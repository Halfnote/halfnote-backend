import logging
from typing import Callable, NamedTuple

from django.db import DatabaseError, connection, transaction
from django.db.models import Avg, Case, Count, Exists, F, FloatField, IntegerField, OuterRef, Q, Subquery, TextField, Value, When
from django.db.models.functions import Cast, Coalesce, Concat, Left, Lower, NullIf
from django.utils import timezone
from rest_framework.decorators import api_view, throttle_classes
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle

from accounts.serializers import PersonSerializer
from accounts.views import ranked_people
from warehouse import models as warehouse
from warehouse.models import Clean, sort_key
from warehouse.text import clean, clean_like_postgres, without_marks

from . import views
from .models import Album, Artist, ArtistFollow, List, Review, Song
from .services import ExternalMusicService

logger = logging.getLogger(__name__)

PAGE_SIZE = 20
PREVIEW_SIZE = 3
MAX_RESULTS = 1000
CATALOG_MIN_LENGTH = 3
TYPE_TIMEOUT = '500ms'
BEST = ['tier', '-popularity', 'key', 'ref']
NEWEST = [F('year').desc(nulls_last=True), 'key', 'ref']
AZ = ['key', 'ref']


class DiscoverSearchThrottle(UserRateThrottle):
    scope = 'discover_search'


class Search(NamedTuple):
    q: str
    request: object
    filters: frozenset = frozenset()
    year: str = ''

    @property
    def catalog_q(self):
        return without_marks(self.q)


class Kind(NamedTuple):
    sources: Callable
    rows: Callable
    filters: set
    sorts: dict
    has_year: bool = False


def tier(q, *fields):
    starts, word = Q(), Q()
    for field in fields:
        starts |= Q(**{f'{field}__startswith': q})
        word |= Q(**{f'{field}__contains': f' {q}'})
    return Case(When(starts, then=1), When(word, then=2), default=3, output_field=IntegerField())


def average_rating():
    rated = Review.objects.filter(rating__isnull=False)
    newer = rated.filter(album=OuterRef('album'), user=OuterRef('user'), created_at__gt=OuterRef('created_at'))
    latest = rated.filter(~Exists(newer), album=OuterRef('pk'))
    return Subquery(latest.order_by().values('album').annotate(average=Avg('rating')).values('average'))


def in_year(year):
    this_year = timezone.now().year
    return {'': Q(), 'current': Q(year=this_year), 'before': Q(year__lt=this_year)}[year]


def by_followed(user):
    return Q(user__in=user.following.all())


def is_saved(discogs_id):
    return Exists(Album.objects.filter(discogs_id=Cast(OuterRef(discogs_id), TextField())))


def albums(search):
    columns = ['ref', 'key', 'name', 'by', 'year', 'cover', 'rating', 'popularity', 'tier']
    q = search.q
    saved = (Album.objects
             .annotate(key=sort_key('title'), by_key=sort_key('artist'),
                       text=Concat(Clean('title'), Value(' '), Clean('artist'), output_field=TextField()))
             .filter(in_year(search.year), text__contains=q)
             .annotate(ref=F('discogs_id'), name=F('title'), by=F('artist'), cover=F('cover_url'),
                       rating=average_rating(), popularity=Count('reviews'), tier=tier(q, 'key', 'by_key')))
    if 'rated_8' in search.filters:
        saved = saved.filter(rating__gte=8)
    if 'friends_reviewed' in search.filters:
        saved = saved.filter(Exists(Review.objects.filter(by_followed(search.request.user), album=OuterRef('pk'))))
    if search.filters or len(search.catalog_q) < CATALOG_MIN_LENGTH:
        return [saved.values(*columns)]
    catalog = (warehouse.Album.objects
               .filter(in_year(search.year), ~is_saved('id'), search_text__contains=search.catalog_q, title__isnull=False)
               .annotate(key=sort_key('title'), by_key=sort_key('artist_name'),
                         ref=Cast('id', TextField()), name=F('title'), by=F('artist_name'), cover=F('cover_url'),
                         rating=Value(None, FloatField()), popularity=Value(0), tier=tier(q, 'key', 'by_key')))
    return [saved.values(*columns), catalog.values(*columns)]


