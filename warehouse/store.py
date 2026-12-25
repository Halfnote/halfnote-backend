from django.conf import settings
from django.db import connections, transaction
from psycopg2.extras import Json, execute_values

from warehouse.text import clean

JSON_COLUMNS = {'credits', 'artists', 'name_variations', 'members', 'urls'}


def upsert_albums(rows):
    _upsert('discogs.album', ['id'], [
        {**r, 'search_text': clean(' '.join(filter(None, [r['title'], r.get('artist_name')])))} if 'title' in r else r
        for r in rows
    ], touch=True)


def upsert_artists(rows):
    _upsert('discogs.artist', ['id'], [
        {**r, 'search_text': clean(r['name'] or '')} if 'name' in r else r for r in rows
    ], touch=True)


def upsert_songs(album_id_to_songs):
    rows = [{'album_id': album_id, **s} for album_id, songs in album_id_to_songs.items() for s in songs]
    with transaction.atomic(using=settings.WAREHOUSE_DB), connections[settings.WAREHOUSE_DB].cursor() as c:
        _upsert('discogs.song', ['album_id', 'position'], rows, touch=False)
        # Dev's login to the shared catalog has no DELETE permission.
        if settings.WAREHOUSE_DB == 'default':
            c.execute(
                'DELETE FROM discogs.song s WHERE s.album_id = ANY(%s) AND NOT EXISTS '
                '(SELECT 1 FROM unnest(%s::bigint[], %s::text[]) k(album_id, position) '
                'WHERE k.album_id = s.album_id AND k.position = s.position)',
                [list(album_id_to_songs), [r['album_id'] for r in rows], [r['position'] for r in rows]],
            )


def _upsert(table, key, rows, touch):
    # Postgres rejects an upsert that hits the same key twice in one statement, and Discogs repeats track positions.
    rows = list({tuple(r[k] for k in key): r for r in rows}.values())
    if not rows:
        return
    cols = list(rows[0])
    fields = [c for c in cols if c not in key]
    updates = [f'{c} = excluded.{c}' for c in fields] + (['updated_at = now()'] if touch else [])
    sql = (
        f'INSERT INTO {table} AS t ({", ".join(cols)}) VALUES %s '
        f'ON CONFLICT ({", ".join(key)}) DO UPDATE SET {", ".join(updates)} '
        f'WHERE ({", ".join("t." + c for c in fields)}) IS DISTINCT FROM ({", ".join("excluded." + c for c in fields)})'
    )
    values = [tuple(Json(r[c]) if c in JSON_COLUMNS and r[c] is not None else r[c] for c in cols) for r in rows]
    with connections[settings.WAREHOUSE_DB].cursor() as c:
        execute_values(c.cursor, sql, values, page_size=len(rows))
