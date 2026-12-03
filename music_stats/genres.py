import time

import requests
from spotipy.exceptions import SpotifyException

from . import config
from .spotify_auth import safe_spotify_call

LASTFM_URL = "http://ws.audioscrobbler.com/2.0/"
MAX_LASTFM_TAGS = 5
MIN_LASTFM_TAG_COUNT = 20  # Last.fm tag weights are normalised 0-100

# Tags that describe the listener or the place, not the music.
LASTFM_NOISE = {
    "seen live", "favorites", "favourites", "favorite", "favourite", "awesome", "love", "loved",
    "albums i own", "male vocalists", "female vocalists", "american", "british", "canadian",
    "my music", "good", "best", "spotify", "all", "under 2000 listeners",
}


class SourceError(Exception):
    pass


def _clean(names):
    seen, out = set(), []
    for name in names:
        name = (name or "").strip().lower()
        if name and name not in seen:
            seen.add(name)
            out.append(name)
    return out


def fetch_spotify_artist_genres(sp, artist_ids):
    """Returns {artist_id: [genres]} for the given ids. Raises SourceError if Spotify refuses."""
    result = {}
    ids = [a for a in dict.fromkeys(artist_ids) if a]
    try:
        for i in range(0, len(ids), 50):
            data = safe_spotify_call(sp.artists, ids[i:i + 50])
            for artist in data.get("artists") or []:
                if artist:
                    result[artist["id"]] = _clean(artist.get("genres") or [])
    except SpotifyException as e:
        raise SourceError(f"spotify artists lookup failed: {e}") from e
    return result


def _lastfm_call(method, **params):
    params.update({"method": method, "api_key": config.LASTFM_API_KEY, "format": "json", "autocorrect": 1})
    try:
        resp = requests.get(LASTFM_URL, params=params, timeout=10)
        data = resp.json()
    except Exception as e:
        raise SourceError(f"lastfm {method} failed: {e}") from e
    time.sleep(0.25)  # stay well under Last.fm's rate limit
    if "error" in data:
        # 6 = "not found" is a normal outcome, anything else is a real failure
        if data["error"] == 6:
            return {}
        raise SourceError(f"lastfm {method} error {data['error']}: {data.get('message')}")
    return data


def _tags(data, key, exclude):
    tags = (data.get(key) or {}).get("tag") or []
    if isinstance(tags, dict):
        tags = [tags]
    names = [
        t["name"] for t in tags
        if int(t.get("count") or 0) >= MIN_LASTFM_TAG_COUNT
    ]
    return [n for n in _clean(names) if n not in LASTFM_NOISE and n not in exclude][:MAX_LASTFM_TAGS]


def fetch_lastfm_genres(artist, track):
    """Track tags first, falling back to the artist's tags. Raises SourceError on API failure."""
    if not config.LASTFM_API_KEY:
        return []
    exclude = {artist.lower(), track.lower()}
    tags = _tags(_lastfm_call("track.gettoptags", artist=artist, track=track), "toptags", exclude)
    if not tags:
        tags = _tags(_lastfm_call("artist.gettoptags", artist=artist), "toptags", exclude)
    return tags


MUSICBRAINZ_URL = "https://musicbrainz.org/ws/2"
_mb_last_call = 0.0
_mb_artist_genres = {}  # mbid -> [genres], per process
_mb_artist_ids = {}  # lowercase artist name -> mbid or None
_deezer_album_genres = {}  # album id -> [genres]


def _mb_get(path, **params):
    """MusicBrainz allows ~1 request/second; retries when it reports being busy."""
    global _mb_last_call
    for attempt in range(3):
        wait = 1.1 - (time.time() - _mb_last_call)
        if wait > 0:
            time.sleep(wait)
        _mb_last_call = time.time()
        try:
            resp = requests.get(
                MUSICBRAINZ_URL + path,
                params={**params, "fmt": "json"},
                headers={"User-Agent": config.MUSICBRAINZ_USER_AGENT},
                timeout=15,
            )
        except requests.RequestException as e:
            raise SourceError(f"musicbrainz {path} failed: {e}") from e
        if resp.status_code == 404:
            return {}
        if resp.status_code in (429, 503):
            time.sleep(2 * (attempt + 1))
            continue
        if resp.status_code != 200:
            raise SourceError(f"musicbrainz {path} returned {resp.status_code}")
        return resp.json()
    raise SourceError(f"musicbrainz {path} is busy")


def _mb_artist_from_isrc(isrc):
    data = _mb_get(f"/isrc/{isrc}", inc="artist-credits")
    for rec in data.get("recordings") or []:
        credits = rec.get("artist-credit") or []
        if credits and credits[0].get("artist", {}).get("id"):
            return credits[0]["artist"]["id"]
    return None


def _mb_artist_from_name(name):
    key = name.lower()
    if key not in _mb_artist_ids:
        data = _mb_get("/artist", query=f'artist:"{name}"', limit=3)
        _mb_artist_ids[key] = next(
            (a["id"] for a in data.get("artists") or []
             if a.get("name", "").lower() == key and int(a.get("score") or 0) >= 90),
            None,
        )
    return _mb_artist_ids[key]


def _mb_genres_for(mbid):
    if mbid not in _mb_artist_genres:
        data = _mb_get(f"/artist/{mbid}", inc="genres")
        ranked = sorted(data.get("genres") or [], key=lambda g: g.get("count", 0), reverse=True)
        _mb_artist_genres[mbid] = _clean(g["name"] for g in ranked)
    return _mb_artist_genres[mbid]


def fetch_musicbrainz_genres(artist, isrc):
    """All MusicBrainz genres of the recording's artist (ISRC match first, else exact artist name)."""
    isrc_mbid = _mb_artist_from_isrc(isrc) if isrc else None
    result = _mb_genres_for(isrc_mbid) if isrc_mbid else []
    if not result:
        name_mbid = _mb_artist_from_name(artist)
        if name_mbid and name_mbid != isrc_mbid:
            result = _mb_genres_for(name_mbid)
    return result


def _deezer_get(path):
    try:
        data = requests.get(f"https://api.deezer.com{path}", timeout=10).json()
    except Exception as e:
        raise SourceError(f"deezer {path} failed: {e}") from e
    err = data.get("error")
    if err:
        if err.get("code") == 800:  # no data
            return {}
        raise SourceError(f"deezer {path} error: {err}")
    return data


def fetch_deezer_genres(isrc):
    """Deezer only exposes genres per album, so this is coarse (e.g. Pop, Rock, Dance)."""
    if not isrc:
        return []
    album_id = (_deezer_get(f"/track/isrc:{isrc}").get("album") or {}).get("id")
    if not album_id:
        return []
    if album_id not in _deezer_album_genres:
        data = _deezer_get(f"/album/{album_id}")
        _deezer_album_genres[album_id] = _clean(g["name"] for g in (data.get("genres") or {}).get("data") or [])
    return _deezer_album_genres[album_id]
