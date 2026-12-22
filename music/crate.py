from django.db.models import CharField, Q, Value
from django.db.models.functions import MD5, Cast, Concat

from .models import Album

CRATE_SIZE = 50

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
    # Sorting by a per-(user, day, album) hash gives a shuffle that stays put: dropping one
    # album (the user reviewed it) leaves every other album's position unchanged.
    score = MD5(Concat(Value(f'{user.id}:{day.isoformat()}:'), Cast('id', CharField())))
    return (Album.objects.filter(in_crate_pool=True)
            .exclude(Q(cover_url='') | Q(cover_url__isnull=True))
            .exclude(reviews__user=user)
            .annotate(score=score)
            .order_by('score')[:CRATE_SIZE])
