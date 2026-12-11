"""Taste profile: artist and track weights.

load_profile() reads taste_profile.json (built by profile_builder.py) and merges
seed_artists.txt on top as manual overrides. Without the JSON, the seed file alone is used.
Likes and skips from the radio (taste_radio.db) are applied on top of either.
"""
import json
import re
from collections import Counter

from . import db
from .config import ROOT, SEED_ARTISTS_FILE
from .util import clean_title, drop_feat, normalize, primary_artist, split_title

PROFILE_JSON = ROOT / "taste_profile.json"
ENRICHMENT_JSON = ROOT / "taste_enrichment.json"

# Likes: the song becomes "a song you love"; the artist rises a step, to at least the floor.
LIKE_TRACK = 1.0
LIKE_ARTIST_FLOOR = 0.6
LIKE_ARTIST_STEP = 0.05
# Skips: a small score penalty, much smaller than a like, capped so skips never bury anything.
SKIP_SONG, SKIP_SONG_CAP = 0.03, 0.15        # per skip of this exact song
SKIP_ARTIST, SKIP_ARTIST_CAP = 0.01, 0.10    # per skip of any song by this artist


class Profile:
    def __init__(self, artists=None, tracks=None, source="", genres=None, similar=None):
        self.artists = artists or {}   # normalized artist -> (weight 0-1, display name)
        self.tracks = tracks or {}     # (normalized artist, normalized title) -> weight
        self.genres = genres or {}     # cleaned MusicBrainz tag -> weight 0-1
        self.similar = similar or {}   # normalized artist -> (score 0-1, display name, via)
        self.source = source
        self.skipped_songs = Counter()     # (normalized artist, normalized title) -> skips
        self.skipped_artists = Counter()   # normalized artist -> skips
        self.liked_songs = set()           # (normalized artist, normalized title)

    def add_like(self, artist, title):
        """A liked song gets the top track weight; its artist moves up a step."""
        a, t = self._song_key(artist, title)
        if not a or not t or (a, t) in self.liked_songs:   # liking a song twice counts once
            return
        self.liked_songs.add((a, t))
        self.tracks[(a, t)] = max(self.tracks.get((a, t), 0), LIKE_TRACK)
        weight, name = self.artist_weight(artist)
        if name:
            # update every spelling of this artist (aliases share the display name)
            keys = [k for k, v in self.artists.items() if v[1] == name]
        else:
            keys, name = [a], drop_feat(artist)
        new = min(1.0, max(weight + LIKE_ARTIST_STEP, LIKE_ARTIST_FLOOR))
        for k in keys:
            self.artists[k] = (new, name)

    def add_skip(self, artist, title):
        a, t = self._song_key(artist, title)
        if a and t:
            self.skipped_songs[(a, t)] += 1
            self.skipped_artists[a] += 1

    def skip_penalty(self, artist, title):
        """Small score reduction for songs and artists you've skipped (0 if never)."""
        a, t = self._song_key(artist, title)
        return (min(SKIP_SONG_CAP, SKIP_SONG * self.skipped_songs[(a, t)]) +
                min(SKIP_ARTIST_CAP, SKIP_ARTIST * self.skipped_artists[a]))

    def apply_feedback(self):
        """Replay every like and skip saved by the radio, oldest first."""
        for event, artist, title in db.feedback():
            if event == "like":
                self.add_like(artist, title)
            else:
                self.add_skip(artist, title)
        if self.liked_songs or self.skipped_songs:
            self.source += " + your likes/skips"
        return self

    def similarity(self, artist):
        """(score, via favorite) for the best-matching similar artist, or (0, None)."""
        best = (0.0, None)
        for name in self._credited(artist):
            if name in self.similar and self.similar[name][0] > best[0]:
                best = (self.similar[name][0], self.similar[name][2])
        return best

    def tag_overlap(self, tags):
        """(0-1 overlap between an artist's [(tag, count)] and your genres, top shared tag)."""
        total = sum(c for _, c in tags)
        if not total or not self.genres:
            return 0.0, None
        hits = [(c * self.genres[t], t) for t, c in tags if t in self.genres]
        if not hits:
            return 0.0, None
        return min(1.0, sum(h for h, _ in hits) / total), max(hits)[1]

    def _credited(self, artist):
        """Every artist credited in a stream's artist field, normalized."""
        parts = re.split(r"\s*(?:,|&|\band\b|\bx\b|/|\bwith\b|\bvs\.?|\bfeat\.?|\bft\.?|"
                         r"\bfeaturing)\s*", artist or "", flags=re.I)
        names = [normalize(artist)] + [normalize(p) for p in parts]
        return [n for n in dict.fromkeys(names) if n]

    def artist_weight(self, artist):
        """(weight, display name) of the best-matching profile artist, or (0, None)."""
        best = (0.0, None)
        for name in self._credited(artist):
            if name in self.artists and self.artists[name][0] > best[0]:
                best = self.artists[name]
        return best

    def track_bonus(self, artist, title):
        """Weight if this exact song is in the profile, else 0."""
        t = normalize(clean_title(title))
        for name in self._credited(artist):
            for key in (name, self._canon(name)):     # "Lumineers" also finds "The Lumineers"
                if (key, t) in self.tracks:
                    return self.tracks[(key, t)]
        return 0.0

    def _canon(self, key):
        """A normalized artist, mapped to its profile name's spelling if it has one."""
        return normalize(self.artists[key][1]) if key in self.artists else key

    def _song_key(self, artist, title):
        return self._canon(normalize(artist)), normalize(clean_title(title))

    def __len__(self):
        return len(self.artists)


