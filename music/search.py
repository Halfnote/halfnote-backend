import logging
import string
from contextlib import contextmanager
from typing import Callable, NamedTuple

from django.conf import settings
from django.db import DEFAULT_DB_ALIAS, DatabaseError, connections, transaction
from django.db.models import (
    Avg, Case, Count, Exists, F, FloatField, IntegerField, OuterRef, Q, Subquery, TextField, Value, When)
from django.db.models.functions import Cast, Coalesce, Concat, Lower, NullIf
from django.utils import timezone
from rest_framework.decorators import api_view, throttle_classes
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle

from accounts.serializers import PersonSerializer
from accounts.views import ranked_people
from warehouse import models as warehouse
from warehouse.models import Clean, sort_key
from warehouse.router import is_shared_catalog
from warehouse.text import clean, clean_like_postgres, without_marks

from . import views
from .models import Album, Artist, ArtistFollow, List, Review, Song
from .services import ExternalMusicService

logger = logging.getLogger(__name__)

ALL_TYPES = 'all'
PAGE_SIZE = 20
PREVIEW_SIZE = 3
MAX_RESULTS = 1000
MIN_QUERY_LENGTH = 2
MIN_CATALOG_QUERY_LENGTH = 3
QUERY_TIMEOUT = '500ms'
SHARED_CATALOG_QUERY_TIMEOUT = '1000ms'
REVIEW_PREVIEW_LENGTH = 200
EVERY_WORD_RANK = 4
SONG_STARTS_WITH_QUERY_RANK = 5
SONG_CONTAINS_QUERY_RANK = 6
# Two calls can run one after the other, so neither may wait long.
DISCOGS_ARTISTS_TIMEOUT_SECONDS = 4
# The app rounds averages, so 7.5 is shown as an 8.
MIN_AVERAGE_SHOWN_AS_8 = 7.5


class DiscoverSearchThrottle(UserRateThrottle):
    scope = 'discover_search'


class SongMatches(NamedTuple):
    """Discogs IDs of the albums that have a matching song."""
    starting_with_query: frozenset = frozenset()
    containing_query: frozenset = frozenset()
    is_complete: bool = True


class Search(NamedTuple):
    request: object
    typed: str
    type: str
    filters: frozenset
    year: str
    sort: str
    page: int
    songs: SongMatches = SongMatches()

    @property
    def user(self):
        return self.request.user

    # App columns are cleaned in Postgres, but the catalog's search_text was cleaned in Python, which
    # strips more accent marks. Each side needs a query cleaned the same way, or some scripts never match.
    @property
    def query(self):
        return clean_like_postgres(self.typed)

    @property
    def catalog_query(self):
        return without_marks(self.typed)

    @property
    def can_use_catalog(self):
        return len(self.catalog_query) >= MIN_CATALOG_QUERY_LENGTH

    @property
    def is_filtered(self):
        return bool(self.filters or self.year)

    @property
    def page_size(self):
        return PREVIEW_SIZE if self.type == ALL_TYPES else PAGE_SIZE

    def without_filters(self):
        return self._replace(filters=frozenset(), year='')


class SearchType(NamedTuple):
    build_querysets: Callable
    build_rows: Callable
    sorts: dict
    filters: set = frozenset()
    has_year: bool = False
    uses_catalog: bool = False


class TypeResult(NamedTuple):
    match_count: int | None
    filtered_count: int | None
    rows: list


def match_rank(query, *fields):
    starts_with_query = Q()
    word_starts_with_query = Q()
    for field in fields:
        starts_with_query |= Q(**{f'{field}__startswith': query})
        word_starts_with_query |= Q(**{f'{field}__contains': f' {query}'})
    return Case(
        When(starts_with_query, then=1),
        When(word_starts_with_query, then=2),
        default=3,
        output_field=IntegerField())


def title_and_artist(title, artist):
    return Concat(Clean(title), Value(' '), Clean(artist), output_field=TextField())


