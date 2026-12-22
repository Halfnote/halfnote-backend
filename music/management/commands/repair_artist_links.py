import time

import requests
from django.core.management.base import BaseCommand, CommandError

from music.models import Album, Artist
from music.services import JOB_CALLS_PER_MINUTE, DiscogsUnavailable, ExternalMusicService, wait_for_discogs_budget
from music.views import VARIOUS_ARTISTS_ID, get_or_create_artist, is_discogs_id
from warehouse import models as warehouse


class Command(BaseCommand):
    help = "Relink every album to the artist in its Discogs record. Resume a stopped run with --from."

    def add_arguments(self, parser):
        parser.add_argument('--from', dest='start', default='', help='Discogs ID of the album to resume at')

    def handle(self, *args, start, **options):
        self.discogs = ExternalMusicService()
        albums = Album.objects.filter(discogs_id__gte=start).order_by('discogs_id').select_related('artist_rel')
        relinked = skipped = 0
        for checked, album in enumerate(albums, start=1):
            credit = self.credited_artist(album)
            artist = self.artist_for(credit) if credit else None
            if not artist and not (credit and str(credit['id']) == VARIOUS_ARTISTS_ID):
                skipped += 1
                self.stdout.write(f'  skipped {album.discogs_id} {album}')
            elif album.artist_rel != artist:
                self.stdout.write(f'  {album}: {album.artist_rel} -> {artist}')
                album.artist_rel = artist
                album.artist_photo_url = artist.primary_image_url if artist else None
                album.save(update_fields=['artist_rel', 'artist_photo_url'])
                relinked += 1
            if checked % 50 == 0:
                self.stdout.write(f'{checked} checked, resume with --from {album.discogs_id}')
        self.stdout.write(self.style.SUCCESS(f'Relinked {relinked}, skipped {skipped}'))

    def credited_artist(self, album):
        if is_discogs_id(album.discogs_id):
            credit = (warehouse.Artist.objects.filter(id__in=warehouse.Album.objects.filter(
                id=album.discogs_id, title__isnull=False).values('artist_id'), name__isnull=False)
                .values('id', 'name').first())
            if credit:
                return credit
        record = self.fetch(f'masters/{album.discogs_id}', album)
        if record:
            return next(iter(record.get('artists') or []), None)
        record = self.fetch(f'releases/{album.discogs_id}', album) or {}
        credit = next(iter(record.get('artists') or []), None)
        same_name = credit and self.discogs._clean_artist_name(credit['name']) == album.artist
        return credit if same_name else None

    def artist_for(self, credit):
        wait_for_discogs_budget(1, limit=JOB_CALLS_PER_MINUTE)
        try:
            artist = get_or_create_artist(credit['id'])
        except DiscogsUnavailable:
            return None
        if artist and artist.discogs_name != credit['name']:
            Artist.objects.filter(pk=artist.pk).update(discogs_name=credit['name'])
        return artist

    def fetch(self, endpoint, album):
        for _ in range(3):
            wait_for_discogs_budget(1, limit=JOB_CALLS_PER_MINUTE)
            try:
                return self.discogs._make_request(endpoint)
            except requests.exceptions.RequestException as e:
                status = getattr(e.response, 'status_code', None)
                if status == 404:
                    return None
                if status not in (None, 429):
                    raise
                time.sleep(60)
        raise CommandError(f'Discogs kept failing. Resume with --from {album.discogs_id}')
