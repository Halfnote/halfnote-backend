from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db.models import Func, TextField
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from music.models import Album, Artist, ArtistFollow, List, ListItem, ListLike, Review, ReviewLike, Song
from music.search import SEARCH_TYPES
from warehouse.store import upsert_albums, upsert_artists, upsert_songs

User = get_user_model()


class SearchCase(TestCase):
    def setUp(self):
        cache.clear()
        self.discogs = self.enterContext(patch('music.views.request_discogs_search', return_value=[]))
        self.enterContext(patch('requests.sessions.Session.request', side_effect=AssertionError('network call')))
        self.me = self.person('me')
        self.client = APIClient()
        self.client.force_authenticate(self.me)

    def person(self, username, **fields):
        return User.objects.create_user(username=username, onboarded_at=timezone.now(), **fields)

    def get(self, q, **params):
        return self.client.get('/api/search/', {'q': q, **params})

    def titles(self, q, type='albums', **params):
        return [r['title'] for r in self.get(q, type=type, **params).json()['results']]


class AlbumSearchTests(SearchCase):
    def test_logged_out_search_is_rejected(self):
        self.assertEqual(APIClient().get('/api/search/', {'q': 'lorde'}).status_code, 401)

    def test_saved_and_catalog_albums_come_back_together_without_duplicates(self):
        saved = Album.objects.create(title='Melodrama', artist='Lorde', year=2017, discogs_id='1', cover_url='https://x/m.jpg')
        Review.objects.create(album=saved, user=self.me, rating=9)
        upsert_albums([
            {'id': 1, 'title': 'Melodrama', 'year': 2017, 'artist_id': 5, 'artist_name': 'Lorde', 'cover_url': None},
            {'id': 2, 'title': 'Pure Heroine', 'year': 2013, 'artist_id': 5, 'artist_name': 'Lorde', 'cover_url': 'https://x/p.jpg'}])

        body = self.get('lorde', type='albums').json()

        self.assertEqual(body['results'], [
            {'discogs_id': '1', 'title': 'Melodrama', 'artist': 'Lorde', 'year': 2017, 'cover_url': 'https://x/m.jpg', 'average_rating': 9.0},
            {'discogs_id': '2', 'title': 'Pure Heroine', 'artist': 'Lorde', 'year': 2013, 'cover_url': 'https://x/p.jpg', 'average_rating': None}])
        self.assertEqual((body['counts']['albums'], body['total'], body['page'], body['errors']), (2, 2, 1, []))
        self.discogs.assert_not_called()

    def test_best_match_ranks_starts_with_then_later_word_then_anywhere_then_reviews(self):
        for id, title in enumerate(['Pablo', 'Say Lo', 'Loveless', 'Lost'], 1):
            Album.objects.create(title=title, artist='X', discogs_id=str(id))
        Review.objects.create(album=Album.objects.get(title='Loveless'), user=self.me, rating=3)
        self.assertEqual(self.titles('lo'), ['Loveless', 'Lost', 'Say Lo', 'Pablo'])

    def test_accents_and_case_are_ignored_in_both_sources(self):
        Album.objects.create(title='Lemonade', artist='Beyoncé', discogs_id='1')
        upsert_albums([{'id': 2, 'title': 'Renaissance', 'artist_name': 'Beyoncé'}])
        self.assertEqual(self.titles('beyonce'), ['Lemonade', 'Renaissance'])
        self.assertEqual(self.titles('BEYONCÉ'), ['Lemonade', 'Renaissance'])

    def test_title_and_artist_can_be_searched_together(self):
        upsert_albums([{'id': 2, 'title': 'Melodrama', 'artist_name': 'Lorde'}])
        self.assertEqual(self.titles('melodrama lorde'), ['Melodrama'])

    def test_two_characters_only_search_saved_albums(self):
        Album.objects.create(title='Lost', artist='X', discogs_id='1')
        upsert_albums([{'id': 2, 'title': 'Loveless', 'artist_name': 'MBV'}])
        self.assertEqual(self.titles('lo'), ['Lost'])

    def test_query_must_be_2_to_100_characters(self):
        self.assertEqual([self.get(q).status_code for q in ('', ' a ', 'a' * 101, 'a' * 100 + ' ')], [400, 400, 400, 200])

    def test_a_nul_byte_is_rejected(self):
        self.assertEqual(self.get('lo\x00rde').status_code, 400)

    def test_a_number_in_brackets_can_be_searched(self):
        Album.objects.create(title='Hits (1975)', artist='X', discogs_id='1')
        self.assertEqual(self.titles('(1975)'), ['Hits (1975)'])

    def test_curly_and_straight_apostrophes_match_in_both_sources(self):
        Album.objects.create(title="Pepper's", artist='X', discogs_id='1')
        Album.objects.create(title='Pepper’s Ghost', artist='X', discogs_id='2')
        upsert_albums([{'id': 3, 'title': "Pepper's Lane", 'artist_name': 'X'},
                       {'id': 4, 'title': 'Pepper’s Moon', 'artist_name': 'X'},
                       {'id': 5, 'title': 'Songs', 'artist_name': 'X'}])
        upsert_songs({5: [track('1', 'Pepper’s Song')]})
        everything = ["Pepper's", 'Pepper’s Ghost', "Pepper's Lane", 'Pepper’s Moon', 'Songs']
        self.assertEqual(self.titles("pepper's"), everything)
        self.assertEqual(self.titles('Pepper’s'), everything)

    def test_words_match_in_any_order_after_exact_phrases(self):
        saved = Album.objects.create(title='Melodrama', artist='Lorde', discogs_id='1')
        Review.objects.create(album=saved, user=self.me, rating=9)
        upsert_albums([{'id': 2, 'title': 'Melodrama Tour', 'artist_name': 'Lorde'},
                       {'id': 3, 'title': 'Lorde Melodrama Covers', 'artist_name': 'X'},
                       {'id': 4, 'title': 'Pure Heroine', 'artist_name': 'Lorde'}])
        found = ['Lorde Melodrama Covers', 'Melodrama', 'Melodrama Tour']
        self.assertEqual(self.titles('lorde melodrama'), found)
        self.assertCountEqual(self.titles('Lorde - Melodrama'), found)
        self.assertEqual(self.get('lorde melodrama', type='reviews').json()['total'], 1)
        self.assertEqual(self.titles('lorde nothing'), [])

    def test_marks_outside_latin_are_matched_in_both_sources(self):
        for title in ('がくせい', 'हिन्दी'):
            with self.subTest(title):
                Album.objects.all().delete()
                Album.objects.create(title=title, artist='X', discogs_id='1')
                upsert_albums([{'id': 2, 'title': title, 'artist_name': 'Y'}])
                self.assertEqual(self.titles(title), [title, title])

    def test_percent_and_underscore_match_literally(self):
        Album.objects.create(title='100% Pure', artist='X', discogs_id='1')
        Album.objects.create(title='1000 Pure', artist='X', discogs_id='2')
        self.assertEqual(self.titles('0% p'), ['100% Pure'])

    def test_filters(self):
        now = timezone.now()
        friend, stranger = self.person('friend'), self.person('stranger')
        self.me.following.add(friend)
        loved = Album.objects.create(title='Love A', artist='X', year=now.year, discogs_id='1')
        cooled = Album.objects.create(title='Love B', artist='X', year=2000, discogs_id='2')
        upsert_albums([{'id': 3, 'title': 'Love C', 'artist_name': 'X', 'year': now.year},
                       {'id': 4, 'title': 'Love D', 'artist_name': 'X', 'year': None}])
        Review.objects.create(album=loved, user=stranger, rating=8)
        Review.objects.create(album=cooled, user=friend, rating=10, created_at=now - timedelta(days=1))
        Review.objects.create(album=cooled, user=friend, rating=5, created_at=now)

        self.assertEqual(self.titles('love', filters='rated_8'), ['Love A'])
        self.assertEqual(self.titles('love', filters='friends_reviewed'), ['Love B'])
        self.assertEqual(self.titles('love', filters='rated_8,friends_reviewed'), [])
        Review.objects.create(album=loved, user=friend, rating=7)
        self.assertEqual(self.titles('love', filters='rated_8'), ['Love A'])
        Review.objects.create(album=loved, user=self.me, rating=7)
        self.assertEqual(self.titles('love', filters='rated_8'), [])
        self.assertEqual(self.titles('love', year='current'), ['Love A', 'Love C'])
        self.assertEqual(self.titles('love', year='before'), ['Love B'])
        body = self.get('love', type='albums', filters='friends_reviewed').json()
        self.assertEqual((body['counts']['albums'], body['total']), (4, 2))

    def test_sorts(self):
        a = Album.objects.create(title='Love Z', artist='X', year=1990, discogs_id='1')
        b = Album.objects.create(title='Love Y', artist='X', year=None, discogs_id='2')
        upsert_albums([{'id': 3, 'title': 'Élove', 'artist_name': 'X', 'year': 2020}])
        Review.objects.create(album=a, user=self.me, rating=4)
        Review.objects.create(album=b, user=self.me, rating=9)
        self.assertEqual(self.titles('love', sort='rating'), ['Love Y', 'Love Z', 'Élove'])
        self.assertEqual(self.titles('love', sort='newest'), ['Élove', 'Love Z', 'Love Y'])
        self.assertEqual(self.titles('love', sort='az'), ['Élove', 'Love Y', 'Love Z'])

    def test_pages_hold_20_and_counts_stop_at_1000(self):
        upsert_albums([{'id': i, 'title': f'Love {i:04}', 'artist_name': 'X'} for i in range(1, 1003)])
        page = self.get('love', type='albums', page=2).json()
        self.assertEqual((page['total'], page['counts']['albums'], page['page']), (1000, 1000, 2))
        self.assertEqual([r['title'] for r in page['results']], [f'Love {i:04}' for i in range(21, 41)])

    def test_the_exact_title_leads_even_for_a_common_word(self):
        upsert_albums([{'id': i, 'title': f'A Love {i}', 'artist_name': 'X'} for i in range(1, 1500)] + [{'id': 5000, 'title': 'Love', 'artist_name': 'X'}])
        self.assertEqual(self.titles('love')[0], 'Love')

    def test_params_that_do_not_fit_the_type_are_rejected(self):
        for params in ({'type': 'labels'}, {'type': 'songs'}, {'type': 'albums', 'sort': 'hot'}, {'type': 'albums', 'filters': 'following'},
                       {'type': 'albums', 'year': '1999'}, {'type': 'artists', 'year': 'current'},
                       {'type': 'people', 'sort': 'newest'}, {'type': 'albums', 'page': '0'}, {'type': 'albums', 'page': 'x'},
                       {'type': 'albums', 'page': '51'}, {'filters': 'rated_8'}, {'year': 'current'}, {'sort': 'az'}, {'page': '2'}):
            with self.subTest(params):
                self.assertEqual(self.get('love', **params).status_code, 400)


