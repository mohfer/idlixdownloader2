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
[![Platform](https://img.shields.io/badge/platform-Linux%20x86__64-fcc624?style=flat-square&logo=linux&logoColor=black)](#requirements)
[![License](https://img.shields.io/badge/license-MIT-blue?style=flat-square)](LICENSE)

[Features](#features) • [Requirements](#requirements) • [Installation](#installation) • [Usage](#usage) • [How it works](#how-it-works) • [Troubleshooting](#troubleshooting)

A fast, browser-free downloader for [IDLIX](https://z3.idlixku.com). Browse the homepage or search, pick seasons and episodes with the keyboard, choose quality and subtitles, and get a ready-to-play MKV.

No URL hunting, no page rendering, and no browser process.

## Features

- **Home screen** — sections from `/api/homepage` in a sidebar (Featured, Trending, Network Originals, ...) with an aligned title table.
- **Arrow navigation** — `↑`/`↓` within a list, `→` into the title list, `←` back to the sections, `Enter` opens a title.
- **Search** — press `s`, type a title, and results appear after a 350 ms debounce.
- **Drill-down selection** — `Space` selects a whole season, `Enter` opens its episode list (or confirms a selected season), `a` toggles select-all/clear-all. Downloaded episodes are marked with `✔`.
- **Download dashboard** — two columns: title/quality/subtitle + per-stage progress (video/audio, speed and ETA) on the left, structured log panel on the right (`d` toggles debug lines).
- **Browser-free** — playback is resolved through IDLIX's HTTP API, not by opening a page.
- **Quality and subtitle pickers** — centered modal menus with bandwidth-aware quality selection and correct ISO 639-2 subtitle tags (`eng`/`ind`).
- **Batch downloads** — quality and subtitle choices are asked once and reused for the rest of the batch.
- **Resume support** — interrupted downloads keep segment progress and saved quality/subtitle preferences; resume matches by bandwidth.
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

> [!IMPORTANT]
> FFmpeg is required for the final mux. The downloader handles the HLS/fMP4 part itself.

> [!WARNING]
> Downloading currently works on **Linux x86_64 only**. IDLIX asks for a Cloudflare Turnstile token before playback, and the no-browser solver (`cfsolve-python`) publishes Linux x86_64 wheels only. On Windows/macOS the app still installs and browses, but the download stops with `TurnstileRequired`.

No browser is required. `plyer` is optional (desktop notification only).

## Installation

```bash
git clone https://github.com/mohfer/idlixdownloader2.git
cd idlixdownloader2
uv sync
```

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
5. Watch the per-stage progress and structured logs; the final MKV is written to `output/`.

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
| `Esc` | Go back, close a modal, or cancel the running download |
| `d` | Show/hide debug log lines |
| `?` | Help overlay with all bindings |
| `q` / `Ctrl+C` | Quit (asks for confirmation while a download is running) |

Going back from the episode list returns to the season list, and back from the season list returns to the home screen.

### URL mode

You can skip the home screen and pass a page URL directly:

```bash
# Movie
uv run idlixdownloader2 "https://z3.idlixku.com/movie/toy-story-5-2026"

# Specific episode
uv run idlixdownloader2 "https://z3.idlixku.com/series/oh-my-guard-2026/season/1/episode/1"
```

For a parent series URL, the TUI opens the season/episode pickers. Skip the menus with explicit flags:

```bash
uv run idlixdownloader2 "https://z3.idlixku.com/series/oh-my-guard-2026" --season 1 --episode 2
```

### Manual config URL

If you already have a MajorPlay config URL, pass it as the second argument to skip API resolution:

```bash
uv run idlixdownloader2 "https://z3.idlixku.com/movie/..." "https://e2e.majorplay.net/.../config.json?t=JWT_TOKEN"
```

### Account login (1080p)

Anonymous playback is capped at 720p and takes the Turnstile challenge. A
logged-in account gets the plan's quality (the free "Regular" plan is 1080p)
and skips the challenge.

```bash
cp .env.example .env    # then fill in IDLIX_IDENTIFIER and IDLIX_PASSWORD
```

The `.env` file is gitignored. Real environment variables override it. The
login session is cached in `~/.config/idlixdownloader2/auth.json` and reused
until the server rejects it, so the account's device limit is not consumed on
every run. If the limit is already full, the login uses the same
"replace existing session" option as the website.

If login fails, the downloader logs the reason and continues anonymously
(720p).


### Output layout

```text
output/Toy Story 5 (2026)/Toy Story 5 (2026).mkv
output/Berlin (2023)/Season 01/Berlin - s01e01.mkv
```

The release year comes from the API detail or the slug's `-YYYY` suffix and is omitted when unknown.

### Resume an interrupted download

Re-run the same command. If a state file and segments exist, the tool offers:

- **Resume** — reuse the saved quality/subtitle and skip completed segments.
- **Start fresh** — delete old segments and start over.

Resume matches quality by **bandwidth**, so it still works when MajorPlay omits `RESOLUTION=` and only reports kbps. After a successful download the `.state`/`.segments` files are removed automatically, so the next run starts clean.

Preferences (quality + subtitle) are stored in `~/.config/idlixdownloader2/preferences.json`; override the location with `IDLIXDOWNLOADER_CONFIG_DIR`.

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

IDLIX's player resolves a stream in four HTTP calls:

1. `GET /api/movies/<slug>` or `/api/series/<slug>/season/<s>/episode/<e>` — content id
2. `GET /api/watch/play-info/<type>/<id>` — gate token and unlock time
3. Wait for the server-side gate (~15 seconds)
4. `POST /api/watch/session/claim` — exchange the gate token for a playback claim
5. `POST <redeemUrl>` — get the MajorPlay master playlist and subtitle tracks

> [!NOTE]
> The ~15 second gate is enforced by the server. Claiming earlier returns `kind: "pending"` with `remainingMs`; the resolver waits and retries automatically.

> [!NOTE]
> When `play-info` returns a Turnstile `verification` object, the token is solved locally with [`cfsolve-python`](https://github.com/iqbalmh18/cfsolve-python) (no browser) while the gate counts down, then sent as `verificationToken` to the claim call. `cfsolve-python` only publishes Linux x86_64 wheels, so this step is what limits downloads to Linux today.

### Download and mux

1. Parse the disguised M3U8 master playlist.
2. Pick a video variant by bandwidth, plus the audio track and subtitles.
3. Download the init segment and all fMP4 fragments in parallel (5 workers, 3 attempts per segment, then one extra retry pass over failures).
4. Concatenate `init + fragments` into a complete MP4.
5. Mux video, audio, and subtitle into the final MKV.

The JWT token from the master playlist is appended to variant and segment URLs. Subtitle URLs work without it.

### State files

| Layout | State file | Segments |
| --- | --- | --- |
| Movie | `output/<Title> (<year>)/download_state.json` | `output/<Title> (<year>)/segments/` |
| Episode | `output/<Title> (<year>)/Season <SS>/.state/s<S>e<E>.json` | `.../Season <SS>/.segments/s<S>e<E>/` |

State stores the label, resolution, bandwidth, subtitle info, and a timestamp. Both are removed after a successful download; a failed or cancelled run keeps them for resuming. State from the older flat layout is still detected and its quality/subtitle preferences are reused.

## Project structure

```text
idlixdownloader2/
├── src/idlixdownloader2/
│   ├── __init__.py
│   ├── __main__.py        # CLI entry point
│   ├── downloader.py      # pipeline, logging, state, resume, FFmpeg mux
│   ├── resolver.py        # homepage, search, HTTP API resolver
│   ├── turnstile.py       # no-browser Turnstile solver (cfsolve-python)
│   └── tui.py             # Textual app/screens, modals, console fallback
├── tests/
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
- Try a shorter query (at least 2 characters).
- If the API is unavailable, use URL mode as a workaround.

**Resolution fails**

- Transient API/CDN failures are retried automatically; run again first.
- A `TurnstileRequired` error means the API wants verification and `cfsolve-python` is missing or failed. It is installed automatically on Linux x86_64 only.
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
