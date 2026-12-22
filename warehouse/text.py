import re
import unicodedata

ALBUM_FORMATS = ('EP', 'Album', 'LP')
NOT_ALBUMS = {'Single', 'Maxi-Single', 'Compilation'}


def album_format(descriptions):
    if descriptions & NOT_ALBUMS:
        return None
    return next((f for f in ALBUM_FORMATS if f in descriptions), None)


def clean(s):
    s = re.sub(r'\s*\(\d+\)\s*$', '', s)
    s = ''.join(c for c in unicodedata.normalize('NFKD', s.lower()) if not unicodedata.combining(c))
    return ' '.join(s.split())