def has_every_word(field, query):
    """Matches the words in any order: "lorde melodrama" finds the text "melodrama lorde"."""
    words = {word.strip(string.punctuation) for word in query.split()}
    has_long_word = any(len(word) >= MIN_CATALOG_QUERY_LENGTH for word in words)
    # The catalog's indexes can't find words shorter than 3 characters, so at least one must be longer.
    if not has_long_word:
        return Q(**{f'{field}__contains': query})
    matches = Q()
    for word in sorted(words):
        matches &= Q(**{f'{field}__contains': word})
    return matches


def average_rating():
    rated = Review.objects.filter(rating__isnull=False)
    newer_by_same_user = rated.filter(
        album=OuterRef('album'), user=OuterRef('user'), created_at__gt=OuterRef('created_at'))
    latest_per_user = rated.filter(~Exists(newer_by_same_user), album=OuterRef('pk'))
    return Subquery(latest_per_user.order_by().values('album').annotate(average=Avg('rating')).values('average'))


def matches_year(year):
    this_year = timezone.now().year
    return {'': Q(), 'current': Q(year=this_year), 'before': Q(year__lt=this_year)}[year]


def by_followed_users(user):
    return Q(user__in=user.following.all())


def is_saved(model, catalog_id):
    # One query can't span two databases, so a shared catalog needs the saved IDs as values.
    if is_shared_catalog():
        saved_ids = model.objects.values_list('discogs_id', flat=True)
        return Q(**{f'{catalog_id}__in': [int(saved_id) for saved_id in saved_ids if saved_id.isdecimal()]})
    return Exists(model.objects.filter(discogs_id=Cast(OuterRef(catalog_id), TextField())))


@contextmanager
def time_limited_queries(uses_catalog):
    with time_limited_database(DEFAULT_DB_ALIAS, QUERY_TIMEOUT):
        if uses_catalog and is_shared_catalog():
            with time_limited_database(settings.WAREHOUSE_DB, SHARED_CATALOG_QUERY_TIMEOUT):
                yield
        else:
            yield


@contextmanager
def time_limited_database(database, timeout):
    with transaction.atomic(using=database), connections[database].cursor() as cursor:
        cursor.execute('SET LOCAL statement_timeout = %s', [timeout])
        # Otherwise the capped catalog matches can differ between requests, so pages repeat or skip rows.
        cursor.execute('SET LOCAL synchronize_seqscans = off')
        yield


def album_ids_by_song(search):
    saved = (
        Song.objects
        .annotate(search_text=Clean('title'), sort_text=sort_key('title'))
        .values_list('album__discogs_id', flat=True)
        .distinct())
    starting_with_query = set(saved.filter(sort_text__startswith=search.query))
    containing_query = set(saved.filter(search_text__contains=search.query))
    if search.can_use_catalog:
        catalog = (
            warehouse.Song.objects
            .annotate(sort_text=sort_key('title'))
            .values_list('album_id', flat=True))
        catalog_starting = catalog.filter(sort_text__startswith=search.query).order_by('sort_text')
        starting_with_query.update(str(album_id) for album_id in catalog_starting[:MAX_RESULTS])
    return starting_with_query, containing_query - starting_with_query


def search_songs(search):
    try:
        with time_limited_queries(uses_catalog=True):
            starting_with_query, containing_query = album_ids_by_song(search)
    except DatabaseError:
        logger.exception('Song search failed')
        return SongMatches(is_complete=False)
    return SongMatches(frozenset(starting_with_query), frozenset(containing_query))


