from django.db import migrations


# The backfill moved to 0030_drop_album_tracklist, which no longer needs app code that has since changed.
class Migration(migrations.Migration):

    dependencies = [
        ('music', '0023_song'),
    ]

    operations = []
