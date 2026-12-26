import random

from django.db.models import Max, Q

from warehouse import models as warehouse

from .models import Review

CRATE_SIZE = 50
# Shuffling the whole warehouse is slow, so the crate looks up random IDs. Most have no album or no cover.
RANDOM_ID_COUNT = 1000

ALT_STYLES = ['Indie Rock', 'Alternative Rock', 'Post-Punk', 'Shoegaze', 'Dream Pop', 'Lo-Fi', 'Emo', 'Experimental']

# Each slot's share of the pool, and the genre or style filters that fill it.
GENRE_SHARES = {
    'rock': (0.125, [{'genre': 'Rock'}]),
    'alt': (0.125, [{'style': style} for style in ALT_STYLES]),
    'hiphop': (0.125, [{'genre': 'Hip Hop'}]),
    'electronic': (0.125, [{'genre': 'Electronic'}]),
    'pop': (0.125, [{'genre': 'Pop'}]),
    'funksoul': (0.125, [{'genre': 'Funk / Soul'}]),
    'jazz': (0.125, [{'genre': 'Jazz'}]),
    'folk': (0.125, [{'genre': 'Folk, World, & Country'}]),
}

DECADE_SHARES = {1960: 0.10, 1970: 0.10, 1980: 0.10, 1990: 0.10, 2000: 0.15, 2010: 0.22, 2020: 0.23}


def split(total, weights):
    """Whole-number shares of `total` in proportion to `weights`, summing exactly to `total`."""
    scale = total / sum(weights.values())
    raw = {key: weight * scale for key, weight in weights.items()}
    shares = {key: int(value) for key, value in raw.items()}
    by_remainder = sorted(raw, key=lambda key: raw[key] - shares[key], reverse=True)
    for key in by_remainder[:total - sum(shares.values())]:
        shares[key] += 1
    return shares


def crate_albums(user, day):
    """Random warehouse albums. They stay the same all day, and reviewing one leaves the others in place."""
    highest_id = warehouse.Album.objects.aggregate(Max('id'))['id__max'] or 0
    shuffle = random.Random(f'{user.id}:{day.isoformat()}')
    random_ids = shuffle.sample(range(1, highest_id + 1), min(RANDOM_ID_COUNT, highest_id))
    album_by_id = (warehouse.Album.objects
                   .filter(title__isnull=False)
                   .exclude(Q(cover_url='') | Q(cover_url__isnull=True))
                   .in_bulk(random_ids))
    reviewed_ids = set(Review.objects.filter(user=user).values_list('album__discogs_id', flat=True))
    albums = [album_by_id[id] for id in random_ids if id in album_by_id and str(id) not in reviewed_ids]
    return [{
        'discogs_id': str(album.id),
        'title': album.title,
        'artist': album.artist_name or '',
        'year': album.year,
        'cover_url': album.cover_url,
    } for album in albums[:CRATE_SIZE]]