def album_querysets(search):
    columns = ['discogs_id', 'title', 'artist_name', 'year', 'cover_url', 'rating', 'sort_text', 'popularity', 'match_rank']
    rank = match_rank(search.query, 'sort_text', 'sort_artist')

    saved = (
        Album.objects
        .annotate(search_text=title_and_artist('title', 'artist'))
        .filter(
            matches_year(search.year),
            has_every_word('search_text', search.query)
            | Q(discogs_id__in=search.songs.starting_with_query | search.songs.containing_query))
        .annotate(
            artist_name=F('artist'),
            rating=average_rating(),
            sort_text=sort_key('title'),
            sort_artist=sort_key('artist'),
            popularity=Count('reviews'),
            match_rank=Case(
                When(search_text__contains=search.query, then=rank),
                When(has_every_word('search_text', search.query), then=EVERY_WORD_RANK),
                When(discogs_id__in=search.songs.starting_with_query, then=SONG_STARTS_WITH_QUERY_RANK),
                default=SONG_CONTAINS_QUERY_RANK,
                output_field=IntegerField())))
    if 'rated_8' in search.filters:
        saved = saved.filter(rating__gte=MIN_AVERAGE_SHOWN_AS_8)
    if 'friends_reviewed' in search.filters:
        saved = saved.filter(Exists(Review.objects.filter(by_followed_users(search.user), album=OuterRef('pk'))))
    if search.filters or not search.can_use_catalog:
        return [saved.values(*columns)]

    catalog = (
        warehouse.Album.objects
        .filter(matches_year(search.year), title__isnull=False)
        .exclude(is_saved(Album, 'id'))
        .annotate(
            discogs_id=Cast('id', TextField()),
            rating=Value(None, FloatField()),
            sort_text=sort_key('title'),
            sort_artist=sort_key('artist_name'),
            popularity=Value(0)))
    matches_phrase = Q(search_text__contains=search.catalog_query)
    matches_every_word = has_every_word('search_text', search.catalog_query)

    song_album_ids = [album_id for album_id in search.songs.starting_with_query if album_id.isdecimal()]
    by_song = (
        catalog
        .filter(id__in=song_album_ids)
        .exclude(matches_every_word)
        .annotate(match_rank=Value(SONG_STARTS_WITH_QUERY_RANK)))

    querysets = [
        saved,
        catalog.filter(matches_phrase).annotate(match_rank=rank),
        by_song,
    ]
    if matches_every_word != matches_phrase:
        by_every_word = catalog.filter(matches_every_word).exclude(matches_phrase)
        querysets.append(by_every_word.annotate(match_rank=Value(EVERY_WORD_RANK)))
    return [albums.values(*columns) for albums in querysets]


def album_rows(albums):
    return [{
        'discogs_id': album['discogs_id'],
        'title': album['title'],
        'artist': album['artist_name'],
        'year': album['year'],
        'cover_url': album['cover_url'] or None,
        'average_rating': album['rating'],
    } for album in albums]


def artist_querysets(search):
    columns = ['discogs_id', 'name', 'photo_url', 'sort_text', 'popularity', 'match_rank']
    rank = match_rank(search.query, 'sort_text')

    saved = (
        Artist.objects
        .annotate(search_text=Clean('name'))
        .filter(search_text__contains=search.query)
        .annotate(
            photo_url=F('primary_image_url'),
            sort_text=sort_key('name'),
            popularity=Count('albums__reviews'),
            match_rank=rank))
    if 'following' in search.filters:
        saved = saved.filter(Exists(ArtistFollow.objects.filter(artist=OuterRef('pk'), user=search.user)))
    if search.filters or not search.can_use_catalog:
        return [saved.values(*columns)]

    catalog = (
        warehouse.Artist.objects
        .filter(search_text__contains=search.catalog_query)
        .exclude(id=views.VARIOUS_ARTISTS_ID)
        .exclude(is_saved(Artist, 'id'))
        .annotate(
            discogs_id=Cast('id', TextField()),
            photo_url=F('image_url'),
            sort_text=sort_key('name'),
            popularity=Value(0),
            match_rank=rank))
    return [saved.values(*columns), catalog.values(*columns)]


def artist_rows(artists):
    ids = [artist['discogs_id'] for artist in artists]
    saved_album_counts = dict(
        Artist.objects.filter(discogs_id__in=ids).values_list('discogs_id').annotate(Count('albums')))
    catalog_album_counts = dict(
        warehouse.Album.objects.filter(artist_id__in=ids, title__isnull=False)
        .values_list('artist_id').annotate(Count('id')))
    clean_artist_name = ExternalMusicService()._clean_artist_name

    return [{
        'discogs_id': artist['discogs_id'],
        'name': clean_artist_name(artist['name']),
        'image_url': artist['photo_url'] or None,
        'album_count': max(
            saved_album_counts.get(artist['discogs_id'], 0),
            catalog_album_counts.get(int(artist['discogs_id']), 0)),
        'review_count': artist['popularity'],
    } for artist in artists]


