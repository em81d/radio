"""Taste Radio main loop (console).

Run: .\\.venv\\Scripts\\python.exe -m taste_radio.radio
Keys: s = skip (switch now), a = ads (leave + report the station's title lag),
      l = like, o = open the station list (type a number + Enter to jump), q = quit
"""
import os
import sys
import time

from . import db
from .config import CONFIG
from .explicit import ALLOWED, BLOCKED, ExplicitChecker
from .musicbrainz import TagLookup
from .nowplaying import Poller, is_music
from .player import Player
from .profile import load_profile
from .scorer import Scorer
from .stations import load_pool
from .util import clean_title, normalize, primary_artist, split_title

try:
    import msvcrt
except ImportError:          # not Windows: keys disabled
    msvcrt = None

TICK = 1.0
EXPLICIT_LOOKAHEAD = 5       # top candidates to explicit-check each tick
HOME_LOOKAHEAD = 2           # best fallback stations to keep explicit-checked
HOME_MARGIN = 0.05           # home must beat the current station's average by this much
STARTUP_WAIT = 20            # seconds to wait for a matching song before going home
SAME_START_SECONDS = 30      # same song on two stations: starts this close count as a tie
SKIP_MEMORY_HOURS = 3        # how long a skipped song stays out of Next up
STALE_TITLE_SECONDS = 240    # reported stations: distrust a title showing longer than this


