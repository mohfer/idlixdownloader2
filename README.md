<div align="center">

# idlixdownloader2

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/logo-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/logo-light.png">
  <img alt="idlixdownloader2" src="docs/logo-dark.png" width="560">
</picture>

*Browse, pick, and download IDLIX titles from the terminal — no browser.*

[![Python](https://img.shields.io/badge/Python-3.13%2B-3776ab?style=flat-square&logo=python&logoColor=white)](https://python.org)
[![uv](https://img.shields.io/badge/uv-package%20manager-de5fe9?style=flat-square)](https://docs.astral.sh/uv/)
[![FFmpeg](https://img.shields.io/badge/FFmpeg-required-007808?style=flat-square&logo=ffmpeg&logoColor=white)](https://ffmpeg.org)
[![Platform](https://img.shields.io/badge/tested%20on-Linux%20x86__64-fcc624?style=flat-square&logo=linux&logoColor=black)](#requirements)
[![License](https://img.shields.io/badge/license-MIT-blue?style=flat-square)](LICENSE)

[Features](#features) • [Requirements](#requirements) • [Installation](#installation) • [Login](#login) • [Usage](#usage) • [How it works](#how-it-works) • [Troubleshooting](#troubleshooting)

A fast, browser-free downloader for [IDLIX](https://z4.idlixku.com). Browse the homepage or search, pick seasons and episodes with the keyboard, choose quality and subtitles, and get a ready-to-play MKV.

No URL hunting, no page rendering, and no browser process.

</div>

## Features

- **Home screen** — sections from `/api/homepage` in a sidebar (Featured, Trending, Network Originals, ...) with an aligned title table.
- **Arrow navigation** — `↑`/`↓` within a list, `→` into the title list, `←` back to the sections, `Enter` opens a title.
- **Search** — press `s`, type a title, and results appear after a 350 ms debounce.
- **Drill-down selection** — `Space` selects a whole season, `Enter` opens its episode list (or confirms a selected season), `a` toggles select-all/clear-all. Downloaded episodes are marked with `✔`.
- **Download dashboard** — two columns: title/quality/subtitle + per-stage progress (video/audio, speed and ETA) on the left, structured log panel on the right (`d` toggles debug lines).
- **Browser-free** — playback is resolved through IDLIX's HTTP API, not by opening a page.
- **Account login (optional)** — credentials from `.env`; skips the Turnstile challenge and serves your plan's quality instead of the anonymous 720p cap.
- **Quality and subtitle pickers** — centered modal menus with resolution-tier quality (480/720/1080) and correct ISO 639-2 subtitle tags (`eng`/`ind`).
- **Batch downloads** — quality and subtitle choices are asked once and reused for the rest of the batch.
- **Resume support** — interrupted downloads keep segment progress and saved quality/subtitle preferences; resume matches by resolution tier, not bitrate.
- **Long downloads keep going** — an expired playback token is renewed in place (no re-login, no new ad gate), so a multi-hour series run finishes.
- **Cross-session preferences** — after a successful download the chosen quality and subtitle language become the defaults next time.
- **Cancellation** — `Esc` on the download screen stops at the next segment boundary; re-run later to resume.
- **Parallel fetching** — five segment workers with automatic retries, one extra retry pass, and a failure summary if segments remain.
- **Clean output** — fMP4 fragments are assembled by binary concat and muxed to a single MKV; `.state`/`.segments` resume files are removed after success.
- **Completion feedback** — terminal bell plus an optional desktop notification when `plyer` is installed.
- **English UI** throughout.

## Requirements

- **Python 3.13+**
- **[uv](https://docs.astral.sh/uv/)**
- **FFmpeg** available on `PATH` — verify with `ffmpeg -version`
- **An IDLIX account (optional)** — set `IDLIX_IDENTIFIER` and `IDLIX_PASSWORD` in `.env` for 1080p and to skip Turnstile (see [Login](#login))

> [!IMPORTANT]
> FFmpeg is required for the final mux. The downloader handles the HLS/fMP4 part itself.

> [!WARNING]
> **Anonymous downloads work on Linux x86_64 only.** IDLIX asks for a Cloudflare Turnstile token before anonymous playback, and the no-browser solver (`cfsolve-python`) publishes Linux x86_64 wheels only. On Windows/macOS the app still installs and browses, but an anonymous download stops with `TurnstileRequired`. Logging in skips the challenge on any platform and lifts the anonymous 720p cap to your plan's quality.

No browser is required. `plyer` is optional (desktop notification only).

## Installation

```bash
git clone https://github.com/mohfer/idlixdownloader2.git
cd idlixdownloader2
uv sync
```

## Login

Login is optional. Each run logs in only when `IDLIX_IDENTIFIER` and
`IDLIX_PASSWORD` are set. Without credentials the downloader stays anonymous:
on Linux x86_64 the Turnstile challenge is solved by the bundled no-browser
solver and playback is capped at 720p. A logged-in session skips the challenge
and is served the account plan's quality (the free "Regular" plan is 1080p).

```bash
cp .env.example .env    # then fill in IDLIX_IDENTIFIER and IDLIX_PASSWORD
```

The `.env` file is gitignored and read from the current directory (override
with `IDLIXDOWNLOADER_ENV_FILE`). Real environment variables override it. The
login session is cached in `~/.config/idlixdownloader2/auth.json` (override
with `IDLIXDOWNLOADER_AUTH_FILE`) and reused until the server rejects it, so
the account's device limit is not consumed on every run. If the limit is
already full, the login uses the same "replace existing session" option as the
website.

If login fails, the downloader logs the API's reason and continues anonymously,
so on Linux x86_64 the download still runs at 720p. Fix the credentials and
re-run for the plan's quality. Passing a MajorPlay config URL as the second
argument skips API resolution, so that mode needs no login.

## Usage

### Browse and download

```bash
uv run idlixdownloader2
```

Then:

1. The home screen lists sections from IDLIX. Use `↑`/`↓` to pick a section; `→` moves into the title list.
2. Press `Enter` to open the highlighted title. Press `s` at any time to search instead.
3. For a series, `Space` selects a whole season, `Enter` opens its episode list (or confirms a selected season), and `a` toggles select-all/clear-all. Pending whole-season picks survive drilling into another season.
4. Pick quality and subtitle in the modal menus.
5. Watch the per-stage progress and structured logs; the final MKV is written to the output directories (see [Output layout](#output-layout)).

All prompts stay inside the TUI. There is no switch back to plain terminal output during an interactive session.

### Keyboard controls

| Key | Action |
| --- | --- |
| `↑` / `↓` | Move within the current list |
| `→` | Move from the sections list into the title list |
| `←` | Move back from the title list to the sections |
| `Space` | Toggle a season/episode |
| `a` | Select all / clear all |
| `Enter` | Open a title, drill into a season, or confirm a selection |
| `s` | Open search (`Esc` returns to the home screen) |
| `Esc` | Go back, close a modal, or cancel the running download (quits on the home screen) |
| `d` | Show/hide debug log lines |
| `?` | Help overlay with all bindings |
| `q` / `Ctrl+C` | Quit (asks for confirmation) |

Going back from the episode list returns to the season list, and back from the season list returns to the home screen.

### URL mode

You can skip the home screen and pass a page URL directly:

```bash
# Movie
uv run idlixdownloader2 "https://z4.idlixku.com/movie/toy-story-5-2026"

# Specific episode
uv run idlixdownloader2 "https://z4.idlixku.com/series/oh-my-guard-2026/season/1/episode/1"
```

For a parent series URL, the TUI opens the season/episode pickers. Skip the menus with explicit flags:

```bash
uv run idlixdownloader2 "https://z4.idlixku.com/series/oh-my-guard-2026" --season 1 --episode 2
```

### Manual config URL

If you already have a MajorPlay config URL, pass it as the second argument to skip API resolution:

```bash
uv run idlixdownloader2 "https://z4.idlixku.com/movie/..." "https://e2e.majorplay.net/.../config.json?t=JWT_TOKEN"
```

### Output layout

```text
output/Toy Story 5 (2026).mkv
output/Berlin (2023)/Season 01/Berlin - s01e01.mkv
```

Movies are written flat (no per-title folder). Override the roots with
`IDLIXDOWNLOADER_MOVIE_DIR` / `IDLIXDOWNLOADER_SERIES_DIR` (see
`.env.example`), e.g. `/opt/data/Movie` and `/opt/data/TV Series`; relative
paths resolve against the working directory.

The release year comes from the API detail or the slug's `-YYYY` suffix and is omitted when unknown.

### Resume an interrupted download

Re-run the same command. If a state file exists, the tool offers:

- **Resume** — reuse the saved quality/subtitle and skip completed segments.
- **Start fresh** — delete old segments and start over.

Resume matches quality by **resolution tier**. Masters name heights inconsistently (`RESOLUTION=`, `NAME="720p"`, or neither), so heights are bucketed into 480/720/1080 and the nearest tier is used when the saved one is missing; bitrate is only a last-resort label. After a successful download the `.state`/`.segments` files are removed automatically, so the next run starts clean.

Preferences (quality + subtitle) are stored in `~/.config/idlixdownloader2/preferences.json`; override the location with `IDLIXDOWNLOADER_CONFIG_DIR`.

Tokens are refreshed in place: the 15-minute access token is renewed per episode, and a 60-minute config token that expires mid-download is replaced through the claim's renewal token (`refresh-claim` → `redeem`) — no gate and no new login.

## How it works

### Home and search

The home screen calls:

```text
GET /api/homepage
```

Sections (Featured, Trending, ...) are flattened from the `data` key; the featured carousel wraps each title under `data[i].content`. Ads, promo modals, and episode-only sections are dropped.

The search screen calls:

```text
GET /api/search?q=<query>
```

Results include `contentType` and `slug`. Selecting a result builds `/movie/<slug>` or `/series/<slug>` and continues to the pickers.

### Playback resolution

IDLIX's player resolves a stream in these HTTP calls (login only when configured):

1. `POST /api/auth/login` — only when credentials are configured; the session is cached (see [Login](#login))
2. `GET /api/movies/<slug>` or `/api/series/<slug>/season/<s>/episode/<e>` — content id
3. `GET /api/watch/play-info/<type>/<id>` — gate token and unlock time
4. Wait for the server-side gate (~15 seconds)
5. `POST /api/watch/session/claim` — exchange the gate token for a playback claim
6. `POST <redeemUrl>` — get the MajorPlay master playlist and subtitle tracks

> [!NOTE]
> The ~15 second gate is enforced by the server. Claiming earlier returns `kind: "pending"` with `remainingMs`; the resolver waits and retries automatically.

> [!NOTE]
> A logged-in session skips the Turnstile `verification` object that anonymous `play-info` responses carry. Without credentials the resolver solves it with the bundled no-browser solver ([`cfsolve-python`](https://github.com/iqbalmh18/cfsolve-python)) while the gate counts down, then sends the token as `verificationToken`. `cfsolve-python` only publishes Linux x86_64 wheels, so this is what limits anonymous downloads to Linux today.

### Download and mux

1. Parse the disguised M3U8 master playlist.
2. Pick a video variant by resolution tier (480/720/1080), plus the audio track and subtitles.
3. Download the init segment and all fMP4 fragments in parallel (5 workers, 3 attempts per segment, then one extra retry pass over failures).
4. Concatenate `init + fragments` into a complete MP4.
5. Mux video, audio, and subtitle into the final MKV.

The JWT token from the master playlist is appended to variant and segment URLs. Subtitle URLs work without it. The token lives 60 minutes; when a segment returns 401/403 mid-download, the resolver mints a new claim with `POST /watch/session/refresh-claim` and redeems it for a fresh token, then retries the segment.

### State files

| Layout | State file | Segments |
| --- | --- | --- |
| Movie | `<movie_dir>/.state/<Title> (<year>).json` | `<movie_dir>/.segments/<Title> (<year>)/` |
| Episode | `output/<Title> (<year>)/Season <SS>/.state/s<S>e<E>.json` | `.../Season <SS>/.segments/s<S>e<E>/` |

State stores the label, quality tier, resolution, bandwidth, subtitle info, and a timestamp. Both are removed after a successful download; a failed or cancelled run keeps them for resuming. State from older layouts (movie per-title folders, the original flat layout) is still detected and its quality/subtitle preferences are reused.

## Project structure

```text
idlixdownloader2/
├── src/idlixdownloader2/
│   ├── __init__.py
│   ├── __main__.py        # CLI entry point
│   ├── auth.py            # account login + cached session cookies
│   ├── config.py          # .env loader
│   ├── downloader.py      # pipeline, logging, state, resume, FFmpeg mux
│   ├── resolver.py        # homepage, search, HTTP API resolver
│   ├── turnstile.py       # no-browser Turnstile solver (cfsolve-python)
│   └── tui.py             # Textual app/screens, modals, console fallback
├── tests/
│   ├── test_config.py
│   ├── test_downloader.py
│   └── test_resolver.py
├── output/                # downloads (gitignored)
├── pyproject.toml
└── uv.lock
```

## Troubleshooting

**Home screen shows nothing**

- The homepage payload may have changed shape; the flattener expects entries under `data`.
- Press `s` to fall back to search.

**Search shows no results**

- Wait for the debounce to finish, or check your connection.
- Use at least 2 characters; 1-character queries are ignored.
- If the API is unavailable, use URL mode as a workaround.

**Resolution fails**

- Transient API/CDN failures are retried automatically; run again first.
- A `TurnstileRequired` error means the API wants anonymous verification and the solver is missing or failed. It is installed automatically on Linux x86_64 only; set `IDLIX_IDENTIFIER` and `IDLIX_PASSWORD` in `.env` to skip the challenge on any platform.
- Check that the title still exists on IDLIX.

**Claim stays `pending`**

- The gate is server-enforced. The resolver waits automatically.
- Persistent `pending` usually means clock skew; retry, or sync your system time.

**Connection reset while downloading**

- Connection resets and HTTP 5xx responses are retried (3 attempts), plus one extra pass over failed segments.
- Re-run the command; completed segments are skipped.

**Segments fail repeatedly**

- Check your connection and retry.
- If the CDN is flaky, wait a few minutes.
- A fresh resolution gets a new JWT when the old one expires.

**Subtitle track has the wrong language label**

- The MKV track is tagged from the selected subtitle (`eng` or `ind`), not hardcoded.
- For files downloaded by an older version, remux without re-downloading:

```bash
ffmpeg -i old.mkv -map 0 -c copy \
  -metadata:s:s:0 language=eng \
  -metadata:s:s:0 title=English \
  -y fixed.mkv
```

**FFmpeg not found**

- Install FFmpeg and add its `bin` directory to `PATH`.
- Verify with `ffmpeg -version`.

**Resume picked a different quality**

- Different qualities have different segment counts; that is normal.
- If the saved quality is unavailable or ambiguous, choose **Start fresh**.

**Ctrl+C left the terminal in a weird state**

- `Ctrl+C` is handled by the app and exits cleanly, restoring the terminal.
- If a shell still looks odd after an error, run `reset` (Unix) or open a new terminal tab.