def track(position, title):
    return {'position': position, 'title': title, 'sort_order': 1, 'duration_seconds': None, 'artists': [], 'credits': []}


class SongTitleSearchTests(SearchCase):
    def setUp(self):
        super().setUp()
        self.now = timezone.now()
        self.saved = Album.objects.create(title='Melodrama', artist='Lorde', year=2017, discogs_id='1')
        Song.objects.create(album=self.saved, position='A1', title='Green Light', sort_order=1)
        Song.objects.create(album=self.saved, position='A2', title='Green Light (Reprise)', sort_order=2)
        upsert_albums([{'id': 1, 'title': 'Melodrama', 'artist_name': 'Lorde', 'year': 2017},
                       {'id': 2, 'title': 'Blur', 'artist_name': 'Blur', 'year': self.now.year},
                       {'id': 4, 'title': 'Evergreen', 'artist_name': 'X', 'year': 2000}])
        upsert_albums([{'id': 3, 'main_release_id': 9}])
        upsert_songs({1: [track('A1', 'Green Light')], 2: [track('B1', 'Green Déjà')],
                      3: [track('1', 'Green Untitled Album')], 4: [track('1', 'Green')]})

    def test_a_song_finds_its_album_once_after_title_matches(self):
        Review.objects.create(album=self.saved, user=self.me, rating=9)
        body = self.get('green', type='albums').json()
        self.assertEqual([a['title'] for a in body['results']], ['Evergreen', 'Melodrama', 'Blur'])
        self.assertEqual((body['total'], body['counts']['albums']), (3, 3))
        self.assertEqual(self.titles('green deja'), ['Blur'])
        self.discogs.assert_not_called()

    def test_filters_and_sorts_include_song_matches(self):
        friend = self.person('friend')
        self.me.following.add(friend)
        self.assertEqual(self.titles('green', filters='rated_8'), [])
        Review.objects.create(album=self.saved, user=friend, rating=8)
        self.assertEqual(self.titles('green', filters='rated_8,friends_reviewed'), ['Melodrama'])
        self.assertEqual(self.titles('green', year='current'), ['Blur'])
        self.assertEqual(self.titles('green', year='before'), ['Evergreen', 'Melodrama'])
        self.assertEqual(self.titles('green', sort='az'), ['Blur', 'Evergreen', 'Melodrama'])

    def test_two_characters_only_search_saved_songs(self):
        self.assertEqual(self.titles('gr'), ['Melodrama'])

    def test_songs_that_start_with_the_query_come_first(self):
        saved = Album.objects.create(title='A', artist='X', discogs_id='5')
        Song.objects.create(album=saved, position='1', title='Say Hello', sort_order=1)
        upsert_albums([{'id': 6, 'title': 'B', 'artist_name': 'X'}])
        upsert_songs({6: [track('1', 'Hello')]})
        self.assertEqual(self.titles('hello'), ['B', 'A'])

    def test_catalog_songs_match_only_from_the_start_of_the_title(self):
        upsert_albums([{'id': 5, 'title': 'A', 'artist_name': 'X'}])
        upsert_songs({5: [track('1', 'Say Hello')]})
        self.assertEqual(self.titles('say hello'), ['A'])
        self.assertEqual(self.titles('hello'), [])

    def test_a_slow_song_search_is_not_reported_as_no_albums(self):
        with patch('music.search.album_ids_by_song', slow_song_search):
            body = self.get('nothing matches this', type='albums').json()
        self.assertEqual((body['counts']['albums'], body['total'], body['errors']), (None, None, ['albums']))
        self.discogs.assert_not_called()

    def test_a_slow_song_search_keeps_the_title_matches(self):
        with patch('music.search.album_ids_by_song', slow_song_search):
            body = self.get('green', type='albums').json()
        self.assertEqual([a['title'] for a in body['results']], ['Evergreen'])
        self.assertEqual((body['total'], body['counts']['albums'], body['errors']), (1, 1, []))
        self.discogs.assert_not_called()


