"""Enrich the taste profile with genres (MusicBrainz) and similar artists (ListenBrainz).

python -m taste_radio.enrich            build taste_enrichment.json (top 300 artists)
python -m taste_radio.enrich --top 500  use more artists

MusicBrainz allows ~1 request per second and needs 2 per artist, so a first run takes
~2 s per artist (~3 minutes for 100, ~11 for 300); later runs use the 30-day cache.
"""
import json
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

from .musicbrainz import MetadataError, similar, top_tags
from .profile import ENRICHMENT_JSON, PROFILE_JSON, liked_artists
from .util import normalize

N_GENRES = 40
MIN_SIMILAR = 0.05
# Artist-list profiles: + CONSENSUS_BONUS for each extra favorite that strongly links to
# an artist (match >= STRONG_MATCH), up to CONSENSUS_CAP. Weak links don't count: popular
# artists appear far down almost every list, and counting those rewarded popularity.
CONSENSUS_BONUS = 0.1
CONSENSUS_CAP = 0.2
STRONG_MATCH = 0.5


def build(top_n=300):
    if not PROFILE_JSON.exists():
        raise SystemExit("taste_profile.json not found: run python -m taste_radio.profile_builder first")
    data = json.loads(PROFILE_JSON.read_text(encoding="utf-8"))
    profile = data["artists"]
    # a short hand-written list: reward artists that several favorites point to
    consensus = data.get("source", {}).get("type") == "artist_list"
    top = list(profile.items())[:top_n]
    known = {normalize(a) for a in profile} | {normalize(a) for a in data.get("aliases", {})}
    # artists of songs liked on the radio that the profile doesn't have yet
    liked = [(n, w) for n, w in liked_artists().items() if normalize(n) not in known]
    if liked:
        print(f"  + {len(liked)} artists from songs you liked: "
              f"{', '.join(n for n, _ in liked[:8])}{' ...' if len(liked) > 8 else ''}")
        top += liked
        known |= {normalize(n) for n, _ in liked}

    done, failed = [0], []

    def fetch(item):
        name, w = item
        try:
            tags, sims = top_tags(name), similar(name)
        except MetadataError as e:
            failed.append((name, str(e)))
            tags, sims = [], []
        done[0] += 1
        if done[0] % 5 == 0 or done[0] == len(top):
            print(f"\r  Artist lookups: {done[0]}/{len(top)}", end="", flush=True)
        return name, w, tags, sims

    with ThreadPoolExecutor(max_workers=4) as ex:
        results = list(ex.map(fetch, top))
    print()

    genres, sim, artist_tags, links = {}, {}, {}, defaultdict(set)
    for name, w, tags, sims in results:
        artist_tags[name] = tags
        for tag, count in tags:
            genres[tag] = genres.get(tag, 0) + w * count / 100
        for other, match in sims:
            s = w * match
            key = normalize(other)
            if s >= MIN_SIMILAR:
                if match >= STRONG_MATCH:
                    links[key].add(name)
                if s > sim.get(key, (0,))[0]:
                    sim[key] = (round(s, 4), other, name)
    if consensus:
        for key, (s, other, via) in sim.items():
            bonus = min(CONSENSUS_CAP, CONSENSUS_BONUS * max(len(links[key]) - 1, 0))
            sim[key] = (round(min(1.0, s + bonus), 4), other, via)

    top_genres = sorted(genres.items(), key=lambda x: -x[1])[:N_GENRES]
    peak = top_genres[0][1] if top_genres else 1
    data = {
        "built_at": time.strftime("%Y-%m-%d %H:%M"),
        "artists_used": len(top),
        "genres": {t: round(v / peak, 4) for t, v in top_genres},
        "consensus_bonus": CONSENSUS_BONUS if consensus else 0,
        "similar": {v[1]: {"score": v[0], "via": v[2], "strong_links": len(links[k])}
                    for k, v in sorted(sim.items(), key=lambda x: -x[1][0])},
        "artist_tags": artist_tags,
    }
    ENRICHMENT_JSON.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
    return data, known, failed


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    n = int(sys.argv[sys.argv.index("--top") + 1]) if "--top" in sys.argv else 300
    data, known, failed = build(n)
    print(f"\nTop genres (from your top {data['artists_used']} artists):")
    for tag, w in list(data["genres"].items())[:20]:
        print(f"  {w:5.2f}  {tag}")
    new = [(name, v) for name, v in data["similar"].items() if normalize(name) not in known]
    print(f"\nSimilar artists: {len(data['similar'])} total, {len(new)} not in your profile. Top 20 new:")
    for name, v in new[:20]:
        more = f", {v['strong_links']} strong links" if v.get("strong_links", 0) > 1 else ""
        print(f"  {v['score']:5.2f}  {name}  (via {v['via']}{more})")
    if failed:
        print(f"\n{len(failed)} lookups failed, e.g. {failed[0]}")
    print(f"\nSaved {ENRICHMENT_JSON.name}")


if __name__ == "__main__":
    main()