def album_rows(found):
    return [{'discogs_id': a['ref'], 'title': a['name'], 'artist': a['by'], 'year': a['year'],
             'cover_url': a['cover'] or None, 'average_rating': a['rating']} for a in found]


def songs(search):
    columns = ['ref', 'key', 'name', 'place', 'year', 'popularity', 'tier']
    q = search.q
    saved = (Song.objects.annotate(key=sort_key('title'), text=Clean('title')).filter(text__contains=q)
             .annotate(ref=F('album__discogs_id'), name=F('title'), place=F('position'), year=F('album__year'),
                       popularity=Count('album__reviews'), tier=tier(q, 'key'))
             .filter(in_year(search.year)))
    if len(search.catalog_q) < CATALOG_MIN_LENGTH:
        return [saved.values(*columns)]
    album = warehouse.Album.objects.filter(in_year(search.year), id=OuterRef('album_id'), title__isnull=False)
    catalog = (warehouse.Song.objects.annotate(key=sort_key('title'), text=Clean('title'))
               .filter(Exists(album), ~is_saved('album_id'), text__contains=q)
               .annotate(ref=Cast('album_id', TextField()), name=F('title'), place=F('position'),
                         year=Subquery(album.values('year')), popularity=Value(0), tier=tier(q, 'key')))
    return [saved.values(*columns), catalog.values(*columns)]


def song_rows(found):
    ids = {s['ref'] for s in found}
    albums = {str(a.id): (a.title, a.artist_name, a.cover_url) for a in warehouse.Album.objects.filter(id__in=ids)}
    albums |= {a.discogs_id: (a.title, a.artist, a.cover_url) for a in Album.objects.filter(discogs_id__in=ids)}
    rows = []
    for song in found:
        title, artist, cover = albums[song['ref']]
        rows.append({'title': song['name'], 'artist': artist, 'position': song['place'],
                     'album': {'discogs_id': song['ref'], 'title': title, 'cover_url': cover or None}})
    return rows


def artists(search):
    columns = ['ref', 'key', 'label', 'image', 'popularity', 'tier']
    q = search.q
    saved = (Artist.objects.annotate(key=sort_key('name'), text=Clean('name')).filter(text__contains=q)
             .annotate(ref=F('discogs_id'), label=F('name'), image=F('primary_image_url'),
                       popularity=Count('albums__reviews'), tier=tier(q, 'key')))
    if 'following' in search.filters:
        saved = saved.filter(Exists(ArtistFollow.objects.filter(artist=OuterRef('pk'), user=search.request.user)))
    if search.filters or len(search.catalog_q) < CATALOG_MIN_LENGTH:
        return [saved.values(*columns)]
    known = Artist.objects.filter(discogs_id=Cast(OuterRef('id'), TextField()))
    catalog = (warehouse.Artist.objects.exclude(id=views.VARIOUS_ARTISTS_ID).filter(~Exists(known), search_text__contains=search.catalog_q)
               .annotate(key=sort_key('name'), ref=Cast('id', TextField()), label=F('name'), image=F('image_url'),
                         popularity=Value(0), tier=tier(q, 'key')))
    return [saved.values(*columns), catalog.values(*columns)]


def artist_rows(found):
    ids = [a['ref'] for a in found]
    saved = dict(Artist.objects.filter(discogs_id__in=ids).values_list('discogs_id').annotate(Count('albums')))
    catalog = dict(warehouse.Album.objects.filter(artist_id__in=ids, title__isnull=False).values_list('artist_id').annotate(Count('id')))
    return [{'discogs_id': a['ref'], 'name': ExternalMusicService()._clean_artist_name(a['label']), 'image_url': a['image'] or None,
             'album_count': max(saved.get(a['ref'], 0), catalog.get(int(a['ref']), 0)), 'review_count': a['popularity']} for a in found]