class SharedCatalogSearchTests(SearchCase):
    def test_a_shared_catalog_gives_the_same_results_as_one_database(self):
        for number in range(1, 13):
            saved = Album.objects.create(title=f'Love {number}', artist='Zed', discogs_id=str(number), year=2000 + number if number % 3 else None)
            if number % 2:
                Review.objects.create(album=saved, user=self.me, rating=number % 10 + 1)
            Artist.objects.create(name=f'Lover {number}', discogs_id=str(number))
        upsert_albums([{'id': number, 'title': f'Love {number}' if number % 2 else f'My Love {number}', 'artist_name': 'Zed',
                        'year': 1990 + number if number % 5 else None} for number in range(6, 40)])
        upsert_albums([{'id': 50, 'title': 'Other', 'artist_name': 'Zed', 'year': 1999}])
        upsert_songs({50: [track('A1', 'Love Song')]})
        upsert_artists([{'id': number, 'name': f'Lover {number}'} for number in range(6, 40)])

        for type, page_count in {'albums': 3, 'artists': 2, 'all': 1}.items():
            for sort in SEARCH_TYPES[type].sorts if type in SEARCH_TYPES else ['best']:
                for page in range(1, page_count + 1):
                    with self.subTest(type=type, sort=sort, page=page):
                        one_database = self.get('love', type=type, sort=sort, page=page).json()
                        with patch('music.search.is_shared_catalog', return_value=True):
                            shared_catalog = self.get('love', type=type, sort=sort, page=page).json()
                        self.assertEqual(shared_catalog, one_database)
                        self.assertEqual(one_database['errors'], [])


    def test_types_without_catalog_rows_work_while_the_catalog_is_unreachable(self):
        with override_settings(WAREHOUSE_DB='unreachable'):
            for type_name in ('reviews', 'lists', 'people'):
                with self.subTest(type_name):
                    body = self.get('love', type=type_name).json()
                    self.assertEqual((body['total'], body['errors']), (0, []))


