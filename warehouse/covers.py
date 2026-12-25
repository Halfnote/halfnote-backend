import requests
from django.conf import settings
from django.db import connections

from music.services import JOB_CALLS_PER_MINUTE, ExternalMusicService, wait_for_discogs_budget

MAX_RESULTS = 10000  # Discogs search stops at page 100 of 100

UNCHECKED = 'cover_checked_at IS NULL AND title IS NOT NULL'
IN_SLICE = (
    'format IS NOT DISTINCT FROM %(format)s AND year IS NOT DISTINCT FROM %(year)s'
    " AND (%(genre)s = ANY(genres) OR %(genre)s IS NULL AND coalesce(genres, '{}') = '{}')"
)


def run(limit=JOB_CALLS_PER_MINUTE):
    discogs = ExternalMusicService()
    groups = _sql(
        f'SELECT DISTINCT format, year, genre FROM discogs.album LEFT JOIN LATERAL unnest(genres) genre ON true '
        f'WHERE {UNCHECKED} ORDER BY 1, 2, 3'
    )
    for i, (format, year, genre) in enumerate(groups, start=1):
        print(f'covers: group {i}/{len(groups)} {format} {year} {genre}', flush=True)
        _cover(discogs, {'format': format, 'year': year, 'genre': genre}, limit)


def _cover(discogs, s, limit):
    params = {'type': 'master', **{k: v for k, v in s.items() if v}, 'per_page': 100}
    page, pages = 1, 1
    while page <= pages:
        wait_for_discogs_budget(1, limit=limit)
        try:
            data = discogs._make_request('database/search', {**params, 'page': page})
        except requests.HTTPError as e:
            if e.response is None or e.response.status_code != 404:
                raise
            break
        _save(data['results'])
        pages = min(data['pagination']['pages'], MAX_RESULTS // 100)
        page += 1
    _sql(f'UPDATE discogs.album SET cover_checked_at = now() WHERE {UNCHECKED} AND {IN_SLICE}', s)


def _save(results):
    _sql(
        'UPDATE discogs.album a SET cover_url = r.url, cover_checked_at = now() '
        'FROM unnest(%(ids)s::bigint[], %(urls)s::text[]) r(id, url) WHERE a.id = r.id',
        {'ids': [r['id'] for r in results],
         'urls': [None if 'spacer.gif' in (r.get('cover_image') or 'spacer.gif') else r['cover_image'] for r in results]},
    )


def _sql(sql, params=None):
    with connections[settings.WAREHOUSE_DB].cursor() as c:
        c.execute(sql, params)
        return c.fetchall() if c.description else None
