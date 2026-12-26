"""
Halfnote Music Views
Optimized views for music search, reviews, and social features with performance improvements
"""

import hashlib
import re
import logging
import requests
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.postgres.search import TrigramSimilarity, TrigramWordSimilarity
from django.core.cache import cache
from django.db import DatabaseError, transaction
from django.db.models import Count, Exists, Max, OuterRef, Q, Sum, prefetch_related_objects
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes, throttle_classes
from rest_framework.pagination import CursorPagination
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle

from .models import fill_songs, latest_rated_average, RecentlyViewedAlbum, Album, Review, Genre, Activity, ReviewLike, Comment, List, ListItem, ListLike, Artist, ArtistFollow, OnThisDay
from .serializers import (
    AlbumSerializer, SongSerializer, ReviewSerializer, ReviewWriteSerializer, AlbumSearchResultSerializer,
    ActivitySerializer, CommentSerializer, GenreSerializer,
    ListSerializer, ListSummarySerializer, ListItemSerializer
)
from .crate import crate_albums
from .onboarding import ONBOARDING_DISCOGS_IDS
from .services import DiscogsUnavailable, album_details, artist_details, discogs_budget_left, discogs_headers
from warehouse import models as warehouse
from warehouse.models import sort_key
from warehouse.text import clean, clean_like_postgres

User = get_user_model()

logger = logging.getLogger(__name__)


# ============================================================================
# SEARCH VIEWS
# ============================================================================

SEARCH_PAGE_SIZE = 50


def request_discogs_search(query, search_type='q', timeout=10, **params):
    """Discogs search hits (masters by default), or None when Discogs failed (429, timeout, outage) or the minute budget is spent."""
    if not discogs_budget_left():
        logger.warning("Discogs search skipped: minute budget spent")
        return None
    try:
        response = requests.get(
            f"{settings.DISCOGS_API_URL}/database/search",
            params={
                search_type: query,
                "type": "master",
                "per_page": SEARCH_PAGE_SIZE,
                **params,
            },
            headers=discogs_headers(),
            timeout=(2, timeout)
        )
    except requests.RequestException as e:
        logger.error(f"Discogs API error: {e}")
        return None

    if not response.ok:
        logger.error(f"Discogs API error: {response.status_code}")
        return None

    return response.json().get('results', [])


SEARCH_TTL = 60 * 60 * 24 * 7
SEARCH_FRESH_FOR = 60 * 60 * 24
SEARCH_MAX_LENGTH = 100
SEARCH_TYPES = ('q', 'artist')


class SearchThrottle(UserRateThrottle):
    scope = 'search'


LOCAL_RESULTS_LIMIT = 10
ARTIST_MATCHES = 5
MAX_SCORED_MATCHES = 300


def with_average_ratings(results):
    reviews = defaultdict(list)
    for review in Review.objects.filter(album__discogs_id__in=[str(r['id']) for r in results], rating__isnull=False).select_related('album'):
        reviews[review.album.discogs_id].append(review)
    return [{**r, 'average_rating': latest_rated_average(reviews[str(r['id'])])[0]} for r in results]


def search_local_albums(query, search_type='q'):
    """Albums already in our database, most reviewed first, in the Discogs search result shape."""
    matches = Q(artist__icontains=query)
    if search_type == 'q':
        matches |= Q(title__icontains=query)
    albums = (Album.objects.filter(matches)
              .annotate(review_count=Count('reviews')).order_by('-review_count', 'title')[:LOCAL_RESULTS_LIMIT])
    return [{
        'id': int(a.discogs_id),
        'title': a.title,
        'artist': a.artist,
        'year': a.year,
        'genre': a.discogs_genres,
        'style': a.discogs_styles,
        'cover_image': a.cover_url or '',
        'artist_photo_url': a.artist_photo_url,
        'thumb': a.cover_url or '',
    } for a in albums]


def by_similarity(query):
    return TrigramWordSimilarity(query, 'search_text').desc(), TrigramSimilarity('search_text', query).desc()


def warehouse_artists(query):
    # Trigram indexes can't serve queries shorter than 3 characters.
    if len(query) < 3:
        return warehouse.Artist.objects.none()
    query = clean(query)
    return warehouse.Artist.objects.filter(search_text__trigram_word_similar=query).order_by(*by_similarity(query))


def warehouse_album_ids_to_score(query):
    # A common word matches thousands of albums, and reading them all from disk takes seconds.
    albums = warehouse.Album.objects.filter(title__isnull=False)
    starting_with_query = (albums.annotate(sort_text=sort_key('title'))
                           .filter(sort_text__startswith=clean_like_postgres(query)).order_by('sort_text'))
    containing_query = albums.filter(search_text__trigram_word_similar=clean(query))
    return {
        *starting_with_query.values_list('id', flat=True)[:MAX_SCORED_MATCHES],
        *containing_query.values_list('id', flat=True)[:MAX_SCORED_MATCHES],
    }


