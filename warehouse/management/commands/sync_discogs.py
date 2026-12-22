from django.core.management.base import BaseCommand
from django.utils import timezone

from warehouse import sync


class Command(BaseCommand):
    help = "Load this month's Discogs dump into the discogs schema, resuming where the last run stopped."

    def handle(self, *args, **options):
        sync.run(timezone.now().date().replace(day=1))
