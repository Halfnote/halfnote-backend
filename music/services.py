import requests
import logging
import time
from typing import List, Dict, Optional, Any
from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import APIException

from music.models import duration_seconds, duration_text
from warehouse import models as warehouse
from warehouse.store import upsert_albums, upsert_artists, upsert_songs
from warehouse.text import album_format

logger = logging.getLogger(__name__)

DISCOGS_CALLS_PER_MINUTE = 55
JOB_CALLS_PER_MINUTE = 40


# Discogs allows 60 calls in any rolling 60 seconds. Counting in 10-second buckets and summing
# the last 7 (60-70 seconds) tracks that window; clock-minute buckets forced a minute of idle
# after every burst and halved throughput.
BUCKET_SECONDS = 10
WINDOW_BUCKETS = 7


def _bucket():
    return int(time.time() // BUCKET_SECONDS)


def record_discogs_call():
    key = f'discogs_calls_{_bucket()}'
    cache.add(key, 0, BUCKET_SECONDS * (WINDOW_BUCKETS + 1))
    try:
        return cache.incr(key) or 0
    except ValueError:
        return 0


def discogs_calls_recent():
    now = _bucket()
    counts = cache.get_many([f'discogs_calls_{now - i}' for i in range(WINDOW_BUCKETS)])
    return sum(counts.values())


def discogs_budget_left():
    record_discogs_call()
    return discogs_calls_recent() <= DISCOGS_CALLS_PER_MINUTE


def wait_for_discogs_budget(calls, limit=DISCOGS_CALLS_PER_MINUTE):
    while discogs_calls_recent() + calls > limit:
        time.sleep(1)


def discogs_headers():
    # Credentials go in a header, never the URL: request errors and logs print the full URL.
    return {
        'User-Agent': 'HalfnoteApp/1.0',
        'Authorization': f'Discogs key={settings.DISCOGS_CONSUMER_KEY}, secret={settings.DISCOGS_CONSUMER_SECRET}',
    }


class DiscogsUnavailable(APIException):
    status_code = 503
    default_detail = {'error': 'Discogs is busy. Try again in a minute.'}


def raise_unless_not_found(error):
    if getattr(error.response, 'status_code', None) != 404:
        raise DiscogsUnavailable from error


class ExternalMusicService:
    def __init__(self):
        self.base_url = settings.DISCOGS_API_URL
        self.user_agent = "HalfnoteApp/1.0 +http://halfnote.com"
        self.last_request_time = 0
        self.min_request_interval = 1.0  # Minimum seconds between requests
    
    def _clean_artist_name(self, artist_name: str) -> str:
        """
        Clean up artist names by removing Discogs disambiguation numbers like (2), (3), etc.
        But keep meaningful parentheses like band names: "Earth, Wind & Fire"
        """
        if not artist_name:
            return artist_name
            
        # Remove disambiguation numbers: (2), (3), (10), etc.
        # This regex matches ( followed by digits followed by )
        import re
        cleaned = re.sub(r'\s*\(\d+\)$', '', artist_name).strip()
        return cleaned if cleaned else artist_name
        
    def _make_request(self, endpoint: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """
        Make a request to the Discogs API
        """
        url = f"{self.base_url}/{endpoint}"
        logger.info(f"Making Discogs API request to: {url}")
        record_discogs_call()

        try:
            response = requests.get(url, params=params, headers=discogs_headers(), timeout=(2, 10))
            response.raise_for_status()
            return response.json()
        except requests.exceptions.RequestException as e:
            logger.error(f"Error making request to Discogs API: {str(e)}")
            raise
    
    def search_discogs(self, query):
        """Search for albums on Discogs"""
        logger.info(f"Searching Discogs for query: {query}")
        
        try:
            params = {
                'type': 'master',  # Just master releases
                'format': 'album', 
                'per_page': 10     
            }
            
            # If query contains " - ", split into artist and title
            if ' - ' in query:
                artist, title = query.split(' - ', 1)
                params['artist'] = artist.strip()
                params['release_title'] = title.strip()
            else:
                params['q'] = query
            
            data = self._make_request("database/search", params)
            if not data:
                return []
                
            formatted_results = []
            for item in data.get('results', []):
                try:
                    # Extract artist from the title if it contains " - "
                    item_artist = item.get('artist', '')
                    if not item_artist and ' - ' in item.get('title', ''):
                        parts = item.get('title', '').split(' - ', 1)
                        item_artist = parts[0].strip()
                    
                    formatted_results.append({
                        'title': item.get('title', '').split(' - ')[-1].strip(),
                        'artist': self._clean_artist_name(item_artist),
                        'year': item.get('year'),
                        'genres': item.get('genre', []),
                        'styles': item.get('style', []),
                        'cover_image': item.get('cover_image', ''),
                        'discogs_id': str(item.get('id'))
                    })
                except Exception as e:
                    logger.error(f"Error processing Discogs result: {str(e)}")
                    continue
            
            return formatted_results
            
        except Exception as e:
            logger.error(f"Discogs API error: {str(e)}")
            return []

    def get_album_details(self, discogs_id):
        """Get detailed information about an album from Discogs"""
        logger.info(f"Fetching album details for Discogs ID: {discogs_id}")

        try:
            # First try to get the master release
            try:
                master_data = self._make_request(f"masters/{discogs_id}")
            except requests.exceptions.HTTPError as e:
                if e.response.status_code != 404:
                    raise
                master_data = None

            if master_data:
                # If we found a master release, get the main release
                main_release_id = master_data.get('main_release')
                if main_release_id:
                    release_data = self._make_request(f"releases/{main_release_id}")
                else:
                    release_data = None
            else:
                # If not found as a master, try the release endpoint
                release_data = self._make_request(f"releases/{discogs_id}")
                master_data = None

            if not release_data and not master_data:
                logger.error(f"Album not found on Discogs: {discogs_id}")
                return None

            # Use release data if available, otherwise use master data
            data = release_data or master_data
            master_or_release = master_data or release_data

            # Get the main artist name
            artist_name = "Unknown Artist"
            artist_id = None
            if master_or_release.get('artists'):
                raw_artist_name = master_or_release['artists'][0].get('name', "Unknown Artist")
                artist_name = self._clean_artist_name(raw_artist_name)
                artist_id = master_or_release['artists'][0].get('id')

            # Get the tracklist with more details
            tracklist = []
            if 'tracklist' in data:
                for track in data['tracklist']:
                    if track.get('type_') != 'heading':  # Skip headings
                        # Clean artist names in tracklist
                        artists = track.get('artists', [])
                        cleaned_artists = []
                        for artist in artists:
                            if isinstance(artist, dict) and 'name' in artist:
                                cleaned_name = self._clean_artist_name(artist['name'])
                                cleaned_artist = artist.copy()
                                cleaned_artist['name'] = cleaned_name
                                cleaned_artists.append(cleaned_artist)
                            elif isinstance(artist, str):
                                cleaned_artists.append(self._clean_artist_name(artist))
                            else:
                                cleaned_artists.append(artist)

                        # Clean extraartists names as well
                        extraartists = track.get('extraartists', [])
                        cleaned_extraartists = []
                        for artist in extraartists:
                            if isinstance(artist, dict) and 'name' in artist:
                                cleaned_name = self._clean_artist_name(artist['name'])
                                cleaned_artist = artist.copy()
                                cleaned_artist['name'] = cleaned_name
                                cleaned_extraartists.append(cleaned_artist)
                            else:
                                cleaned_extraartists.append(artist)

                        tracklist.append({
                            'position': track.get('position', ''),
                            'title': track.get('title', ''),
                            'duration': track.get('duration', ''),
                            'artists': cleaned_artists,
                            'extraartists': cleaned_extraartists
                        })

            # Get credits with cleaned artist names
            credits = []
            if 'extraartists' in data:
                for artist in data['extraartists']:
                    credits.append({
                        'name': self._clean_artist_name(artist.get('name', '')),
                        'role': artist.get('role', ''),
                        'id': artist.get('id', '')
                    })

            album_data = {
                'title': master_or_release.get('title', ''),
                'artist': artist_name,
                'artist_id': artist_id,
                'year': master_or_release.get('year', ''),
                'genres': master_or_release.get('genres', []),
                'styles': master_or_release.get('styles', []),
                'cover_image': '',
                'discogs_id': discogs_id,
                'main_release_id': master_data and master_data.get('main_release'),
                'format': album_format({d for f in data.get('formats', []) for d in f.get('descriptions', [])}),
                'label': self._clean_artist_name(data['labels'][0]['name']) if data.get('labels') else '',
                'tracklist': tracklist,
                'credits': credits
            }

            # Get the cover image
            if 'images' in data and data['images']:
                primary_images = [img for img in data['images'] if img.get('type') == 'primary']
                if primary_images:
                    album_data['cover_image'] = primary_images[0].get('uri', '')
                else:
                    album_data['cover_image'] = data['images'][0].get('uri', '')

            return album_data
        except requests.exceptions.RequestException as e:
            raise_unless_not_found(e)
            return None
        except Exception as e:
            logger.error(f"Error fetching album details from Discogs: {str(e)}")
            return None

    def get_artist_details(self, artist_id: str) -> Optional[Dict[str, Any]]:
        """
        Get detailed information about an artist from Discogs
        """
        logger.info(f"Fetching artist details for Discogs artist ID: {artist_id}")

        try:
            data = self._make_request(f"artists/{artist_id}")

            if not data:
                logger.error(f"Artist not found on Discogs: {artist_id}")
                return None

            # Extract primary image
            primary_image_url = ''
            images_list = data.get('images', [])
            if images_list:
                # Try to get primary image first
                primary_images = [img for img in images_list if img.get('type') == 'primary']
                if primary_images:
                    primary_image_url = primary_images[0].get('uri', '')
                else:
                    # Fallback to first image
                    primary_image_url = images_list[0].get('uri', '')

            # Extract member information
            members_list = []
            if 'members' in data:
                for member in data.get('members', []):
                    members_list.append({
                        'id': member.get('id', ''),
                        'name': self._clean_artist_name(member.get('name', '')),
                        'active': member.get('active', True)
                    })

            artist_data = {
                'discogs_id': str(artist_id),
                'name': self._clean_artist_name(data.get('name', '')),
                'discogs_name': data.get('name', ''),
                'real_name': data.get('realname', ''),
                'profile': data.get('profile', ''),
                'primary_image_url': primary_image_url,
                'images': images_list,
                'name_variations': data.get('namevariations', []),
                'urls': data.get('urls', []),
                'members': members_list,
                'discogs_url': data.get('uri', ''),
                'data_quality': data.get('data_quality', '')
            }

            return artist_data

        except requests.exceptions.RequestException as e:
            raise_unless_not_found(e)
            return None
        except Exception as e:
            logger.error(f"Error fetching artist details from Discogs: {str(e)}")
            return None


def album_details(discogs_id):
    album = warehouse.Album.objects.filter(id=discogs_id, title__isnull=False).first()
    if album is None:
        details = ExternalMusicService().get_album_details(discogs_id)
        # Only masters belong in the warehouse; an ID Discogs resolved as a release could collide with a master ID.
        if details and details.get('main_release_id') and details.get('format'):
            save_album(int(discogs_id), details)
        return details
    if not album.cover_url:
        album.cover_url = fetch_cover(album.id)
    return {
        'title': album.title, 'artist': album.artist_name or '', 'artist_id': album.artist_id, 'year': album.year,
        'genres': album.genres or [], 'styles': album.styles or [], 'cover_image': album.cover_url or '',
        'discogs_id': discogs_id, 'label': album.label or '', 'credits': album.credits or [],
        'tracklist': [{
            'position': s.position, 'title': s.title or '', 'duration': duration_text(s.duration_seconds),
            'artists': s.artists or [], 'extraartists': s.credits or [],
        } for s in warehouse.Song.objects.filter(album_id=album.id).order_by('sort_order')],
    }


@transaction.atomic(using=settings.WAREHOUSE_DB)
def save_album(album_id, details):
    cover = {'cover_url': details['cover_image'], 'cover_checked_at': timezone.now()} if details['cover_image'] else {}
    upsert_albums([{
        'id': album_id, 'title': details['title'], 'year': details['year'] or None, 'artist_id': details['artist_id'],
        'artist_name': details['artist'], 'main_release_id': details['main_release_id'], 'format': details['format'], 'genres': details['genres'],
        'styles': details['styles'], 'label': details['label'], 'credits': details['credits'], **cover,
    }])
    upsert_songs({album_id: [{
        'position': track['position'] or str(number), 'title': track['title'], 'sort_order': number,
        'duration_seconds': duration_seconds(track['duration']), 'artists': track['artists'],
        'credits': track['extraartists'],
    } for number, track in enumerate(details['tracklist'], start=1)]})


def fetch_cover(album_id):
    if not discogs_budget_left():
        return None
    try:
        response = requests.get(f'{settings.DISCOGS_API_URL}/masters/{album_id}', headers=discogs_headers(), timeout=(2, 4))
        response.raise_for_status()
        images = response.json().get('images') or []
    except requests.RequestException as e:
        logger.error(f'Discogs cover fetch failed: {e}')
        return None
    primary = [i for i in images if i.get('type') == 'primary'] or images
    url = primary[0].get('uri') if primary else None
    upsert_albums([{'id': album_id, 'cover_url': url, 'cover_checked_at': timezone.now()}])
    return url


def artist_details(discogs_id):
    artist = warehouse.Artist.objects.filter(id=discogs_id, name__isnull=False).first()
    if artist:
        return {
            'discogs_id': str(artist.id), 'name': ExternalMusicService()._clean_artist_name(artist.name),
            'discogs_name': artist.name, 'real_name': artist.real_name or '', 'profile': artist.profile or '',
            'primary_image_url': artist.image_url or '', 'name_variations': artist.name_variations or [],
            'urls': artist.urls or [], 'members': artist.members or [],
        }
    details = ExternalMusicService().get_artist_details(discogs_id)
    if details:
        upsert_artists([{
            'id': int(discogs_id), 'name': details.get('discogs_name'), 'real_name': details.get('real_name'),
            'profile': details.get('profile'), 'name_variations': details.get('name_variations'),
            'members': details.get('members'), 'urls': details.get('urls'),
            'image_url': details.get('primary_image_url') or None, 'image_checked_at': timezone.now(),
        }])
    return details