def best_warehouse_albums(query):
    # Trigram indexes can't serve queries shorter than 3 characters.
    if len(query) < 3:
        return warehouse.Album.objects.none()
    return (warehouse.Album.objects.filter(id__in=warehouse_album_ids_to_score(query))
            .order_by(*by_similarity(clean(query))))


def search_warehouse_albums(query, search_type='q'):
    if search_type == 'artist':
        artists = list(warehouse_artists(query).values_list('id', flat=True)[:ARTIST_MATCHES])
        albums = sorted(warehouse.Album.objects.filter(artist_id__in=artists, title__isnull=False),
                        key=lambda a: (artists.index(a.artist_id), -(a.year or 0)))
    else:
        albums = best_warehouse_albums(query)
    return [{
        'id': a.id,
        'title': a.title,
        'artist': a.artist_name,
        'year': a.year,
        'genre': a.genres or [],
        'style': a.styles or [],
        'cover_image': a.cover_url or '',
        'artist_photo_url': None,
        'thumb': a.cover_url or '',
    } for a in albums[:SEARCH_PAGE_SIZE]]


def cached_discogs(key, fetch):
    fetched_at, cached = cache.get(key) or (None, None)

    if fetched_at and time.time() - fetched_at < SEARCH_FRESH_FOR:
        return cached, 'hit'

    results = fetch()
    if results is not None:
        cache.set(key, (time.time(), results), SEARCH_TTL)
        return results, 'miss'

    if cached is not None:
        return cached, 'stale'
    return [], 'unavailable'


def query_hash(query):
    return hashlib.md5(query.encode()).hexdigest()


def cached_discogs_albums(query, search_type='q'):
    prefix = 'albums_by_artist_' if search_type == 'artist' else 'search_v2_album'
    return cached_discogs(prefix + query_hash(query), lambda: fetch_discogs_albums(query, search_type))


def search_query(request):
    query = ' '.join(request.GET.get('q', '').split()).lower()
    if not query:
        return None, 'Query parameter required'
    if len(query) > SEARCH_MAX_LENGTH:
        return None, f'Query must be at most {SEARCH_MAX_LENGTH} characters'
    return query, None


@api_view(['GET'])
@permission_classes([AllowAny])
@throttle_classes([SearchThrottle])
def search(request):
    """Albums from our database, then the warehouse; Discogs only when neither has a match."""
    query, error = search_query(request)
    if error:
        return Response({'error': error}, status=400)
    search_type = request.GET.get('type', 'q')
    if search_type not in SEARCH_TYPES:
        return Response({'error': "type must be 'q' or 'artist'"}, status=400)

    try:
        results = search_local_albums(query, search_type)
        seen = {r['id'] for r in results}
        results += [r for r in search_warehouse_albums(query, search_type) if r['id'] not in seen]
        outcome = None
        if not results:
            results, outcome = cached_discogs_albums(query, search_type)
            logger.info(f"Search cache {outcome}")
        return Response({'results': with_average_ratings(results), 'cached': outcome in ('hit', 'stale')})

    except Exception as e:
        logger.error(f"Search failed: {e}")
        return Response({'error': 'Search failed'}, status=500)


def fetch_discogs_albums(query, search_type='q'):
    """Discogs hits parsed into search results, or None when Discogs failed."""
    results = request_discogs_search(query, search_type)
    if results is None:
        return None
    processed_results = []

    for result in results:
        title = result.get('title', '')
        artist = 'Various Artists'
        album_title = title
        
        # Parse artist and title from Discogs format
        if ' - ' in title:
            parts = title.split(' - ', 1)
            if len(parts) == 2 and len(parts[0].strip()) < 100:
                # Clean up disambiguation numbers
                clean_artist = re.sub(r'\s*\(\d+\)$', '', parts[0].strip())
                artist = clean_artist or parts[0].strip()
                album_title = parts[1].strip()
        
        processed_results.append({
            'id': result.get('id'),
            'title': album_title,
            'artist': artist,
            'year': result.get('year'),
            'genre': result.get('genre', []),
            'style': result.get('style', []),
            'cover_image': result.get('cover_image', ''),
            'artist_photo_url': None,
            'thumb': result.get('thumb', ''),
        })
    
    return processed_results


# ============================================================================
# ALBUM VIEWS
# ============================================================================

