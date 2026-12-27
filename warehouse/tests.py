import gzip
import io
from datetime import date, datetime, timezone
from math import ceil
from pathlib import Path
from unittest import mock

import requests
from django.core.management import CommandError, call_command
from django.db import connection
from django.db.models.functions import Now
from django.test import SimpleTestCase, TestCase, TransactionTestCase

import xml.etree.ElementTree as ET

from music.models import Artist as AppArtist
from music.services import DiscogsUnavailable
from warehouse import covers, dump, photos, store, sync
from warehouse.models import Album, Artist, Song, SyncRun

FIXTURES = Path(__file__).parent / 'fixtures'
DEC = date(2026, 12, 1)
JAN = date(2027, 1, 1)
OLD = datetime(2000, 1, 1, tzinfo=timezone.utc)
KEPT = {169944, 267770, 324986, 15165, 55259, 1160774}
COVER = 'https://i.discogs.com/cover.jpg'

RELEASE = {'id': 33013, 'main_release_id': 1, 'format': 'LP', 'label': 'Creation', 'credits': []}
MASTER = {'id': 33013, 'title': 'Loveless', 'year': 1991, 'artist_id': 7, 'artist_name': 'My Bloody Valentine',
          'genres': ['Rock'], 'styles': ['Shoegaze']}


def song(position, title):
    return {'position': position, 'title': title, 'sort_order': 0, 'duration_seconds': None,
            'artists': [], 'credits': []}


class StoreTests(TestCase):
    def test_only_changed_rows_bump_updated_at(self):
        store.upsert_albums([{**RELEASE, **MASTER}])
        Album.objects.update(updated_at=OLD)
        store.upsert_albums([{**RELEASE, **MASTER}])
        self.assertEqual(Album.objects.get().updated_at, OLD)
        store.upsert_albums([{**MASTER, 'year': 1992}])
        self.assertGreater(Album.objects.get().updated_at, OLD)

    def test_resync_keeps_cover_and_the_other_pass_fields(self):
        store.upsert_albums([RELEASE])
        store.upsert_albums([MASTER])
        Album.objects.update(cover_url=COVER, cover_checked_at=Now())
        store.upsert_albums([{**RELEASE, 'label': 'Sire'}])
        row = Album.objects.get()
        self.assertEqual((row.label, row.title, row.cover_url), ('Sire', 'Loveless', COVER))
        self.assertEqual(row.search_text, 'loveless my bloody valentine')

    def test_stale_song_positions_are_deleted(self):
        store.upsert_songs({1: [song('A1', 'Only Shallow'), song('A2', 'Loomer')], 2: [song('A1', 'Other')]})
        store.upsert_songs({1: [song('A1', 'Only Shallow')]})
        self.assertEqual(list(Song.objects.order_by('album_id').values_list('album_id', 'position')),
                         [(1, 'A1'), (2, 'A1')])

    def test_song_cleanup_stays_fast_when_the_batch_exceeds_work_mem(self):
        songs = {album: [song(str(n), 'x') for n in range(20)] for album in range(1000)}
        with connection.cursor() as c:
            c.execute("SET LOCAL work_mem = '64kB'")
            c.execute("SET LOCAL statement_timeout = '5s'")
        store.upsert_songs(songs)
        self.assertEqual(Song.objects.count(), 20000)


def fake_fetch(month):
    def fetch(name):
        if f'{month:%Y%m%d}' not in name:
            return None
        if name.endswith('CHECKSUM.txt'):
            return io.BytesIO(b'')
        return io.BytesIO(gzip.compress((FIXTURES / name.split('_')[2].removesuffix('.gz')).read_bytes()))
    return mock.Mock(side_effect=fetch)


def run(month=DEC):
    with mock.patch('warehouse.sync.fetch', fake_fetch(month)), mock.patch('warehouse.covers.run'), \
            mock.patch('warehouse.photos.run') as fill_photos:
        sync.run(month)
    return fill_photos


