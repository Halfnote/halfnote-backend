from collections import Counter
from datetime import timedelta
from io import StringIO
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase
from django.utils import timezone
from rest_framework.test import APIClient

from music.models import Activity, Album, Artist, ArtistFollow, Comment, Genre, OnThisDay, Review, ReviewLike, Song, fill_songs
from music.services import DISCOGS_CALLS_PER_MINUTE, DiscogsUnavailable, ExternalMusicService, discogs_budget_left
from music.views import import_album_from_discogs, request_discogs_search
from warehouse.models import Album as WarehouseAlbum, Artist as WarehouseArtist, Song as WarehouseSong
from warehouse.store import upsert_albums, upsert_artists, upsert_songs

User = get_user_model()


def client_for(user):
    client = APIClient()
    client.force_authenticate(user)
    return client


class ViewerSpecificFieldTests(TestCase):
    def setUp(self):
        cache.clear()
        self.author = User.objects.create_user(username='author', password='pw', onboarded_at=timezone.now())
        self.alice = User.objects.create_user(username='alice', password='pw', onboarded_at=timezone.now())
        self.bob = User.objects.create_user(username='bob', password='pw', onboarded_at=timezone.now())
        self.album = Album.objects.create(title='Album', artist='Artist', discogs_id='123')
        self.review = Review.objects.create(album=self.album, user=self.author, rating=8)
        Activity.objects.create(user=self.author, activity_type='review_created', review=self.review)

    def get_as(self, user, url):
        response = client_for(user).get(url)
        self.assertEqual(response.status_code, 200)
        return response.data

    def like_as(self, user):
        self.assertEqual(client_for(user).post(f'/api/music/reviews/{self.review.id}/like/').status_code, 200)

    def assert_liked_per_viewer(self, url, pick):
        self.like_as(self.alice)
        self.assertTrue(pick(self.get_as(self.alice, url))['is_liked_by_user'])
        self.assertFalse(pick(self.get_as(self.bob, url))['is_liked_by_user'])

    def test_album_detail(self):
        self.assert_liked_per_viewer('/api/music/albums/123/', lambda d: d['reviews'][0])

    def test_user_reviews(self):
        self.assert_liked_per_viewer('/api/accounts/users/author/reviews/', lambda d: d[0])

    def test_user_activity(self):
        self.assert_liked_per_viewer('/api/accounts/users/author/activity/', lambda d: d[-1]['review_details'])

    def test_review_likes_with_review(self):
        self.assert_liked_per_viewer(
            f'/api/music/reviews/{self.review.id}/likes/?include_review=true', lambda d: d['review'])

    def test_user_profile_is_following(self):
        client_for(self.alice).post('/api/accounts/users/author/follow/')
        self.assertTrue(self.get_as(self.alice, '/api/accounts/users/author/')['is_following'])
        self.assertFalse(self.get_as(self.bob, '/api/accounts/users/author/')['is_following'])

    def test_followers_list_is_following(self):
        client_for(self.alice).post('/api/accounts/users/author/follow/')
        client_for(self.alice).post('/api/accounts/users/bob/follow/')
        client_for(self.bob).post('/api/accounts/users/author/follow/')
        url = '/api/accounts/users/author/followers/'
        as_alice = {u['username']: u['is_following'] for u in self.get_as(self.alice, url)}
        as_author = {u['username']: u['is_following'] for u in self.get_as(self.author, url)}
        self.assertEqual(as_alice['bob'], True)
        self.assertEqual(as_author['bob'], False)


class ActivityFeedFreshnessTests(TestCase):
    def setUp(self):
        cache.clear()
        self.author = User.objects.create_user(username='author', password='pw')
        self.follower = User.objects.create_user(username='follower', password='pw')
        self.follower.following.add(self.author)
        self.album = Album.objects.create(
            title='Album', artist='Artist', discogs_id='123',
            artist_photo_url='https://example.com/a.jpg',
        )
        self.add_review('old')

    def add_review(self, discogs_id):
        album = Album.objects.create(title=discogs_id, artist='X', discogs_id=discogs_id)
        review = Review.objects.create(album=album, user=self.author, rating=8)
        Activity.objects.create(user=self.author, activity_type='review_created', review=review)

    def feed(self, user, query):
        response = client_for(user).get(f'/api/music/activity/?{query}')
        self.assertEqual(response.status_code, 200)
        return [a['id'] for a in response.data]

    def post_review(self):
        response = client_for(self.author).post('/api/music/albums/123/review/', {'rating': 8}, format='json')
        self.assertEqual(response.status_code, 201)

    def test_new_review_shows_in_authors_feed(self):
        self.assertEqual(len(self.feed(self.author, 'type=you')), 1)
        self.post_review()
        self.assertEqual(len(self.feed(self.author, 'type=you')), 2)

    def test_new_review_shows_in_followers_feed(self):
        self.assertEqual(len(self.feed(self.follower, 'type=friends')), 1)
        self.post_review()
        self.assertEqual(len(self.feed(self.follower, 'type=friends')), 2)

    def test_feed_pages_differ(self):
        self.add_review('x1')
        self.add_review('x2')
        page1 = self.feed(self.follower, 'type=friends&offset=0&limit=2')
        page2 = self.feed(self.follower, 'type=friends&offset=2&limit=2')
        self.assertEqual((len(page1), len(page2)), (2, 1))


DISCOGS_ALBUM = {
    'title': 'OK Computer', 'artist': 'Radiohead', 'year': 1997,
    'genres': ['Rock'], 'styles': ['Alternative Rock'],
    'cover_image': 'https://example.com/cover.jpg', 'discogs_id': '777',
    'tracklist': [{'position': '1', 'title': 'Airbag', 'duration': '4:44', 'artists': [], 'extraartists': []}],
    'credits': [{'name': 'Nigel Godrich', 'role': 'Producer', 'id': 1}],
}


@patch.object(ExternalMusicService, 'get_album_details', return_value=DISCOGS_ALBUM)
class DiscogsImportTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(username='u', password='pw')

    def assert_saved_in_full(self):
        album = Album.objects.get(discogs_id='777')
        self.assertEqual(
            (album.tracklist, album.credits, album.discogs_genres, album.discogs_styles, album.cover_url),
            (DISCOGS_ALBUM['tracklist'], DISCOGS_ALBUM['credits'], ['Rock'], ['Alternative Rock'],
             'https://example.com/cover.jpg'))

    def test_first_album_view_saves_album_and_returns_serializer_shape(self, *_):
        data = client_for(self.user).get('/api/music/albums/777/').data
        self.assert_saved_in_full()
        self.assertTrue(data['exists_in_db'])
        self.assertEqual(data['album']['cover_url'], 'https://example.com/cover.jpg')
        self.assertEqual(data['album']['tracklist'], DISCOGS_ALBUM['tracklist'])

    def test_first_review_saves_album_in_full(self, *_):
        response = client_for(self.user).post('/api/music/albums/777/review/', {'rating': 9}, format='json')
        self.assertEqual(response.status_code, 201)
        self.assert_saved_in_full()


@patch.object(ExternalMusicService, 'get_artist_details', return_value={
    'discogs_id': '42', 'name': 'Radiohead', 'primary_image_url': 'https://example.com/artist.jpg'})
@patch.object(ExternalMusicService, 'get_album_details', return_value={**DISCOGS_ALBUM, 'artist_id': 42})
class AlbumArtistPhotoTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = client_for(User.objects.create_user(username='u', password='pw'))

    def test_album_photo_comes_from_artist_row_without_refetching(self, *mocks):
        self.client.get('/api/music/albums/777/')
        self.client.get('/api/music/albums/777/')

        self.assertEqual(Album.objects.get(discogs_id='777').artist_photo_url, 'https://example.com/artist.jpg')
        self.assertEqual([m.call_count for m in mocks], [1, 1])


def discogs_label_response(endpoint, params=None):
    if endpoint.startswith('masters/'):
        return {'main_release': 1, 'title': 'Gang Signs & Prayer', 'artists': [{'name': 'Stormzy'}]}
    return {'labels': [{'name': 'Merky Records (2)'}]}


def discogs_error(code):
    return requests.exceptions.HTTPError(response=SimpleNamespace(status_code=code))


class ReleaseFallbackTests(TestCase):
    def details(self, master_error):
        def respond(endpoint, params=None):
            if endpoint.startswith('masters/'):
                raise master_error
            return {'title': 'Legendary Love', 'artists': [{'name': 'Snoh Aalegra'}]}
        with patch.object(ExternalMusicService, '_make_request', side_effect=respond) as request:
            return ExternalMusicService().get_album_details('39018578'), [c.args[0] for c in request.call_args_list]

    def test_id_that_is_not_a_master_is_read_as_a_release(self):
        album, endpoints = self.details(discogs_error(404))
        self.assertEqual((album['title'], endpoints), ('Legendary Love', ['masters/39018578', 'releases/39018578']))

    def test_other_master_errors_do_not_fall_back_to_a_release(self):
        with self.assertRaises(DiscogsUnavailable):
            self.details(discogs_error(429))


class DiscogsUnavailableTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = client_for(User.objects.create_user(username='u', password='pw'))

    def test_unsaved_pages_are_503_when_discogs_is_busy_and_404_when_it_has_no_record(self):
        calls = [
            lambda: self.client.get('/api/music/albums/5/'),
            lambda: self.client.post('/api/music/albums/5/review/', {'rating': 8}, format='json'),
            lambda: self.client.get('/api/music/artists/5/'),
        ]
        for error, status in ((discogs_error(429), 503), (requests.exceptions.ConnectTimeout(), 503), (discogs_error(404), 404)):
            with patch.object(ExternalMusicService, '_make_request', side_effect=error):
                for call in calls:
                    response = call()
                    self.assertEqual((response.status_code, list(response.data)), (status, ['error']))

    def test_album_still_saves_when_only_the_artist_lookup_fails(self):
        details = {**DISCOGS_ALBUM, 'artist_id': 42}
        with patch.object(ExternalMusicService, 'get_album_details', return_value=details), \
                patch.object(ExternalMusicService, '_make_request', side_effect=discogs_error(429)):
            self.assertEqual(self.client.get('/api/music/albums/777/').status_code, 200)
        self.assertIsNone(Album.objects.get(discogs_id='777').artist_rel)


@patch.object(ExternalMusicService, '_make_request', side_effect=discogs_label_response)
class AlbumLabelTests(TestCase):
    def test_album_detail_returns_label_without_discogs_suffix(self, *_):
        cache.clear()
        data = client_for(User.objects.create_user(username='u', password='pw')).get('/api/music/albums/888/').data
        self.assertEqual(data['album']['label'], 'Merky Records')
        self.assertEqual(Album.objects.get(discogs_id='888').label, 'Merky Records')