@api_view(['GET'])
@permission_classes([AllowAny])
def album_detail(request, discogs_id):
    """Get album details with reviews"""
    album = import_album_from_discogs(discogs_id)
    if not album:
        return Response({'error': 'Album not found'}, status=404)

    is_following_author = Exists(User.following.through.objects.filter(from_user_id=request.user.id, to_user=OuterRef('user')))
    reviews = list(Review.objects.filter(album=album).annotate(is_following_author=is_following_author).select_related('user', 'favorite_song').prefetch_related('likes', 'comments', 'user_genres').order_by('-is_following_author', '-created_at'))
    average_rating, rating_count = latest_rated_average(reviews)

    return Response({
        'album': {**AlbumSerializer(album).data, 'songs': SongSerializer(album.songs.all(), many=True).data},
        'reviews': [
            {**data, 'is_following_author': review.is_following_author}
            for review, data in zip(reviews, ReviewSerializer(reviews, many=True, context={'request': request}).data)
        ],
        'review_count': len({r.user_id for r in reviews}),
        'average_rating': average_rating,
        'rating_count': rating_count,
        'exists_in_db': True,
        'cached': False
    })


VARIOUS_ARTISTS_ID = '194'


def is_discogs_id(value):
    return bool(re.fullmatch(r'[1-9][0-9]*', str(value)))


def get_or_create_artist(discogs_id):
    discogs_id = str(discogs_id)
    if not is_discogs_id(discogs_id) or discogs_id == VARIOUS_ARTISTS_ID:
        return None
    artist = Artist.objects.filter(discogs_id=discogs_id).first()
    if artist:
        return artist

    details = artist_details(discogs_id)
    if not details:
        return None
    try:
        with transaction.atomic():
            return Artist.objects.get_or_create(discogs_id=discogs_id, defaults=details)[0]
    except DatabaseError as e:
        logger.error(f"Error saving artist {discogs_id}: {e}")
        return None


def import_album_from_discogs(discogs_id):
    """Import album from Discogs if it doesn't exist"""
    album = Album.objects.filter(discogs_id=discogs_id).first()
    if album:
        return album
    # The ID becomes part of a Discogs URL, so "123?x=1" or "0123" would store a second copy of album 123.
    if not is_discogs_id(discogs_id):
        return None

    album_data = album_details(discogs_id)
    if not album_data:
        return None

    try:
        artist = get_or_create_artist(album_data.get('artist_id'))
    except DiscogsUnavailable:
        artist = None
    with transaction.atomic():
        album, _ = Album.objects.get_or_create(discogs_id=discogs_id, defaults={
            'title': album_data['title'],
            'artist': album_data['artist'],
            'artist_rel': artist,
            'year': album_data.get('year') or None,
            'cover_url': album_data.get('cover_image', ''),
            'artist_photo_url': artist.primary_image_url if artist else None,
            'discogs_genres': album_data.get('genres', []),
            'discogs_styles': album_data.get('styles', []),
            'credits': album_data.get('credits', []),
            'label': album_data.get('label', ''),
        })
        fill_songs(album, album_data.get('tracklist', []))
    return album


# ============================================================================
# REVIEW VIEWS
# ============================================================================

def validation_error(errors):
    """Contract shape: one message in `error`, the first problem per field in `fields`."""
    fields = {name: str(msgs[0]) for name, msgs in errors.items() if name != 'non_field_errors'}
    first = errors.get('non_field_errors') or next(iter(errors.values()))
    return Response({'error': str(first[0]), 'fields': fields}, status=400)


def set_genres(review, genre_names):
    review.user_genres.set([Genre.objects.get_or_create(name=name)[0] for name in genre_names])


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def create_review(request, discogs_id):
    """Create a review. A user may review the same album more than once."""
    album = import_album_from_discogs(discogs_id)
    if not album:
        return Response({'error': 'Album not found'}, status=404)

    serializer = ReviewWriteSerializer(data=request.data, context={'album': album})
    if not serializer.is_valid():
        return validation_error(serializer.errors)
    review = serializer.save(user=request.user, album=album)
    set_genres(review, request.data.get('genres', []))

    Activity.objects.create(
        user=request.user,
        activity_type='review_created',
        review=review
    )

    return Response(ReviewSerializer(review, context={'request': request}).data, status=201)


@api_view(['GET', 'PUT', 'DELETE'])
@permission_classes([IsAuthenticated])
def review_detail(request, review_id):
    """Get, update, or delete a review"""
    review = get_object_or_404(Review, id=review_id)
    
    if request.method == 'GET':
        return Response(review_cards([review], request.user)[0])
    
    # Only allow owner to modify
    if review.user != request.user:
        return Response({'error': 'Permission denied'}, status=403)
    
    if request.method == 'PUT':
        # Partial: keys left out keep their values.
        serializer = ReviewWriteSerializer(review, data=request.data, partial=True)
        if not serializer.is_valid():
            return validation_error(serializer.errors)
        review = serializer.save()
        if 'genres' in request.data:
            set_genres(review, request.data['genres'])
        return Response(ReviewSerializer(review, context={'request': request}).data)
    
    elif request.method == 'DELETE':
        review.delete()
        return Response({'message': 'Review deleted'}, status=204)