class Radio:
    def __init__(self):
        self.profile = load_profile()
        self.pool = load_pool()
        self.by_url = {s["url"]: s for s in self.pool}
        self.order = {s["url"]: i for i, s in enumerate(self.pool)}
        self.explicit = ExplicitChecker()
        self.tags = TagLookup() if self.profile.genres else None
        self.scorer = Scorer(self.profile, self.explicit, self.tags)
        self.player = Player(volume=CONFIG["volume"])
        self.poller = Poller(self.pool, CONFIG["poll_interval"], CONFIG["current_poll_interval"],
                             on_change=self._song_changed)
        self.avg = {}                 # url -> (mean score, n): picks the "home" station
        self.current = None
        self.cur_title = None
        self.cur_reason = ""
        self.tuned_at = 0.0
        self.scores = {}
        self.message = ""
        self.running = True
        self.started_at = time.time()
        self._last_frame = None       # last screen drawn (minus queue count)
        self.skipped = {}             # song key -> when you skipped it
        self.reported = set(db.ads_reports())  # station names whose title lags into ads
        self.list_urls = None         # station list ([o]): urls in numbered order while open
        self.list_input = ""          # digits typed so far in the station list

    def _song_changed(self, url, title):
        """Poller callback (worker thread): learn how often each station fits your taste."""
        station = self.by_url.get(url)
        if not station or not is_music(title, station["name"]):
            return
        artist, song = split_title(title)
        try:
            score, _ = self.scorer.taste(artist, song)
            db.record_station_song(url, station["name"], score)
        except Exception:  # noqa: BLE001 - stats are best-effort
            pass

    # ---- choosing stations -------------------------------------------------
    def home(self, exclude=None):
        """Best station on average whose current song is playable."""
        ok = [u for u, (_, _, v) in self.scores.items()
              if u != exclude and v == ALLOWED]
        self._expire_skips()
        # avoid stations playing a song you skipped, unless that's all there is
        ok = [u for u in ok if not self._is_skipped(u)] or ok
        ok = [u for u in ok if not self._stale(u)] or ok
        if not ok:
            # nothing confirmed clean: settle for a station on an ad/ID (not a song)
            ok = [u for u, (_, r, v) in self.scores.items()
                  if u != exclude and v is None and self.poller_ok(u)]
        if not ok:
            return None
        return max(ok, key=lambda u: (self.avg.get(u, (0, 0))[0], -self.order[u]))

    def _next_up(self, exclude=None):
        """Playable matches as (score, url, reason), best first, one station per song.

        If several stations play the same song, keep the one where it started most
        recently; starts within SAME_START_SECONDS count as a tie (higher score wins).
        """
        cands = sorted(((s, u, r) for u, (s, r, v) in self.scores.items()
                        if u != exclude and v == ALLOWED and s > 0),
                       key=lambda x: (-x[0], self.order[x[1]]))
        self._expire_skips()
        keep = {}                                  # song key -> (score, url, reason)
        for c in cands:
            key = self._song_key(self.snap[c[1]]["title"])
            if key in self.skipped or self._stale(c[1]):
                continue
            if key not in keep or self._started_later(c[1], keep[key][1]):
                keep[key] = c
        return sorted(keep.values(), key=lambda x: (-x[0], self.order[x[1]]))

    @staticmethod
    def _song_key(title):
        """Same song across stations/versions: (primary artist, cleaned title)."""
        artist, song = split_title(title)
        return primary_artist(artist), normalize(clean_title(song))

    def _expire_skips(self):
        cutoff = time.time() - SKIP_MEMORY_HOURS * 3600
        self.skipped = {k: t for k, t in self.skipped.items() if t >= cutoff}

    def _is_skipped(self, url):
        return self._song_key(self.snap.get(url, {}).get("title")) in self.skipped

    def _stale(self, url):
        """Reported station whose title has been up too long: probably ads by now."""
        if self.by_url[url]["name"] not in self.reported:
            return False
        since = self.snap.get(url, {}).get("changed_at") or self.started_at
        return time.time() - since > STALE_TITLE_SECONDS

    def _started_later(self, a, b):
        """True if station a's song clearly started after station b's (unknown = oldest)."""
        ta, tb = self.snap[a].get("changed_at"), self.snap[b].get("changed_at")
        if ta is None:
            return False
        if tb is None:
            return True
        return ta - tb > SAME_START_SECONDS

    def best(self, exclude=None):
        cands = self._next_up(exclude)
        if cands and cands[0][0] >= CONFIG["score_threshold"]:
            return cands[0][1]
        return None

    def _mean(self, url):
        return self.avg.get(url, (0.0, 0))[0]

    def poller_ok(self, url):
        st = self.snap.get(url, {})
        return st.get("title") is not None and st.get("error") is None

    def tune(self, url, why):
        if url is None:
            self.player.stop()
            self.current, self.cur_title = None, None
            self.message = f"Nothing safe to play right now ({why}); waiting..."
            return
        if url != self.current:
            self.player.play(url)
            self.poller.set_current(url)
            self.poller.poll_now(url)
            self.current = url
            self.tuned_at = time.time()
        self.message = why
        self.cur_title = self.snap.get(url, {}).get("title")
        self._log_play()

    def _log_play(self):
        if not self.current or not is_music(self.cur_title, self.by_url[self.current]["name"]):
            return
        a, t = split_title(self.cur_title)
        s, reason, _ = self.scores.get(self.current, (0, "", None))
        self.cur_reason = reason
        db.log_play(self.by_url[self.current]["name"], a, t, s, reason)
        self.scorer.note_play(a, t)

    # ---- main loop -----------------------------------------------------------
    def tick(self):
        now = time.time()
        self.snap = self.poller.snapshot()

        # Explicit checks: current song first, then the top candidates by taste alone
        cur_state = self.snap.get(self.current, {})
        if self.current and cur_state.get("title"):
            self.explicit.request_check(cur_state["title"], priority=0)
        ranked = []
        for url, st in self.snap.items():
            t = st.get("title")
            if url != self.current and is_music(t, self.by_url[url]["name"]):
                base, _ = self.scorer.taste(*split_title(t))
                if base > 0:
                    ranked.append((base, url, t))
        for _, url, t in sorted(ranked, reverse=True)[:EXPLICIT_LOOKAHEAD]:
            if not self.by_url[url]["plays_clean"]:
                self.explicit.request_check(t, priority=1)
        # Keep a safe fallback ready: check the best "home" stations too
        homes = sorted((u for u, st in self.snap.items()
                        if u != self.current and is_music(st.get("title"), self.by_url[u]["name"])),
                       key=lambda u: (-self.avg.get(u, (0, 0))[0], self.order[u]))
        for u in homes[:HOME_LOOKAHEAD]:
            self.explicit.request_check(self.snap[u]["title"], priority=0 if not self.current else 1)

        self.scores = {url: self.scorer.score(self.by_url[url], st, now)
                       for url, st in self.snap.items() if st.get("title")}
        for url, (s, reason, v) in self.scores.items():
            if reason != "not music":
                m, n = self.avg.get(url, (0.0, 0))
                self.avg[url] = ((m * n + s) / (n + 1), min(n + 1, 200))

        if self.current is None:
            # Give the top candidates' explicit checks a few seconds before settling for home
            target = self.best()
            if target:
                self.tune(target, f"started on a match ({self.scores[target][1]})")
            elif now - self.started_at > STARTUP_WAIT and (target := self.home()):
                self.tune(target, "tuned to the home station")
            else:
                self.message = "Checking songs for explicit lyrics before playing..."
            return

        # Player died: move on
        if self.player.failed():
            self.tune(self.best(self.current) or self.home(self.current),
                      "stream failed; switched")
            return

        new_title = cur_state.get("title")
        verdict = self.scores.get(self.current, (0, "", None))[2]

        # Explicit exception: leave immediately, ignoring the minimum time
        if verdict == BLOCKED:
            self.tune(self.best(self.current) or self.home(self.current),
                      f"left: explicit song ({new_title})")
            return

        if new_title and new_title != self.cur_title:
            self.cur_title = new_title
            if now - self.tuned_at >= CONFIG["min_seconds_per_station"]:
                target = self.best()
                if not target:
                    # nothing good on air: go home only if home is clearly better here
                    h = self.home()
                    if h and self._mean(h) > self._mean(self.current) + HOME_MARGIN:
                        target = h
                if target and target != self.current:
                    s, reason, _ = self.scores[target]
                    self.tune(target, f"song ended; switched ({reason})")
                    return
            self._log_play()

    # ---- station list ([o]) --------------------------------------------------
    def open_list(self):
        """Number every station, best taste score first; the order stays fixed while open."""
        def key(u):
            s = self.scores.get(u)
            return (s is None, -(s[0] if s else 0), self.order[u])
        self.list_urls = sorted(self.by_url, key=key)
        self.list_input = ""

    def close_list(self):
        self.list_urls, self.list_input = None, ""

    def list_key(self, k):
        """Keys while the station list is open: digits, Backspace, Enter, Esc/o."""
        if k.isdigit():
            if len(self.list_input) < len(str(len(self.list_urls))):
                self.list_input += k
        elif k == "\x08":                  # Backspace
            self.list_input = self.list_input[:-1]
        elif k in ("\x1b", "o"):           # Esc
            self.close_list()
        elif k in ("\r", "\n") and self.list_input:
            n = int(self.list_input)
            if not 1 <= n <= len(self.list_urls):
                self.message = f"No station #{n}"
                self.list_input = ""
                return
            self.jump(self.list_urls[n - 1])

    def jump(self, url):
        name = self.by_url[url]["name"]
        verdict = self.scores.get(url, (0, "", None))[2]
        if verdict == BLOCKED:
            # it would leave again on the next tick anyway
            self.message = f"Can't jump to {name}: it's playing an explicit song"
            self.list_input = ""
            return
        self.close_list()
        if url == self.current:
            self.message = f"Already on {name}"
            return
        self.tune(url, f"jumped to {name}")

    def keys(self):
        if not msvcrt:
            return
        while msvcrt.kbhit():
            k = msvcrt.getwch()
            if k in ("\x00", "\xe0"):      # arrow/function keys send a second code: drop it
                msvcrt.getwch()
                continue
            k = k.lower()
            if k == "q":
                self.running = False
            elif self.list_urls is not None:
                self.list_key(k)
            elif k == "o":
                self.open_list()
            elif k == "s" and self.current:
                a, t = split_title(self.cur_title)
                if is_music(self.cur_title, self.by_url[self.current]["name"]):
                    self.skipped[self._song_key(self.cur_title)] = time.time()
                    if a and t:
                        self.profile.add_skip(a, t)   # small lasting penalty (profile.py)
                db.log_play(self.by_url[self.current]["name"], a, t, 0, "skipped", event="skip")
                self.tune(self.best(self.current) or self.home(self.current), "skipped")
            elif k == "a" and self.current:
                # the station's title is stuck on the last song during ads:
                # report the station, but don't hold it against the song
                name = self.by_url[self.current]["name"]
                a, t = split_title(self.cur_title)
                db.log_play(name, a, t, 0, "ads report", event="ads")
                self.reported.add(name)
                self.tune(self.best(self.current) or self.home(self.current),
                          f"left: ads on {name} (station reported)")
            elif k == "l" and self.current and self.cur_title:
                a, t = split_title(self.cur_title)
                db.log_play(self.by_url[self.current]["name"], a, t, 0, "liked", event="like")
                if a and t:
                    self.profile.add_like(a, t)       # now "a song you love" (profile.py)
                self.message = f"Liked: {self.cur_title}"

    def draw(self):
        out = ["\x1b[2J\x1b[H", "TASTE RADIO", "=" * 60]
        if self.current:
            st = self.by_url[self.current]
            s, reason, v = self.scores.get(self.current, (0, "", None))
            out += [f"Station : {st['name']}  [{self.player.state()}]",
                    f"Playing : {self.cur_title or '...'}",
                    f"Why     : {self.cur_reason or reason}",
                    f"Explicit: {v or 'n/a'}"]
        else:
            out.append("Not playing.")
        out += ["", self.message, ""]
        if self.list_urls is not None:
            out += self._draw_list()
        else:
            out.append("Next up:")
            ranked = self._next_up(self.current)[:3]
            for s, u, r in ranked:
                out.append(f"  {s:4.2f}  {self.snap[u]['title'][:45]:45}  {self.by_url[u]['name'][:22]}  ({r})")
            if not ranked:
                out.append("  (no station is playing a profile match right now)")
        live = sum(1 for v in self.snap.values() if v["title"])
        stats = (f"Profile: {len(self.profile)} artists from {self.profile.source}   "
                 f"Stations: {live}/{len(self.pool)} reporting   ")
        if self.list_urls is not None:
            keys = f"Jump to #: {self.list_input}_   [Enter] jump  [Esc/o] close  [q] quit"
        else:
            keys = "Keys: [s] skip  [a] ads  [l] like  [o] stations  [q] quit"
        out += ["", stats, keys]
        # Only print when something changed; the queue count alone doesn't count
        frame = "\n".join(out)
        if frame == self._last_frame:
            return
        self._last_frame = frame
        out[-2] = stats + f"Explicit queue: {self.explicit._q.qsize()}"
        sys.stdout.write("\n".join(out) + "\n")
        sys.stdout.flush()

    def _draw_list(self):
        """Every station with what it's playing: '>' = on now, 'E' = explicit (can't jump)."""
        out = ["All stations (best match first):"]
        width = len(str(len(self.list_urls)))
        for i, u in enumerate(self.list_urls, 1):
            title = self.snap.get(u, {}).get("title")
            s, r, v = self.scores.get(u, (None, "", None))
            mark = ">" if u == self.current else ("E" if v == BLOCKED else " ")
            score = f"{s:4.2f}" if s is not None else "  - "
            out.append(f"{mark}{i:>{width}}. {score}  {(title or '(no info)')[:45]:45}  "
                       f"{self.by_url[u]['name'][:22]:22}  {r[:30]}")
        return out

    def run(self):
        self.poller.start()
        self.snap = {}
        try:
            while self.running:
                self.tick()
                self.keys()
                self.draw()
                time.sleep(TICK)
        except KeyboardInterrupt:
            pass
        finally:
            self.player.stop()
            self.poller.stop()
            print("\nBye.")


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    os.system("")            # enable ANSI escape codes in the Windows console
    radio = Radio()
    if not len(radio.profile):
        print("Note: seed_artists.txt has no artists yet, so the radio will stay on the "
              "home station.\n")
        time.sleep(2)
    radio.run()


if __name__ == "__main__":
    main()