@patch('music.management.commands.backfill_album_labels.time.sleep')
@patch.object(ExternalMusicService, 'get_album_details', return_value={**DISCOGS_ALBUM, 'label': 'Parlophone'})
class BackfillAlbumMetaTests(TestCase):
    def test_fills_empty_labels_and_skips_filled_ones(self, details, _):
        Album.objects.create(title='Empty', artist='X', discogs_id='1')
        Album.objects.create(title='Filled', artist='X', discogs_id='2', label='XL')
        call_command('backfill_album_labels', stdout=StringIO())
        self.assertEqual(dict(Album.objects.values_list('discogs_id', 'label')), {'1': 'Parlophone', '2': 'XL'})
        details.assert_called_once_with('1')


class SearchDiscogsCallTests(TestCase):
    def test_search_makes_one_discogs_call_and_no_artist_photo_lookups(self):
        """Discogs allows 60 calls a minute; search used to spend 21 per query, mostly on artist photos."""
        hits = {'results': [{'id': i, 'title': 'Artist %d - Album' % i} for i in range(25)]}
        cache.clear()
        with patch('music.views.requests.get', return_value=SimpleNamespace(ok=True, json=lambda: hits)) as get:
            results = APIClient().get('/api/music/search/', {'q': 'artist'}).json()['results']

        self.assertEqual(get.call_count, 1)
        self.assertEqual({r['artist_photo_url'] for r in results}, {None})


class SearchCacheTests(TestCase):
    def setUp(self):
        cache.clear()

    def search(self, q):
        return APIClient().get('/api/music/search/', {'q': q})

    def test_empty_discogs_results_are_cached(self):
        with patch('music.views.request_discogs_search', return_value=[]) as discogs:
            self.search('zzzz')
            self.assertTrue(self.search('zzzz').json()['cached'])
        discogs.assert_called_once()

    def test_queries_differing_in_case_and_whitespace_share_a_cache_entry(self):
        with patch('music.views.request_discogs_search', return_value=[]) as discogs:
            for q in ['Radiohead  OK', 'radiohead ok', '  RADIOHEAD ok ']:
                self.search(q)
        discogs.assert_called_once_with('radiohead ok', 'q')


class SearchTypeTests(TestCase):
    def setUp(self):
        cache.clear()
        Album.objects.create(title='Drake Equation', artist='Tub Ring', discogs_id='1')
        Album.objects.create(title='Views', artist='Drake', discogs_id='2')

    def search(self, q='drake', **params):
        hits = {'results': []}
        with patch('music.views.requests.get', return_value=SimpleNamespace(ok=True, json=lambda: hits)) as get:
            response = APIClient().get('/api/music/search/', {'q': q, **params})
        sent = get.call_args.kwargs['params'] if get.called else None
        return sent, [r['title'] for r in response.json()['results']]

    def test_artist_and_album_searches_use_their_own_filter(self):
        self.assertEqual(self.search(), (None, ['Drake Equation', 'Views']))
        self.assertEqual(self.search(type='artist'), (None, ['Views']))

    def test_artist_and_album_searches_use_their_own_discogs_filter_and_cache(self):
        self.assertEqual(self.search('lorde')[0], {'q': 'lorde', 'type': 'master', 'per_page': 50})
        self.assertEqual(self.search('lorde', type='artist')[0], {'artist': 'lorde', 'type': 'master', 'per_page': 50})
        self.assertIsNone(self.search('lorde', type='artist')[0])

    def test_unknown_type_is_rejected(self):
        response = APIClient().get('/api/music/search/', {'q': 'drake', 'type': 'per_page'})
        self.assertEqual(response.status_code, 400)


class SearchFreshnessTests(TestCase):
    def setUp(self):
        cache.clear()
        self.now = 1_000_000.0
        self.enterContext(patch('music.views.time', SimpleNamespace(time=lambda: self.now)))

    def search(self, hits):
        with patch('music.views.request_discogs_search', return_value=hits) as discogs:
            titles = [r['title'] for r in APIClient().get('/api/music/search/', {'q': 'artist'}).json()['results']]
        return titles, discogs.call_count

    def test_search_within_a_day_is_served_from_cache(self):
        self.search([{'id': 1, 'title': 'Artist - Old'}])
        self.now += 23 * 3600
        self.assertEqual(self.search([{'id': 2, 'title': 'Artist - New'}]), (['Old'], 0))

    def test_search_older_than_a_day_refreshes_from_discogs(self):
        self.search([{'id': 1, 'title': 'Artist - Old'}])
        self.now += 2 * 86400
        self.assertEqual(self.search([{'id': 2, 'title': 'Artist - New'}]), (['New'], 1))

    def test_stale_search_is_served_when_discogs_is_unavailable(self):
        self.search([{'id': 1, 'title': 'Artist - Old'}])
        self.now += 2 * 86400
        self.assertEqual(self.search(None), (['Old'], 1))


class SearchAbuseTests(TestCase):
    def setUp(self):
        cache.clear()
        self.enterContext(patch('music.views.request_discogs_search', return_value=[]))

    def test_one_client_is_throttled_after_30_searches_a_minute(self):
        client = APIClient()
        codes = [client.get('/api/music/search/', {'q': f'q{i}'}).status_code for i in range(31)]
        self.assertEqual(codes[-2:], [200, 429])

    def test_overlong_query_is_rejected(self):
        self.assertEqual(APIClient().get('/api/music/search/', {'q': 'a' * 101}).status_code, 400)


class DiscogsBudgetTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_search_skips_discogs_once_the_minute_budget_is_spent_and_still_returns_local_albums(self):
        Album.objects.create(title='Ours', artist='Artist', discogs_id='1')
        service = ExternalMusicService()
        with patch('music.services.requests.get', return_value=SimpleNamespace(raise_for_status=lambda: None, json=lambda: {})):
            for _ in range(DISCOGS_CALLS_PER_MINUTE):
                service._make_request('releases/1')
        with patch('music.views.requests.get') as get:
            results = APIClient().get('/api/music/search/', {'q': 'artist'}).json()['results']
        get.assert_not_called()
        self.assertEqual([r['title'] for r in results], ['Ours'])

    def test_calls_from_the_previous_minute_still_count_early_in_the_next(self):
        with patch('music.services.time', SimpleNamespace(time=lambda: 60 * 1000 + 59)):
            for _ in range(DISCOGS_CALLS_PER_MINUTE):
                discogs_budget_left()
        with patch('music.services.time', SimpleNamespace(time=lambda: 60 * 1001 + 5)):
            self.assertFalse(discogs_budget_left())
        with patch('music.services.time', SimpleNamespace(time=lambda: 60 * 1002 + 5)):
            self.assertTrue(discogs_budget_left())

    def test_a_job_with_a_lower_limit_waits_while_users_still_have_budget(self):
        from music.services import wait_for_discogs_budget
        sleeps = []
        clock = SimpleNamespace(time=lambda: 60 * 1000, sleep=lambda s: (sleeps.append(s), cache.clear()))
        with patch('music.services.time', clock):
            for _ in range(39):
                discogs_budget_left()
            self.assertTrue(discogs_budget_left())
            wait_for_discogs_budget(1, limit=40)
            self.assertEqual(len(sleeps), 1)


class SearchLocalAlbumsTests(TestCase):
    def setUp(self):
        cache.clear()
        Album.objects.create(title='Ours Only', artist='Local Band', discogs_id='111')
        Album.objects.create(title='Both', artist='Local Band', discogs_id='222')

    def search(self):
        return [(r['id'], r['title']) for r in APIClient().get('/api/music/search/', {'q': 'local band'}).json()['results']]

    def test_local_albums_answer_without_discogs(self):
        with patch('music.views.request_discogs_search') as discogs:
            self.assertEqual(self.search(), [(222, 'Both'), (111, 'Ours Only')])
        discogs.assert_not_called()

    def test_discogs_failure_is_not_cached(self):
        Album.objects.all().delete()
        with patch('music.views.request_discogs_search', return_value=None):
            self.assertEqual(self.search(), [])
        with patch('music.views.request_discogs_search', return_value=[{'id': 333, 'title': 'Local Band - New'}]):
            self.assertEqual(self.search()[0], (333, 'New'))


class SearchAverageRatingTests(TestCase):
    def setUp(self):
        cache.clear()
        self.enterContext(patch('music.views.request_discogs_search', return_value=[
            {'id': 123, 'title': 'Artist - Rated'}, {'id': 456, 'title': 'Artist - Unknown'}]))
        self.album = Album.objects.create(title='Rated', artist='Someone', discogs_id='123')
        self.a = User.objects.create_user(username='a', password='pw')
        now = timezone.now()
        Review.objects.create(album=self.album, user=self.a, rating=4, created_at=now - timedelta(days=1))
        Review.objects.create(album=self.album, user=self.a, rating=8, created_at=now)

    def ratings(self):
        return {r['id']: r['average_rating'] for r in APIClient().get('/api/music/search/', {'q': 'artist'}).json()['results']}

    def test_results_carry_latest_rated_average_or_null(self):
        self.assertEqual(self.ratings(), {123: 8, 456: None})

    def test_cached_search_reflects_new_rating(self):
        self.ratings()
        Review.objects.create(album=self.album, user=User.objects.create_user(username='b', password='pw'), rating=4)
        self.assertEqual(self.ratings(), {123: 6, 456: None})


class ReviewConstraintTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='u', password='pw')
        self.album = Album.objects.create(title='Album', artist='Artist', discogs_id='123')

    def test_review_needs_rating_or_headline(self):
        from django.db import IntegrityError
        with self.assertRaises(IntegrityError):
            Review.objects.create(album=self.album, user=self.user, rating=None, headline='')


class CreateReviewTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(username='u', password='pw')
        Album.objects.create(title='Album', artist='Artist', discogs_id='123')

    def post(self, body):
        return client_for(self.user).post('/api/music/albums/123/review/', body, format='json')

    def test_needs_rating_or_headline(self):
        response = self.post({'body': ''})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data['error'], 'Add a rating or a headline')

    def test_short_take_without_rating(self):
        response = self.post({'headline': 'Great record'})
        self.assertEqual(response.status_code, 201)
        self.assertEqual(
            (response.data['rating'], response.data['headline'], response.data['body'], response.data['content']),
            (None, 'Great record', '', 'Great record'))

    def test_full_review_content_joins_headline_and_body(self):
        response = self.post({'rating': 8, 'headline': 'Great record', 'body': 'Track 3.\nThe closer.'})
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data['content'], 'Great record\n\nTrack 3.\nThe closer.')

    def test_rejects_body_without_headline(self):
        response = self.post({'rating': 8, 'body': 'Orphan body'})
        self.assertEqual(response.status_code, 400)
        self.assertIn('body', response.data['fields'])

    def test_rejects_bad_fields(self):
        cases = [
            ({'rating': 11}, 'rating'),
            ({'rating': 8, 'headline': 'x' * 151}, 'headline'),
            ({'rating': 8, 'headline': 'two\nlines'}, 'headline'),
            ({'rating': 8, 'headline': 'h', 'body': 'x' * 5001}, 'body'),
        ]
        for body, field in cases:
            with self.subTest(field=field, body=str(body)[:40]):
                response = self.post(body)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(list(response.data['fields']), [field])

    def test_second_review_of_same_album_is_a_new_review(self):
        self.assertEqual(self.post({'rating': 6}).status_code, 201)
        self.assertEqual(self.post({'rating': 9}).status_code, 201)
        self.assertEqual(Review.objects.filter(user=self.user).count(), 2)


class EditReviewTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(username='u', password='pw')
        album = Album.objects.create(title='Album', artist='Artist', discogs_id='123')
        self.review = Review.objects.create(album=album, user=self.user, rating=7, headline='Head', body='Body')
        self.review.user_genres.add(Genre.objects.get_or_create(name='Rock')[0])

    def put(self, body, user=None):
        return client_for(user or self.user).put(f'/api/music/reviews/{self.review.id}/', body, format='json')

    def test_keys_left_out_keep_their_values(self):
        response = self.put({'rating': 9})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            (response.data['rating'], response.data['headline'], response.data['body']), (9, 'Head', 'Body'))
        self.assertEqual([g['name'] for g in response.data['user_genres']], ['Rock'])

    def test_null_clears_rating_and_empty_body_makes_short_take(self):
        response = self.put({'rating': None, 'body': ''})
        self.assertEqual(response.status_code, 200)
        self.assertEqual((response.data['rating'], response.data['content']), (None, 'Head'))

    def test_rejects_change_leaving_no_rating_or_headline(self):
        response = self.put({'rating': None, 'headline': '', 'body': ''})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data['error'], 'Add a rating or a headline')

    def test_only_owner_can_edit(self):
        other = User.objects.create_user(username='o', password='pw')
        self.assertEqual(self.put({'rating': 1}, other).status_code, 403)


class ReviewDetailTests(TestCase):
    def test_get_returns_the_feed_card_shape_for_any_review(self):
        author = User.objects.create_user(username='stranger', password='pw', name='Stranger')
        viewer = User.objects.create_user(username='viewer', password='pw')
        album = Album.objects.create(title='Album', artist='Artist', discogs_id='123', year=2026)
        Song.objects.create(album=album, position='1', title='One', sort_order=1)
        review = Review.objects.create(album=album, user=author, rating=8, headline='Head', body='Body')
        ReviewLike.objects.create(user=viewer, review=review)

        response = client_for(viewer).get(f'/api/music/reviews/{review.id}/')

        self.assertEqual(response.status_code, 200)
        card = response.data
        self.assertNotIn('latest_activity', card)
        self.assertEqual(card['author'], {'username': 'stranger', 'name': 'Stranger', 'avatar': None, 'avatar_preset': None})
        self.assertEqual(
            (card['review']['id'], card['review']['rating'], card['review']['headline'], card['review']['likes_count'], card['review']['is_liked']),
            (review.id, 8, 'Head', 1, True))
        self.assertEqual((card['album']['discogs_id'], card['album']['tracklist']),
                         ('123', [{'position': '1', 'title': 'One', 'duration': '', 'artists': [], 'extraartists': []}]))


class RepeatReviewStatsTests(TestCase):
    def setUp(self):
        cache.clear()
        self.album = Album.objects.create(title='Album', artist='Artist', discogs_id='123')
        self.a = User.objects.create_user(username='a', password='pw', onboarded_at=timezone.now())
        self.b = User.objects.create_user(username='b', password='pw', onboarded_at=timezone.now())
        self.minute = 0

    def review(self, user, rating, headline='h'):
        from datetime import timedelta
        from django.utils import timezone
        self.minute += 1
        return Review.objects.create(
            album=self.album, user=user, rating=rating, headline=headline,
            created_at=timezone.now() + timedelta(minutes=self.minute))

    def test_album_average_uses_each_users_latest_rated_review(self):
        self.review(self.a, 4)
        self.review(self.a, 10)
        self.review(self.b, 6)
        self.review(self.b, None)
        data = client_for(self.a).get('/api/music/albums/123/').data
        self.assertEqual((data['average_rating'], data['review_count'], len(data['reviews'])), (8, 2, 4))

    def test_rating_count_counts_each_users_latest_rated_review_once(self):
        c = User.objects.create_user(username='c', password='pw')
        self.review(self.a, 4)
        self.review(self.a, 10)
        self.review(self.b, 6)
        self.review(self.b, None)
        self.review(c, None)
        data = APIClient().get('/api/music/albums/123/').data
        self.assertEqual((data['rating_count'], data['review_count']), (2, 3))

    def test_rating_count_is_zero_without_ratings(self):
        self.review(self.a, None)
        data = APIClient().get('/api/music/albums/123/').data
        self.assertEqual((data['rating_count'], data['average_rating']), (0, None))

    def test_album_card_shows_most_recent_review(self):
        self.review(self.a, 4)
        latest = self.review(self.a, None)
        self.a.favorite_albums.add(self.album)
        card = client_for(self.a).get('/api/accounts/users/a/').data['favorite_albums'][0]
        self.assertEqual((card['user_review_id'], card['user_rating']), (latest.id, None))


class AlbumReviewOrderTests(TestCase):
    def setUp(self):
        cache.clear()
        album = Album.objects.create(title='Album', artist='Artist', discogs_id='123')
        self.viewer = User.objects.create_user(username='viewer', password='pw')
        now = timezone.now()
        for days_ago, name in [(14, 'maraq'), (2, 'kofiadj'), (6, 'priyaplays')]:
            Review.objects.create(album=album, user=User.objects.create_user(username=name, password='pw'),
                                  rating=7, created_at=now - timedelta(days=days_ago))
        self.viewer.following.add(User.objects.get(username='maraq'))

    def rows(self, client):
        return [(r['username'], r['is_following_author'])
                for r in client.get('/api/music/albums/123/').data['reviews']]

    def test_followed_authors_first_then_newest(self):
        self.assertEqual(self.rows(client_for(self.viewer)),
                         [('maraq', True), ('kofiadj', False), ('priyaplays', False)])

    def test_anonymous_gets_newest_first_and_no_follows(self):
        self.assertEqual(self.rows(APIClient()),
                         [('kofiadj', False), ('priyaplays', False), ('maraq', False)])


class ActivityHeadlineTests(TestCase):
    def test_feed_carries_whole_headline_and_body(self):
        user = User.objects.create_user(username='u', password='pw')
        album = Album.objects.create(title='Album', artist='Artist', discogs_id='123')
        headline = 'x' * 150
        review = Review.objects.create(album=album, user=user, headline=headline, body='More')
        Activity.objects.create(user=user, activity_type='review_created', review=review)
        details = client_for(user).get('/api/music/activity/?type=you').data[0]['review_details']
        self.assertEqual((details['headline'], details['body'], details['rating']), (headline, 'More', None))


@patch.object(ExternalMusicService, 'get_album_details', return_value=DISCOGS_ALBUM)
class RecentlyViewedTests(TestCase):
    url = '/api/music/recently-viewed/'

    def setUp(self):
        cache.clear()
        self.client = client_for(User.objects.create_user(username='u', password='pw'))

    def view(self, discogs_id):
        return self.client.post(self.url, {'discogs_id': discogs_id}, format='json')

    def ids(self):
        return [r['id'] for r in self.client.get(self.url).data['results']]

    def test_empty_history(self, *_):
        self.assertEqual(self.client.get(self.url).data, {'results': []})

    def test_first_view_imports_album_and_returns_search_shape(self, *_):
        self.assertEqual(self.view('777').status_code, 204)
        item = self.client.get(self.url).data['results'][0]
        self.assertEqual(
            {k: item[k] for k in ('id', 'title', 'artist', 'year', 'cover_image')},
            {'id': 777, 'title': 'OK Computer', 'artist': 'Radiohead', 'year': 1997,
             'cover_image': 'https://example.com/cover.jpg'})
        self.assertIn('viewed_at', item)

    def test_newest_first_one_entry_per_album_max_ten(self, *_):
        for i in range(12):
            Album.objects.create(title=f'A{i}', artist='X', discogs_id=str(i))
            self.view(str(i))
        self.view('3')
        self.assertEqual(self.ids(), [3, 11, 10, 9, 8, 7, 6, 5, 4, 2])

    def test_unknown_album_is_404(self, details):
        details.return_value = None
        self.assertEqual(self.view('999').status_code, 404)

    def test_missing_discogs_id_is_400(self, *_):
        for body in ({}, [1], '1'):
            with self.subTest(body=body):
                self.assertEqual(self.client.post(self.url, body, format='json').status_code, 400)

    def test_requires_login(self, *_):
        self.assertIn(APIClient().get(self.url).status_code, (401, 403))