@api_view(['PUT', 'DELETE', 'POST'])
@permission_classes([IsAuthenticated])
def review_like(request, review_id):
    """PUT likes, DELETE unlikes; both idempotent. POST is the deprecated toggle."""
    review = get_object_or_404(Review, id=review_id)
    likes = ReviewLike.objects.filter(user=request.user, review=review)
    liked = not likes.exists() if request.method == 'POST' else request.method == 'PUT'

    if liked:
        likes.get_or_create(user=request.user, review=review)
        # Only the first like is activity, so re-liking can't push a review back to the top.
        activity = dict(user=request.user, activity_type='review_liked', review=review)
        if not Activity.objects.filter(**activity).exists():
            Activity.objects.create(**activity)
    else:
        likes.delete()

    count = review.likes.count()
    if request.method == 'POST':
        return Response({'action': 'liked' if liked else 'unliked', 'like_count': count})
    return Response({'liked': liked, 'likes_count': count})


RECENTLY_VIEWED_LIMIT = 10


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def recently_viewed(request):
    """GET the user's last 10 albums tapped from search; POST {discogs_id} to record a tap."""
    if request.method == 'POST':
        discogs_id = request.data.get('discogs_id') if isinstance(request.data, dict) else None
        if not discogs_id:
            return Response({'error': 'discogs_id is required'}, status=400)
        album = import_album_from_discogs(str(discogs_id))
        if not album:
            return Response({'error': 'Album not found'}, status=404)
        RecentlyViewedAlbum.objects.update_or_create(
            user=request.user, album=album, defaults={'viewed_at': timezone.now()})
        return Response(status=204)

    rows = (RecentlyViewedAlbum.objects.filter(user=request.user)
            .select_related('album').order_by('-viewed_at')[:RECENTLY_VIEWED_LIMIT])
    # Same item shape as /music/search/ so the composer renders both lists with one row.
    return Response({'results': [{
        'id': int(row.album.discogs_id) if row.album.discogs_id.isdigit() else row.album.discogs_id,
        'title': row.album.title,
        'artist': row.album.artist,
        'year': row.album.year,
        'cover_image': row.album.cover_url or '',
        'viewed_at': row.viewed_at,
    } for row in rows]})


# ============================================================================
# ACTIVITY VIEWS
# ============================================================================

@api_view(['GET'])
@permission_classes([IsAuthenticated])
def activity_feed(request):
    """Get personalized activity feed with optimized queries"""
    activity_type = request.GET.get('type', 'friends')
    
    # Base query with optimal prefetching to avoid N+1 queries
    base_query = Activity.objects.select_related(
        'user', 'target_user', 'review__user', 'review__album', 'comment__user'
    ).prefetch_related(
        'review__user_genres', 'review__likes', 'review__comments'
    )
    
    if activity_type == 'friends':
        # Get activities from followed users
        following_users = request.user.following.values_list('id', flat=True)
        activities = base_query.filter(user__id__in=following_users)
    elif activity_type == 'you':
        # Get user's own activities
        activities = base_query.filter(user=request.user)
    elif activity_type == 'incoming':
        # Get activities where user is mentioned/involved
        activities = base_query.filter(
            review__user=request.user
        ).exclude(user=request.user)
    else:
        activities = Activity.objects.none()
    
    # Pagination with efficient ordering
    offset = int(request.GET.get('offset', 0))
    limit = min(int(request.GET.get('limit', 20)), 50)  # Cap at 50 items
    
    paginated_activities = activities.order_by('-created_at')[offset:offset + limit]
    serializer = ActivitySerializer(paginated_activities, many=True, context={'request': request})
    return Response(serializer.data)


class FeedPagination(CursorPagination):
    page_size = 20
    ordering = ('-latest_at', '-id')


def person(user):
    return {'username': user.username, 'name': user.name, 'avatar': user.avatar.url if user.avatar else None,
            'avatar_preset': user.avatar_preset}


def count_by_review(model, review_ids):
    return dict(model.objects.filter(review__in=review_ids).values_list('review').annotate(Count('id')))


