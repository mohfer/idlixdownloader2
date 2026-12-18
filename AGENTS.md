# AGENTS.md

This file provides guidance to coding agents when working with code in this repository.

## Commands

**Setup:**
```bash
uv sync                              # Install dependencies
```

**Run:**
```bash
uv run idlixdownloader2                    # Home TUI: browse sections, pick a title, then seasons/episodes
uv run idlixdownloader2 <video_url>        # URL mode: skip home/search
uv run idlixdownloader2 <video_url> <config_url>         # Manual: skip resolution, use known config URL
uv run idlixdownloader2 <series_url> --season 1 --episode 2
```

**Test:**
```bash
uv run python -m unittest discover -s tests                     # Full suite
uv run python -m unittest discover -s tests -p "test_resolver.py"  # One module
uv run python -m unittest tests.test_downloader.TestLanguageParsing.test_parse_language_english  # Single test
```

No linter/formatter is configured. Dependencies: `requests`, `cfsolve-python` (Linux x86_64 only, for Turnstile), `inquirerpy`, `textual`, `rich`. Python ≥ 3.13. FFmpeg must be on PATH (`ffmpeg -version`). No browser dependency.

## Architecture

`MajorPlayDownloader` in `src/idlixdownloader2/downloader.py` owns the pipeline; `IdlixResolver` in `src/idlixdownloader2/resolver.py` owns playback resolution. CLI is `idlixdownloader2` → `__main__.main()` → `downloader.main()`.

### Pipeline (`download`)

1. **Home** (no-URL mode) — Textual home screen fetches `/api/homepage` once per session (`resolver.homepage_sections`); sidebar of sections + title list. `s` opens search, Enter opens a title, Esc quits. Fetch failure falls back to search-only.
2. **Search** — Textual search screen with 350ms debounce calls `/api/search?q=...`; returns a page URL. Esc returns to home.
3. **Series selection** — `prepare_series_targets` lists seasons via `/api/series/<slug>` and episodes via `/api/series/<slug>/season/<n>`. Season menu: Enter on an unselected season drills into its episode list; Space selects the whole season; Enter on a selected season confirms it (all its episodes); `a` toggles select-all/deselect-all; pending whole-season selections survive drill navigation and merge into the final picks. Episode labels prefix `✔` for already-downloaded episodes. Esc goes back.
4. **Metadata** (`get_video_info`) — scrape page for title (slug fallback). Title/year come from the API resolver (`base_title`, `year` in `ResolvedStream`) or the slug `-YYYY` tail.
5. **Config discovery** — `IdlixResolver.resolve` over HTTP only. A Turnstile `verification` challenge is solved by `turnstile.solve` (injected as `solve_turnstile`); `TurnstileRequired` is fatal only when no solver is available. Manual config URL skips this. The returned claim (with `renewalToken`) is kept for mid-download renewal.
6. **Resume check** — if the episode/movie state file + segments dir exist, prompt continue vs fresh. Legacy flat-layout state is still found (`find_legacy_state`) and reused for quality/subtitle prefs.
7. **Playlist** (`get_config_playlist`) — fetch disguised M3U8 master; `parse_variants` reads `RESOLUTION`, then `NAME="…p"`, then bandwidth as a last-resort tier. Quality is a **tier** (480/720/1080) bucketed from the real height (`tier_of_height`), with `pick_variant` landing on the nearest tier for incomplete ladders; a saved cross-session tier becomes the highlighted default.
8. **Subtitle choice** — interactive, or restored from state by base URL (JWT query stripped). A saved cross-session language becomes the default choice. Labels via `format_subtitle_label` (playlist NAME/LANGUAGE, `/i18n/<code>/`, or generic `Subtitle`).
9. **Subtitle language** — `resolve_subtitle_language` prioritizes the `/i18n/<code>/` path, then the API `language` code, then the display name; `normalize_language` maps to ISO 639-2 (`eng`/`ind`). The mux step tags the track with this code (never a hardcoded language).
10. **Download + mux** (`download_segments` → `download_with_ffmpeg`) — parallel fMP4 segments with per-stage progress (video/audio) including speed + ETA in the TUI, one extra retry pass over failed segments (failure summary if any remain), binary concat, FFmpeg → MKV. A 401/403 segment triggers `_renew_playback`: `refresh-claim` mints a new claim from `renewalToken`, `redeem` gives a fresh 60-minute config token, and the playlist/segment URLs are rebuilt (no gate, no login). Batch downloads reuse the first episode's quality tier/subtitle preference (`preferred_quality`, `preferred_subtitle_language`).
11. **After success** — quality tier and subtitle language are saved to `preferences.json` (`~/.config/idlixdownloader2/`, overridable via `IDLIXDOWNLOADER_CONFIG_DIR`) and reused as defaults next session. Completion rings the terminal bell + optional `plyer` desktop notification.

