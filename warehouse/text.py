import re
import unicodedata

ALBUM_FORMATS = ('EP', 'Album', 'LP')
NOT_ALBUMS = {'Single', 'Maxi-Single', 'Compilation'}


def album_format(descriptions):
    if descriptions & NOT_ALBUMS:
        return None
    return next((f for f in ALBUM_FORMATS if f in descriptions), None)


def with_straight_apostrophes(s):
    return re.sub('[‘’]', "'", s)


def clean_like_postgres(s):
    return re.sub('[\u0300-\u036f]', '', unicodedata.normalize('NFKD', with_straight_apostrophes(s)).lower())


def without_marks(s):
    return ''.join(c for c in unicodedata.normalize('NFKD', with_straight_apostrophes(s).lower()) if not unicodedata.combining(c))


def clean(s):
    return ' '.join(without_marks(re.sub(r'\s*\(\d+\)\s*$', '', s)).split())