class SharedCatalogTests(TestCase):
    def test_nothing_is_saved_to_a_shared_catalog(self):
        with mock.patch('warehouse.store.is_shared_catalog', return_value=True):
            store.upsert_albums([{**RELEASE, **MASTER}])
            store.upsert_artists([{'id': 7, 'name': 'My Bloody Valentine'}])
            store.upsert_songs({33013: [song('A1', 'Only Shallow')]})
        self.assertFalse(Album.objects.exists() or Artist.objects.exists() or Song.objects.exists())


class SyncTests(TestCase):
    def test_keeps_main_album_lp_ep_releases_with_master_fields(self):
        run()
        self.assertEqual(set(Album.objects.values_list('id', flat=True)), KEPT)
        row = Album.objects.get(id=169944)
        self.assertEqual((row.title, row.format, row.search_text), ('Flowerhead', 'Album', 'flowerhead datacide'))

    def test_finished_month_does_nothing(self):
        run()
        fetch = fake_fetch(DEC)
        with mock.patch('warehouse.sync.fetch', fetch), mock.patch('warehouse.covers.run') as fill_covers:
            sync.run(DEC)
        fetch.assert_not_called()
        fill_covers.assert_not_called()

    def test_month_finished_before_the_photos_step_existed_runs_only_photos_until_done(self):
        run()
        SyncRun.objects.update(step='covers')
        with mock.patch('warehouse.sync.fetch', fake_fetch(DEC)), \
                mock.patch('warehouse.sync._load') as load_dump, \
                mock.patch('warehouse.covers.run') as fill_covers, \
                mock.patch('warehouse.photos.run', side_effect=[RuntimeError('killed'), None]) as fill_photos:
            with self.assertRaises(RuntimeError):
                sync.run(DEC)
            sync.run(DEC)
            sync.run(DEC)
        load_dump.assert_not_called()
        fill_covers.assert_not_called()
        self.assertEqual(fill_photos.call_count, 2)

    def test_next_month_adds_missing_albums_and_leaves_saved_ones_alone(self):
        run(DEC)
        missing_album = Album.objects.get(id=169944)
        song_count = Song.objects.filter(album_id=missing_album.id).count()
        Album.objects.filter(id=missing_album.id).delete()
        Song.objects.filter(album_id=missing_album.id).delete()
        Artist.objects.filter(id=missing_album.artist_id).delete()
        Album.objects.update(title='Saved in December')
        Artist.objects.update(name='Saved in December')
        saved_artist_count = Artist.objects.count()
        nameless_artist = Artist.objects.first()
        Artist.objects.filter(id=nameless_artist.id).update(name=None)
        unfinished_album = Album.objects.exclude(id=missing_album.id).first()
        Album.objects.filter(id=unfinished_album.id).update(main_release_id=None)

        with mock.patch('warehouse.store.upsert_songs', wraps=store.upsert_songs) as upsert_songs:
            run(JAN)

        self.assertEqual(set(upsert_songs.call_args.args[0]), {missing_album.id, unfinished_album.id})
        self.assertEqual(Album.objects.get(id=missing_album.id).title, missing_album.title)
        self.assertEqual(Song.objects.filter(album_id=missing_album.id).count(), song_count)
        self.assertTrue(Artist.objects.filter(id=missing_album.artist_id).exists())
        self.assertEqual(Album.objects.filter(title='Saved in December').count(), len(KEPT) - 1)
        self.assertIsNotNone(Artist.objects.get(id=nameless_artist.id).name)
        self.assertEqual(Artist.objects.filter(name='Saved in December').count(), saved_artist_count - 1)

    def test_interrupted_run_resumes_after_last_finished_batch(self):
        real, calls = store.upsert_songs, []

        def crash_on_second_batch(rows):
            calls.append(rows)
            if len(calls) == 2:
                raise RuntimeError('killed')
            real(rows)

        with mock.patch('warehouse.sync.BATCH', 2), \
                mock.patch('warehouse.store.upsert_songs', side_effect=crash_on_second_batch), \
                self.assertRaises(RuntimeError):
            run()
        self.assertEqual(set(Album.objects.values_list('id', flat=True)), {169944, 267770})

        with mock.patch('warehouse.sync.BATCH', 2), \
                mock.patch('warehouse.store.upsert_albums', wraps=store.upsert_albums) as albums:
            run()
        written = [r['id'] for c in albums.call_args_list for r in c.args[0] if 'main_release_id' in r]
        self.assertEqual(sorted(written), sorted(KEPT - {169944, 267770}))
        self.assertIsNotNone(SyncRun.objects.get().finished_at)


