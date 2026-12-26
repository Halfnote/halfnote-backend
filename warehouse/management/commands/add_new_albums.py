from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from music.services import JOB_CALLS_PER_MINUTE, ExternalMusicService, album_details, wait_for_discogs_budget
from warehouse.models import Album
from warehouse.text import album_format

MAX_PAGES_PER_YEAR = 3
CALLS_PER_ALBUM = 2


class Command(BaseCommand):
    help = "Add this year's newest Discogs albums that the catalog doesn't have yet."

    def handle(self, *args, **options):
        found_ids = {album_id for year in years_to_search() for album_id in search_newest_album_ids(year)}
        missing_ids = found_ids - saved_album_ids(found_ids)
        failed_count = 0
        for album_id in sorted(missing_ids):
            try:
                fetch_and_save_album(album_id)
            except Exception as error:
                failed_count += 1
                self.stderr.write(f'album {album_id} failed: {error.__cause__ or error}')

        summary = f'new albums: {len(saved_album_ids(missing_ids))} saved, {failed_count} failed'
        if failed_count:
            raise CommandError(summary)
        self.stdout.write(summary)


def years_to_search():
    today = timezone.now()
    return [today.year, today.year - 1] if today.month == 1 else [today.year]


def search_newest_album_ids(year):
    params = {
        'type': 'master',
        'format': 'Album',
        'year': year,
        'sort': 'date_added',
        'sort_order': 'desc',
        'per_page': 100,
    }
    results = []
    for page in range(1, MAX_PAGES_PER_YEAR + 1):
        wait_for_discogs_budget(1, limit=JOB_CALLS_PER_MINUTE)
        data = ExternalMusicService()._make_request('database/search', {**params, 'page': page})
        results += data['results']
        if page >= data['pagination']['pages']:
            break
    return [result['id'] for result in results if album_format(set(result.get('format', [])))]


def saved_album_ids(album_ids):
    return set(Album.objects.filter(id__in=album_ids, title__isnull=False).values_list('id', flat=True))


def fetch_and_save_album(album_id):
    wait_for_discogs_budget(CALLS_PER_ALBUM, limit=JOB_CALLS_PER_MINUTE)
    if album_details(album_id) is None:
        raise LookupError('Discogs returned no details')