def review_cards(reviews, me):
    reviews = list(reviews)
    prefetch_related_objects(reviews, 'album__songs')
    ids = [r.id for r in reviews]
    likes = count_by_review(ReviewLike, ids)
    comments = count_by_review(Comment, ids)
    liked = set(ReviewLike.objects.filter(review__in=ids, user=me.pk).values_list('review_id', flat=True))
    return [{
        'review': {
            'id': r.id, 'rating': r.rating, 'headline': r.headline, 'body': r.body, 'created_at': r.created_at,
            'likes_count': likes.get(r.id, 0), 'comments_count': comments.get(r.id, 0),
            'is_liked': r.id in liked,
            'favorite_song': SongSerializer(r.favorite_song).data if r.favorite_song else None,
        },
        'author': person(r.user),
        'album': {
            'discogs_id': r.album.discogs_id, 'title': r.album.title, 'artist': r.album.artist,
            'year': r.album.year, 'cover_url': r.album.cover_url, 'tracklist': r.album.tracklist,
        },
    } for r in reviews]


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def feed(request):
    """One card per review, ordered by its newest counted activity (see activity-contract.md)."""
    me = request.user
    following = me.following.all()
    # Filter before annotate so MAX only sees the counted activity rows.
    reviews = (Review.objects
               .filter(Q(activity__user=me) | Q(activity__user__in=following) | Q(user=me))
               .annotate(latest_at=Max('activity__created_at'))
               .filter(latest_at__isnull=False)
               .select_related('user', 'album', 'favorite_song'))
    paginator = FeedPagination()
    page = paginator.paginate_queryset(reviews, request)

    ids = [r.id for r in page]
    latest_at = {r.id: r.latest_at for r in page}
    candidates = (Activity.objects
                  .filter(Q(user=me) | Q(user__in=following) | Q(review__user=me),
                          review__in=ids, created_at__in=latest_at.values())
                  .select_related('user').order_by('id'))
    latest = {a.review_id: a for a in candidates if a.created_at == latest_at[a.review_id]}
    cards = review_cards(page, me)
    for card, r in zip(cards, page):
        card['latest_activity'] = {
            'type': latest[r.id].activity_type,
            'actor': person(latest[r.id].user),
            'created_at': latest[r.id].created_at,
        }
    return paginator.get_paginated_response(cards)


def request_day(request):
    """The device's local date from `?date=YYYY-MM-DD`, the server's date when absent, None when malformed."""
    raw = request.query_params.get('date')
    try:
        return datetime.strptime(raw, '%Y-%m-%d').date() if raw else timezone.now().date()
    except ValueError:
        return None


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def crate(request):
    day = request_day(request)
    if day is None:
        return Response({'error': 'date must be YYYY-MM-DD'}, status=400)
    albums = crate_albums(request.user, day)
    rated = with_average_ratings([{'id': album['discogs_id']} for album in albums])
    return Response({'albums': [{**album, 'average_rating': r['average_rating']} for album, r in zip(albums, rated)]})


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def discover(request):
    day = request_day(request)
    if day is None:
        return Response({'error': 'date must be YYYY-MM-DD'}, status=400)
    entry = (OnThisDay.objects.filter(month=day.month, day=day.day).order_by('?')
             .values('month', 'day', 'year', 'headline', 'body', 'discogs_id').first())
    if entry:
        entry['years_ago'] = day.year - entry['year']
    top = (Review.objects.filter(created_at__gte=timezone.now() - timedelta(days=30))
           .annotate(like_count=Count('likes')).order_by('-like_count', '-created_at')
           .select_related('user', 'album', 'favorite_song')[:5])
    return Response({'top_reviews': review_cards(top, request.user), 'on_this_day': entry})


@api_view(['GET'])
@permission_classes([AllowAny])
def onboarding_albums(request):
    albums = (Album.objects.filter(discogs_id__in=ONBOARDING_DISCOGS_IDS).order_by('?')
              .values('discogs_id', 'title', 'artist', 'year', 'cover_url'))
    return Response({'albums': list(albums)})


# ============================================================================
# COMMENT VIEWS
# ============================================================================

@api_view(['GET', 'POST'])
@permission_classes([AllowAny])
def review_comments(request, review_id):
    """Get or create comments for a review"""
    review = get_object_or_404(Review, id=review_id)
    
    if request.method == 'GET':
        # Cache GET requests for comments
        cache_key = f'review_comments_{review_id}'
        cached_comments = cache.get(cache_key)
        
        if cached_comments:
            return Response({'comments': cached_comments})
        
        comments = Comment.objects.filter(review=review).select_related('user').order_by('created_at')
        serializer = CommentSerializer(comments, many=True, context={'request': request})
        
        # Cache for 2 minutes (comments change frequently)
        cache.set(cache_key, serializer.data, 120)
        
        return Response({'comments': serializer.data})
    
    elif request.method == 'POST':
        if not request.user.is_authenticated:
            return Response({'error': 'Authentication required'}, status=401)
        
        comment = Comment.objects.create(
            user=request.user,
            review=review,
            content=request.data.get('content', '')
        )
        
        # Create activity
        Activity.objects.create(
            user=request.user,
            activity_type='comment_created',
            review=review,
            comment=comment
        )
        
        cache.delete(f'review_comments_{review_id}')
        
        return Response(CommentSerializer(comment, context={'request': request}).data, status=201)