def reviews(search):
    q = search.q
    found = (Review.objects.select_related('user', 'album')
             .annotate(title_key=sort_key('album__title'), by_key=sort_key('album__artist'), headline_key=sort_key('headline'),
                       headline_text=Clean('headline'),
                       text=Concat(Clean('album__title'), Value(' '), Clean('album__artist'), output_field=TextField()))
             .filter(Q(text__contains=q) | Q(headline_text__contains=q))
             .annotate(popularity=Count('likes'), tier=tier(q, 'title_key', 'by_key', 'headline_key'), body_start=Left('body', 200),
                       is_following=Exists(search.request.user.following.filter(pk=OuterRef('user')))))
    if 'from_friends' in search.filters:
        found = found.filter(is_following=True)
    if 'rated_8' in search.filters:
        found = found.filter(rating__gte=8)
    return [found]


def review_rows(found):
    return [{
        'id': r.id,
        'user': {'username': r.user.username, 'display_name': r.user.name or r.user.username,
                 'avatar': r.user.avatar.url if r.user.avatar else None, 'avatar_preset': r.user.avatar_preset},
        'is_following': r.is_following,
        'created_at': r.created_at,
        'album': {'discogs_id': r.album.discogs_id, 'title': r.album.title, 'cover_url': r.album.cover_url or None},
        'rating': r.rating,
        'headline': r.headline,
        'body': r.body_start,
    } for r in found]


def lists(search):
    q, user = search.q, search.request.user
    found = (List.objects.filter(Q(is_public=True) | Q(user=user)).select_related('user')
             .annotate(key=sort_key('name'), text=Clean('name')).filter(text__contains=q)
             .annotate(popularity=Count('likes', distinct=True), album_count=Count('items', distinct=True), tier=tier(q, 'key')))
    if 'by_friends' in search.filters:
        found = found.filter(by_followed(user))
    return [found]


def list_rows(found):
    return [{'id': l.id, 'name': l.name, 'owner_username': l.user.username, 'album_count': l.album_count} for l in found]


def people(search):
    found = ranked_people(' '.join(search.request.GET['q'].split()), search.request).annotate(
        key=Lower(Coalesce(NullIf('name', Value('')), 'username')))
    return [found.filter(is_following=True) if search.filters else found]


def person_rows(found):
    return [{**PersonSerializer(p).data, 'bio': p.bio} for p in found]


KINDS = {
    'albums': Kind(albums, album_rows, {'rated_8', 'friends_reviewed'}, {
        'best': BEST, 'rating': [F('rating').desc(nulls_last=True), 'key', 'ref'], 'newest': NEWEST, 'az': AZ}, has_year=True),
    'songs': Kind(songs, song_rows, set(), {'best': BEST, 'newest': NEWEST, 'az': AZ}, has_year=True),
    'artists': Kind(artists, artist_rows, {'following'}, {'best': BEST, 'az': AZ}),
    'reviews': Kind(reviews, review_rows, {'from_friends', 'rated_8'}, {
        'best': ['tier', '-popularity', '-created_at', '-id'], 'rating': [F('rating').desc(nulls_last=True), '-created_at', '-id'],
        'newest': ['-created_at', '-id']}),
    'lists': Kind(lists, list_rows, {'by_friends'}, {'best': ['tier', '-popularity', '-updated_at', '-id'], 'az': ['key', 'id']}),
    'people': Kind(people, person_rows, {'following'}, {'best': ['rank', 'username'], 'az': ['key', 'username']}),
}


def discogs_albums(query):
    hits, _ = views.cached_discogs_albums(query)
    return album_rows([{
        'ref': str(h['id']), 'name': h['title'], 'by': h['artist'], 'year': int(h['year']) if h['year'] else None,
        'cover': views.discogs_image(h), 'rating': h['average_rating']} for h in views.with_average_ratings(hits[:PAGE_SIZE])])