class ArtistSearchTests(SearchCase):
    def setUp(self):
        super().setUp()
        self.lorde = Artist.objects.create(name='Lorde', discogs_id='5', primary_image_url='https://x/l.jpg')
        album = Album.objects.create(title='Melodrama', artist='Lorde', artist_rel=self.lorde, discogs_id='1')
        Review.objects.create(album=album, user=self.me, rating=9)
        Review.objects.create(album=album, user=self.me, rating=8)
        upsert_artists([{'id': 5, 'name': 'Lorde', 'image_url': None}, {'id': 6, 'name': 'Lordi (2)', 'image_url': None}])
        upsert_albums([{'id': i, 'title': 'T', 'artist_id': artist, 'artist_name': 'N'} for i, artist in ((1, 5), (2, 5), (3, 6))])

    def test_saved_and_catalog_artists_come_back_with_counts(self):
        body = self.get('lord', type='artists').json()
        self.assertEqual(body['results'], [
            {'discogs_id': '5', 'name': 'Lorde', 'image_url': 'https://x/l.jpg', 'album_count': 2, 'review_count': 2},
            {'discogs_id': '6', 'name': 'Lordi', 'image_url': None, 'album_count': 1, 'review_count': 0}])

    def test_various_is_not_an_artist(self):
        upsert_artists([{'id': 194, 'name': 'Various', 'image_url': None}])
        self.assertEqual(self.get('various', type='artists').json()['results'], [])

    def test_following_and_az(self):
        names = lambda **params: [a['name'] for a in self.get('lord', type='artists', **params).json()['results']]
        self.assertEqual(names(filters='following'), [])
        ArtistFollow.objects.create(user=self.me, artist=self.lorde)
        self.assertEqual(names(filters='following'), ['Lorde'])
        self.assertEqual(names(sort='az'), ['Lorde', 'Lordi'])