### HTTP resolver (`resolver.py`)

1. `GET /api/movies/<slug>` or `/api/series/<slug>/season/<s>/episode/<e>` → content id.
2. `GET /api/watch/play-info/<type>/<id>` → `gateToken`, `unlockAt` (server gate, ~15s).
3. `_wait_for_unlock` sleeps until `unlockAt` (max 16s per sleep; never bypasses the gate).
4. `POST /api/watch/session/claim` with `{"gateToken": ...}` → `kind: "pentos"` claim, or `kind: "pending"` + `remainingMs` (retry after waiting).
5. `POST <redeemUrl>` with `{"claim": ..., "mode": "browser"}` → master playlist + subtitle tracks. Redeeming the same claim again returns a fresh 60-minute token.
6. `POST /api/watch/session/refresh-claim` with `{"renewalToken": ...}` → a new claim (no gate, no Turnstile); the player uses it when a claim expires.
7. `play-info`/claim may return `verification`; the injected solver produces a token sent as `verificationToken`, and `TurnstileRequired` is raised only if no solver is wired or it returns no token. `ContentNotFound` on 404s.
8. `POST /api/auth/refresh` (auth.py) slides the 15-minute `access_token` cookie; `play-info`/`redeem`/`refresh-claim` return 401 `"Access token required"` without it.
9. `GET /api/homepage` → sections payload for the home screen; `homepage_sections` flattens it (entries live under `data`: featured wraps titles as `data[i].content` with `contentType` on the wrapper, other sections list titles flat; `items` accepted as fallback shape). Ads, promo modals, `latest_episodes`, and empty sections are dropped.

The master token must be appended to variant and segment URLs; subtitle URLs work without it. The redeem host must be `*.majorplay.net/api/play`.

### Resume / state

- Output layout: `<movie_dir>/<Title> (<year>).mkv` flat for movies (no per-title folder; resume state/segments in sibling `.state/`/`.segments/`); `<series_dir>/<Title> (<year>)/Season <SS>/<Title> - s<S>e<E>.mkv` for series (year from the API detail or the slug `-YYYY` tail; omitted when unknown). Roots default to `./output`, overridden by `IDLIXDOWNLOADER_MOVIE_DIR`/`IDLIXDOWNLOADER_SERIES_DIR`. Single source: `output_paths()`.
- State files: movie → `<movie_dir>/.state/<Title> (<year>).json` (segments in `<movie_dir>/.segments/<Title> (<year>)/`); series episode → `<series_dir>/<Title> (<year>)/Season <SS>/.state/s<S>e<E>.json` (`label`, `quality` tier, `resolution` height, `bandwidth`, `subtitle` dict, timestamp). Segments live in a matching `.segments/s<S>e<E>/` dir. After a successful download `cleanup_completed()` removes the state file and segment dir (and the empty `.state`/`.segments` parents); a failed/cancelled run keeps them for resume.
- Resume matches quality by **tier**, so a different bitrate (or a `NAME=`-only master) still resumes into the same tier; older states without `quality` are migrated once from `resolution`/`bandwidth`. `pick_variant` uses the nearest tier when the saved one is gone.
- Legacy state (`output/<Title>.../download_state.json`, including the previous movie folder layout) is still located via `find_legacy_state`: continuing reuses its quality/subtitle prefs but downloads into the new layout; fresh deletes the legacy state + segments.
- Helpers: `save_state`, `load_state`, `get_language_from_subtitle_url` (`/i18n/<code>/` → display name), `format_subtitle_label`, `sanitize_filename`.
- Resume keeps quality/subtitle prefs; segment download skips existing `.m4s`. Fresh mode deletes segments + state.
- Subtitle rematch ignores JWT query so resume survives token expiry; resolution must still produce a fresh config URL/token for new segment fetches.
- Different qualities ⇒ different segment counts; wrong-quality resume can mix partial segments — prefer Fresh if match is ambiguous.