# ============================================================================
# LIST VIEWS
# ============================================================================

@api_view(['GET', 'POST'])
@permission_classes([AllowAny])
def lists_view(request):
    """Get public lists or create a new list"""
    if request.method == 'GET':
        offset = int(request.GET.get('offset', 0))
        limit = int(request.GET.get('limit', 20))
        
        lists = List.objects.filter(is_public=True).select_related('user').order_by('-updated_at')[offset:offset + limit]
        serializer = ListSummarySerializer(lists, many=True, context={'request': request})
        
        return Response({
            'lists': serializer.data,
            'total_count': List.objects.filter(is_public=True).count(),
            'has_more': List.objects.filter(is_public=True).count() > offset + limit
        })
    
    elif request.method == 'POST':
        if not request.user.is_authenticated:
            return Response({'error': 'Authentication required'}, status=401)
        
        list_obj = List.objects.create(
            user=request.user,
            name=request.data.get('name', ''),
            description=request.data.get('description', ''),
            is_public=request.data.get('is_public', True)
        )
        
        return Response(ListSerializer(list_obj, context={'request': request}).data, status=201)


@api_view(['GET'])
@permission_classes([AllowAny])
def user_lists(request, username):
    """Get lists by a specific user"""
    
    user = get_object_or_404(User, username=username)
    
    # Show public lists, or all lists if viewing own profile
    if request.user.is_authenticated and request.user == user:
        lists = List.objects.filter(user=user)
    else:
        lists = List.objects.filter(user=user, is_public=True)
    
    lists = lists.select_related('user').order_by('-updated_at')
    serializer = ListSummarySerializer(lists, many=True, context={'request': request})
    
    return Response(serializer.data)


@api_view(['GET', 'PUT', 'DELETE'])
@permission_classes([AllowAny])
def list_detail(request, list_id):
    """Get, update, or delete a specific list"""
    list_obj = get_object_or_404(List.objects.prefetch_related('items__album__songs'), id=list_id)
    
    # Check permissions for non-public lists
    if not list_obj.is_public and (not request.user.is_authenticated or request.user != list_obj.user):
        return Response({'error': 'List not found'}, status=404)
    
    if request.method == 'GET':
        # Cache for GET requests only
        cache_key = f'list_detail_{list_id}_{request.user.id if request.user.is_authenticated else "anon"}'
        cached_data = cache.get(cache_key)
        
        if cached_data:
            return Response(cached_data)
        
        serializer = ListSerializer(list_obj, context={'request': request})
        
        # Cache for 5 minutes (lists change moderately)
        cache.set(cache_key, serializer.data, 300)
        
        return Response(serializer.data)
    
    elif request.method == 'PUT':
        # Only owner can update
        if not request.user.is_authenticated or request.user != list_obj.user:
            return Response({'error': 'Permission denied'}, status=403)
        
        list_obj.name = request.data.get('name', list_obj.name)
        list_obj.description = request.data.get('description', list_obj.description)
        list_obj.is_public = request.data.get('is_public', list_obj.is_public)
        list_obj.save()
        
        # Clear relevant caches
        cache_keys = [
            f'list_detail_{list_id}_anon',
            f'list_detail_{list_id}_{request.user.id}',
            f'user_lists_{list_obj.user.username}',
        ]
        
        # Clear list likes cache for different pagination combinations
        for offset in [0, 20, 40]:
            for limit in [20, 50]:
                cache_keys.append(f'list_likes_{list_id}_{offset}_{limit}')
        
        cache.delete_many(cache_keys)
        
        serializer = ListSerializer(list_obj, context={'request': request})
        return Response(serializer.data)
    
    elif request.method == 'DELETE':
        # Only owner can delete
        if not request.user.is_authenticated or request.user != list_obj.user:
            return Response({'error': 'Permission denied'}, status=403)
        
        list_obj.delete()
        return Response({'message': 'List deleted'}, status=204)