class ReviewSearchTests(SearchCase):
    def setUp(self):
        super().setUp()
        self.kofi, self.yara = self.person('kofi', name='Kofi', avatar_preset='cat'), self.person('yara')
        self.me.following.add(self.kofi)
        now = timezone.now()
        lost = Album.objects.create(title='Lost Weekend', artist='X', discogs_id='1', cover_url='https://x/w.jpg')
        other = Album.objects.create(title='Get Lost', artist='Y', discogs_id='2')
        self.first = Review.objects.create(album=lost, user=self.kofi, rating=7, headline='Fine', body='b' * 300, created_at=now - timedelta(days=2))
        self.second = Review.objects.create(album=lost, user=self.yara, rating=9, created_at=now - timedelta(days=1))
        self.third = Review.objects.create(album=other, user=self.yara, headline='Comfort', body='nothing', created_at=now)
        ReviewLike.objects.create(user=self.me, review=self.first)

    def ids(self, q='lost', **params):
        return [r['id'] for r in self.get(q, type='reviews', **params).json()['results']]

    def test_row(self):
        row = self.get('lost', type='reviews').json()['results'][0]
        self.assertEqual(row.pop('created_at')[:10], self.first.created_at.date().isoformat())
        self.assertEqual(row, {
            'id': self.first.id, 'user': {'username': 'kofi', 'display_name': 'Kofi', 'avatar': None, 'avatar_preset': 'cat'},
            'is_following': True, 'album': {'discogs_id': '1', 'title': 'Lost Weekend', 'cover_url': 'https://x/w.jpg'},
            'rating': 7, 'headline': 'Fine', 'body': 'b' * 200})

    def test_the_words_in_a_review_are_not_searched(self):
        self.assertEqual(self.ids('comfort'), [])
        self.assertEqual(self.ids('mf'), [])
        self.assertEqual(self.ids('nothing'), [])

    def test_filters_and_sorts(self):
        first, second, third = self.first.id, self.second.id, self.third.id
        self.assertEqual(self.ids(), [first, second, third])
        self.assertEqual(self.ids(filters='from_friends'), [first])
        self.assertEqual(self.ids(filters='rated_8'), [second])
        self.assertEqual(self.ids(sort='rating'), [second, first, third])
        self.assertEqual(self.ids(sort='newest'), [third, second, first])


class ListSearchTests(SearchCase):
    def setUp(self):
        super().setUp()
        friend, stranger = self.person('friend'), self.person('stranger')
        self.me.following.add(friend)
        List.objects.create(user=stranger, name='Slow hidden', is_public=False)
        List.objects.create(user=friend, name='Slow friend hidden', is_public=False)
        self.mine = List.objects.create(user=self.me, name='Slow mine', is_public=False)
        self.theirs = List.objects.create(user=friend, name='Slow friend')
        self.liked = List.objects.create(user=stranger, name='Slow public')
        ListLike.objects.create(user=self.me, list=self.liked)
        ListItem.objects.create(list=self.liked, album=Album.objects.create(title='A', artist='B', discogs_id='1'))

    def names(self, **params):
        return [r['name'] for r in self.get('slow', type='lists', **params).json()['results']]

    def test_public_lists_and_my_own_but_never_someone_elses_private_list(self):
        self.assertEqual(self.names(), ['Slow public', 'Slow friend', 'Slow mine'])
        self.assertEqual(self.get('slow').json()['counts']['lists'], 3)

    def test_filter_sort_and_row(self):
        self.assertEqual(self.names(filters='by_friends'), ['Slow friend'])
        self.assertEqual(self.names(sort='az'), ['Slow friend', 'Slow mine', 'Slow public'])
        self.assertEqual(self.get('slow', type='lists').json()['results'][0],
                         {'id': self.liked.id, 'name': 'Slow public', 'owner_username': 'stranger', 'album_count': 1})