### MajorPlay obfuscation

Standard HLS, disguised:
- Master playlist as `.json`; fMP4 fragments as `.js`/`.png`/`.jpg`/`.css`/`.svg`/`.html`
- Multi-CDN; JWT on query (~55 min lifetime) must stay on every authenticated URL
- Pre-roll VAST ads are replaced by the API gate; no ad interaction is needed

### Design choices worth preserving

- **HTTP only**: plain `requests` with a Chrome User-Agent resolves the API chain without rendering — the IDLIX edge only needs the UA, not TLS impersonation. No browser path exists. Turnstile tokens come from `cfsolve-python` (native Rust, no browser), solved during the 15s gate wait.
- **Binary concat, not FFmpeg concat demuxer**: `init + frags` is already valid fMP4; faster path.
- **Retry wrapper (`_http_get`)**: playlist/init/subtitle/config fetches retry 3× on connection resets and 5xx; segment downloads retry 3× on top of that, plus one extra retry pass over failed segments before a failure summary.
- **Structured logs**: the downloader emits `(level, message)` events via `_log(level)` (`step|info|ok|warn|error|debug`) — never raw console text. TUI renders colored badges (`format_log_event`), console renders `[OK]`/`[!]`/`[X]` markers (`format_console_event`). `[DEBUG]` lines are buffered but hidden until the `d` toggle. All user-facing text (UI labels, headers, prompts, log messages) is in English.
- **Textual owns the interactive session**: home (homepage API) → search → season/episode drill menus → download dashboard (two-column: info + per-stage progress left, log panel right). Home navigation: ↑↓ within a list, → into the title list, ← back to sections, Enter opens a title. Choice menus (quality, subtitle, resume prompt, download finished, quit/cancel confirmations) are centered `ModalScreen` overlays (`ListModalScreen`/`ConfirmScreen`), never full pages. InquirerPy/Rich are only the non-interactive console fallback.
- **Table headers**: home/search headers sit above a `ListView` (no prefix). Episode/season headers sit above a `SelectionList`, whose rows start after the 4-char toggle button (`▐X▌` + space), so `SelectScreen` pads headers with 4 spaces; `episode_table` also widens the runtime column to fit the `Runtime` header. Rating cells hold the bare value (the header already says `Rating`).
- **Modal overlays stay translucent**: the global `Screen { background: $surface; }` rule also matches `ModalScreen` (type selectors match subclasses), which makes modals opaque and hides the screen underneath. `ConfirmScreen/ListModalScreen/HelpScreen` therefore re-declare `background: $background 60%`, so the previous screen stays visible (dimmed) behind the popup.
- **Focus highlight repaint**: Textual caches the highlighted line style while a `ListView` is unfocused, so `focus()` alone leaves the dim style. `HomeScreen._focus_list` re-sets `index` (`None` → value) after focusing to force the focused highlight; →/← use it.
- **UI contract**: `ui.log_event(level, msg)` (alias `log`), `ui.select_seasons(title, labels, preselected)` → `("confirm", indices) | ("drill", {"index", "selected"}) | ("back", None)`, `ui.select_episodes(title, labels, season)`, `ui.select_subtitle(labels, default)`, `ui.start_progress(label, total, stage)`, `ui.set_info(**fields)`, `ui.notify_done(success)`. `ConsoleUI` and `TextualUI` both implement it, so tests can inject a fake.
- **Cancellation**: `DownloadCancelled` + `cancel_requested` Event checked inside segment fetches; the TUI cancel modal calls `downloader.request_cancel()`. Resume data survives a cancel (skip existing `.m4s` on re-run).
- **Cross-session preferences**: `preferences.json` stores `quality` (tier) + `subtitle` (ISO code or empty) after a successful download and becomes the default/highlighted choice next session; batch mode keeps using `preferred_quality`/`preferred_subtitle_language` within one run.
- **Batch preferences**: the first episode's quality tier and subtitle language are reused for the rest of the batch.