@api_view(['GET'])
@permission_classes([AllowAny])
def list_likes(request, list_id):
    """Get users who liked a list with caching"""
    list_obj = get_object_or_404(List, id=list_id)
    
    # Check permissions for non-public lists
    if not list_obj.is_public and (not request.user.is_authenticated or request.user != list_obj.user):
        return Response({'error': 'List not found'}, status=404)
    
    offset = int(request.GET.get('offset', 0))
    limit = min(int(request.GET.get('limit', 20)), 50)

    # Cache key includes pagination
    cache_key = f'list_likes_{list_id}_{offset}_{limit}'
    cached_data = cache.get(cache_key)
    
    if cached_data:
        return Response(cached_data)

    likes = ListLike.objects.filter(list=list_obj).select_related('user')[offset:offset + limit]
    
    users_data = []
    for like in likes:
        users_data.append({
            'id': like.user.id,
            'username': like.user.username,
            'avatar': like.user.avatar.url if like.user.avatar else None,
            'avatar_preset': like.user.avatar_preset,
            'is_staff': like.user.is_staff
        })
    
    total_count = ListLike.objects.filter(list=list_obj).count()

    response_data = {
        'users': users_data,
        'total_count': total_count,
        'has_more': total_count > offset + limit,
        'next_offset': offset + limit if total_count > offset + limit else None
    }
    
    # Cache for 3 minutes (likes change frequently)
    cache.set(cache_key, response_data, 180)

    return Response(response_data)


# ============================================================================
# ARTIST VIEWS
# ============================================================================

HIDDEN_FORMATS = {'Unofficial Release', 'Compilation'}


def discogs_image(result):
    url = result.get('cover_image') or ''
    return url if url and 'spacer.gif' not in url else None


def fetch_discography(artist):
    if not artist.discogs_name:
        try:
            details = artist_details(artist.discogs_id)
        except DiscogsUnavailable:
            return None
        if not details:
            return None
        artist.discogs_name = details['discogs_name']
        artist.save(update_fields=['discogs_name'])

    results = request_discogs_search(artist.name, 'artist', timeout=4, format='Album', per_page=100)
    if results is None:
        return None
    credit = f'{artist.discogs_name} - '
    return [{
        'discogs_id': str(r['id']),
        'title': r['title'][len(credit):],
        'year': int(r['year']) if str(r.get('year') or '').isdigit() else None,
        'cover_url': discogs_image(r),
        'styles': r.get('style', []),
        'genres': r.get('genre', []),
    } for r in results if r['title'].startswith(credit) and not HIDDEN_FORMATS & set(r.get('format', []))]


def artist_discography(artist):
    albums, outcome = [{
        'discogs_id': str(a.id),
        'title': a.title,
        'year': a.year,
        'cover_url': a.cover_url,
        'styles': a.styles or [],
        'genres': a.genres or [],
    } for a in warehouse.Album.objects.filter(artist_id=artist.discogs_id, title__isnull=False)], None
    if not albums:
        albums, outcome = cached_discogs(f'artist_albums_{artist.discogs_id}', lambda: fetch_discography(artist))
    saved = artist.albums.exclude(discogs_id__in=[a['discogs_id'] for a in albums]).order_by('title')
    albums = albums + [{
        'discogs_id': a.discogs_id,
        'title': a.title,
        'year': a.year,
        'cover_url': a.cover_url or None,
        'styles': a.discogs_styles,
        'genres': a.discogs_genres,
    } for a in saved]
    return sorted(albums, key=lambda a: a['year'] or 0, reverse=True), outcome != 'unavailable'


def most_common_genre(albums):
    for field in ('styles', 'genres'):
        counts = Counter(name for a in albums for name in a[field])
        if counts:
            return counts.most_common(1)[0][0]
    return None


def artist_members(artist):
    members = sorted((m for m in artist.members if m.get('id')), key=lambda m: not m.get('active', True))
    photos = dict(Artist.objects.filter(discogs_id__in=[str(m['id']) for m in members])
                  .values_list('discogs_id', 'primary_image_url'))
    return [{
        'discogs_id': str(m['id']),
        'name': m['name'],
        'active': m.get('active', True),
        'image_url': photos.get(str(m['id'])) or None,
    } for m in members]


def artist_follower_count(artist):
    return artist.follows.filter(user__onboarded_at__isnull=False).count()