class DroppedConnectionTests(TransactionTestCase):
    def test_run_survives_a_connection_dropped_while_reading(self):
        read_records = dump.records

        def drop_connection_then_read(stream):
            connection.connection.close()
            yield from read_records(stream)

        with mock.patch('warehouse.dump.records', drop_connection_then_read):
            run(DEC)
            run(JAN)

        self.assertEqual(set(Album.objects.values_list('id', flat=True)), KEPT)
        self.assertEqual(SyncRun.objects.exclude(finished_at=None).count(), 2)


class DumpTests(SimpleTestCase):
    def test_artist_keeps_the_discogs_name_suffix(self):
        el = ET.fromstring('<artist><id>468108</id><name>Dave (13)</name></artist>')
        self.assertEqual(dump.artist(el)['name'], 'Dave (13)')


class FetchTests(SimpleTestCase):
    def fetch(self, *responses):
        with mock.patch('warehouse.sync.requests.get', side_effect=[
            mock.Mock(status_code=status, headers={'Retry-After': '5000'}) for status in responses
        ]), mock.patch('warehouse.sync.time.sleep') as sleep:
            return sync.fetch('discogs_20261201_CHECKSUM.txt'), sleep

    def test_rate_limit_waits_up_to_15_minutes_and_retries_once(self):
        stream, sleep = self.fetch(429, 200)
        self.assertIsNotNone(stream)
        sleep.assert_called_once_with(900)
        self.assertIsNone(self.fetch(429, 429)[0])


def response(body):
    return mock.Mock(status_code=200, raise_for_status=lambda: None, json=lambda: body)


class CoverTests(TestCase):
    def setUp(self):
        self.masters, self.requests, self.elsewhere = [], [], 0
        patch_wait = mock.patch('warehouse.covers.wait_for_discogs_budget')
        patch_get = mock.patch('music.services.requests.get', side_effect=self.search)
        patch_wait.start()
        patch_get.start()
        self.addCleanup(mock.patch.stopall)

    def albums(self, *rows):
        Album.objects.bulk_create([Album(**{'title': 'T', 'format': 'Album', 'year': 1994, 'genres': ['Rock'],
                                            'styles': [], **r}) for r in rows])

    def search(self, url, params, **kwargs):
        self.requests.append(params)
        items = len(self.masters) + self.elsewhere
        page = params['page']
        return response({'pagination': {'pages': ceil(items / 100), 'items': items},
                         'results': self.masters[(page - 1) * 100:page * 100]})

    def test_covers_match_by_id_and_spacer_means_no_cover(self):
        self.albums({'id': 1}, {'id': 2}, {'id': 3})
        self.masters = [{'id': 1, 'cover_image': COVER}, {'id': 2, 'cover_image': 'https://x/spacer.gif'},
                        {'id': 999, 'cover_image': COVER}]
        covers.run()
        rows = dict(Album.objects.values_list('id', 'cover_url'))
        self.assertEqual(rows, {1: COVER, 2: None, 3: None})
        self.assertFalse(Album.objects.filter(cover_checked_at=None).exists())

    def test_group_discogs_counts_over_10000_stops_at_page_100(self):
        self.albums({'id': 1}, {'id': 2})
        self.masters = [{'id': 1, 'cover_image': COVER}]
        self.elsewhere = 15000
        covers.run()
        self.assertEqual([p['page'] for p in self.requests], list(range(1, 101)))
        self.assertEqual(dict(Album.objects.values_list('id', 'cover_url')), {1: COVER, 2: None})
        self.assertFalse(Album.objects.filter(cover_checked_at=None).exists())

    def test_rerun_after_everything_is_checked_makes_no_calls(self):
        self.albums({'id': 1}, {'id': 2, 'year': 1995})
        covers.run()
        self.requests.clear()
        covers.run()
        self.assertEqual(self.requests, [])


