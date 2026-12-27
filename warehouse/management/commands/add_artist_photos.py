from django.core.management.base import BaseCommand
from django.utils import timezone

from music.models import Artist as AppArtist
from music.services import JOB_CALLS_PER_MINUTE, DiscogsUnavailable, ExternalMusicService, wait_for_discogs_budget
from warehouse.models import Artist
from warehouse.store import upsert_artists

LOG_EVERY = 1000
MAX_FAILURES_IN_A_ROW = 5


class Command(BaseCommand):
    help = "Add photos to catalog artists we haven't checked yet, resuming where the last run stopped."

    def handle(self, *args, **options):
        artist_ids = unchecked_artist_ids()
        failures_in_a_row = 0
        for position, artist_id in enumerate(artist_ids, start=1):
            if position % LOG_EVERY == 1:
                print(f'photos: artist {position:,}/{len(artist_ids):,}', flush=True)
            try:
                photo_url = fetch_photo_url(artist_id)
            except DiscogsUnavailable as error:
                failures_in_a_row += 1
                print(f'photos: artist {artist_id} failed: {error.__cause__}', flush=True)
                if failures_in_a_row == MAX_FAILURES_IN_A_ROW:
                    raise
                continue
            failures_in_a_row = 0
            save_photo_url(artist_id, photo_url)


def unchecked_artist_ids():
    unchecked_ids = Artist.objects.filter(image_checked_at=None, name__isnull=False).order_by('id').values_list('id', flat=True)
    app_artist_ids = set(AppArtist.objects.values_list('discogs_id', flat=True))
    return sorted(unchecked_ids, key=lambda artist_id: str(artist_id) not in app_artist_ids)


def fetch_photo_url(artist_id):
    wait_for_discogs_budget(1, limit=JOB_CALLS_PER_MINUTE)
    details = ExternalMusicService().get_artist_details(artist_id)
    return details['primary_image_url'] or None if details else None


def save_photo_url(artist_id, photo_url):
    if photo_url:
        AppArtist.objects.filter(discogs_id=str(artist_id), primary_image_url='').update(primary_image_url=photo_url)
    upsert_artists([{'id': artist_id, 'image_url': photo_url, 'image_checked_at': timezone.now()}])
