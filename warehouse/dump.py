import gzip
import xml.etree.ElementTree as ET

from music.models import duration_seconds
from music.services import ExternalMusicService
from warehouse.text import album_format

clean_name = ExternalMusicService()._clean_artist_name


def records(stream):
    depth = 0
    root = None
    for event, el in ET.iterparse(gzip.open(stream), events=('start', 'end')):
        if event == 'start':
            root = el if root is None else root
            depth += 1
            continue
        depth -= 1
        if depth == 1:
            yield el
            # Clearing the root too drops finished records, so memory stays flat over a 10 GB file.
            root.clear()


def _int(text):
    return int(text) if text else None


def _artist(el):
    return {**{c.tag: c.text or '' for c in el}, 'id': _int(el.findtext('id')), 'name': clean_name(el.findtext('name'))}


def release(el):
    master = el.find('master_id')
    if master is None or master.get('is_main_release') != 'true':
        return None
    format = album_format({d.text for d in el.iterfind('formats/format/descriptions/description')})
    if not format:
        return None
    tracks = [t for t in el.iterfind('tracklist/track')
              if t.findtext('position') or t.findtext('duration') or t.find('sub_tracks') is not None]
    label = el.find('labels/label')
    album = {
        'id': int(master.text),
        'main_release_id': int(el.get('id')),
        'format': format,
        'label': clean_name(label.get('name')) if label is not None else '',
        'credits': [{'name': clean_name(a.findtext('name')), 'role': a.findtext('role') or '', 'id': _int(a.findtext('id'))}
                    for a in el.iterfind('extraartists/artist')],
    }
    songs = [{
        'position': t.findtext('position') or str(number),
        'title': t.findtext('title') or '',
        'sort_order': number,
        'duration_seconds': duration_seconds(t.findtext('duration')),
        'artists': [_artist(a) for a in t.iterfind('artists/artist')],
        'credits': [_artist(a) for a in t.iterfind('extraartists/artist')],
    } for number, t in enumerate(tracks, start=1)]
    return album, songs


def master(el):
    artist = el.find('artists/artist')
    return {
        'id': int(el.get('id')),
        'title': el.findtext('title'),
        'year': _int(el.findtext('year')) or None,
        'artist_id': _int(artist.findtext('id')) if artist is not None else None,
        'artist_name': clean_name(artist.findtext('name')) if artist is not None else None,
        'genres': [g.text for g in el.iterfind('genres/genre')],
        'styles': [s.text for s in el.iterfind('styles/style')],
    }


def artist(el):
    return {
        'id': int(el.findtext('id')),
        'name': el.findtext('name'),
        'real_name': el.findtext('realname'),
        'profile': el.findtext('profile'),
        'name_variations': [n.text for n in el.iterfind('namevariations/name')],
        'members': [{'id': _int(m.get('id')), 'name': clean_name(m.text)} for m in el.iterfind('members/name')],
        'urls': [u.text for u in el.iterfind('urls/url')],
    }