class FeedTests(TestCase):
    url = '/api/music/feed/'

    def setUp(self):
        self.me = User.objects.create_user(username='me', password='pw')
        self.friend = User.objects.create_user(username='friend', password='pw', name='Friend')
        self.stranger = User.objects.create_user(username='stranger', password='pw')
        self.me.following.add(self.friend)
        self.t = timezone.now() - timedelta(days=1)

    def at(self, minutes):
        return self.t + timedelta(minutes=minutes)

    def post(self, user, minutes, discogs_id=None):
        discogs_id = discogs_id or f'{user.username}-{minutes}'
        album = Album.objects.create(title=f'T{discogs_id}', artist='A', discogs_id=discogs_id, year=2001)
        review = Review.objects.create(album=album, user=user, rating=7, headline='h', created_at=self.at(minutes))
        Activity.objects.create(user=user, activity_type='review_created', review=review, created_at=self.at(minutes))
        return review

    def act(self, user, kind, review, minutes):
        Activity.objects.create(user=user, activity_type=kind, review=review, created_at=self.at(minutes))

    def feed(self, user=None, url=None):
        response = client_for(user or self.me).get(url or self.url)
        self.assertEqual(response.status_code, 200)
        return response.data

    def ids(self, user=None):
        return [card['review']['id'] for card in self.feed(user)['results']]

    def test_requires_login(self):
        self.assertEqual(APIClient().get(self.url).status_code, 401)

    def test_empty_feed(self):
        self.assertEqual(self.feed(), {'next': None, 'previous': None, 'results': []})

    def test_shows_followed_and_own_reviews_not_strangers(self):
        mine = self.post(self.me, 1)
        friends = self.post(self.friend, 2)
        self.post(self.stranger, 3)
        self.assertEqual(self.ids(), [friends.id, mine.id])

    def test_strangers_activity_on_my_review_bumps_it(self):
        mine = self.post(self.me, 1)
        friends = self.post(self.friend, 2)
        self.act(self.stranger, 'review_liked', mine, 3)
        self.assertEqual(self.ids(), [mine.id, friends.id])

    def test_strangers_activity_on_followed_review_does_not_count(self):
        mine = self.post(self.me, 1)
        friends = self.post(self.friend, 2)
        self.act(self.stranger, 'review_liked', friends, 3)
        self.act(self.stranger, 'comment_created', mine, 4)
        self.act(self.stranger, 'comment_created', friends, 5)
        self.assertEqual(self.ids(), [mine.id, friends.id])

    def test_followed_activity_on_strangers_review_shows_it(self):
        old = self.post(self.stranger, 1)
        friends = self.post(self.friend, 2)
        self.act(self.friend, 'review_liked', old, 3)
        self.assertEqual(self.ids(), [old.id, friends.id])

    def test_one_card_per_review_with_many_activities(self):
        friends = self.post(self.friend, 1)
        mine = self.post(self.me, 2)
        for minutes in (3, 4, 5):
            self.act(self.friend, 'comment_created', friends, minutes)
            self.act(self.stranger, 'comment_created', mine, minutes)
        self.act(self.me, 'review_liked', friends, 6)
        self.assertEqual(self.ids(), [friends.id, mine.id])

    def test_cursor_pages_through_every_card_once(self):
        reviews = [self.post(self.friend, minutes) for minutes in range(25)]
        for minutes in range(30, 35):
            self.act(self.stranger, 'comment_created', reviews[0], minutes)
        first = self.feed()
        second = self.feed(url=first['next'])
        self.assertEqual((len(first['results']), len(second['results']), second['next']), (20, 5, None))
        seen = [card['review']['id'] for card in first['results'] + second['results']]
        self.assertEqual(seen, [r.id for r in reversed(reviews)])

    def test_ties_on_latest_activity_page_by_id(self):
        reviews = [self.post(self.friend, 0, discogs_id=str(n)) for n in range(21)]
        first = self.feed()
        seen = [card['review']['id'] for card in first['results'] + self.feed(url=first['next'])['results']]
        self.assertEqual(seen, [r.id for r in reversed(reviews)])

    def test_invalid_cursor_is_404(self):
        response = client_for(self.me).get(self.url + '?cursor=bogus')
        self.assertEqual((response.status_code, str(response.data['detail'])), (404, 'Invalid cursor'))

    def test_card_shape_and_latest_activity_per_viewer(self):
        review = self.post(self.friend, 1, discogs_id='42')
        Song.objects.create(album=review.album, position='1', title='One', sort_order=1, duration_seconds=60)
        ReviewLike.objects.create(user=self.me, review=review)
        self.act(self.me, 'review_liked', review, 2)
        Comment.objects.create(user=self.stranger, review=review, content='c')
        self.act(self.stranger, 'comment_created', review, 3)

        card = self.feed()['results'][0]
        self.assertEqual(card, {
            'review': {
                'id': review.id, 'rating': 7, 'headline': 'h', 'body': '', 'created_at': self.at(1),
                'likes_count': 1, 'comments_count': 1, 'is_liked': True, 'favorite_song': None,
            },
            'author': {'username': 'friend', 'name': 'Friend', 'avatar': None, 'avatar_preset': None},
            'album': {
                'discogs_id': '42', 'title': 'T42', 'artist': 'A', 'year': 2001, 'cover_url': None,
                'tracklist': [{'position': '1', 'title': 'One', 'duration': '1:00', 'artists': [], 'extraartists': []}],
            },
            'latest_activity': {
                'type': 'review_liked',
                'actor': {'username': 'me', 'name': '', 'avatar': None, 'avatar_preset': None},
                'created_at': self.at(2),
            },
        })

        card = self.feed(self.friend)['results'][0]
        self.assertFalse(card['review']['is_liked'])
        self.assertEqual((card['latest_activity']['type'], card['latest_activity']['actor']['username']),
                         ('comment_created', 'stranger'))

    def test_page_query_count_does_not_grow_with_cards(self):
        for minutes in range(25):
            review = self.post(self.friend if minutes % 2 else self.stranger, minutes)
            review.favorite_song = Song.objects.create(album=review.album, position='1', title='One', sort_order=1)
            review.save()
            ReviewLike.objects.create(user=self.stranger, review=review)
            Comment.objects.create(user=self.friend, review=review, content='c')
            self.act(self.friend, 'comment_created', review, minutes + 30)
        client = client_for(self.me)
        with self.assertNumQueries(6):
            self.assertEqual(len(client.get(self.url).data['results']), 20)


class DiscoverTests(TestCase):
    url = '/api/music/discover/'

    def setUp(self):
        self.me = User.objects.create_user(username='me', password='pw')

    def test_requires_login(self):
        self.assertEqual(APIClient().get(self.url).status_code, 401)

    def test_invalid_date_is_400(self):
        for bad in ('2026-13-01', 'tomorrow', '16/11/2026', '20261116', '2026-W47-1'):
            response = client_for(self.me).get(self.url, {'date': bad})
            self.assertEqual((response.status_code, response.data), (400, {'error': 'date must be YYYY-MM-DD'}))

    def discover(self, **params):
        response = client_for(self.me).get(self.url, params)
        self.assertEqual(response.status_code, 200)
        return response.data

    def test_on_this_day_is_picked_for_the_dates_month_and_day(self):
        OnThisDay.objects.create(month=11, day=16, year=1986, headline='Other day')
        OnThisDay.objects.create(month=10, day=15, year=1986, headline='Other month')
        OnThisDay.objects.create(month=11, day=15, year=1986, headline='Licensed to Ill', body='b', discogs_id='1234567')
        self.assertEqual(self.discover(date='2026-11-15')['on_this_day'], {
            'month': 11, 'day': 15, 'year': 1986, 'years_ago': 40,
            'headline': 'Licensed to Ill', 'body': 'b', 'discogs_id': '1234567',
        })

    def test_on_this_day_without_linked_album(self):
        OnThisDay.objects.create(month=2, day=29, year=2000, headline='Leap')
        entry = self.discover(date='2024-02-29')['on_this_day']
        self.assertEqual((entry['years_ago'], entry['body'], entry['discogs_id']), (24, '', None))

    def test_on_this_day_is_null_when_no_entry(self):
        OnThisDay.objects.create(month=11, day=16, year=1986, headline='Other day')
        self.assertIsNone(self.discover(date='2026-11-15')['on_this_day'])

    def review(self, days_ago, likes=0, user=None):
        album = Album.objects.create(title='T', artist='A', discogs_id=f'{days_ago}-{likes}', year=2001)
        review = Review.objects.create(album=album, user=user or self.me, rating=7, headline='h',
                                       created_at=timezone.now() - timedelta(days=days_ago))
        for n in range(likes):
            liker = User.objects.create_user(username=f'liker-{review.id}-{n}', password='pw')
            ReviewLike.objects.create(user=liker, review=review)
        return review

    def top_ids(self):
        return [card['review']['id'] for card in self.discover()['top_reviews']]

    def test_top_reviews_by_likes_then_newest_within_30_days(self):
        self.review(31, likes=9)
        older = self.review(29, likes=1)
        newer = self.review(2, likes=1)
        unliked = self.review(1)
        top = self.review(10, likes=3)
        self.assertEqual(self.top_ids(), [top.id, newer.id, older.id, unliked.id])

    def test_top_reviews_include_unrated_short_takes(self):
        album = Album.objects.create(title='T', artist='A', discogs_id='unrated', year=2001)
        take = Review.objects.create(album=album, user=self.me, rating=None, headline='short take')
        self.assertEqual(self.top_ids(), [take.id])

    def test_top_reviews_cap_at_5(self):
        reviews = [self.review(1, likes=n) for n in range(7)]
        self.assertEqual(self.top_ids(), [r.id for r in reversed(reviews[2:])])

    def test_top_review_card_is_the_feed_card_without_latest_activity(self):
        friend = User.objects.create_user(username='friend', password='pw')
        self.me.following.add(friend)
        review = self.review(1, likes=2, user=friend)
        ReviewLike.objects.create(user=self.me, review=review)
        Comment.objects.create(user=friend, review=review, content='c')
        Activity.objects.create(user=friend, activity_type='review_created', review=review)

        feed_card = client_for(self.me).get('/api/music/feed/').data['results'][0]
        del feed_card['latest_activity']
        card = self.discover()['top_reviews'][0]
        self.assertEqual(card, feed_card)
        self.assertEqual((card['review']['likes_count'], card['review']['is_liked']), (3, True))

        card = client_for(friend).get(self.url).data['top_reviews'][0]
        self.assertFalse(card['review']['is_liked'])

    def test_no_recent_reviews_is_empty_list(self):
        self.review(40, likes=2)
        self.assertEqual(self.discover()['top_reviews'], [])


class ReviewLikeTests(TestCase):
    def setUp(self):
        self.author = User.objects.create_user(username='author', password='pw')
        self.fan = User.objects.create_user(username='fan', password='pw')
        album = Album.objects.create(title='Album', artist='Artist', discogs_id='123')
        self.review = Review.objects.create(album=album, user=self.author, rating=8)
        self.url = f'/api/music/reviews/{self.review.id}/like/'
        self.client = client_for(self.fan)

    def send(self, method, url=None):
        return getattr(self.client, method)(url or self.url)

    def like_activities(self):
        return Activity.objects.filter(user=self.fan, review=self.review, activity_type='review_liked').count()

    def test_put_and_delete_are_idempotent(self):
        for _ in range(2):
            response = self.send('put')
            self.assertEqual((response.status_code, response.data), (200, {'liked': True, 'likes_count': 1}))
        for _ in range(2):
            response = self.send('delete')
            self.assertEqual((response.status_code, response.data), (200, {'liked': False, 'likes_count': 0}))
        self.assertEqual(self.like_activities(), 1)

    def test_like_unlike_like_creates_one_activity(self):
        for method in ('put', 'delete', 'put'):
            self.send(method)
        self.assertEqual(self.like_activities(), 1)

    def test_old_post_toggle_still_works_and_creates_one_activity(self):
        responses = [self.send('post').data for _ in range(3)]
        self.assertEqual(responses, [
            {'action': 'liked', 'like_count': 1},
            {'action': 'unliked', 'like_count': 0},
            {'action': 'liked', 'like_count': 1},
        ])
        self.assertEqual(self.like_activities(), 1)

    def test_missing_review_is_404(self):
        for method in ('put', 'delete'):
            self.assertEqual(self.send(method, '/api/music/reviews/999/like/').status_code, 404)

    def test_requires_login(self):
        for method in ('put', 'delete'):
            self.assertEqual(getattr(APIClient(), method)(self.url).status_code, 401)