class PhotoTests(TestCase):
    def setUp(self):
        self.discogs_artists, self.requested_ids = {}, []
        self.wait_for_budget = mock.patch('warehouse.photos.wait_for_discogs_budget').start()
        mock.patch('music.services.requests.get', side_effect=self.discogs).start()
        self.addCleanup(mock.patch.stopall)

    def discogs(self, url, **kwargs):
        artist_id = int(url.removeprefix('https://api.discogs.com/artists/'))
        self.requested_ids.append(artist_id)
        artist = self.discogs_artists.get(artist_id)
        if artist is None:
            raise requests.HTTPError('404 Not Found', response=mock.Mock(status_code=404))
        if isinstance(artist, Exception):
            raise artist
        return response(artist)

    def add_artist(self, artist_id, discogs_artist):
        store.upsert_artists([{'id': artist_id, 'name': f'Artist {artist_id}'}])
        self.discogs_artists[artist_id] = discogs_artist

    def test_saves_the_primary_photo_and_never_checks_an_artist_twice(self):
        self.add_artist(1, {'images': [{'type': 'secondary', 'uri': 'https://x/other.jpg'}, {'type': 'primary', 'uri': COVER}]})
        self.add_artist(2, {'images': []})
        self.add_artist(3, None)
        photos.run()
        self.assertEqual(dict(Artist.objects.values_list('id', 'image_url')), {1: COVER, 2: None, 3: None})
        self.assertEqual(Artist.objects.get(id=1).name, 'Artist 1')
        self.assertEqual(self.wait_for_budget.mock_calls, [mock.call(1, limit=40)] * 3)
        photos.run()
        self.assertEqual(self.requested_ids, [1, 2, 3])

    def test_artists_in_the_app_go_first_and_get_a_missing_photo(self):
        for artist_id in (1, 2, 3):
            self.add_artist(artist_id, {'images': [{'type': 'primary', 'uri': COVER}]})
        AppArtist.objects.create(discogs_id='2', name='Has a photo', primary_image_url='https://x/kept.jpg')
        AppArtist.objects.create(discogs_id='3', name='Has none')
        photos.run()
        self.assertEqual(self.requested_ids, [2, 3, 1])
        self.assertEqual(dict(AppArtist.objects.values_list('discogs_id', 'primary_image_url')),
                         {'2': 'https://x/kept.jpg', '3': COVER})

    def test_failed_artist_is_skipped_and_retried_on_the_next_run(self):
        self.add_artist(1, requests.Timeout('Discogs timed out'))
        self.add_artist(2, {'images': []})
        photos.run()
        self.discogs_artists[1] = {'images': [{'type': 'primary', 'uri': COVER}]}
        photos.run()
        self.assertEqual(self.requested_ids, [1, 2, 1])
        self.assertEqual(Artist.objects.get(id=1).image_url, COVER)

    def test_stops_when_discogs_is_down(self):
        for artist_id in range(1, 11):
            self.add_artist(artist_id, requests.Timeout('Discogs timed out'))
        with self.assertRaises(DiscogsUnavailable):
            photos.run()
        self.assertEqual(self.requested_ids, [1, 2, 3, 4, 5])
        self.assertFalse(Artist.objects.exclude(image_checked_at=None).exists())


