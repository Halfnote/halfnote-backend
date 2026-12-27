import io
import time
from urllib.parse import quote

import requests
import urllib3
from django.conf import settings
from django.db import connections, transaction
from django.utils import timezone

from warehouse import covers, dump, photos, store
from warehouse.models import Album, Artist, SyncRun

BATCH = 5000
LOG_EVERY = 1_000_000
MAX_WAIT = 15 * 60
RECONNECTS = 5
HEADERS = {'User-Agent': 'HalfnoteApp/1.0'}
STEPS = ['releases', 'masters', 'artists', 'covers', 'photos']


def fetch(name):
    url = 'https://data.discogs.com/?download=' + quote(f'data/{name[8:12]}/{name}', safe='')
    for attempt in range(2):
        response = requests.get(url, headers=HEADERS, stream=True, timeout=60)
        if response.status_code != 429 or attempt:
            break
        wait = response.headers.get('Retry-After', '')
        time.sleep(min(int(wait) if wait.isdigit() else MAX_WAIT, MAX_WAIT))
    # data.discogs.com rate-limits per IP, and Render shares outbound IPs; tomorrow's cron resumes from the saved batch.
    if response.status_code in (404, 429):
        print(f'{name}: HTTP {response.status_code}, retrying on the next run', flush=True)
        return None
    response.raise_for_status()
    return Download(url, response)


class Download(io.RawIOBase):
    def __init__(self, url, response):
        self.url, self.response, self.pos = url, response, 0

    def readable(self):
        return True

    def readinto(self, buffer):
        for attempt in range(RECONNECTS + 1):
            try:
                if self.response is None:
                    self.response = requests.get(self.url, headers={**HEADERS, 'Range': f'bytes={self.pos}-'},
                                                 stream=True, timeout=60)
                    if self.response.status_code != 206:
                        raise requests.HTTPError(f'HTTP {self.response.status_code}')
                n = self.response.raw.readinto(buffer)
            except (urllib3.exceptions.HTTPError, requests.RequestException) as e:
                if attempt == RECONNECTS:
                    raise
                print(f'download dropped at byte {self.pos} ({e}), reconnecting', flush=True)
                self.response = None
                time.sleep(30)
                continue
            self.pos += n
            return n

    def close(self):
        if self.response is not None:
            self.response.close()
        super().close()


def run(month):
    state = SyncRun.objects.filter(dump_date=month).first()
    if state and not remaining_steps(state):
        print(f'{month:%Y-%m} already finished', flush=True)
        return
    prefix = f'discogs_{month:%Y%m%d}_'
    checksum = fetch(prefix + 'CHECKSUM.txt')
    if checksum is None:
        return
    checksum.close()
    state = state or SyncRun.objects.create(dump_date=month, step=STEPS[0], last_id=0, started_at=timezone.now())

    for step in remaining_steps(state):
        if state.step != step:
            state.step, state.last_id, state.finished_at = step, 0, None
            _close_idle_connection()
            state.save()
        print(f'{step}: starting after id {state.last_id}', flush=True)
        if step == 'covers':
            covers.run()
        elif step == 'photos':
            photos.run()
        else:
            stream = fetch(prefix + f'{step}.xml.gz')
            if stream is None:
                return
            with stream:
                _load(state, stream)
    state.finished_at = timezone.now()
    state.save()
    print(f'{month:%Y-%m} finished', flush=True)


def remaining_steps(state):
    step_position = STEPS.index(state.step)
    return STEPS[step_position + 1:] if state.finished_at else STEPS[step_position:]


def _missing_rows(step, stream):
    if step == 'releases':
        yield from _missing_releases(stream)
        return
    if step == 'masters':
        missing_ids, parse = _ids(Album.objects.filter(title=None)), dump.master
    else:
        missing_ids, parse = _missing_artist_ids(), dump.artist
    for el in _records(step, stream):
        row = parse(el)
        if row['id'] in missing_ids:
            yield row['id'], row


def _missing_releases(stream):
    saved_album_ids = _ids(Album.objects.exclude(main_release_id=None))
    for el in _records('releases', stream):
        release = dump.release(el)
        if release is None:
            continue
        album, _ = release
        if album['id'] not in saved_album_ids:
            yield album['main_release_id'], release


def _records(step, stream):
    for count, el in enumerate(dump.records(stream), start=1):
        if count % LOG_EVERY == 0:
            print(f'{step}: read {count:,} records', flush=True)
        yield el


def _missing_artist_ids():
    credited_artist_ids = _ids(Album.objects.exclude(artist_id=None), 'artist_id')
    return credited_artist_ids - _ids(Artist.objects.exclude(name=None))


def _ids(rows, column='id'):
    return set(rows.values_list(column, flat=True))


def _write(step, batch):
    if step == 'releases':
        store.upsert_albums([album for album, _ in batch])
        store.upsert_songs({album['id']: songs for album, songs in batch})
    elif step == 'masters':
        store.upsert_albums(batch)
    else:
        store.upsert_artists(batch)


def _load(state, stream):
    batch = []
    for id, row in _missing_rows(state.step, stream):
        if id <= state.last_id:
            continue
        batch.append(row)
        if len(batch) >= BATCH:
            _save(state, batch, id)
            batch = []
    if batch:
        _save(state, batch, id)


def _close_idle_connection():
    # Hours can pass between saves while a file is read, long enough for the network to drop the connection.
    connection = connections[settings.WAREHOUSE_DB]
    if not connection.in_atomic_block:
        connection.close()


def _save(state, batch, last_id):
    _close_idle_connection()
    with transaction.atomic(using=settings.WAREHOUSE_DB), connections[settings.WAREHOUSE_DB].cursor() as c:
        c.execute("SET LOCAL statement_timeout = '15min'")
        _write(state.step, batch)
        state.last_id = last_id
        state.save()
    print(f'{state.step}: saved {len(batch)} rows, last id {last_id}', flush=True)