### Layout

- `src/idlixdownloader2/resolver.py` — HTTP API resolver + search + homepage normalization; `base_title`/`year` helpers
- `src/idlixdownloader2/downloader.py` — orchestration, structured logging, output naming, state, preferences, download logic
- `src/idlixdownloader2/tui.py` — Textual app: HomeScreen, SearchScreen, SelectScreen (drill), DownloadScreen dashboard, LogPanel, modals; `ConsoleUI`/`TextualUI` bridge
- `src/idlixdownloader2/__main__.py` — CLI entry
- `tests/test_downloader.py` — unittest (playlist, quality tiers, video info, output paths, state, legacy state, preferences, downloaded markers, language, subtitle labels, token renewal, series selection via FakeUI, log formatting, cancel/retry)
- `tests/test_resolver.py` — resolver chain, wait logic, URL parsing, error mapping, homepage sections, year helpers
- `output/` — downloads (gitignored); per-title dirs hold the year folder, `Season <SS>/.segments/`, `.state/`, final `.mkv`

### Debug

- **HTTP resolution fails**: check whether the API returned `verification` (Turnstile — solver missing, non-Linux-x86_64, or solve failed) or a 404 (bad slug/season/episode).
- **Claim stuck `pending`**: server gate not yet open; the resolver waits automatically. Persistent pending suggests clock skew — retry.
- **HTTP 403 on segments**: JWT expired → re-resolve; do not reuse stale config URLs for long runs.
- **Many segment failures**: 3 retries/segment + one retry pass already; wait and re-run if CDN is flaky.
- **Cancel hangs**: cancel only takes effect at the next segment boundary check; the executor is shut down with `cancel_futures=True` immediately after.
- **Ctrl+C freezes the terminal**: Textual never catches `KeyboardInterrupt`; on Windows SIGINT blows through `asyncio.run` and leaves the terminal in raw mode. `run_app` installs a SIGINT handler that calls `app.exit(0)` (plus a `KeyboardInterrupt` catch in `main`), so Ctrl+C exits cleanly.
- **Homepage empty**: the payload shape may have changed — `homepage_sections` reads `data` (featured wraps titles under `data[i].content`), with `items` as fallback; verify live with `resolver.homepage()`.
- **Preferences not applied**: `preferences.json` lives in `~/.config/idlixdownloader2/` (override via `IDLIXDOWNLOADER_CONFIG_DIR`); the saved tier is always applicable because `pick_variant` falls back to the nearest one.
- **Batch stops with 401 mid-run**: the 15-minute access token expired; `_ensure_login` now refreshes it per episode (`POST /api/auth/refresh`). A stale `auth.json` refresh cookie triggers one login with `replace_existing=True`.
- **Long episode hits 403 segments**: the 60-minute config JWT expired; `download_segments` renews via `refresh-claim` + `redeem` on the first 401/403 and retries the segment with the new URLs.