def review_querysets(search):
    reviews = (
        Review.objects
        .select_related('user', 'album')
        .annotate(album_text=title_and_artist('album__title', 'album__artist'), headline_text=Clean('headline'))
        .filter(has_every_word('album_text', search.query) | Q(headline_text__contains=search.query))
        .annotate(
            sort_title=sort_key('album__title'),
            sort_artist=sort_key('album__artist'),
            sort_headline=sort_key('headline'),
            popularity=Count('likes'),
            match_rank=match_rank(search.query, 'sort_title', 'sort_artist', 'sort_headline'),
            is_following=Exists(search.user.following.filter(pk=OuterRef('user')))))
    if 'from_friends' in search.filters:
        reviews = reviews.filter(is_following=True)
    if 'rated_8' in search.filters:
        reviews = reviews.filter(rating__gte=8)
    return [reviews]


def review_rows(reviews):
    return [{
        'id': review.id,
        'user': {
            'username': review.user.username,
            'display_name': review.user.name or review.user.username,
            'avatar': review.user.avatar.url if review.user.avatar else None,
            'avatar_preset': review.user.avatar_preset,
        },
        'is_following': review.is_following,
        'created_at': review.created_at,
        'album': {
            'discogs_id': review.album.discogs_id,
            'title': review.album.title,
            'cover_url': review.album.cover_url or None,
        },
        'rating': review.rating,
        'headline': review.headline,
        'body': review.body[:REVIEW_PREVIEW_LENGTH],
    } for review in reviews]


def list_querysets(search):
    lists = (
        List.objects
        .select_related('user')
        .annotate(search_text=Clean('name'))
        .filter(Q(is_public=True) | Q(user=search.user), search_text__contains=search.query)
        .annotate(
            sort_text=sort_key('name'),
            popularity=Count('likes', distinct=True),
            album_count=Count('items', distinct=True),
            match_rank=match_rank(search.query, 'sort_text')))
    if 'by_friends' in search.filters:
        lists = lists.filter(by_followed_users(search.user))
    return [lists]


def list_rows(lists):
    return [{
        'id': album_list.id,
        'name': album_list.name,
        'owner_username': album_list.user.username,
        'album_count': album_list.album_count,
    } for album_list in lists]


def people_querysets(search):
    people = ranked_people(search.typed, search.request).annotate(
        sort_text=Lower(Coalesce(NullIf('name', Value('')), 'username')))
    if 'following' in search.filters:
        people = people.filter(is_following=True)
    return [people]


def people_rows(people):
    return [{**PersonSerializer(person).data, 'bio': person.bio} for person in people]


HIGHEST_RATED = F('rating').desc(nulls_last=True)

SEARCH_TYPES = {
    'albums': SearchType(
        album_querysets,
        album_rows,
        filters={'rated_8', 'friends_reviewed'},
        has_year=True,
        uses_catalog=True,
        sorts={
            'best': ['match_rank', '-popularity', 'sort_text', 'discogs_id'],
            'rating': [HIGHEST_RATED, 'sort_text', 'discogs_id'],
            'newest': [F('year').desc(nulls_last=True), 'sort_text', 'discogs_id'],
            'az': ['sort_text', 'discogs_id'],
        }),
    'artists': SearchType(
        artist_querysets,
        artist_rows,
        filters={'following'},
        uses_catalog=True,
        sorts={
            'best': ['match_rank', '-popularity', 'sort_text', 'discogs_id'],
            'az': ['sort_text', 'discogs_id'],
        }),
    'reviews': SearchType(
        review_querysets,
        review_rows,
        filters={'from_friends', 'rated_8'},
        sorts={
            'best': ['match_rank', '-popularity', '-created_at', '-id'],
            'rating': [HIGHEST_RATED, '-created_at', '-id'],
            'newest': ['-created_at', '-id'],
        }),
    'lists': SearchType(
        list_querysets,
        list_rows,
        filters={'by_friends'},
        sorts={
            'best': ['match_rank', '-popularity', '-updated_at', '-id'],
            'az': ['sort_text', 'id'],
        }),
    'people': SearchType(
        people_querysets,
        people_rows,
        filters={'following'},
        sorts={
            'best': ['rank', 'username'],
            'az': ['sort_text', 'username'],
        }),
}