TRACKS = [
    {'position': 'A1', 'title': 'Airbag', 'duration': '4:44',
     'artists': [{'name': 'Radiohead'}], 'extraartists': [{'name': 'Nigel Godrich', 'role': 'Producer'}]},
    {'position': '', 'title': 'Untitled', 'duration': '', 'artists': [], 'extraartists': []},
    {'position': 'B1', 'title': 'Long One', 'duration': '1:02:03', 'artists': [], 'extraartists': []},
    {'position': 'B2', 'title': 'Odd', 'duration': 'about 3m', 'artists': [], 'extraartists': []},
]


@patch.object(ExternalMusicService, 'get_album_details', return_value={**DISCOGS_ALBUM, 'tracklist': TRACKS})
class SongImportTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(username='u', password='pw')

    def test_import_creates_one_song_per_track(self, *_):
        client_for(self.user).get('/api/music/albums/777/')
        songs = Song.objects.filter(album__discogs_id='777').order_by('sort_order')
        self.assertEqual(
            [(s.position, s.title, s.sort_order, s.duration_seconds) for s in songs],
            [('A1', 'Airbag', 1, 284), ('2', 'Untitled', 2, None), ('B1', 'Long One', 3, 3723), ('B2', 'Odd', 4, None)])
        self.assertEqual((songs[0].artists, songs[0].credits),
                         ([{'name': 'Radiohead'}], [{'name': 'Nigel Godrich', 'role': 'Producer'}]))

    def test_failed_song_fill_does_not_leave_an_album_without_songs(self, *_):
        with patch('music.views.fill_songs', side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                client_for(self.user).get('/api/music/albums/777/')
        self.assertFalse(Album.objects.filter(discogs_id='777').exists())


class FillSongsTests(TestCase):
    def test_fills_from_tracklist_and_refill_keeps_ids(self):
        album = Album.objects.create(title='Album', artist='Artist', discogs_id='123')
        fill_songs(album, TRACKS)
        ids = list(album.songs.values_list('id', flat=True))
        self.assertEqual(list(album.songs.values_list('position', flat=True)), ['A1', '2', 'B1', 'B2'])

        fill_songs(album, [{**TRACKS[0], 'title': 'Airbag (Remastered)'}, *TRACKS[1:]])
        self.assertEqual(list(album.songs.values_list('id', flat=True)), ids)
        self.assertEqual(album.songs.first().title, 'Airbag (Remastered)')


class AlbumSongsTests(TestCase):
    def test_album_page_lists_songs_in_album_order(self):
        album = Album.objects.create(title='Album', artist='Artist', discogs_id='123')
        b1 = Song.objects.create(album=album, position='B1', title='Second', sort_order=2, duration_seconds=252)
        a1 = Song.objects.create(album=album, position='A1', title='First', sort_order=1)
        data = APIClient().get('/api/music/albums/123/').data['album']
        self.assertEqual(data['songs'], [
            {'id': a1.id, 'position': 'A1', 'title': 'First', 'duration_seconds': None},
            {'id': b1.id, 'position': 'B1', 'title': 'Second', 'duration_seconds': 252},
        ])
        self.assertEqual(data['tracklist'], [
            {'position': 'A1', 'title': 'First', 'duration': '', 'artists': [], 'extraartists': []},
            {'position': 'B1', 'title': 'Second', 'duration': '4:12', 'artists': [], 'extraartists': []},
        ])

    def test_tracklist_keeps_the_discogs_shape_after_import(self):
        with patch.object(ExternalMusicService, 'get_album_details', return_value={**DISCOGS_ALBUM, 'tracklist': TRACKS}):
            data = APIClient().get('/api/music/albums/777/').data['album']
        self.assertEqual(data['tracklist'], [
            TRACKS[0], {**TRACKS[1], 'position': '2'}, TRACKS[2], {**TRACKS[3], 'duration': ''}])


class FavoriteSongTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(username='u', password='pw')
        self.album = Album.objects.create(title='Album', artist='Artist', discogs_id='123')
        self.sky = Song.objects.create(album=self.album, position='A3', title='Sky', sort_order=3, duration_seconds=252)
        other = Album.objects.create(title='Other', artist='Artist', discogs_id='456')
        self.elsewhere = Song.objects.create(album=other, position='1', title='Elsewhere', sort_order=1)
        self.sky_json = {'id': self.sky.id, 'position': 'A3', 'title': 'Sky', 'duration_seconds': 252}

    def create(self, body):
        return client_for(self.user).post('/api/music/albums/123/review/', {'rating': 8, **body}, format='json')

    def test_create_with_song_from_album(self):
        response = self.create({'favorite_song_id': self.sky.id})
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data['favorite_song'], self.sky_json)
        self.assertEqual(Review.objects.get().favorite_song, self.sky)

    def test_create_without_song_is_null(self):
        response = self.create({})
        self.assertEqual((response.status_code, response.data['favorite_song']), (201, None))

    def test_rejects_song_from_another_album_or_missing(self):
        for song_id in (self.elsewhere.id, 999999, 'abc'):
            with self.subTest(song_id=song_id):
                response = self.create({'favorite_song_id': song_id})
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.data, {
                    'error': 'Pick a song from this album',
                    'fields': {'favorite_song_id': 'Pick a song from this album'},
                })
        self.assertFalse(Review.objects.exists())

    def test_edit_sets_keeps_and_clears(self):
        review = Review.objects.create(album=self.album, user=self.user, rating=7)
        url = f'/api/music/reviews/{review.id}/'
        put = lambda body: client_for(self.user).put(url, body, format='json')
        self.assertEqual(put({'favorite_song_id': self.sky.id}).data['favorite_song'], self.sky_json)
        self.assertEqual(put({'rating': 9}).data['favorite_song'], self.sky_json)
        response = put({'favorite_song_id': self.elsewhere.id})
        self.assertEqual((response.status_code, list(response.data['fields'])), (400, ['favorite_song_id']))
        self.assertEqual(put({'favorite_song_id': None}).data['favorite_song'], None)
        review.refresh_from_db()
        self.assertIsNone(review.favorite_song)


    def test_deleting_song_clears_favourite(self):
        review = Review.objects.create(album=self.album, user=self.user, rating=7, favorite_song=self.sky)
        self.sky.delete()
        response = client_for(self.user).get(f'/api/music/reviews/{review.id}/')
        self.assertEqual((response.status_code, response.data['review']['favorite_song']), (200, None))

    def test_feed_card_and_album_page_reviews_carry_favourite_song(self):
        review = Review.objects.create(album=self.album, user=self.user, rating=7, favorite_song=self.sky)
        Activity.objects.create(user=self.user, activity_type='review_created', review=review)
        card = client_for(self.user).get('/api/music/feed/').data['results'][0]
        self.assertEqual(card['review']['favorite_song'], self.sky_json)
        page = APIClient().get('/api/music/albums/123/').data
        self.assertEqual(page['reviews'][0]['favorite_song'], self.sky_json)


@patch('music.services.requests.get')
class DiscogsCredentialsTests(TestCase):
    """Request errors and logs print the full URL, so the secret must never be in it."""

    def assert_secret_in_header_only(self, get):
        kwargs = get.call_args.kwargs
        self.assertNotIn('secret', kwargs.get('params') or {})
        self.assertNotIn('key', kwargs.get('params') or {})
        self.assertIn('secret=', kwargs['headers']['Authorization'])

    def test_service_requests(self, get):
        get.return_value.json.return_value = {}
        ExternalMusicService()._make_request('masters/1')
        self.assert_secret_in_header_only(get)

    def test_search_requests(self, get):
        cache.clear()
        get.return_value.ok = True
        get.return_value.json.return_value = {'results': []}
        request_discogs_search('lorde')
        self.assert_secret_in_header_only(get)


class CrateTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='u', password='pw')
        self.client = client_for(self.user)
        for i in range(60):
            Album.objects.create(discogs_id=str(1000 + i), title=f'A{i}', artist='X', year=1990,
                                 cover_url='https://example.com/c.jpg', in_crate_pool=True)
        Album.objects.create(discogs_id='1', title='No cover', artist='X', cover_url='', in_crate_pool=True)
        Album.objects.create(discogs_id='2', title='Not pooled', artist='X', cover_url='https://example.com/c.jpg')

    def ids(self, date='2026-12-13'):
        return [a['discogs_id'] for a in self.client.get(f'/api/music/crate/?date={date}').data['albums']]

    def test_fifty_pool_albums_with_covers(self):
        ids = self.ids()
        self.assertEqual(len(ids), 50)
        self.assertFalse({'1', '2'} & set(ids))

    def test_same_all_day_new_next_day(self):
        self.assertEqual(self.ids(), self.ids())
        self.assertNotEqual(self.ids(), self.ids('2026-12-14'))

    def test_reviewing_a_card_removes_only_that_card(self):
        before = self.ids()
        Review.objects.create(user=self.user, album=Album.objects.get(discogs_id=before[11]), rating=7)
        after = self.ids()
        self.assertNotIn(before[11], after)
        self.assertEqual(after[:49], before[:11] + before[12:])
        self.assertEqual(len(after), 50)

    def test_fewer_than_fifty_left(self):
        for album in Album.objects.filter(in_crate_pool=True).exclude(cover_url='')[:15]:
            Review.objects.create(user=self.user, album=album, rating=5)
        self.assertEqual(len(self.ids()), 45)

    def test_card_shape_and_average_rating(self):
        first = self.ids()[0]
        other = User.objects.create_user(username='o', password='pw')
        Review.objects.create(user=other, album=Album.objects.get(discogs_id=first), rating=8)
        card = self.client.get('/api/music/crate/?date=2026-12-13').data['albums'][0]
        self.assertEqual(card, {'discogs_id': first, 'title': card['title'], 'artist': 'X', 'year': 1990,
                                'cover_url': 'https://example.com/c.jpg', 'average_rating': 8})

    def test_login_required(self):
        self.assertEqual(APIClient().get('/api/music/crate/').status_code, 401)