@api_view(['GET'])
@permission_classes([AllowAny])
def artist_detail(request, discogs_id):
    artist = get_or_create_artist(discogs_id)
    if not artist:
        return Response({'error': 'Artist not found'}, status=404)

    albums, complete = artist_discography(artist)
    reviews = Review.objects.filter(album__discogs_id__in=[a['discogs_id'] for a in albums])
    latest_rated = Q(id__in=reviews.filter(rating__isnull=False).order_by('album', 'user', '-created_at')
                     .distinct('album', 'user').values('id'))
    stats = {row['album__discogs_id']: row for row in reviews.values('album__discogs_id').annotate(
        people=Count('user', distinct=True),
        raters=Count('id', filter=latest_rated),
        total=Sum('rating', filter=latest_rated))}
    raters = sum(row['raters'] for row in stats.values())
    top = (reviews.exclude(headline='').annotate(like_count=Count('likes')).order_by('-like_count', '-created_at')
           .select_related('user', 'album', 'favorite_song')[:3])

    def album_row(album):
        row = stats.get(album['discogs_id'], {'people': 0, 'raters': 0})
        return {
            **{key: album[key] for key in ('discogs_id', 'title', 'year', 'cover_url')},
            'review_count': row['people'],
            'average_rating': row['total'] / row['raters'] if row['raters'] else None,
        }

    return Response({
        'artist': {
            'discogs_id': artist.discogs_id,
            'name': artist.name,
            'image_url': artist.primary_image_url or None,
            'genre': most_common_genre(albums),
            'discogs_url': f'https://www.discogs.com/artist/{artist.discogs_id}',
        },
        'is_following': artist.follows.filter(user=request.user.pk).exists(),
        'follower_count': artist_follower_count(artist),
        'review_count': sum(row['people'] for row in stats.values()),
        'average_rating': sum(row['total'] or 0 for row in stats.values()) / raters if raters else None,
        'albums': [album_row(a) for a in albums],
        'discography_complete': complete,
        'top_reviews': review_cards(top, request.user),
        'members': artist_members(artist),
    })


@api_view(['POST', 'DELETE'])
@permission_classes([IsAuthenticated])
def follow_artist(request, discogs_id):
    artist = Artist.objects.filter(discogs_id=discogs_id).first()
    if not artist:
        return Response({'error': 'Artist not found'}, status=404)
    following = request.method == 'POST'
    if following:
        ArtistFollow.objects.get_or_create(user=request.user, artist=artist)
    else:
        ArtistFollow.objects.filter(user=request.user, artist=artist).delete()
    return Response({'following': following, 'follower_count': artist_follower_count(artist)})


# ============================================================================
# UTILITY VIEWS
# ============================================================================

@api_view(['GET'])
@permission_classes([AllowAny])
def genres(request):
    """Get all available genres with caching"""
    cache_key = 'all_genres'
    cached_genres = cache.get(cache_key)

    if cached_genres:
        return Response({'genres': cached_genres})

    genres = Genre.objects.all().order_by('name')
    serializer = GenreSerializer(genres, many=True)

    # Cache for 1 hour (genres don't change often)
    cache.set(cache_key, serializer.data, 3600)

    return Response({'genres': serializer.data})

@api_view(['GET'])
@permission_classes([AllowAny])
def review_likes(request, review_id):
    """Get users who liked a review"""
    review = get_object_or_404(Review, id=review_id)
    
    offset = int(request.GET.get('offset', 0))
    limit = min(int(request.GET.get('limit', 20)), 50)
    include_review = request.GET.get('include_review') == 'true'
    
    likes = ReviewLike.objects.filter(review=review).select_related('user')[offset:offset + limit]
    total_count = review.likes.count()

    # Format users array as expected by frontend
    users_data = []
    for like in likes:
        users_data.append({
            'id': like.user.id,
            'username': like.user.username,
            'avatar': like.user.avatar.url if like.user.avatar else None,
            'avatar_preset': like.user.avatar_preset,
            'is_staff': like.user.is_staff
        })

    response_data = {
        'users': users_data,
        'total_count': total_count,
        'has_more': total_count > offset + limit,
        'next_offset': offset + limit if total_count > offset + limit else None
    }
    
    if include_review:
        response_data['review'] = ReviewSerializer(review, context={'request': request}).data

    return Response(response_data)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def pin_review(request, review_id):
    """Pin or unpin a review"""
    review = get_object_or_404(Review, id=review_id, user=request.user)
    
    # Toggle pin status
    review.is_pinned = not review.is_pinned
    review.save()
    
    return Response({
        'pinned': review.is_pinned,
        'message': 'Review pinned' if review.is_pinned else 'Review unpinned'
    })


@api_view(['PUT', 'DELETE'])
@permission_classes([IsAuthenticated])
def comment_detail(request, comment_id):
    """Update or delete a comment"""
    comment = get_object_or_404(Comment, id=comment_id, user=request.user)
    
    if request.method == 'PUT':
        comment.content = request.data.get('content', comment.content)
        comment.save()
        return Response(CommentSerializer(comment, context={'request': request}).data)
    
    elif request.method == 'DELETE':
        comment.delete()
        return Response({'message': 'Comment deleted'}, status=204)


@api_view(['DELETE'])
@permission_classes([IsAuthenticated])
def delete_activity(request, activity_id):
    """Delete an activity (if user owns it)"""
    activity = get_object_or_404(Activity, id=activity_id, user=request.user)
    activity.delete()
    return Response({'message': 'Activity deleted'}, status=204)