def fetch_discogs_artists(query):
    hits = views.request_discogs_search(query, type='artist')
    if hits is None:
        return None
    found = [{'ref': str(h['id']), 'label': h['title'], 'image': views.discogs_image(h), 'popularity': 0} for h in hits]
    return [a for a in found if a['ref'] != views.VARIOUS_ARTISTS_ID and (a['image'] or clean(a['label']) == clean(query))]


def discogs_artists(query):
    hits, _ = views.cached_discogs(f'artist_search_{views.query_hash(query)}', lambda: fetch_discogs_artists(query))
    return artist_rows(hits[:PAGE_SIZE])


DISCOGS = {'albums': discogs_albums, 'artists': discogs_artists}


def count(sources):
    return min(MAX_RESULTS, sum(s.values(one=Value(1))[:MAX_RESULTS].count() for s in sources))


def read_params(params):
    typed = ' '.join(params.get('q', '').split())
    q = clean_like_postgres(typed)
    if len(q) < 2 or len(typed) > views.SEARCH_MAX_LENGTH or '\x00' in typed:
        return None, f'q must be 2 to {views.SEARCH_MAX_LENGTH} characters'

    name = params.get('type', 'all')
    if name != 'all' and name not in KINDS:
        return None, 'Unknown type'
    kind = KINDS.get(name)
    filters = frozenset(filter(None, params.get('filters', '').split(',')))
    if not filters <= (kind.filters if kind else set()):
        return None, f'Unknown filter for {name}'
    year = params.get('year', '')
    if year not in (('', 'current', 'before') if kind and kind.has_year else ('',)):
        return None, f'Unknown year for {name}'
    sort = params.get('sort', 'best')
    if sort not in (kind.sorts if kind else ('best',)):
        return None, f'Unknown sort for {name}'
    page = params.get('page', '1')
    if page not in map(str, range(1, MAX_RESULTS // PAGE_SIZE + 1 if kind else 2)):
        return None, 'Unknown page'
    return (q, name, filters, year, sort, int(page)), None


def find(kind, search, sort, page, limit):
    start = (page - 1) * limit
    found, *catalog = kind.sources(search)
    if catalog:
        prefixed = catalog[0].filter(key__startswith=search.q).order_by('key')[:MAX_RESULTS]
        found = found.union(prefixed, catalog[0][:MAX_RESULTS])
    return kind.rows(found.order_by(*kind.sorts[sort])[start:start + limit])


@api_view(['GET'])
@throttle_classes([DiscoverSearchThrottle])
def discover_search(request):
    params, error = read_params(request.GET)
    if error:
        return Response({'error': error}, status=400)
    q, selected, filters, year, sort, page = params

    size = PREVIEW_SIZE if selected == 'all' else PAGE_SIZE
    counts, totals, sections, errors = {}, {}, {}, []
    for name, kind in KINDS.items():
        shown = selected in ('all', name)
        try:
            with transaction.atomic(), connection.cursor() as cursor:
                cursor.execute('SET LOCAL statement_timeout = %s', [TYPE_TIMEOUT])
                counts[name] = totals[name] = count(kind.sources(Search(q, request)))
                if shown:
                    search = Search(q, request, filters, year)
                    if filters or year:
                        totals[name] = count(kind.sources(search))
                    sections[name] = find(kind, search, sort, page, size)
        except DatabaseError:
            logger.exception(f'Search failed for {name}')
            errors.append(name)
            counts[name] = totals[name] = None
            sections[name] = []
            continue
        if shown and name in DISCOGS and not counts[name] and len(q) >= CATALOG_MIN_LENGTH and page == 1 and not filters and not year:
            try:
                found = DISCOGS[name](' '.join(request.GET['q'].lower().split()))
            except Exception:
                logger.exception(f'Discogs fallback failed for {name}')
                continue
            counts[name] = totals[name] = len(found)
            sections[name] = found[:size]

    if len(errors) == len(KINDS):
        return Response({'error': 'Search failed'}, status=500)
    if selected == 'all':
        return Response({'counts': counts, 'errors': errors, 'sections': sections})
    return Response({'counts': counts, 'errors': errors, 'total': totals[selected], 'page': page, 'results': sections[selected]})