def parse_seed_lines(path):
    """[(artist, title or None, weight or None)] in file order.

    Format: 'Artist', 'Artist | 0.8', 'Artist - Title'; '#' starts a comment line.
    weight is None when the line doesn't give one.
    """
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, _, w = line.partition("|")
        try:
            weight = max(0.0, min(1.0, float(w))) if w.strip() else None
        except ValueError:
            weight = None
        name = name.strip()
        a, t = split_title(name)
        out.append((a, t, weight) if a else (name, None, weight))
    return out


def load_seed(path=SEED_ARTISTS_FILE):
    artists, tracks = {}, {}
    if not path.exists():
        return Profile(source="none")
    for a, t, weight in parse_seed_lines(path):
        weight = 1.0 if weight is None else weight
        if t:
            tracks[(normalize(a), normalize(clean_title(t)))] = weight
            key = primary_artist(a)
            artists[key] = max(artists.get(key, (0, a)), (weight, a))
        else:
            artists[normalize(a)] = (weight, a)
    return Profile(artists, tracks, source="seed_artists.txt")


def load_profile():
    """taste_profile.json if built, with seed_artists.txt merged in as overrides."""
    seed = load_seed()
    if not PROFILE_JSON.exists():
        return seed.apply_feedback()
    data = json.loads(PROFILE_JSON.read_text(encoding="utf-8"))
    artists = {normalize(a): (w, a) for a, w in data.get("artists", {}).items()}
    # alternate spellings stations use, e.g. "Lumineers" for "The Lumineers"
    for alias, canonical in data.get("aliases", {}).items():
        key, target = normalize(alias), normalize(canonical)
        if key and key not in artists and target in artists:
            artists[key] = artists[target]
    tracks = {}
    for t in data.get("tracks", []):
        key = (normalize(t["artist"]), normalize(clean_title(t["title"])))
        tracks[key] = max(tracks.get(key, 0), t["weight"])
    # seed entries win when they're higher (a way to boost what the export under-counts)
    for k, v in seed.artists.items():
        if v[0] > artists.get(k, (0, None))[0]:
            artists[k] = v
    for k, w in seed.tracks.items():
        tracks[k] = max(tracks.get(k, 0), w)
    source = "taste_profile.json" + (" + seed_artists.txt" if len(seed) else "")
    genres, similar = {}, {}
    if ENRICHMENT_JSON.exists():
        enr = json.loads(ENRICHMENT_JSON.read_text(encoding="utf-8"))
        genres = enr.get("genres", {})
        similar = {normalize(name): (v["score"], name, v["via"])
                   for name, v in enr.get("similar", {}).items()}
        source += " + MusicBrainz"
    return Profile(artists, tracks, source=source, genres=genres,
                   similar=similar).apply_feedback()


def liked_artists():
    """{display name: weight} for artists of songs you've liked, so enrich can include them."""
    p = Profile()
    p.apply_feedback()
    return {name: w for w, name in p.artists.values()}
