from django.contrib.postgres.fields import ArrayField
from django.contrib.postgres.indexes import GinIndex
from django.db import models
from django.db.models.functions import Collate, Left, Now


# Indexes store this expression. Django can't detect a change to the template, so changing it needs a migration that rebuilds them.
class Clean(models.Func):
    template = r"lower(regexp_replace(normalize(translate(%(expressions)s, '‘’', ''''''), NFKD), '[\u0300-\u036f]', '', 'g'))"
    output_field = models.TextField()


def sort_key(field):
    return Collate(Left(Clean(field), 100), 'C')


class Album(models.Model):
    id = models.BigIntegerField(primary_key=True)
    title = models.TextField(null=True)
    year = models.IntegerField(null=True)
    artist_id = models.BigIntegerField(null=True)
    artist_name = models.TextField(null=True)
    main_release_id = models.BigIntegerField(null=True)
    format = models.TextField(null=True)
    genres = ArrayField(models.TextField(), null=True)
    styles = ArrayField(models.TextField(), null=True)
    label = models.TextField(null=True)
    credits = models.JSONField(null=True)
    cover_url = models.TextField(null=True)
    cover_checked_at = models.DateTimeField(null=True)
    updated_at = models.DateTimeField(db_default=Now())
    search_text = models.TextField(null=True)

    class Meta:
        db_table = 'discogs"."album'
        indexes = [
            GinIndex(fields=['search_text'], opclasses=['gin_trgm_ops'], name='album_search_text_trgm'),
            models.Index(fields=['artist_id'], name='album_artist_id'),
            models.Index(sort_key('title'), name='album_title_prefix'),
        ]


class Song(models.Model):
    pk = models.CompositePrimaryKey('album_id', 'position')
    album_id = models.BigIntegerField()
    position = models.TextField()
    title = models.TextField(null=True)
    sort_order = models.IntegerField(null=True)
    duration_seconds = models.IntegerField(null=True)
    artists = models.JSONField(null=True)
    credits = models.JSONField(null=True)

    class Meta:
        db_table = 'discogs"."song'
        indexes = [models.Index(sort_key('title'), name='song_title_prefix')]


class Artist(models.Model):
    id = models.BigIntegerField(primary_key=True)
    name = models.TextField(null=True)
    real_name = models.TextField(null=True)
    profile = models.TextField(null=True)
    name_variations = models.JSONField(null=True)
    members = models.JSONField(null=True)
    urls = models.JSONField(null=True)
    image_url = models.TextField(null=True)
    image_checked_at = models.DateTimeField(null=True)
    updated_at = models.DateTimeField(db_default=Now())
    search_text = models.TextField(null=True)

    class Meta:
        db_table = 'discogs"."artist'
        indexes = [GinIndex(fields=['search_text'], opclasses=['gin_trgm_ops'], name='artist_search_text_trgm')]


class SyncRun(models.Model):
    dump_date = models.DateField(primary_key=True)
    step = models.TextField(null=True)
    last_id = models.BigIntegerField(null=True)
    started_at = models.DateTimeField(null=True)
    finished_at = models.DateTimeField(null=True)

    class Meta:
        db_table = 'discogs"."sync_run'