class PeopleSearchTests(SearchCase):
    def setUp(self):
        super().setUp()
        self.person('lola', bio='hi')
        self.followed = self.person('zed', name='Ana Lola')
        self.person('lo', name='Zoe')
        self.me.following.add(self.followed)
        User.objects.create_user(username='lonely')

    def names(self, q='lo', **params):
        return [r['username'] for r in self.get(q, type='people', **params).json()['results']]

    def test_people_rank_like_the_existing_people_search(self):
        self.assertEqual(self.names(), ['lo', 'zed', 'lola'])
        self.assertEqual(self.names(), [u['username'] for u in self.client.get('/api/accounts/users/search/', {'q': 'lo'}).json()['users']])

    def test_accented_names_still_match_themselves(self):
        self.person('jose', name='José')
        self.assertEqual(self.names('josé'), ['jose'])

    def test_filter_sort_and_row(self):
        self.assertEqual(self.names(filters='following'), ['zed'])
        self.assertEqual(self.names(sort='az'), ['zed', 'lola', 'lo'])
        row = self.get('lola', type='people').json()['results'][0]
        self.assertEqual({k: row[k] for k in ('username', 'display_name', 'is_following', 'bio')},
                         {'username': 'lola', 'display_name': 'lola', 'is_following': False, 'bio': 'hi'})


def slow_song_search(search):
    list(*slow_query(search))


def slow_query(search):
    return [Album.objects.annotate(nap=Func(template='pg_sleep(5)::text', output_field=TextField())).filter(nap='x')]


class AllTabTests(SearchCase):
    def test_all_shows_three_of_each_type_with_every_count(self):
        upsert_albums([{'id': i, 'title': f'Love {i}', 'artist_name': 'X'} for i in range(1, 6)])
        self.person('lovely')
        body = self.get('love').json()
        self.assertEqual([a['title'] for a in body['sections']['albums']], ['Love 1', 'Love 2', 'Love 3'])
        self.assertEqual([p['username'] for p in body['sections']['people']], ['lovely'])
        self.assertEqual(body['counts'], {'albums': 5, 'artists': 0, 'reviews': 0, 'lists': 0, 'people': 1})
        self.assertEqual((body['errors'], sorted(body['sections'])), ([], sorted(body['counts'])))

    def test_a_slow_type_is_reported_and_the_others_still_return(self):
        Album.objects.create(title='Love', artist='X', discogs_id='1')
        slow = SEARCH_TYPES['reviews']._replace(build_querysets=slow_query)
        with patch.dict('music.search.SEARCH_TYPES', reviews=slow):
            body = self.get('love').json()
            reviews = self.get('love', type='reviews').json()
        self.assertEqual((body['errors'], body['counts']['reviews'], body['sections']['reviews']), (['reviews'], None, []))
        self.assertEqual((body['counts']['albums'], len(body['sections']['albums'])), (1, 1))
        self.assertEqual((reviews['errors'], reviews['total'], reviews['results']), (['reviews'], None, []))

    def test_search_fails_when_every_type_fails(self):
        with patch('music.search.QUERY_TIMEOUT', 'bad'):
            self.assertEqual(self.get('love').status_code, 500)

    def test_one_user_gets_120_searches_a_minute(self):
        codes = [self.get('x' * 101).status_code for _ in range(121)]
        self.assertEqual(codes[-2:], [400, 429])