SLOTS = {'Rock': {'genres': ['Rock']}, 'Hip Hop': {'genres': ['Hip Hop']}, 'Electronic': {'genres': ['Electronic']},
         'Pop': {'genres': ['Pop']}, 'Funk / Soul': {'genres': ['Funk / Soul']}, 'Jazz': {'genres': ['Jazz']},
         'Folk, World, & Country': {'genres': ['Folk, World, & Country']}, 'alt': {'genres': [], 'styles': ['Shoegaze']}}


def fill_warehouse(per_decade=6):
    """Albums for every slot and decade, but no Hip Hop before 1980; ids encode the slot."""
    rows = []
    for n, (slot, tags) in enumerate(SLOTS.items()):
        for decade in range(1960, 2030, 10):
            if slot == 'Hip Hop' and decade < 1980:
                continue
            rows += [{'id': n * 10**6 + decade * 100 + i, 'title': f'{slot} {decade} {i}', 'artist_name': 'X',
                      'year': decade + i, 'styles': [], **tags, 'cover_url': 'https://example.com/c.jpg'}
                     for i in range(per_decade)]
    upsert_albums(rows)
    WarehouseAlbum.objects.create(id=99, year=1990, genres=['Rock'], cover_url='https://example.com/c.jpg')
    WarehouseAlbum.objects.create(id=98, title='No cover', year=1990, genres=['Rock'], styles=[])


