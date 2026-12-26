from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models
from django.db.models.functions import Collate, Left

from warehouse.models import Clean

DROP_INDEX = 'DROP INDEX CONCURRENTLY IF EXISTS discogs.song_title_prefix'


class Migration(migrations.Migration):

    atomic = False

    dependencies = [
        ('warehouse', '0001_initial'),
    ]

    operations = [
        migrations.RunSQL('SET statement_timeout = 0', 'SET statement_timeout = 0'),
        # An interrupted concurrent build leaves an invalid index with this name, so a retry must drop it first.
        migrations.RunSQL(DROP_INDEX, DROP_INDEX),
        AddIndexConcurrently(
            model_name='song',
            index=models.Index(Collate(Left(Clean('title'), 100), 'C'), name='song_title_prefix'),
        ),
        migrations.RunSQL('ANALYZE discogs.song', migrations.RunSQL.noop),
        migrations.RunSQL('RESET statement_timeout', 'RESET statement_timeout'),
    ]