class OneTypeSearchTests(SearchCase):
    def test_only_the_shown_type_is_searched(self):
        for shown_type in SEARCH_TYPES:
            with self.subTest(shown_type):
                body = self.get('love', type=shown_type).json()
                self.assertEqual((body['counts'], body['errors']), ({shown_type: 0}, []))

    def test_songs_are_looked_up_only_for_albums(self):
        for type_name, lookup_count in {'albums': 1, 'artists': 0, 'reviews': 0, 'lists': 0, 'people': 0}.items():
            with self.subTest(type_name), patch('music.search.album_ids_by_song', return_value=(set(), set())) as song_lookup:
                self.get('love', type=type_name)
                self.assertEqual(song_lookup.call_count, lookup_count)


class DiscogsFallbackTests(SearchCase):
    def setUp(self):
        super().setUp()
        self.discogs.side_effect = lambda query, search_type='q', **params: self.hits[params.get('type', 'master')]
        self.hits = {
            'master': [{'id': 7, 'title': 'Lorde (2) - Melodrama', 'year': '2017', 'cover_image': 'https://x/m.jpg'},
                       {'id': 8, 'title': 'Lorde - Rare', 'cover_image': 'https://x/spacer.gif'}],
            'artist': [{'id': 5, 'title': 'Lorde (2)', 'cover_image': 'https://x/l.jpg'},
                       {'id': 6, 'title': 'Lorde Fan', 'cover_image': 'https://x/spacer.gif'},
                       {'id': 194, 'title': 'Various', 'cover_image': 'https://x/v.jpg'}]}

    def test_discogs_answers_when_nothing_is_saved_or_in_the_catalog(self):
        body = self.get('Lorde').json()
        self.assertEqual(body['sections']['albums'], [
            {'discogs_id': '7', 'title': 'Melodrama', 'artist': 'Lorde', 'year': 2017, 'cover_url': 'https://x/m.jpg', 'average_rating': None},
            {'discogs_id': '8', 'title': 'Rare', 'artist': 'Lorde', 'year': None, 'cover_url': None, 'average_rating': None}])
        self.assertEqual(body['sections']['artists'], [
            {'discogs_id': '5', 'name': 'Lorde', 'image_url': 'https://x/l.jpg', 'album_count': 0, 'review_count': 0}])
        self.assertEqual((body['counts']['albums'], body['counts']['artists']), (2, 1))

        albums = self.get('lorde', type='albums').json()
        self.assertEqual((albums['total'], albums['counts']['albums'], len(albums['results'])), (2, 2, 2))
        self.assertEqual(self.discogs.call_count, 2)

    def test_all_asks_discogs_only_when_no_album_or_artist_matches(self):
        upsert_artists([{'id': 5, 'name': 'Lorde', 'image_url': None}])
        self.person('melodrama')
        self.get('lorde')
        self.discogs.assert_not_called()
        self.get('melodrama')
        self.assertEqual(self.discogs.call_count, 2)

    def test_an_open_tab_asks_discogs_when_only_that_type_is_empty(self):
        upsert_artists([{'id': 5, 'name': 'Lorde', 'image_url': None}])
        self.assertEqual(self.titles('lorde'), ['Melodrama', 'Rare'])
        self.get('lorde', type='artists')
        self.get('nobody', type='people')
        self.assertEqual(self.discogs.call_count, 1)

    def test_discogs_is_not_called_for_short_filtered_or_later_page_searches(self):
        self.get('lo')
        self.get('lorde', type='albums', filters='rated_8')
        self.get('lorde', type='albums', year='current')
        self.get('lorde', type='albums', page=2)
        self.discogs.assert_not_called()

    def test_discogs_is_not_called_after_a_timeout(self):
        with patch.dict('music.search.SEARCH_TYPES', {n: SEARCH_TYPES[n]._replace(build_querysets=slow_query)
                for n in ('albums', 'artists')}):
            Album.objects.create(title='Love', artist='X', discogs_id='1')
            self.assertEqual(self.get('lorde').json()['errors'], ['albums', 'artists'])
        self.discogs.assert_not_called()

    def test_discogs_outage_returns_an_empty_section(self):
        self.hits = {'master': None, 'artist': None}
        body = self.get('lorde').json()
        self.assertEqual((body['errors'], body['counts']['albums'], body['sections']['albums']), ([], 0, []))

    def test_a_malformed_discogs_reply_keeps_the_other_sections(self):
        self.person('lorde')
        self.hits = {'master': [{'id': 1, 'title': 'Lorde - X', 'year': '19xx'}], 'artist': [{}]}
        body = self.get('lorde').json()
        self.assertEqual((body['counts']['albums'], body['counts']['artists'], body['counts']['people']), (0, 0, 1))