def slot_of(album):
    return list(SLOTS)[int(album.discogs_id) // 10**6]


@patch('requests.get', side_effect=AssertionError('Discogs called'))
class FillCratePoolTests(TestCase):
    def setUp(self):
        fill_warehouse()

    def fill(self, target):
        call_command('fill_crate_pool', target=target, stdout=StringIO())

    def test_fill_leaves_users_part_of_the_discogs_budget(self, _):
        with patch('music.management.commands.fill_crate_pool.wait_for_discogs_budget') as wait:
            self.fill(5)
        self.assertTrue(wait.call_args_list)
        self.assertEqual({c.kwargs.get('limit') for c in wait.call_args_list}, {40})

    def test_fills_to_target_by_genre_share_from_the_warehouse_despite_empty_decades(self, _):
        out = StringIO()
        call_command('fill_crate_pool', target=80, stdout=out)
        pool = Album.objects.filter(in_crate_pool=True)
        self.assertEqual(Counter(slot_of(a) for a in pool), {slot: 10 for slot in SLOTS})
        self.assertIn('hiphop 10/10', out.getvalue())
        self.assertFalse(pool.filter(discogs_genres=['Hip Hop'], year__lt=1980).exists())
        self.assertFalse(pool.filter(discogs_id__in=['98', '99']).exists())

    @patch('music.management.commands.fill_crate_pool.import_album_from_discogs', side_effect=import_album_from_discogs)
    def test_rerun_at_target_imports_nothing(self, imports, _):
        self.fill(100)
        calls = imports.call_count
        self.fill(100)
        self.assertEqual(imports.call_count, calls)
        self.assertEqual(Album.objects.filter(in_crate_pool=True).count(), 100)

    @patch('music.management.commands.fill_crate_pool.import_album_from_discogs')
    def test_existing_album_joins_pool_without_import(self, imports, _):
        WarehouseAlbum.objects.all().delete()
        upsert_albums([{'id': 555, 'title': 'Known', 'year': 2001, 'genres': ['Rock'], 'cover_url': 'https://example.com/c.jpg'}])
        Album.objects.create(discogs_id='555', title='Known', artist='X', cover_url='https://example.com/c.jpg')
        self.fill(1)
        self.assertTrue(Album.objects.get(discogs_id='555').in_crate_pool)
        imports.assert_not_called()

    @patch('music.management.commands.fill_crate_pool.import_album_from_discogs')
    def test_resume_after_crash_keeps_genre_shares(self, imports, _):
        calls = {'n': 0}

        def crash_at_130(discogs_id):
            calls['n'] += 1
            if calls['n'] > 130:
                raise RuntimeError('crash')
            return import_album_from_discogs(discogs_id)

        with patch('music.management.commands.fill_crate_pool.ROUND_SIZE', 16):
            imports.side_effect = crash_at_130
            with self.assertRaises(RuntimeError):
                self.fill(200)
            imports.side_effect = import_album_from_discogs
            self.fill(200)
        pool = Album.objects.filter(in_crate_pool=True)
        rock = sum(slot_of(a) == 'Rock' for a in pool)
        self.assertEqual(pool.count(), 200)
        self.assertLessEqual(abs(rock - 25), 4)


def discogs_master(id, title, year='2000', format=('CD', 'Album'), style=('Indie Rock',)):
    return {'id': id, 'title': title, 'year': year, 'format': list(format), 'style': list(style), 'genre': ['Rock'],
            'cover_image': f'https://example.com/{id}.jpg'}


class ArtistPageTests(TestCase):
    def setUp(self):
        cache.clear()
        self.artist = Artist.objects.create(discogs_id='468108', name='Dave', discogs_name='Dave (13)', members=[
            {'id': 1, 'name': 'Gone', 'active': False}, {'id': 2, 'name': 'Here', 'active': True}])
        self.users = [User.objects.create_user(username=f'u{i}', password='pw', onboarded_at=timezone.now()) for i in range(3)]

    def page(self, hits=(), user=None, discogs_id='468108'):
        client = client_for(user) if user else APIClient()
        with patch('music.views.request_discogs_search', return_value=hits) as discogs:
            response = client.get(f'/api/music/artists/{discogs_id}/')
        self.discogs = discogs
        return response

    def titles(self, hits):
        return [a['title'] for a in self.page(hits).data['albums']]

    def save_album(self, discogs_id, **fields):
        return Album.objects.create(discogs_id=discogs_id, artist='Dave', artist_rel=self.artist, **{'title': discogs_id, **fields})

    def test_lists_only_exact_name_studio_and_live_albums_newest_first(self):
        hits = [
            discogs_master(1, 'Dave (13) - Psychodrama', '2019'),
            discogs_master(2, 'Dave (403) - Other Dave', '2020'),
            discogs_master(3, 'Dave Brubeck - Time Out', '1959'),
            discogs_master(4, 'Dave (13) - Hits', '2022', ['CD', 'Compilation']),
            discogs_master(5, 'Dave (13) - Bootleg', '2022', ['Vinyl', 'Unofficial Release']),
            discogs_master(6, 'Dave (13) - Undated', None),
            discogs_master(7, 'Dave (13) - Live - Leeds', '2023'),
        ]
        self.assertEqual(self.titles(hits), ['Live - Leeds', 'Psychodrama', 'Undated'])

    def test_saved_albums_are_always_listed_once(self):
        self.save_album('1', title='Psychodrama', year=2019)
        self.save_album('4', title='Hits', year=2022)
        hits = [discogs_master(1, 'Dave (13) - Psychodrama', '2019'),
                discogs_master(4, 'Dave (13) - Hits', '2022', ['Compilation'])]
        self.assertEqual(self.titles(hits), ['Hits', 'Psychodrama'])

    def test_discogs_failure_falls_back_to_saved_albums_then_recovers(self):
        self.save_album('9', title='Saved')
        data = self.page(None).data
        self.assertEqual(([a['title'] for a in data['albums']], data['discography_complete']), (['Saved'], False))
        data = self.page([discogs_master(1, 'Dave (13) - Psychodrama')]).data
        self.assertEqual((len(data['albums']), data['discography_complete']), (2, True))
        self.page(None)
        self.discogs.assert_not_called()

    def test_stats_match_album_sheets_with_repeat_and_unrated_reviews(self):
        one, two = self.save_album('1'), self.save_album('2')
        a, b, c = self.users
        now = timezone.now()
        Review.objects.create(album=one, user=a, rating=2, created_at=now - timedelta(days=2))
        Review.objects.create(album=one, user=a, rating=9, created_at=now - timedelta(days=1))
        Review.objects.create(album=one, user=a, headline='No rating', created_at=now)
        Review.objects.create(album=one, user=b, rating=6)
        Review.objects.create(album=one, user=c, headline='No rating')
        Review.objects.create(album=two, user=a, rating=3)
        data = self.page().data
        for row in data['albums']:
            sheet = APIClient().get(f"/api/music/albums/{row['discogs_id']}/").data
            self.assertEqual((row['review_count'], row['average_rating']), (sheet['review_count'], sheet['average_rating']))
        self.assertEqual((data['review_count'], data['average_rating']), (4, 6))

    def test_unreviewed_artist_has_empty_stats(self):
        data = self.page([discogs_master(1, 'Dave (13) - Psychodrama')]).data
        self.assertEqual((data['review_count'], data['average_rating'], data['top_reviews']), (0, None, []))
        self.assertEqual(data['albums'][0], {
            'discogs_id': '1', 'title': 'Psychodrama', 'year': 2000, 'cover_url': 'https://example.com/1.jpg',
            'review_count': 0, 'average_rating': None})
        self.assertEqual(data['artist'], {'discogs_id': '468108', 'name': 'Dave', 'image_url': None, 'genre': 'Indie Rock',
                                          'discogs_url': 'https://www.discogs.com/artist/468108'})

    def test_top_reviews_are_the_three_most_liked_with_text(self):
        album = self.save_album('1')
        reviews = [Review.objects.create(album=album, user=self.users[0], headline=f'r{i}') for i in range(4)]
        silent = Review.objects.create(album=album, user=self.users[0], rating=5)
        for review, likers in ((reviews[0], 2), (silent, 3), (reviews[1], 1)):
            for user in self.users[:likers]:
                ReviewLike.objects.create(review=review, user=user)
        top = self.page(user=self.users[0]).data['top_reviews']
        self.assertEqual([(c['review']['headline'], c['review']['is_liked']) for c in top],
                         [('r0', True), ('r1', True), ('r3', False)])
        self.assertEqual(len(self.page().data['top_reviews']), 3)

    def test_members_list_current_first_with_photos_of_saved_artists(self):
        Artist.objects.create(discogs_id='2', name='Here', primary_image_url='https://example.com/here.jpg')
        self.assertEqual(self.page().data['members'], [
            {'discogs_id': '2', 'name': 'Here', 'active': True, 'image_url': 'https://example.com/here.jpg'},
            {'discogs_id': '1', 'name': 'Gone', 'active': False, 'image_url': None}])

    def test_first_visit_saves_the_artist_and_fills_a_blank_discogs_name(self):
        record = {'name': 'Low (2)', 'images': [], 'members': []}
        Artist.objects.create(discogs_id='8', name='Low')
        with patch.object(ExternalMusicService, '_make_request', return_value=record):
            for discogs_id in ('7', '8'):
                self.assertEqual(self.page(discogs_id=discogs_id).data['artist']['name'], 'Low')
                self.assertEqual(Artist.objects.get(discogs_id=discogs_id).discogs_name, 'Low (2)')
                self.assertEqual(self.discogs.call_args.args[0], 'Low')

    def test_unknown_various_internal_and_malformed_ids_are_404(self):
        with patch.object(ExternalMusicService, 'get_artist_details', return_value=None) as details:
            for discogs_id in ('999', '194', str(self.artist.pk), 'The Strokes', '0468108'):
                self.assertEqual(self.page(discogs_id=discogs_id).status_code, 404, discogs_id)
        self.assertNotIn('194', [c.args[0] for c in details.call_args_list])

    def test_follow_and_unfollow_are_safe_to_repeat(self):
        url = '/api/music/artists/468108/follow/'
        client = client_for(self.users[0])
        for _ in range(2):
            self.assertEqual(client.post(url).data, {'following': True, 'follower_count': 1})
        self.assertEqual(ArtistFollow.objects.count(), 1)
        self.assertTrue(self.page(user=self.users[0]).data['is_following'])
        self.assertFalse(self.page(user=self.users[1]).data['is_following'])
        self.assertFalse(self.page().data['is_following'])
        for _ in range(2):
            self.assertEqual(client.delete(url).data, {'following': False, 'follower_count': 0})

    def test_follow_needs_login_and_a_saved_artist(self):
        self.assertEqual(APIClient().post('/api/music/artists/468108/follow/').status_code, 401)
        self.assertEqual(client_for(self.users[0]).post('/api/music/artists/999/follow/').status_code, 404)

    def test_followers_who_have_not_onboarded_are_not_counted(self):
        ArtistFollow.objects.create(artist=self.artist, user=User.objects.create_user(username='new', password='pw'))
        self.assertEqual(self.page().data['follower_count'], 0)


class ArtistLinkTests(TestCase):
    def respond(self, endpoint, params=None):
        records = {
            'masters/1': {'artists': [{'id': 468108, 'name': 'Dave (13)'}], 'title': 'Psychodrama'},
            'masters/2': {'artists': [{'id': 194, 'name': 'Various'}], 'title': 'Mix'},
            'releases/3': {'artists': [{'id': 5, 'name': 'Somebody Else'}], 'title': 'Unrelated'},
            'artists/468108': {'name': 'Dave (13)'},
        }
        if endpoint not in records:
            raise discogs_error(404)
        return records[endpoint]

    def setUp(self):
        cache.clear()
        self.enterContext(patch.object(ExternalMusicService, '_make_request', side_effect=self.respond))

    def test_import_links_by_discogs_id_and_leaves_various_unlinked(self):
        Artist.objects.create(discogs_id='203017', name='Dave')
        for discogs_id, artist_id in (('1', '468108'), ('2', None)):
            rel = APIClient().get(f'/api/music/albums/{discogs_id}/').data['album']['artist_rel']
            self.assertEqual(rel and rel['discogs_id'], artist_id)

    def test_repair_relinks_wrong_artists_and_leaves_unknown_albums_alone(self):
        wrong = Artist.objects.create(discogs_id='203017', name='Dave Grohl')
        for discogs_id, artist in (('1', 'Dave'), ('2', 'Various'), ('3', 'Dave Grohl')):
            Album.objects.create(discogs_id=discogs_id, title=discogs_id, artist=artist, artist_rel=wrong)
        for _ in range(2):
            call_command('repair_artist_links', stdout=StringIO())
            self.assertEqual(dict(Album.objects.values_list('discogs_id', 'artist_rel__discogs_id')),
                             {'1': '468108', '2': None, '3': '203017'})
        self.assertEqual(Artist.objects.get(discogs_id='468108').discogs_name, 'Dave (13)')

    def test_repair_leaves_users_part_of_the_discogs_budget(self):
        Album.objects.create(discogs_id='1', title='1', artist='Dave')
        with patch('music.management.commands.repair_artist_links.wait_for_discogs_budget') as wait:
            call_command('repair_artist_links', stdout=StringIO())
        self.assertTrue(wait.call_args_list)
        self.assertEqual({c.kwargs.get('limit') for c in wait.call_args_list}, {40})

    def test_repair_reads_the_credit_from_the_warehouse(self):
        upsert_albums([{'id': 11, 'title': 'Psychodrama', 'artist_id': 468108, 'artist_name': 'Dave'}])
        upsert_artists([{'id': 468108, 'name': 'Dave (13)', 'image_checked_at': timezone.now()}])
        wrong = Artist.objects.create(discogs_id='203017', name='Dave Grohl')
        Album.objects.create(discogs_id='11', title='Psychodrama', artist='Dave', artist_rel=wrong)
        with patch.object(ExternalMusicService, '_make_request') as request:
            call_command('repair_artist_links', stdout=StringIO())
        request.assert_not_called()
        artist = Album.objects.get().artist_rel
        self.assertEqual((artist.discogs_id, artist.name, artist.discogs_name), ('468108', 'Dave', 'Dave (13)'))


def master_response(images=()):
    return SimpleNamespace(ok=True, raise_for_status=lambda: None, json=lambda: {'images': list(images)})


class WarehouseAlbumTests(TestCase):
    def setUp(self):
        cache.clear()
        self.now = timezone.now()

    def loveless(self, **fields):
        upsert_albums([{
            'id': 33013, 'title': 'Loveless', 'year': 1991, 'artist_id': 1, 'artist_name': 'My Bloody Valentine',
            'main_release_id': 5, 'genres': ['Rock'], 'styles': ['Shoegaze'], 'label': 'Creation Records',
            'credits': [{'name': 'Kevin Shields', 'role': 'Producer', 'id': 3}],
            'cover_url': 'https://example.com/loveless.jpg', 'cover_checked_at': self.now, **fields}])
        upsert_songs({33013: [
            {'position': 'A1', 'title': 'Only Shallow', 'sort_order': 1, 'duration_seconds': 257,
             'artists': [{'name': 'My Bloody Valentine'}], 'credits': [{'name': 'Kevin Shields', 'role': 'Written-By'}]},
            {'position': 'A2', 'title': 'Loomer', 'sort_order': 2, 'duration_seconds': None, 'artists': [], 'credits': []},
        ]})

    def page(self, discogs_id='33013'):
        return APIClient().get(f'/api/music/albums/{discogs_id}/').data['album']

    def test_warehouse_album_is_copied_in_without_calling_discogs(self):
        self.loveless()
        upsert_artists([{'id': 1, 'name': 'My Bloody Valentine', 'image_url': 'https://example.com/mbv.jpg',
                         'image_checked_at': self.now}])
        with patch('requests.get') as get:
            album = self.page()
        get.assert_not_called()
        self.assertEqual(
            {k: album[k] for k in ('title', 'artist', 'year', 'label', 'cover_url', 'artist_photo_url',
                                   'discogs_genres', 'discogs_styles', 'credits', 'discogs_url')},
            {'title': 'Loveless', 'artist': 'My Bloody Valentine', 'year': 1991, 'label': 'Creation Records',
             'cover_url': 'https://example.com/loveless.jpg', 'artist_photo_url': 'https://example.com/mbv.jpg',
             'discogs_genres': ['Rock'], 'discogs_styles': ['Shoegaze'],
             'credits': [{'name': 'Kevin Shields', 'role': 'Producer', 'id': 3}],
             'discogs_url': 'https://www.discogs.com/master/33013'})
        self.assertEqual((album['artist_rel']['name'], album['artist_rel']['discogs_url']),
                         ('My Bloody Valentine', 'https://www.discogs.com/artist/1'))
        self.assertEqual(album['tracklist'], [
            {'position': 'A1', 'title': 'Only Shallow', 'duration': '4:17', 'artists': [{'name': 'My Bloody Valentine'}],
             'extraartists': [{'name': 'Kevin Shields', 'role': 'Written-By'}]},
            {'position': 'A2', 'title': 'Loomer', 'duration': '', 'artists': [], 'extraartists': []}])
        self.assertEqual([s['title'] for s in album['songs']], ['Only Shallow', 'Loomer'])

    def test_warehouse_album_without_an_artist_still_imports(self):
        self.loveless(artist_id=None, artist_name=None)
        with patch('requests.get') as get:
            self.assertEqual(self.page()['artist'], '')
        get.assert_not_called()

    def test_half_loaded_album_is_fetched_from_discogs(self):
        upsert_albums([{'id': 777, 'main_release_id': 5, 'format': 'LP', 'label': 'Parlophone'}])
        with patch.object(ExternalMusicService, 'get_album_details', return_value=DISCOGS_ALBUM) as details:
            self.assertEqual(self.page('777')['title'], 'OK Computer')
        details.assert_called_once_with('777')

    def test_discogs_result_is_saved_to_the_warehouse_for_the_next_lookup(self):
        records = {
            'masters/777': {
                'main_release': 9, 'title': 'OK Computer', 'year': 1997, 'artists': [{'id': 42, 'name': 'Radiohead'}],
                'genres': ['Rock'], 'styles': ['Alternative Rock']},
            'releases/9': {
                'title': 'OK Computer (Reissue)', 'year': 2016, 'artists': [{'id': 43, 'name': 'Radio Head'}],
                'genres': ['Pop'], 'styles': ['Ballad'], 'labels': [{'name': 'Parlophone'}],
                'tracklist': [{'position': '1', 'title': 'Airbag', 'duration': '4:44'}],
                'extraartists': [{'name': 'Nigel Godrich', 'role': 'Producer', 'id': 7}],
                'images': [{'type': 'primary', 'uri': 'https://example.com/ok.jpg'}],
                'formats': [{'name': 'Vinyl', 'descriptions': ['LP', 'Album']}]},
            'artists/42': {'name': 'Radiohead', 'profile': 'Band', 'images': [{'type': 'primary', 'uri': 'https://example.com/rh.jpg'}]},
        }
        with patch.object(ExternalMusicService, '_make_request', side_effect=lambda endpoint, params=None: records[endpoint]):
            first = self.page('777')
        Album.objects.all().delete()
        Artist.objects.all().delete()
        with patch('requests.get') as get:
            again = self.page('777')
        get.assert_not_called()
        for key in ('title', 'artist', 'year', 'label', 'cover_url', 'artist_photo_url', 'discogs_genres',
                    'discogs_styles', 'credits', 'tracklist'):
            self.assertEqual(again[key], first[key], key)
        self.assertEqual((again['cover_url'], again['artist_rel']['profile']), ('https://example.com/ok.jpg', 'Band'))
        self.assertEqual(WarehouseAlbum.objects.values_list('main_release_id', 'format').get(id=777), (9, 'Album'))
        self.assertEqual(
            WarehouseAlbum.objects.values_list('title', 'year', 'artist_id', 'artist_name', 'genres', 'styles').get(id=777),
            ('OK Computer', 1997, 42, 'Radiohead', ['Rock'], ['Alternative Rock']))

    def test_single_from_discogs_is_not_saved_to_the_warehouse(self):
        records = {
            'masters/778': {
                'main_release': 10, 'title': 'Creep', 'year': 1992, 'artists': [{'id': 42, 'name': 'Radiohead'}]},
            'releases/10': {'formats': [{'name': 'CD', 'descriptions': ['Single']}]},
            'artists/42': {'name': 'Radiohead'},
        }
        with patch.object(ExternalMusicService, '_make_request', side_effect=lambda endpoint, params=None: records[endpoint]):
            self.assertEqual(self.page('778')['title'], 'Creep')
        self.assertFalse(WarehouseAlbum.objects.filter(id=778).exists())

    def test_album_found_only_as_a_release_is_not_saved_to_the_warehouse(self):
        def respond(endpoint, params=None):
            if endpoint.startswith('masters/'):
                raise discogs_error(404)
            return {'title': 'Legendary Love', 'artists': [{'name': 'Snoh Aalegra'}]}
        with patch.object(ExternalMusicService, '_make_request', side_effect=respond):
            self.assertEqual(self.page('39018578')['title'], 'Legendary Love')
        self.assertFalse(WarehouseAlbum.objects.exists())

    def test_unchecked_cover_is_fetched_on_view_and_saved(self):
        self.loveless(artist_id=None, cover_url=None, cover_checked_at=None)
        cover = master_response([{'type': 'secondary', 'uri': 'https://example.com/back.jpg'},
                                 {'type': 'primary', 'uri': 'https://example.com/front.jpg'}])
        with patch('requests.get', return_value=cover) as get:
            self.assertEqual(self.page()['cover_url'], 'https://example.com/front.jpg')
        self.assertIn('masters/33013', get.call_args.args[0])
        Album.objects.all().delete()
        with patch('requests.get') as get:
            self.assertEqual(self.page()['cover_url'], 'https://example.com/front.jpg')
        get.assert_not_called()

    def test_cover_stays_empty_when_budget_is_spent(self):
        self.loveless(artist_id=None, cover_url=None, cover_checked_at=None)
        for _ in range(DISCOGS_CALLS_PER_MINUTE):
            discogs_budget_left()
        with patch('requests.get') as get:
            self.assertFalse(self.page()['cover_url'])
        get.assert_not_called()

    def test_a_cover_response_that_is_not_json_leaves_the_cover_empty(self):
        self.loveless(artist_id=None, cover_url=None, cover_checked_at=None)
        html = SimpleNamespace(ok=True, raise_for_status=lambda: None,
                               json=Mock(side_effect=requests.exceptions.JSONDecodeError('Expecting value', '<html>', 0)))
        with patch('requests.get', return_value=html):
            self.assertFalse(self.page()['cover_url'])

    def test_cover_the_monthly_search_missed_is_fetched_on_first_open(self):
        self.loveless(artist_id=None, cover_url=None, cover_checked_at=self.now)
        cover = master_response([{'type': 'primary', 'uri': 'https://example.com/front.jpg'}])
        with patch('requests.get', return_value=cover):
            self.assertEqual(self.page()['cover_url'], 'https://example.com/front.jpg')


class WarehouseArtistTests(TestCase):
    def setUp(self):
        cache.clear()
        self.now = timezone.now()
        upsert_albums([
            {'id': 1, 'title': 'Psychodrama', 'year': 2019, 'artist_id': 468108, 'artist_name': 'Dave',
             'genres': ['Hip Hop'], 'styles': ['Grime'], 'cover_url': 'https://example.com/p.jpg'},
            {'id': 2, 'title': 'We\'re All Alone', 'year': 2021, 'artist_id': 468108, 'artist_name': 'Dave',
             'genres': ['Hip Hop'], 'styles': ['Grime', 'UK Drill'], 'cover_url': None},
            {'id': 3, 'title': 'Time Out', 'year': 1959, 'artist_id': 5, 'artist_name': 'Dave Brubeck',
             'genres': ['Jazz'], 'styles': [], 'cover_url': None},
        ])
        upsert_albums([{'id': 4, 'artist_id': 468108, 'format': 'LP'}])

    def page(self):
        with patch('music.views.request_discogs_search', return_value=[]) as self.discogs:
            return APIClient().get('/api/music/artists/468108/').data

    def test_artist_page_comes_from_the_warehouse(self):
        upsert_artists([{'id': 468108, 'name': 'Dave (13)', 'image_url': 'https://example.com/dave.jpg',
                         'image_checked_at': self.now, 'members': []}])
        with patch('requests.get') as get:
            data = self.page()
        get.assert_not_called()
        self.discogs.assert_not_called()
        self.assertEqual(data['artist'], {'discogs_id': '468108', 'name': 'Dave', 'image_url': 'https://example.com/dave.jpg',
                                          'genre': 'Grime', 'discogs_url': 'https://www.discogs.com/artist/468108'})
        self.assertEqual([(a['title'], a['cover_url']) for a in data['albums']],
                         [("We're All Alone", None), ('Psychodrama', 'https://example.com/p.jpg')])
        self.assertEqual(Artist.objects.get().discogs_name, 'Dave (13)')

    def test_warehouse_artist_without_a_photo_makes_no_discogs_call(self):
        upsert_artists([{'id': 468108, 'name': 'Dave (13)'}])
        with patch('requests.get') as get:
            artist = self.page()['artist']
        get.assert_not_called()
        self.assertEqual((artist['name'], artist['image_url']), ('Dave', None))

    def test_discography_asks_discogs_only_when_the_warehouse_has_none(self):
        WarehouseAlbum.objects.filter(artist_id=468108, title__isnull=False).delete()
        Artist.objects.create(discogs_id='468108', name='Dave', discogs_name='Dave (13)')
        self.page()
        self.discogs.assert_called_once()


class WarehouseSearchTests(TestCase):
    def setUp(self):
        cache.clear()
        upsert_albums([
            {'id': 33013, 'title': 'Loveless', 'year': 1991, 'artist_id': 1, 'artist_name': 'My Bloody Valentine',
             'genres': ['Rock'], 'styles': ['Shoegaze'], 'cover_url': 'https://example.com/loveless.jpg'},
        ])
        for row in ({'id': 33014, 'title': "Isn't Anything", 'year': 1988, 'artist_id': 1, 'artist_name': 'My Bloody Valentine'},
                    {'id': 40, 'title': 'Tribute to My Bloody Valentine', 'artist_id': 2, 'artist_name': 'Various'},
                    {'id': 41, 'title': 'Björk', 'artist_id': 3, 'artist_name': 'Somebody'},
                    {'id': 42, 'artist_id': 1, 'format': 'LP'}):
            upsert_albums([row])
        upsert_artists([{'id': 1, 'name': 'My Bloody Valentine', 'image_url': None}, {'id': 2, 'name': 'Various', 'image_url': None},
                        {'id': 3, 'name': 'Dave (13)', 'image_url': 'https://example.com/dave.jpg'}])

    def search(self, q, hits=(), **params):
        with patch('music.views.request_discogs_search', return_value=list(hits)) as self.discogs:
            return APIClient().get('/api/music/search/', {'q': q, **params}).json()

    def test_app_albums_come_first_then_warehouse_matches_without_discogs(self):
        Album.objects.create(title='Loveless', artist='My Bloody Valentine', discogs_id='33013',
                             cover_url='https://example.com/app.jpg')
        data = self.search('My Bloody  Valentine')
        self.discogs.assert_not_called()
        ids = [r['id'] for r in data['results']]
        self.assertEqual((ids[0], sorted(ids[1:])), (33013, [40, 33014]))
        self.assertEqual(data['results'][0]['cover_image'], 'https://example.com/app.jpg')
        self.assertEqual(next(r for r in data['results'] if r['id'] == 33014), {
            'id': 33014, 'title': "Isn't Anything", 'artist': 'My Bloody Valentine', 'year': 1988, 'genre': [],
            'style': [], 'cover_image': '', 'artist_photo_url': None, 'thumb': '', 'average_rating': None})
        self.assertFalse(data['cached'])

    def test_warehouse_match_ignores_case_and_accents(self):
        self.assertEqual([r['id'] for r in self.search('BJORK')['results']], [41])

    def test_artist_search_matches_only_the_warehouse_artist(self):
        ids = [r['id'] for r in self.search('my bloody valentine', type='artist')['results']]
        self.assertEqual(sorted(ids), [33013, 33014])

    def test_artist_search_lists_the_closest_artists_albums_first_newest_first(self):
        names = ['John Coltrane'] + [f'John Coltrane Tribute {n}' for n in range(30)]
        upsert_artists([{'id': 100 + i, 'name': name} for i, name in enumerate(names)])
        for i in range(len(names)):
            upsert_albums([{'id': 1000 + i, 'title': f'Album {i}', 'year': 2000, 'artist_id': 100 + i, 'artist_name': names[i]}])
        upsert_albums([{'id': 999, 'title': 'Giant Steps', 'year': 1960, 'artist_id': 100, 'artist_name': 'John Coltrane'}])
        ids = [r['id'] for r in self.search('john coltrane', type='artist')['results']]
        self.assertEqual(ids[:2], [1000, 999])
        self.assertEqual(len(ids), 6)

    def test_short_or_unmatched_queries_go_to_discogs(self):
        for q in ('my', 'zzzz'):
            data = self.search(q, [{'id': 9, 'title': 'Artist - From Discogs'}])
            self.discogs.assert_called_once()
            self.assertEqual([r['title'] for r in data['results']], ['From Discogs'])


class DropTracklistMigrationTests(TransactionTestCase):
    before = [('music', '0029_artist_follow_and_discogs_name')]

    def test_songs_missing_from_the_stored_tracklist_are_created_before_the_column_goes(self):
        executor = MigrationExecutor(connection)
        executor.migrate(self.before)
        old = executor.loader.project_state(self.before).apps
        album = old.get_model('music', 'Album').objects.create(title='A', artist='B', discogs_id='1', tracklist=TRACKS)
        old.get_model('music', 'Song').objects.create(album_id=album.pk, position='A1', title='Kept', sort_order=1)

        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes('music'))

        songs = Song.objects.filter(album__discogs_id='1').order_by('sort_order')
        self.assertEqual([(s.position, s.title, s.sort_order, s.duration_seconds) for s in songs],
                         [('A1', 'Kept', 1, None), ('2', 'Untitled', 2, None), ('B1', 'Long One', 3, 3723), ('B2', 'Odd', 4, None)])