class NewAlbumsTests(TestCase):
    def setUp(self):
        self.search_result_pages, self.page_count_by_year, self.discogs_records = [], {}, {}
        self.searches, self.detail_calls = [], []
        self.today = datetime(2026, 12, 25, tzinfo=timezone.utc)
        self.wait_for_budget = mock.patch(
            'warehouse.management.commands.add_new_albums.wait_for_discogs_budget').start()
        mock.patch('music.services.requests.get', side_effect=self.discogs).start()
        mock.patch('django.utils.timezone.now', side_effect=lambda: self.today).start()
        self.addCleanup(mock.patch.stopall)

    def discogs(self, url, params, **kwargs):
        endpoint = url.removeprefix('https://api.discogs.com/')
        if endpoint == 'database/search':
            self.searches.append(params)
            pages = self.page_count_by_year.get(params['year'], 1)
            results = dict(enumerate(self.search_result_pages, start=1)).get(params['page'], [])
            return response({'pagination': {'pages': pages}, 'results': results})
        self.detail_calls.append(endpoint)
        record = self.discogs_records.get(endpoint)
        if record is None:
            raise requests.HTTPError('404 Not Found', response=mock.Mock(status_code=404))
        if isinstance(record, Exception):
            raise record
        return response(record)

    def add_to_discogs(self, album_id, track_title='Loomer', album_type='Album'):
        self.discogs_records[f'masters/{album_id}'] = {'main_release': album_id * 10, 'title': 'Loveless'}
        self.discogs_records[f'releases/{album_id * 10}'] = {
            'formats': [{'descriptions': [album_type]}],
            'tracklist': [{'position': 'A1', 'title': track_title}],
        }

    def add_new_albums(self):
        output = io.StringIO()
        try:
            call_command('add_new_albums', stdout=output, stderr=output)
        except CommandError as error:
            return output.getvalue().splitlines(), str(error)
        return output.getvalue().splitlines(), None

    def test_saves_only_new_albums_and_reports_failures(self):
        Album.objects.create(id=1, title='Saved')
        Album.objects.create(id=6, title=None)
        compilation = {'id': 2, 'format': ['CD', 'Album', 'Compilation']}
        albums = [{'id': album_id, 'format': ['Vinyl', 'Album']} for album_id in (1, 3, 4, 5, 6)]
        self.search_result_pages = [[compilation, *albums[:3]], albums[3:]]
        self.page_count_by_year = {2026: 2}
        self.discogs_records['masters/3'] = requests.Timeout('Discogs timed out')
        self.add_to_discogs(5, album_type='Single')
        self.add_to_discogs(6)

        output, error = self.add_new_albums()

        self.assertEqual(output, ['album 3 failed: Discogs timed out', 'album 4 failed: Discogs returned no details'])
        self.assertEqual(error, 'new albums: 1 saved, 2 failed')
        self.assertEqual(set(Album.objects.values_list('id', flat=True)), {1, 6})
        self.assertEqual(list(Song.objects.values_list('album_id', 'title')), [(6, 'Loomer')])
        self.assertEqual(self.detail_calls, ['masters/3', 'masters/4', 'releases/4', 'masters/5', 'releases/50',
                                             'masters/6', 'releases/60'])
        search_wait, album_wait = mock.call(1, limit=40), mock.call(2, limit=40)
        self.assertEqual(self.wait_for_budget.mock_calls, [search_wait] * 2 + [album_wait] * 4)

    def test_reads_up_to_3_pages_and_adds_last_year_in_january(self):
        self.page_count_by_year = {2026: 5, 2027: 1}
        self.assertEqual(self.add_new_albums(), (['new albums: 0 saved, 0 failed'], None))
        self.assertEqual([(search['year'], search['page']) for search in self.searches],
                         [(2026, 1), (2026, 2), (2026, 3)])
        self.assertEqual(self.searches[0], {'type': 'master', 'format': 'Album', 'year': 2026, 'sort': 'date_added',
                                            'sort_order': 'desc', 'per_page': 100, 'page': 1})

        self.searches.clear()
        self.today = datetime(2027, 1, 1, tzinfo=timezone.utc)
        self.add_new_albums()
        self.assertEqual([(search['year'], search['page']) for search in self.searches],
                         [(2027, 1), (2026, 1), (2026, 2), (2026, 3)])

        self.searches.clear()
        self.today = datetime(2027, 2, 1, tzinfo=timezone.utc)
        self.add_new_albums()
        self.assertEqual([(search['year'], search['page']) for search in self.searches], [(2027, 1)])

    def test_failed_search_fails_the_command(self):
        with mock.patch('music.services.requests.get', side_effect=requests.Timeout), \
                self.assertRaises(requests.Timeout):
            self.add_new_albums()

    def test_album_is_not_saved_without_its_songs(self):
        self.search_result_pages = [[{'id': 1, 'format': ['Album']}]]
        self.add_to_discogs(1, track_title='Postgres rejects \x00')
        self.assertEqual(self.add_new_albums()[1], 'new albums: 0 saved, 1 failed')
        self.assertFalse(Album.objects.exists())
