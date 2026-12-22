from django.db import migrations


def duration_seconds(text):
    parts = str(text or '').split(':')
    if len(parts) not in (2, 3) or not all(p.isdigit() for p in parts):
        return None
    seconds = 0
    for part in parts:
        seconds = seconds * 60 + int(part)
    return seconds


def create_missing_songs(apps, schema_editor):
    Album, Song = apps.get_model('music', 'Album'), apps.get_model('music', 'Song')
    for album in Album.objects.only('id', 'tracklist').iterator():
        Song.objects.bulk_create([
            Song(album=album, position=track.get('position') or str(number), title=track.get('title', ''),
                 sort_order=number, duration_seconds=duration_seconds(track.get('duration')),
                 artists=track.get('artists', []), credits=track.get('extraartists', []))
            for number, track in enumerate(album.tracklist or [], start=1)
        ], ignore_conflicts=True)


class Migration(migrations.Migration):

    dependencies = [
        ('music', '0029_artist_follow_and_discogs_name'),
    ]

    operations = [
        migrations.RunPython(create_missing_songs, migrations.RunPython.noop),
        migrations.RemoveField(model_name='album', name='tracklist'),
    ]