def count_matches(querysets):
    capped_counts = [queryset.values(one=Value(1))[:MAX_RESULTS].count() for queryset in querysets]
    return min(MAX_RESULTS, sum(capped_counts))


def capped_matches(catalog_matches, query):
    # Ranking every catalog match for a common word like "the" takes seconds. Rank only the first
    # titles that start with the query plus a capped set of other matches.
    starting_with_query = catalog_matches.filter(sort_text__startswith=query).order_by('sort_text')
    return starting_with_query[:MAX_RESULTS], catalog_matches[:MAX_RESULTS]


def fetch_page(search_type, search):
    saved, *catalog = search_type.build_querysets(search)
    sort_fields = search_type.sorts[search.sort]
    first = (search.page - 1) * search.page_size
    end = first + search.page_size
    if catalog and is_shared_catalog():
        return search_type.build_rows(rows_from_two_databases(saved, catalog, search.query, sort_fields, end)[first:end])

    matches = saved
    for catalog_matches in catalog:
        matches = matches.union(*capped_matches(catalog_matches, search.query))
    return search_type.build_rows(matches.order_by(*sort_fields)[first:end])


def rows_from_two_databases(saved, catalog, query, sort_fields, row_limit):
    capped_catalog = [matches for catalog_matches in catalog for matches in capped_matches(catalog_matches, query)]
    catalog_matches = capped_catalog[0].union(*capped_catalog[1:])
    rows = [
        *saved.order_by(*sort_fields)[:row_limit],
        *catalog_matches.order_by(*sort_fields)[:row_limit],
    ]
    return sort_rows(rows, sort_fields)


def sort_rows(rows, sort_fields):
    """Sort like Postgres does. Every descending field with empty values puts them last."""
    for sort_field in reversed(sort_fields):
        if isinstance(sort_field, str):
            name, is_descending = sort_field.removeprefix('-'), sort_field.startswith('-')
        else:
            name, is_descending = sort_field.expression.name, sort_field.descending
        rows = sorted(rows, key=lambda row: (row[name] is not None, row[name]), reverse=is_descending)
    return rows


def search_database(search_type, search):
    with time_limited_queries(search_type.uses_catalog):
        match_count = count_matches(search_type.build_querysets(search.without_filters()))
        filtered_count = match_count
        if search.is_filtered:
            filtered_count = count_matches(search_type.build_querysets(search))
        return TypeResult(match_count, filtered_count, fetch_page(search_type, search))


def discogs_albums(query):
    hits, _ = views.cached_discogs_albums(query)
    return album_rows([{
        'discogs_id': str(hit['id']),
        'title': hit['title'],
        'artist_name': hit['artist'],
        'year': int(hit['year']) if hit['year'] else None,
        'cover_url': views.discogs_image(hit),
        'rating': hit['average_rating'],
    } for hit in views.with_average_ratings(hits[:PAGE_SIZE])])


def fetch_discogs_artists(query):
    hits = views.request_discogs_search(query, timeout=DISCOGS_ARTISTS_TIMEOUT_SECONDS, type='artist')
    if hits is None:
        return None
    artists = [{
        'discogs_id': str(hit['id']),
        'name': hit['title'],
        'photo_url': views.discogs_image(hit),
        'popularity': 0,
    } for hit in hits if str(hit['id']) != views.VARIOUS_ARTISTS_ID]
    return [artist for artist in artists if artist['photo_url'] or clean(artist['name']) == clean(query)]


def discogs_artists(query):
    cache_key = f'artist_search_{views.query_hash(query)}'
    artists, _ = views.cached_discogs(cache_key, lambda: fetch_discogs_artists(query))
    return artist_rows(artists[:PAGE_SIZE])


