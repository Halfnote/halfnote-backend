import django.contrib.postgres.indexes
import django.db.models.functions.comparison
import django.db.models.functions.text
import warehouse.models
from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


def drop_index(name):
    sql = f'DROP INDEX CONCURRENTLY IF EXISTS discogs.{name}'
    return migrations.RunSQL(sql, sql)


def straighten_apostrophes(table):
    return migrations.RunSQL(
        f"UPDATE discogs.{table} SET search_text = translate(search_text, '‘’', '''''') WHERE search_text ~ '[‘’]'",
        migrations.RunSQL.noop)


class Migration(migrations.Migration):

    atomic = False

    dependencies = [
        ('warehouse', '0001_initial'),
    ]

    operations = [
        migrations.RunSQL('SET statement_timeout = 0', 'SET statement_timeout = 0'),
        straighten_apostrophes('album'),
        straighten_apostrophes('artist'),
        drop_index('album_title_prefix'),
        AddIndexConcurrently(
            model_name='album',
            index=models.Index(django.db.models.functions.comparison.Collate(django.db.models.functions.text.Left(warehouse.models.Clean('title'), 100), 'C'), name='album_title_prefix'),
        ),
        drop_index('song_title_trgm'),
        AddIndexConcurrently(
            model_name='song',
            index=django.contrib.postgres.indexes.GinIndex(django.contrib.postgres.indexes.OpClass(warehouse.models.Clean('title'), name='gin_trgm_ops'), name='song_title_trgm'),
        ),
        drop_index('song_title_prefix'),
        AddIndexConcurrently(
            model_name='song',
            index=models.Index(django.db.models.functions.comparison.Collate(django.db.models.functions.text.Left(warehouse.models.Clean('title'), 100), 'C'), name='song_title_prefix'),
        ),
        migrations.RunSQL('ANALYZE discogs.album', migrations.RunSQL.noop),
        migrations.RunSQL('ANALYZE discogs.song', migrations.RunSQL.noop),
        migrations.RunSQL('RESET statement_timeout', 'RESET statement_timeout'),
    ]
