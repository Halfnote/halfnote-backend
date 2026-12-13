import random
import time
from collections import Counter

import requests
from django.core.management.base import BaseCommand, CommandError

from music.crate import DECADE_SHARES, GENRE_SHARES, split
from music.models import Album
from music.services import DISCOGS_CALLS_PER_MINUTE, ExternalMusicService, discogs_calls_recent
from music.views import import_album_from_discogs

PAGES_PER_FILTER = 10  # 10 pages of 50: the 500 most-owned albums
MAX_CALLS_PER_IMPORT = 4  # master, main release, artist search, artist details
# Each round adds this many albums in the full genre mix, so a crash leaves the pool balanced but for one round.
# 80 splits into whole numbers for 8 equal genres; 100 would round the spare half-albums to the same genres every round.
ROUND_SIZE = 80


class Command(BaseCommand):
    help = 'Grow the crate pool to --target albums, weighted by genre and decade. Safe to stop and re-run.'

    def add_arguments(self, parser):
        parser.add_argument('--target', type=int, default=2000)

    def handle(self, *args, target, **options):
        self.discogs = ExternalMusicService()
        self.pages = {}
        pool = Album.objects.filter(in_crate_pool=True)
        genre_weights = {slot: share for slot, (share, _) in GENRE_SHARES.items()}
        planned, added_by_slot = Counter(), Counter()
        self.stdout.write(f'Pool has {pool.count()}, target {target}')
        try:
            while (gap := target - pool.count()) > 0:
                added = 0
                for slot, quota in split(min(ROUND_SIZE, gap), genre_weights).items():
                    got = self.fill_genre(GENRE_SHARES[slot][1], quota)
                    planned[slot] += quota
                    added_by_slot[slot] += got
                    added += got
                self.stdout.write(f'  +{added}, pool {pool.count()}')
                if added == 0:
                    raise CommandError('Discogs has no more albums for these shares; lower --target')
        finally:
            self.stdout.write('Added this run: ' + ' · '.join(
                f'{slot} {added_by_slot[slot]}/{planned[slot]}' for slot in GENRE_SHARES))
        self.stdout.write(self.style.SUCCESS(f'Pool: {pool.count()} albums'))

    def fill_genre(self, filters, quota):
        """Spread `quota` over decades by weight; a decade that runs dry passes its remainder to the others."""
        open_decades = dict(DECADE_SHARES)
        added = 0
        while added < quota and open_decades:
            # A round's share per genre is too small to split evenly over 7 decades, so draw decades by weight.
            draws = Counter(random.choices(list(open_decades), weights=list(open_decades.values()), k=quota - added))
            for decade, cell_quota in draws.items():
                got = self.fill_cell(filters, decade, cell_quota)
                added += got
                if got < cell_quota:
                    del open_decades[decade]
        return added

    def fill_cell(self, filters, decade, quota):
        def fetch(i, page):
            return self.search({**filters[i], 'type': 'master', 'format': 'Album', 'year': f'{decade}-{decade + 9}',
                                'sort': 'have', 'sort_order': 'desc', 'per_page': 50, 'page': page}) or {}

        # Page 1 of each filter tells us how many pages exist, so no call goes to a page past the end.
        first_pages = {i: fetch(i, 1) for i in range(len(filters))}
        pages = [(i, page) for i, data in first_pages.items()
                 for page in range(1, min(PAGES_PER_FILTER, data.get('pagination', {}).get('pages', 0)) + 1)]
        # Alternative has several styles; it still visits only PAGES_PER_FILTER pages, each from a random style.
        pages = random.sample(pages, min(PAGES_PER_FILTER, len(pages)))
        added = 0
        for i, page in pages:
            if added >= quota:
                break
            results = list((first_pages[i] if page == 1 else fetch(i, page)).get('results', []))
            random.shuffle(results)
            for result in results:
                if added >= quota:
                    break
                cover = result.get('cover_image') or ''
                # Discogs serves a spacer.gif placeholder when a master has no image.
                if cover and 'spacer.gif' not in cover and self.add(str(result['id'])):
                    added += 1
        return added

    def add(self, discogs_id):
        album = Album.objects.filter(discogs_id=discogs_id).first()
        if album is None:
            album = self.import_album(discogs_id)
        if album is None or album.in_crate_pool or not album.cover_url:
            return False
        album.in_crate_pool = True
        album.save(update_fields=['in_crate_pool'])
        return True

    def import_album(self, discogs_id):
        # get_album_details hides a 429 as None, so a miss gets one retry after the window clears.
        for attempt in range(2):
            self.wait_for_budget(MAX_CALLS_PER_IMPORT)
            album = import_album_from_discogs(discogs_id)
            if album is not None:
                return album
            if attempt == 0:
                time.sleep(60)
        self.stdout.write(f'    skipped {discogs_id}: Discogs import failed')
        return None

    def search(self, params):
        key = tuple(sorted(params.items()))
        if key not in self.pages:
            self.pages[key] = self.fetch_search(params)
        return self.pages[key]

    def fetch_search(self, params):
        for _ in range(3):
            self.wait_for_budget(1)
            try:
                return self.discogs._make_request('database/search', params)
            except requests.exceptions.HTTPError as e:
                if e.response is not None and e.response.status_code == 404:
                    return None
                if e.response is None or e.response.status_code != 429:
                    raise
                time.sleep(60)
        raise CommandError('Discogs kept rate-limiting searches. Re-run to resume.')

    def wait_for_budget(self, calls):
        while discogs_calls_recent() + calls > DISCOGS_CALLS_PER_MINUTE:
            time.sleep(1)