DISCOGS_SEARCHES = {'albums': discogs_albums, 'artists': discogs_artists}


def types_to_ask_discogs(search, results):
    can_ask_discogs = search.can_use_catalog and search.page == 1 and not search.is_filtered
    if not can_ask_discogs:
        return []
    # The Discogs budget is shared by every user, so the All tab asks only when it has no albums and no artists.
    types = [type_name for type_name in DISCOGS_SEARCHES if search.type in (ALL_TYPES, type_name)]
    has_no_matches = all(results[type_name].match_count == 0 for type_name in types)
    return types if has_no_matches else []


def search_discogs(type_name, search):
    try:
        rows = DISCOGS_SEARCHES[type_name](search.typed.lower())
    except Exception:
        logger.exception(f'Discogs search failed for {type_name}')
        return TypeResult(0, 0, [])
    return TypeResult(len(rows), len(rows), rows[:search.page_size])


def read_search(request):
    def reject(message):
        raise ValidationError({'error': message})

    params = request.GET
    typed = ' '.join(params.get('q', '').split())
    if '\x00' in typed or len(typed) > views.SEARCH_MAX_LENGTH or len(clean_like_postgres(typed)) < MIN_QUERY_LENGTH:
        reject(f'q must be {MIN_QUERY_LENGTH} to {views.SEARCH_MAX_LENGTH} characters')

    type_name = params.get('type', ALL_TYPES)
    if type_name == ALL_TYPES:
        allowed_filters, allowed_years, allowed_sorts, last_page = set(), {''}, {'best'}, 1
    elif type_name in SEARCH_TYPES:
        search_type = SEARCH_TYPES[type_name]
        allowed_filters, allowed_sorts = search_type.filters, search_type.sorts
        allowed_years = {'', 'current', 'before'} if search_type.has_year else {''}
        last_page = MAX_RESULTS // PAGE_SIZE
    else:
        reject('Unknown type')

    filters = frozenset(name for name in params.get('filters', '').split(',') if name)
    if not filters <= allowed_filters:
        reject(f'Unknown filter for {type_name}')
    year = params.get('year', '')
    if year not in allowed_years:
        reject(f'Unknown year for {type_name}')
    sort = params.get('sort', 'best')
    if sort not in allowed_sorts:
        reject(f'Unknown sort for {type_name}')
    try:
        page = int(params.get('page', '1'))
    except ValueError:
        reject('Unknown page')
    if not 1 <= page <= last_page:
        reject('Unknown page')

    return Search(request, typed, type_name, filters, year, sort, page)


@api_view(['GET'])
@throttle_classes([DiscoverSearchThrottle])
def discover_search(request):
    search = read_search(request)
    shown_types = list(SEARCH_TYPES) if search.type == ALL_TYPES else [search.type]
    if 'albums' in shown_types:
        search = search._replace(songs=search_songs(search))
    results = {}
    failed_types = []
    for type_name in shown_types:
        try:
            result = search_database(SEARCH_TYPES[type_name], search)
        except DatabaseError:
            logger.exception(f'Search failed for {type_name}')
            failed_types.append(type_name)
            result = TypeResult(None, None, [])
        is_missing_song_matches = type_name == 'albums' and not search.songs.is_complete
        if result.match_count == 0 and is_missing_song_matches:
            failed_types.append(type_name)
            result = TypeResult(None, None, [])
        results[type_name] = result
    for type_name in types_to_ask_discogs(search, results):
        results[type_name] = search_discogs(type_name, search)

    if len(failed_types) == len(SEARCH_TYPES):
        return Response({'error': 'Search failed'}, status=500)

    body = {
        'counts': {type_name: result.match_count for type_name, result in results.items()},
        'errors': failed_types,
    }
    if search.type == ALL_TYPES:
        body['sections'] = {type_name: result.rows for type_name, result in results.items()}
    else:
        selected = results[search.type]
        body |= {'total': selected.filtered_count, 'page': search.page, 'results': selected.rows}
    return Response(body)
