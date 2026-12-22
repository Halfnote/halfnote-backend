import random
import time
from collections import Counter

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q

from music.crate import DECADE_SHARES, GENRE_SHARES, split
from music.models import Album
from music.services import JOB_CALLS_PER_MINUTE, DiscogsUnavailable, wait_for_discogs_budget
from music.views import import_album_from_discogs
from warehouse import models as warehouse

MAX_CALLS_PER_IMPORT = 1  # artist details, when the artist isn't in the warehouse
# Each round adds this many albums in the full genre mix, so a crash leaves the pool balanced but for one round.
# 80 splits into whole numbers for 8 equal genres; 100 would round the spare half-albums to the same genres every round.
ROUND_SIZE = 80


class Command(BaseCommand):
    help = 'Grow the crate pool to --target albums, weighted by genre and decade. Safe to stop and re-run.'

    def add_arguments(self, parser):
        parser.add_argument('--target', type=int, default=2000)

    def handle(self, *args, target, **options):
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
                    raise CommandError('The warehouse has no more albums for these shares; lower --target')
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
        tags = Q()
        for f in filters:
            tags |= Q(genres__contains=[f['genre']]) if 'genre' in f else Q(styles__contains=[f['style']])
        candidates = (warehouse.Album.objects.filter(tags, title__isnull=False, year__range=(decade, decade + 9))
                      .exclude(cover_url=None).order_by('?').values_list('id', flat=True))
        added = 0
        for album_id in candidates:
            if added >= quota:
                break
            if self.add(str(album_id)):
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
        for attempt in range(2):
            wait_for_discogs_budget(MAX_CALLS_PER_IMPORT, limit=JOB_CALLS_PER_MINUTE)
            try:
                return import_album_from_discogs(discogs_id)
            except DiscogsUnavailable:
                if attempt == 0:
                    time.sleep(60)
        self.stdout.write(f'    skipped {discogs_id}: Discogs import failed')
        return None
