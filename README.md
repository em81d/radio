# Taste Radio

Basically, this app takes a summary of your music taste (either as a Spotify data export or a list of artists you like), creates a taste profile, and browses several hundred free online radio stations to find and stream currently playing music that fits your tastes. Intended as an alternative to streaming services that cost money, play ads, and/or sell your data. 

## Setup
```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
winget install --id VideoLAN.VLC -e
```

## Spotify export → taste profile
```powershell
.\.venv\Scripts\python.exe export_to_csv.py
.\.venv\Scripts\python.exe -m taste_radio.profile_builder
.\.venv\Scripts\python.exe -m taste_radio.profile_builder --top 100
.\.venv\Scripts\python.exe -m taste_radio.enrich
.\.venv\Scripts\python.exe -m taste_radio.enrich --top 500
```

## Artist list → taste profile (no Spotify export)
```powershell
.\.venv\Scripts\python.exe -m taste_radio.profile_builder --artists artist_list.txt
.\.venv\Scripts\python.exe -m taste_radio.profile_builder --artists artist_list.txt --ranked
.\.venv\Scripts\python.exe -m taste_radio.enrich
.\.venv\Scripts\python.exe -m taste_radio.stations --refresh
```
`artist_list.txt` uses the `seed_artists.txt` format (`Artist`, `Artist | 0.8`, `Artist - Title`);
`A/B` lists two artists. Names are checked against MusicBrainz, and any it can't find are
printed. `--ranked` treats the list as best-first (weights 1.0 down to 0.6). Similar artists
that several listed artists strongly point to get a bonus in `enrich`.

Genres come from MusicBrainz and similar artists from ListenBrainz: free, no account or key.
MusicBrainz allows about 1 request per second, so a first build or enrich takes ~2 s per
artist; results are cached for 30 days.

## Run
```powershell
.\.venv\Scripts\python.exe -m taste_radio.radio
```
Keys: `s` skip · `a` ads · `l` like · `o` station list (type a number + Enter to jump, Esc closes) · `q` quit

Likes and skips are saved in `taste_radio.db` and feed back into the profile right away:
- **Like:** the song counts as "a song you love" (top score), and its artist moves up a step, to at least 0.6. An artist you like that isn't in the profile gets added, and the next `enrich` run finds artists similar to them.
- **Skip:** a small penalty: −0.03 for that song and −0.01 for that artist per skip, capped at −0.15 and −0.10.

## Test
```powershell
.\.venv\Scripts\python.exe -m taste_radio.nowplaying --test
.\.venv\Scripts\python.exe -m taste_radio.explicit --test
.\.venv\Scripts\python.exe -m taste_radio.player
.\.venv\Scripts\python.exe -m taste_radio.player <stream url>
```

## Stations
```powershell
.\.venv\Scripts\python.exe -m taste_radio.stations
.\.venv\Scripts\python.exe -m taste_radio.stations --refresh
.\.venv\Scripts\python.exe -m taste_radio.stations --refresh --no-radio-browser
.\.venv\Scripts\python.exe -m taste_radio.stations --stats
```

## Files to edit
| File | Format |
|---|---|
| `seed_artists.txt` | `Artist` · `Artist \| 0.8` · `Artist - Title` (overrides taste_profile.json when higher) |
| `clean_stations.txt` | station name or stream URL per line |
| `dirty_stations.txt` | station name or stream URL per line |
| `config.toml` | see below |

```toml
[musicbrainz]
contact = "you@example.com"   # email or URL, sent in the User-Agent as MusicBrainz asks
version = "TasteRadio/0.2"

[explicit]
unknown_explicit = "allow"   # or "block"

[radio]
poll_interval = 25
current_poll_interval = 5
min_seconds_per_station = 90
score_threshold = 0.2
pool_size = 60
volume = 80
```

## Logs and data
```powershell
.\.venv\Scripts\python.exe -m taste_radio.history
.\.venv\Scripts\python.exe -m taste_radio.history --all
.\.venv\Scripts\python.exe -m taste_radio.history --cache
Get-Content taste_radio\explicit.log -Tail 30
```

## Reset
```powershell
Remove-Item taste_radio\pool.json            # rebuild station pool on next run
Remove-Item taste_radio\taste_radio.db       # clear play log and explicit cache
```
