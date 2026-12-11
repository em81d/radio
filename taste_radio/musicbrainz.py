"""Artist lookups from MusicBrainz (names, genres) and ListenBrainz (similar artists).

Both are free and need no account or key. MusicBrainz allows about 1 request per second
and asks for a User-Agent with a contact (config.toml: contact = "..."). Results are
cached in SQLite for 30 days.
"""
import itertools
import json
import queue
import re
import threading
import time

import requests

from . import db
from .config import user_agent
from .util import normalize

MB_API = "https://musicbrainz.org/ws/2"
LB_SIMILAR = "https://labs.api.listenbrainz.org/similar-artists/json"
LB_ALGORITHM = ("session_based_days_7500_session_300_contribution_5_threshold_10"
                "_limit_100_filter_True_skip_30")
MAX_AGE = 30 * 24 * 3600
MIN_SCORE = 90                 # MusicBrainz search score needed to accept a match
GAPS = {"mb": 1.1, "lb": 0.5}  # seconds between requests, per service

_JUNK = {
    "seen live", "favorites", "favourites", "favorite", "favourite", "my favorite",
    "albums i own", "love", "loved", "awesome", "beautiful", "amazing", "cool", "good",
    "all", "spotify", "under 2000 listeners", "male vocalists", "female vocalists",
    "male vocalist", "female vocalist", "vocalists", "check out", "to listen", "best",
    "american", "british", "uk", "usa", "us", "english", "canadian", "australian", "irish",
    "scottish", "welsh", "swedish", "norwegian", "danish", "german", "dutch", "new zealand",
    "icelandic", "finnish", "belgian", "music", "band", "bands", "artist", "musician",
}
_YEAR = re.compile(r"^(19|20)\d\d$")
_ALIASES = {"hiphop": "hip hop", "r and b": "rnb", "r&b": "rnb", "rhythm and blues": "rnb",
            "electronica": "electronic", "alt rock": "alternative rock", "alt country":
            "alternative country", "singer songwriters": "singer songwriter"}

_throttle = {k: [threading.Lock(), 0.0] for k in GAPS}


class MetadataError(Exception):
    pass


def clean_tag(tag):
    t = re.sub(r"[-_/‐]+", " ", (tag or "").lower()).strip()
    t = re.sub(r"\s+", " ", t)
    return _ALIASES.get(t, t)


def _keep_tag(tag, artist_key):
    return (tag and tag not in _JUNK and not _YEAR.match(tag)
            and normalize(tag) != artist_key and len(tag) <= 40)


def _get(service, url, params):
    """GET JSON, spacing requests per service and retrying when told to slow down."""
    lock_last = _throttle[service]
    for attempt in range(5):
        with lock_last[0]:
            wait = lock_last[1] + GAPS[service] - time.time()
            if wait > 0:
                time.sleep(wait)
            lock_last[1] = time.time()
        try:
            r = requests.get(url, params=params, headers={"User-Agent": user_agent()}, timeout=20)
        except requests.RequestException as e:
            if attempt == 4:
                raise MetadataError(str(e)) from e
            time.sleep(2 * (attempt + 1))
            continue
        if r.status_code in (429, 503):          # rate limited: back off and retry
            time.sleep(2 * (attempt + 1))
            continue
        if r.status_code in (400, 404):
            return None
        if r.status_code != 200:
            raise MetadataError(f"HTTP {r.status_code} from {service}")
        try:
            return r.json()
        except ValueError as e:
            raise MetadataError(f"bad JSON from {service}") from e
    raise MetadataError(f"{service}: gave up after retries")


def _cached(method, artist, fetch):
    key = normalize(artist)
    hit = db.get_lastfm(method, key, MAX_AGE)
    if hit is not None:
        return json.loads(hit)
    result = fetch(key)
    db.put_lastfm(method, key, json.dumps(result))
    return result


def artist_info(artist):
    """{"name", "mbid", "about"} for the best MusicBrainz match, or None if no good match.

    Among equally scored results, an exact name match wins, then the most-tagged artist
    (a rough stand-in for how well known it is).
    """
    def fetch(key):
        phrase = '"' + artist.replace("\\", " ").replace('"', " ").strip() + '"'
        data = _get("mb", f"{MB_API}/artist/", {"query": phrase, "fmt": "json", "limit": 10})
        found = [a for a in (data or {}).get("artists", []) if a.get("score", 0) >= MIN_SCORE]
        if not found:
            return None
        top = max(a["score"] for a in found)
        best = max((a for a in found if a["score"] == top),
                   key=lambda a: (normalize(a["name"]) == key,
                                  sum(t.get("count", 0) for t in a.get("tags", []))))
        return {"name": best["name"], "mbid": best["id"],
                "about": best.get("disambiguation") or ""}
    return _cached("mb_artist", artist, fetch)


def top_tags(artist):
    """[(tag, count 0-100)]: MusicBrainz genres and tags, junk removed, spellings merged."""
    def fetch(key):
        info = artist_info(artist)
        if not info:
            return []
        data = _get("mb", f"{MB_API}/artist/{info['mbid']}", {"inc": "genres+tags", "fmt": "json"})
        votes = {}
        for t in (data or {}).get("genres", []) + (data or {}).get("tags", []):
            name = clean_tag(t.get("name"))
            if _keep_tag(name, key):
                votes[name] = max(votes.get(name, 0), max(int(t.get("count", 0)), 1))
        if not votes:
            return []
        peak = max(votes.values())
        tags = {t: round(100 * v / peak) for t, v in votes.items()}
        return sorted(tags.items(), key=lambda x: -x[1])[:20]
    return [tuple(x) for x in _cached("mb_tags", artist, fetch)]


def similar(artist, limit=100):
    """[(artist name, match 0-1)] from ListenBrainz listening sessions."""
    def fetch(key):
        info = artist_info(artist)
        if not info:
            return []
        data = _get("lb", LB_SIMILAR, {"artist_mbids": info["mbid"], "algorithm": LB_ALGORITHM})
        rows = [a for a in (data or []) if isinstance(a, dict) and a.get("name")][:limit]
        if not rows:
            return []
        peak = max(a.get("score", 0) for a in rows) or 1
        return [(a["name"], round(a.get("score", 0) / peak, 4)) for a in rows]
    return [tuple(x) for x in _cached("lb_similar", artist, fetch)]


def cached_tags(artist):
    """Tags if already cached, else None (never makes a network call)."""
    hit = db.get_lastfm("mb_tags", normalize(artist), MAX_AGE)
    return [tuple(x) for x in json.loads(hit)] if hit is not None else None


class TagLookup:
    """Background tag lookups for artists seen on the radio (non-blocking)."""

    def __init__(self):
        self._q = queue.PriorityQueue()
        self._seq = itertools.count()
        self._queued = set()
        self._lock = threading.Lock()
        threading.Thread(target=self._worker, daemon=True).start()

    def request(self, artist, priority=1):
        key = normalize(artist)
        with self._lock:
            if not key or key in self._queued:
                return
            self._queued.add(key)
        if cached_tags(artist) is None:
            self._q.put((priority, next(self._seq), artist))

    def pending(self):
        return self._q.qsize()

    def _worker(self):
        while True:
            _, _, artist = self._q.get()
            try:
                top_tags(artist)
            except Exception:  # noqa: BLE001 - offline etc.; allow a retry later
                with self._lock:
                    self._queued.discard(normalize(artist))
