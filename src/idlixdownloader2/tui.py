"""Full-screen Textual TUI plus console fallbacks.

Interactive sessions use one Textual app: a home screen fed by the IDLIX
homepage API, a debounced search, season/episode selection, a two-column
download dashboard (info + per-stage progress on the left, structured log
panel on the right), and help/confirm modals.  Non-interactive sessions
(pipes, tests, CI) fall back to numbered prompts and Rich progress.

Log events are structured ``(level, message)`` pairs — never raw console
text — so each UI renders them appropriately: colored badges in the TUI,
``[OK]``/``[!]``/``[X]`` ASCII markers on the plain console.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import signal
import sys
import time
from contextlib import contextmanager
from typing import Any, Callable
from urllib.parse import quote

from InquirerPy import inquirer
from rich.markup import escape
from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.screen import ModalScreen, Screen
from textual.containers import Horizontal, Vertical
from textual.widgets import (
    Input,
    Label,
    ListItem,
    ListView,
    ProgressBar,
    RichLog,
    SelectionList,
    Static,
)
from textual.widgets.selection_list import Selection

BACK = {"skip": [{"key": "escape"}, {"key": "left"}]}
BACK_AND_ALL = {
    **BACK,
    "toggle-all": [{"key": "a"}],
}

SELECT_INSTRUCTION = "Up/Down select  |  Enter continue  |  Esc back"
CHECKBOX_INSTRUCTION = "Space toggle  |  a select all  |  Enter continue  |  Esc back"

APP_CSS = """
Screen { background: $surface; }
#title { padding: 1 2 0 2; text-style: bold; color: $text; }
#subtitle { padding: 0 2; color: $text-muted; }
#search { margin: 1 2; border: tall $accent; }
#results-box, #choices-box { margin: 0 2; height: 1fr; border: round $warning; padding: 0 1; }
#results, #choices { height: 1fr; border: none; background: transparent; padding: 0; }
.list-header { color: $text-muted; text-style: bold; }
#help { padding: 1 2; color: $text-muted; }
#home-body { height: 1fr; }
#sections-box { width: 36; border: round $accent; padding: 0 1; margin: 0 1 0 2; }
#sections { height: 1fr; border: none; background: transparent; padding: 0; }
#items-box { width: 1fr; border: round $warning; padding: 0 1; margin: 0 2 0 1; }
#items { height: 1fr; border: none; background: transparent; padding: 0; }
#dl-grid { height: 1fr; margin: 0 2; }
#info-panel { width: 46; border: round $accent; padding: 1 2; margin-right: 1; }
#info { color: $text; }
#stages { height: auto; }
.stage-row { height: auto; margin-top: 1; }
.stage-label { color: $text; text-style: bold; }
.stage-bar { margin-top: 0; }
.stage-speed { color: $text-muted; }
#log { width: 1fr; border: round $warning; padding: 0 1; }
#confirm-box { width: 50; max-width: 90%; height: auto; border: round $accent; padding: 1 2; background: $surface; }
#confirm-q { color: $text; text-style: bold; }
#confirm-list { height: auto; max-height: 12; border: none; background: transparent; padding: 0; }
#help-box { width: 64; height: auto; max-height: 80%; border: round $accent; padding: 1 2; background: $surface; }
ConfirmScreen, ListModalScreen, HelpScreen {
    align: center middle;
    /* Override the opaque `Screen` background so the screen underneath
       stays visible (dimmed) behind the popup. */
    background: $background 60%;
}
#list-modal-box { width: 60; max-width: 90%; height: auto; border: round $accent; padding: 1 2; background: $surface; }
#list-modal-q { color: $text; text-style: bold; }
#list-modal-sub { color: $text-muted; }
#list-modal-list { height: auto; max-height: 12; border: none; background: transparent; padding: 0; }
#list-modal-help { color: $text-muted; padding-top: 1; }
"""


# ---------------------------------------------------------------------------
# Structured log rendering
# ---------------------------------------------------------------------------
LEVEL_STYLE = {
    "step": ("bold cyan", "▸"),
    "info": ("", "·"),
    "ok": ("bold green", "✔"),
    "warn": ("bold yellow", "⚠"),
    "error": ("bold red", "✖"),
    "debug": ("dim", "·"),
}


def format_log_event(level: str, message: str) -> Text:
    """Render one log event as a Rich ``Text`` with a colored level badge."""
    style, icon = LEVEL_STYLE.get(level, LEVEL_STYLE["info"])
    lines = str(message).splitlines() or [""]
    text = Text()
    text.append(f"{icon} ", style=style or None)
    text.append(lines[0], style=style if level in ("step", "error") else None)
    for line in lines[1:]:
        text.append("\n  ")
        text.append(line, style=style if level == "error" else None)
    return text


CONSOLE_MARKERS = {
    "ok": "[OK] ",
    "warn": "[!] ",
    "error": "[X] ",
    "debug": "[DEBUG] ",
    "step": "",
    "info": "",
}


def format_console_event(level: str, message: str) -> str:
    """Render one log event as plain console text with ASCII markers."""
    marker = CONSOLE_MARKERS.get(level, "")
    prefix = "\n" if level == "step" else ""
    return f"{prefix}{marker}{message}"


def _format_eta(seconds: float) -> str:
    seconds = max(int(seconds), 0)
    minutes, sec = divmod(seconds, 60)
    if minutes >= 60:
        hours, minutes = divmod(minutes, 60)
        return f"{hours}:{minutes:02d}:{sec:02d}"
    return f"{minutes:02d}:{sec:02d}"


def desktop_notify(title: str, message: str):
    """Best-effort desktop notification; silently ignored when unavailable."""
    try:
        from plyer import notification

        notification.notify(title=title, message=message, timeout=5)
    except Exception:
        pass


def item_parts(item: dict[str, Any]) -> tuple[str, str, str, str]:
    """Split a home/search result into ``(title, kind, year, rating)`` cells."""
    kind = "Series" if item.get("contentType") in ("tv_series", "series") else "Movie"
    year = (item.get("releaseDate") or item.get("firstAirDate") or "")[:4]
    rating = str(item.get("voteAverage") or "")
    title = item.get("title") or item.get("originalTitle") or "?"
    return title, kind, year, rating


def format_item_label(
    parts: tuple[str, str, str, str], widths: tuple[int, int, int] | None = None
) -> str:
    """Join label cells with ``|``; with ``widths`` the columns are padded.

    ``widths`` is ``(title, kind, year)``; when given, every cell is padded
    so rows line up as columns.
    """
    title, kind, year, rating = parts
    if widths:
        title = title.ljust(widths[0])
        kind = kind.ljust(widths[1])
        if year:
            year = year.rjust(widths[2])
    cells = [title, kind]
    if year:
        cells.append(year)
    if rating:
        cells.append(rating)
    return "  |  ".join(cells)


def aligned_item_labels(items: list[dict[str, Any]]) -> list[str]:
    """Labels for a list of home items with per-list column alignment."""
    return item_table(items)[1]


def item_table(items: list[dict[str, Any]]) -> tuple[str | None, list[str]]:
    """Aligned labels plus a header row for home/search items.

    Returns ``(header, labels)``; both share the same column widths, so
    the header lines up with the data rows.  Header cells are the
    English column names: Title, Type, Year, Rating.
    """
    parts_list = [item_parts(item) for item in items]
    if not parts_list:
        return None, []
    widths = (
        max(len(p[0]) for p in parts_list),
        max(len(p[1]) for p in parts_list),
        max((len(p[2]) for p in parts_list), default=0),
    )
    labels = [format_item_label(parts, widths) for parts in parts_list]
    header = format_item_label(("Title", "Type", "Year", "Rating"), widths)
    return header, labels


def episode_table(
    episodes: list[dict[str, Any]], downloaded: set[int] | None = None
) -> tuple[str | None, list[str]]:
    """Aligned labels plus a header row for one season's episode list.

    Columns: check mark (✔ for already-downloaded), episode code, episode
    name, runtime.  Returns ``(header, labels)`` with shared widths.
    """
    downloaded = set(downloaded or [])
    rows = []
    for e in episodes:
        number = e.get("episodeNumber")
        if number is None:
            continue
        name = e.get("name") or f"Episode {number}"
        runtime = e.get("runtime")
        rows.append((
            "✔" if number in downloaded else " ",
            f"E{number:02d}",
            str(name),
            f"{runtime} min" if runtime else "",
        ))
    if not rows:
        return None, []
    code_w = max(len(r[1]) for r in rows)
    name_w = max(len(r[2]) for r in rows)
    runtime_w = max((len(r[3]) for r in rows), default=0)
    if runtime_w:
        # The header cell ("Runtime") must fit in the same column.
        runtime_w = max(runtime_w, len("Runtime"))
    labels = [
        f"{check}  {code.ljust(code_w)}  {name.ljust(name_w)}"
        + (f"  ·  {runtime.rjust(runtime_w)}" if runtime else "")
        for check, code, name, runtime in rows
    ]
    header = (
        f"{' '}  {'Ep'.ljust(code_w)}  {'Title'.ljust(name_w)}"
        + (f"  ·  {'Runtime'.rjust(runtime_w)}" if runtime_w else "")
    )
    return header, labels


# ---------------------------------------------------------------------------
# Console fallbacks (non-TTY) and InquirerPy menus
# ---------------------------------------------------------------------------
def is_interactive() -> bool:
    """True when both stdin and stdout are real terminals."""
    return sys.stdin.isatty() and sys.stdout.isatty()


def _message(title: str, subtitle: str | None) -> str:
    return f"{title}\n  {subtitle}" if subtitle else title


def _select_numbered(
    title: str, items: list[str], subtitle: str | None, default: int
) -> int | None:
    print(f"\n{title}")
    if subtitle:
        print(f"  {subtitle}")
    for i, item in enumerate(items, 1):
        print(f"  {i}. {item}")

    while True:
        try:
            raw = input(f"  Select [1-{len(items)}] (Enter={default + 1}): ").strip()
        except EOFError:
            return default
        if not raw:
            return default
        try:
            index = int(raw) - 1
        except ValueError:
            print("  Enter a number.")
            continue
        if 0 <= index < len(items):
            return index
        print("  Invalid choice.")


def _checkbox_numbered(
    title: str, items: list[str], subtitle: str | None
) -> list[int] | None:
    print(f"\n{title}")
    if subtitle:
        print(f"  {subtitle}")
    for i, item in enumerate(items, 1):
        print(f"  {i}. {item}")

    while True:
        try:
            raw = input(
                f"  Select [1-{len(items)}, comma separated, 'a' all, Enter cancel]: "
            ).strip().lower()
        except EOFError:
            return None
        if not raw:
            return None
        if raw in ("a", "all"):
            return list(range(len(items)))
        try:
            indexes = sorted({int(part) - 1 for part in raw.split(",")})
        except ValueError:
            print("  Enter comma-separated numbers.")
            continue
        if indexes and all(0 <= i < len(items) for i in indexes):
            return indexes
        print("  Invalid choice.")


def select(
    title: str,
    items: list[str],
    subtitle: str | None = None,
    default: int = 0,
    max_height: int = 15,
) -> int | None:
    """Single-select menu. Returns the chosen index, or ``None`` on back."""
    if not items:
        return None
    if not is_interactive():
        return _select_numbered(title, items, subtitle, default)

    choices = [{"name": item, "value": i} for i, item in enumerate(items)]
    result = inquirer.select(
        message=_message(title, subtitle),
        choices=choices,
        default=min(max(default, 0), len(items) - 1),
        instruction=SELECT_INSTRUCTION,
        keybindings=BACK,
        qmark="",
        amark="",
        pointer=">",
        max_height=max_height,
        show_cursor=False,
    ).execute()
    return result


def checkbox(
    title: str,
    items: list[str],
    subtitle: str | None = None,
    preselected: list[int] | None = None,
    max_height: int = 15,
) -> list[int] | None:
    """Multi-select menu (Space toggles, ``a`` selects all)."""
    if not items:
        return None
    if not is_interactive():
        return _checkbox_numbered(title, items, subtitle)

    selected = set(preselected or [])
    choices = [
        {"name": item, "value": i, "enabled": i in selected}
        for i, item in enumerate(items)
    ]
    result = inquirer.checkbox(
        message=_message(title, subtitle),
        choices=choices,
        instruction=CHECKBOX_INSTRUCTION,
        long_instruction="Enter with no selection is rejected.",
        keybindings=BACK_AND_ALL,
        qmark="",
        amark="",
        pointer=">",
        enabled_symbol="[x]",
        disabled_symbol="[ ]",
        max_height=max_height,
        show_cursor=False,
        validate=lambda answer: len(answer) > 0,
        invalid_message="Select at least one (Space), or press Esc to go back.",
    ).execute()
    return None if result is None else sorted(result)


def confirm(
    title: str,
    subtitle: str | None = None,
    default: bool = True,
    yes: str = "Yes",
    no: str = "No",
) -> bool | None:
    """Yes/no prompt. Returns ``None`` when the user goes back."""
    if not is_interactive():
        suffix = "Y/n" if default else "y/N"
        while True:
            try:
                raw = input(f"  {title} ({suffix}): ").strip().lower()
            except EOFError:
                return default
            if not raw:
                return default
            if raw in ("y", "yes"):
                return True
            if raw in ("n", "no"):
                return False
            print("  Answer y or n.")

    result = select(
        title,
        [yes, no],
        subtitle=subtitle,
        default=0 if default else 1,
    )
    return None if result is None else result == 0


def prompt_text(
    title: str,
    subtitle: str | None = None,
    prompt: str = "URL: ",
    default: str = "",
    footer: str | None = None,
) -> str | None:
    """Single-line text prompt. Returns ``None`` when the user goes back."""
    if not is_interactive():
        try:
            return input(prompt).strip() or default
        except EOFError:
            return default

    if footer:
        subtitle = f"{subtitle}\n  {footer}" if subtitle else footer
    result = inquirer.text(
        message=_message(title, subtitle),
        default=default,
        instruction="Paste URL  |  Esc back",
        keybindings=BACK,
        qmark="",
        amark="",
        show_cursor=True,
    ).execute()
    return result


# ---------------------------------------------------------------------------
# Console UI (non-interactive / URL mode)
# ---------------------------------------------------------------------------
class _RichProgress:
    def __init__(self, label: str, total: int, stage: str = "video"):
        from rich.progress import (
            BarColumn,
            MofNCompleteColumn,
            Progress,
            TextColumn,
            TimeRemainingColumn,
        )

        self.progress = Progress(
            TextColumn(f"[bold cyan]{label}"),
            BarColumn(),
            MofNCompleteColumn(),
            TimeRemainingColumn(),
            transient=True,
        )
        self.progress.start()
        self.task = self.progress.add_task(label, total=total)

    def advance(self, amount: int = 1):
        self.progress.update(self.task, advance=amount)

    def close(self):
        self.progress.stop()


class ConsoleUI:
    """Plain-terminal implementation used outside the Textual app."""

    def log(self, message: str):
        self.log_event("info", message)

    def log_event(self, level: str, message: str):
        print(format_console_event(level, message))

    def set_info(self, **fields):
        """Info panel updates are TUI-only; the console already logs them."""

    def select_quality(self, labels: list[str], default: int = 0):
        return select("Select quality", labels, "Video quality", default)

    def select_seasons(
        self, title: str, labels: list[str], preselected: list[int] | None = None
    ):
        """Season menu (console): pick whole seasons, then confirm."""
        result = checkbox(
            title,
            labels,
            "Season  ·  Space selects a whole season  |  a select all  |  Enter continue",
            preselected=preselected,
        )
        return ("confirm", sorted(result)) if result else ("back", None)

    def select_episodes(
        self, title: str, labels: list[str], season: int, header: str | None = None
    ):
        subtitle = f"Season {season}  ·  Space toggles episodes, a selects all"
        if header:
            # InquirerPy checkbox rows start after the "[x] " button (4 chars).
            subtitle = f"{'    '}{header}\n  {subtitle}"
        return checkbox(title, labels, subtitle)

    def confirm_resume(self, summary: str):
        return confirm(
            "Previous download found",
            subtitle=summary,
            default=True,
            yes="Resume",
            no="Start fresh",
        )

    def confirm_subtitle(self, label: str):
        return confirm(
            "Include subtitle?",
            subtitle=label,
            default=True,
            yes="Include",
            no="Skip",
        )

    def select_subtitle(self, labels: list[str], default: int = 0):
        return select("Select subtitle", labels, "Choose a subtitle or skip", default)

    def start_progress(self, label: str, total: int, stage: str = "video"):
        return _RichProgress(label, total, stage)

    @contextmanager
    def status(self, message: str):
        from rich.console import Console

        with Console().status(message):
            yield

    def notify_done(self, success: bool):
        print("\a")
        print("Download finished." if success else "Download failed.")


# ---------------------------------------------------------------------------
# Textual widgets
# ---------------------------------------------------------------------------
class LogPanel(RichLog):
    """Log panel with a structured event buffer and a debug toggle."""

    def __init__(self, **kwargs):
        super().__init__(max_lines=2000, wrap=True, **kwargs)
        self.events: list[tuple[str, str]] = []
        self.show_debug = False

    def log_event(self, level: str, message: str):
        self.events.append((level, str(message)))
        if level == "debug" and not self.show_debug:
            return
        self.write(format_log_event(level, str(message)))

    def toggle_debug(self):
        self.show_debug = not self.show_debug
        self.clear()
        for level, message in self.events:
            if level == "debug" and not self.show_debug:
                continue
            self.write(format_log_event(level, message))


# ---------------------------------------------------------------------------
# Textual screens
# ---------------------------------------------------------------------------
class SearchInput(Input):
    BINDINGS = [
        Binding("down", "screen.focus_results", "Hasil", show=False),
    ]


class SearchScreen(Screen):
    """Debounced search over the IDLIX API."""

    BINDINGS = [
        Binding("escape", "cancel", "Back", priority=True),
        Binding("enter", "open_result", "Open", show=False, priority=True),
        Binding("up", "maybe_focus_input", "Search", show=False, priority=True),
    ]

    def __init__(
        self,
        search_fn: Callable[[str], list[dict[str, Any]]],
        debounce: float = 0.35,
    ):
        super().__init__()
        self.search_fn = search_fn
        self.debounce = debounce
        self.items: list[dict[str, Any]] = []
        self._timer = None

    def compose(self) -> ComposeResult:
        yield Static("IDLIX — Search movies and series", id="title")
        yield SearchInput(
            placeholder="Type a title (min. 2 characters)...", id="search"
        )
        with Vertical(id="results-box"):
            yield Static("", id="results-header", classes="list-header")
            yield ListView(id="results")
        yield Static("Type to search...  |  Esc back to home", id="help")

    def on_mount(self):
        self.query_one("#search", SearchInput).focus()

    async def on_input_changed(self, event: Input.Changed):
        if self._timer:
            self._timer.stop()
        query = event.value.strip()
        list_view = self.query_one("#results", ListView)
        help_text = self.query_one("#help", Static)
        if len(query) < 2:
            self.items = []
            await list_view.clear()
            self.query_one("#results-header", Static).update("")
            help_text.update("Type at least 2 characters.")
            return
        help_text.update("Searching...")
        self._timer = self.set_timer(
            self.debounce, lambda: self._run_search(query)
        )

    @work(exclusive=True)
    async def _run_search(self, query: str):
        try:
            results = await asyncio.to_thread(self.search_fn, query)
        except Exception as exc:
            self.query_one("#help", Static).update(f"Error: {escape(str(exc))}")
            return
        if self.query_one("#search", Input).value.strip() != query:
            return
        self.items = results[:50]
        list_view = self.query_one("#results", ListView)
        header, labels = item_table(self.items)
        await list_view.clear()
        for label in labels:
            await list_view.append(ListItem(Label(escape(label))))
        self.query_one("#results-header", Static).update(escape(header or ""))
        if self.items:
            list_view.index = 0
        self.query_one("#help", Static).update(
            f"{len(self.items)} results  |  Down into list  |  "
            "Enter open  |  Esc back to home"
        )

    def on_input_submitted(self, event: Input.Submitted):
        if self.items:
            self.dismiss(self.items[0])

    def action_open_result(self):
        if isinstance(self.focused, ListView):
            list_view = self.query_one("#results", ListView)
            if self.items and list_view.index is not None:
                self.dismiss(self.items[list_view.index])
        elif self.items:
            self.dismiss(self.items[0])

    def on_list_view_selected(self, event: ListView.Selected):
        if 0 <= event.index < len(self.items):
            self.dismiss(self.items[event.index])

    def action_focus_results(self):
        if self.items:
            list_view = self.query_one("#results", ListView)
            if list_view.index is None:
                list_view.index = 0
            list_view.focus()

    def check_action(self, action: str, parameters) -> bool:
        if action == "maybe_focus_input":
            list_view = self.query_one("#results", ListView)
            return isinstance(self.focused, ListView) and list_view.index == 0
        return True

    def action_maybe_focus_input(self):
        self.query_one("#search", SearchInput).focus()

    def action_cancel(self):
        self.dismiss("__back__")


class HomeScreen(Screen):
    """Browse the IDLIX homepage sections (featured, trending, ...)."""

    BINDINGS = [
        Binding("escape", "quit", "Quit", priority=True),
        Binding("s", "open_search", "Search"),
        Binding("right", "focus_items", "Titles", show=False),
        Binding("left", "focus_sections", "Section", show=False),
    ]

    def __init__(self, resolver):
        super().__init__()
        self.resolver = resolver
        self.sections: list[dict[str, Any]] = []
        self.current_items: list[dict[str, Any]] = []

    def compose(self) -> ComposeResult:
        yield Static("IDLIX — Home", id="title")
        with Horizontal(id="home-body"):
            with Vertical(id="sections-box"):
                yield Static("Section", id="sections-header", classes="list-header")
                yield ListView(id="sections")
            with Vertical(id="items-box"):
                yield Static("", id="items-header", classes="list-header")
                yield ListView(id="items")
        yield Static(
            "↑↓ navigate  |  ← sections  |  → titles  |  "
            "Enter open  |  s search  |  q quit",
            id="help",
        )

    def on_mount(self):
        self.query_one("#sections", ListView).focus()
        if self.app.home_cache is not None:
            self._populate(self.app.home_cache)
        else:
            self.query_one("#help", Static).update("Loading home...")
            self._load()

    @work(exclusive=True)
    async def _load(self):
        try:
            payload = await asyncio.to_thread(self.resolver.homepage)
            sections = self.resolver.homepage_sections(payload)
        except Exception as exc:
            self.query_one("#help", Static).update(
                f"Failed to load home: {escape(str(exc))}  |  "
                "s to search  |  q to quit"
            )
            return
        self.app.home_cache = sections
        self._populate(sections)

    def _populate(self, sections):
        self.sections = sections
        sections_view = self.query_one("#sections", ListView)
        self.call_after_refresh(self._fill_sections, sections_view, sections)

    def _fill_sections(self, sections_view, sections):
        sections_view.clear()
        if not sections:
            self.query_one("#help", Static).update(
                "Home is empty  |  s to search  |  q to quit"
            )
            return
        for section in sections:
            sections_view.append(
                ListItem(Label(escape(section["title"])))
            )
        sections_view.index = 0
        self._show_section(0)

    def _show_section(self, index: int):
        if not (0 <= index < len(self.sections)):
            return
        section = self.sections[index]
        self.current_items = section["items"]
        items_view = self.query_one("#items", ListView)
        header, labels = item_table(self.current_items)
        items_view.clear()
        for label in labels:
            items_view.append(ListItem(Label(escape(label))))
        self.query_one("#items-header", Static).update(escape(header or ""))
        if self.current_items:
            items_view.index = 0
        self.query_one("#help", Static).update(
            f"{section['title']}: {len(self.current_items)} titles  |  "
            "Enter open  |  s search  |  q quit"
        )

    def on_list_view_highlighted(self, event: ListView.Highlighted):
        if event.list_view.id == "sections":
            index = event.list_view.index
            if index is not None:
                self._show_section(index)

    def on_list_view_selected(self, event: ListView.Selected):
        if event.list_view.id == "sections":
            # Enter on a section moves into its title list.
            self.action_focus_items()
            return
        if event.list_view.id == "items" and event.index is not None:
            if 0 <= event.index < len(self.current_items):
                self.dismiss(self.current_items[event.index])

    def _focus_list(self, list_view: ListView, fallback: int = 0):
        """Focus a list and force the focused (accent) highlight repaint.

        Textual caches the highlighted line style while the list is not
        focused; simply calling ``focus()`` leaves the dim style until the
        index changes.  Re-setting the index forces the repaint.
        """
        list_view.focus()
        index = list_view.index if list_view.index is not None else fallback
        list_view.index = None
        list_view.index = index

    def action_focus_items(self):
        if self.current_items:
            self._focus_list(self.query_one("#items", ListView))

    def action_focus_sections(self):
        if self.sections:
            self._focus_list(self.query_one("#sections", ListView))

    def action_open_search(self):
        self.dismiss("__search__")

    def action_quit(self):
        self.dismiss(None)


class ListModalScreen(ModalScreen):
    """Centered modal list picker (quality, subtitle, resume, finished...).

    Overlays the current screen instead of replacing it with a full page.
    Returns the chosen index, or ``None`` when the user presses Esc.
    """

    BINDINGS = [
        Binding("escape", "cancel", "Back", priority=True),
    ]

    def __init__(
        self,
        title: str,
        labels: list[str],
        subtitle: str | None = None,
        default: int = 0,
    ):
        super().__init__()
        self.modal_title = title
        self.labels = labels
        self.modal_subtitle = subtitle
        self.default = default

    def compose(self) -> ComposeResult:
        with Vertical(id="list-modal-box"):
            yield Static(escape(self.modal_title), id="list-modal-q")
            if self.modal_subtitle:
                yield Static(escape(self.modal_subtitle), id="list-modal-sub")
            yield ListView(
                *[ListItem(Label(escape(label))) for label in self.labels],
                id="list-modal-list",
            )
            yield Static(
                "Up/Down select  |  Enter confirm  |  Esc cancel",
                id="list-modal-help",
            )

    def on_mount(self):
        list_view = self.query_one("#list-modal-list", ListView)
        list_view.focus()
        if self.labels:
            list_view.index = min(max(self.default, 0), len(self.labels) - 1)

    def on_list_view_selected(self, event: ListView.Selected):
        self.dismiss(event.index)

    def action_cancel(self):
        self.dismiss(None)


class SelectScreen(Screen):
    """Multi-select list.

    ``drill=False`` (episodes): Space toggles, ``a`` toggles all/none,
    Enter confirms, Esc goes back.

    ``drill=True`` (seasons): Space toggles whole-season selection, ``a``
    toggles all/none, Enter on the highlighted season drills into its
    episode list (or confirms when that season is selected), Esc goes back.
    """

    BINDINGS = [
        Binding("escape", "cancel", "Back"),
        Binding("enter", "submit", "Continue", show=False, priority=True),
        Binding("a", "toggle_all", "Select all"),
    ]

    def __init__(
        self,
        title: str,
        labels: list[str],
        subtitle: str | None = None,
        preselected: list[int] | None = None,
        drill: bool = False,
        header: str | None = None,
    ):
        super().__init__()
        self.screen_title = title
        self.labels = labels
        self.screen_subtitle = subtitle
        self.preselected = set(preselected or [])
        self.drill = drill
        self.header = header

    def compose(self) -> ComposeResult:
        yield Static(f"IDLIX — {self.screen_title}", id="title")
        if self.screen_subtitle:
            yield Static(self.screen_subtitle, id="subtitle")
        with Vertical(id="choices-box"):
            if self.header:
                # SelectionList rows start after the toggle button
                # (3 chars + 1 space); pad the header to line up with them.
                yield Static(
                    escape("    " + self.header),
                    id="choices-header",
                    classes="list-header",
                )
            choices = SelectionList(id="choices")
            for i, label in enumerate(self.labels):
                choices.add_option(Selection(label, i, i in self.preselected))
            yield choices
        if self.drill:
            help_text = (
                "Space select whole season  |  Enter open episodes / confirm"
                "  |  a all/none  |  Esc back"
            )
        else:
            help_text = (
                "Space toggle  |  a all/none  |  Enter continue  |  Esc back"
            )
        yield Static(help_text, id="help")

    def on_mount(self):
        choices = self.query_one("#choices", SelectionList)
        choices.focus()
        if self.labels:
            choices.highlighted = 0

    def on_selection_list_selected(self, event: SelectionList.Selected):
        self.action_submit()

    def _selected(self) -> list[int]:
        return sorted(self.query_one("#choices", SelectionList).selected)

    def action_submit(self):
        selected = self._selected()
        if self.drill:
            choices = self.query_one("#choices", SelectionList)
            highlighted = choices.highlighted
            if highlighted is not None and highlighted in selected:
                self.dismiss(("confirm", selected))
            elif highlighted is not None:
                self.dismiss(
                    ("drill", {"index": highlighted, "selected": selected})
                )
            else:
                self.dismiss(("back", None))
            return
        if not selected:
            self.notify("Select at least one item.", severity="warning")
            return
        self.dismiss(selected)

    def action_toggle_all(self):
        choices = self.query_one("#choices", SelectionList)
        if len(self._selected()) == len(self.labels):
            for value in range(len(self.labels)):
                choices.deselect(value)
        else:
            choices.select_all()

    def action_cancel(self):
        self.dismiss(("back", None) if self.drill else None)


class ConfirmScreen(ModalScreen):
    """Yes/no modal used for quitting and cancelling downloads."""

    BINDINGS = [
        Binding("escape", "deny", "No", priority=True),
    ]

    def __init__(self, question: str, yes: str = "Yes", no: str = "No"):
        super().__init__()
        self.question = question
        self.yes = yes
        self.no = no

    def compose(self) -> ComposeResult:
        with Vertical(id="confirm-box"):
            yield Static(escape(self.question), id="confirm-q")
            yield ListView(
                ListItem(Label(escape(self.yes))),
                ListItem(Label(escape(self.no))),
                id="confirm-list",
            )

    def on_mount(self):
        list_view = self.query_one("#confirm-list", ListView)
        list_view.index = 0
        list_view.focus()

    def on_list_view_selected(self, event: ListView.Selected):
        self.dismiss(event.index == 0)

    def action_deny(self):
        self.dismiss(False)


HELP_TEXT = """\
General navigation
  q / Ctrl+C          Quit the app (confirm while a download is running)
  ?                   Help (this screen)
  Esc                 Back to the previous screen

Home
  ↑↓                  Move within the current list
  →                   Move into the title list
  ←                   Back to the section list
  Enter               Open the highlighted title
  s                   Open search

Search
  Type                Search (0.35s debounce)
  ↓ / Enter           Into the results list / open a result
  Esc                 Back to home

Season (season list)
  Space               Select a whole season for download
  Enter               Open that season's episode list (or confirm a
                      season that is already selected)
  a                   Select all / clear all
  Esc                 Back

Episode (episode list)
  Space               Toggle an episode
  a                   Select all / clear all
  Enter               Confirm the selection
  Esc                 Back to the season list

Download
  Esc                 Cancel the download (resumable later)
  d                   Show/hide debug log lines
  Enter               Back to home (after finishing)
"""


class HelpScreen(ModalScreen):
    """Keybinding reference overlay."""

    BINDINGS = [
        Binding("escape", "close", "Close", priority=True),
        Binding("enter", "close", "Close", show=False, priority=True),
    ]

    def compose(self) -> ComposeResult:
        with Vertical(id="help-box"):
            yield Static(HELP_TEXT)

    def action_close(self):
        self.dismiss()


class DownloadScreen(Screen):
    """Two-column download dashboard: info + stages left, log panel right."""

    BINDINGS = [
        Binding("enter", "done", "Back", show=False),
        Binding("escape", "cancel_flow", "Cancel", priority=True),
        Binding("d", "toggle_debug", "Debug log"),
    ]

    def __init__(
        self,
        url: str,
        downloader,
        config_url: str | None = None,
        season: int | None = None,
        episode: int | None = None,
    ):
        super().__init__()
        self.url = url
        self.downloader = downloader
        self.config_url = config_url
        self.season = season
        self.episode = episode
        self.ok = None
        self.done = False
        self.stages: dict[str, dict[str, Any]] = {}
        self.info: dict[str, Any] = {}

    def compose(self) -> ComposeResult:
        yield Static("IDLIX — Download", id="title")
        with Horizontal(id="dl-grid"):
            with Vertical(id="info-panel"):
                yield Static("Preparing...", id="info")
                yield Vertical(id="stages")
            yield LogPanel(id="log")
        yield Static(
            "Download running  |  Esc cancel  |  d debug  |  ? help",
            id="help",
        )

    def on_mount(self):
        self.app.progress_screen = self
        self.run_worker(self._run, thread=True, exclusive=True)

    def _run(self):
        try:
            ok = self.downloader.download(
                self.url,
                self.config_url,
                auto_extract=True,
                season=self.season,
                episode=self.episode,
            )
        except Exception as exc:
            self.app.call_from_thread(self.write_log, "error", str(exc))
            ok = False
        self.app.call_from_thread(self._finish, ok)

    def _finish(self, ok):
        self.ok = ok
        self.done = True
        if getattr(self.downloader, "cancelled", False):
            status = "Cancelled."
        elif ok is None:
            status = "Cancelled."
        elif ok:
            status = "Done."
        else:
            status = "Failed."
        self.update_info({"status": status})
        self.query_one("#help", Static).update(
            "Enter back to home  |  d debug  |  q quit"
        )

    def write_log(self, level: str, message: str):
        self.query_one("#log", LogPanel).log_event(level, message)

    # -- info panel -----------------------------------------------------
    INFO_ORDER = ("title", "year", "target", "quality", "subtitle", "status")

    def update_info(self, fields: dict[str, Any]):
        self.info.update(fields)
        lines = []
        labels = {
            "title": "Title",
            "year": "Year",
            "target": "Target",
            "quality": "Quality",
            "subtitle": "Subtitle",
            "status": "Status",
        }
        for key in self.INFO_ORDER:
            value = self.info.get(key)
            if value in (None, ""):
                continue
            lines.append(f"{labels[key]:9}: {escape(str(value))}")
        self.query_one("#info", Static).update(Text("\n".join(lines)))

    # -- per-stage progress ---------------------------------------------
    def begin_progress(self, label: str, total: int, stage: str = "video"):
        container = self.query_one("#stages", Vertical)
        total = max(total, 1)
        if stage in self.stages:
            row = self.stages[stage]
            row["total"] = total
            row["completed"] = 0
            row["start"] = time.monotonic()
            row["label"].update(escape(label))
            row["bar"].update(total=total, progress=0)
            row["speed"].update("")
            return
        label_widget = Static(escape(label), classes="stage-label")
        bar = ProgressBar(total=total, show_eta=False, classes="stage-bar")
        speed_widget = Static("", classes="stage-speed")
        container.mount(label_widget, bar, speed_widget)
        self.stages[stage] = {
            "label": label_widget,
            "bar": bar,
            "speed": speed_widget,
            "total": total,
            "completed": 0,
            "start": time.monotonic(),
        }

    def advance_progress(self, stage: str, amount: int = 1):
        row = self.stages.get(stage)
        if row is None:
            return
        row["completed"] += amount
        bar = row["bar"]
        bar.update(progress=row["completed"])
        elapsed = time.monotonic() - row["start"]
        if elapsed >= 1 and row["completed"] > 0:
            rate = row["completed"] / elapsed
            remaining = row["total"] - row["completed"]
            eta = remaining / rate if rate > 0 else 0
            row["speed"].update(
                f"{row['completed']}/{row['total']}  ·  "
                f"{rate:.1f} seg/s  ·  ~{_format_eta(eta)} left"
            )

    def finish_progress(self, stage: str = "video"):
        row = self.stages.get(stage)
        if row is None:
            return
        row["bar"].update(progress=row["total"])
        row["speed"].update(f"{row['total']}/{row['total']}  ·  Done")

    # -- actions ----------------------------------------------------------
    def action_done(self):
        if self.done:
            self.dismiss(self.ok)
        else:
            self.notify("Wait for the download to finish.", severity="warning")

    def action_cancel_flow(self):
        if self.done:
            self.dismiss(self.ok)
            return
        self._confirm_cancel()

    def _confirm_cancel(self):
        def _confirm(result):
            if result:
                self.downloader.request_cancel()
                self.query_one("#help", Static).update(
                    "Cancelling... waiting for the worker to stop"
                )

        self.app.push_screen(ConfirmScreen("Cancel this download?"), _confirm)

    def action_toggle_debug(self):
        panel = self.query_one("#log", LogPanel)
        panel.toggle_debug()
        self.notify(
            "Debug log: shown" if panel.show_debug else "Debug log: hidden",
            severity="information",
        )


class DownloaderApp(App):
    """One Textual app for the entire interactive session."""

    CSS = APP_CSS
    TITLE = "IDLIX Downloader"

    BINDINGS = [
        Binding("q", "quit_app", "Quit"),
        Binding("ctrl+c", "quit_app", show=False),
        Binding("question_mark", "help", "Help", priority=True),
    ]

    def __init__(
        self,
        initial_url: str | None = None,
        config_url: str | None = None,
        season: int | None = None,
        episode: int | None = None,
    ):
        super().__init__()
        self.initial_url = initial_url
        self.config_url = config_url
        self.season = season
        self.episode = episode
        self.progress_screen: DownloadScreen | None = None
        self.active_downloader = None
        self.home_cache: list[dict[str, Any]] | None = None
        self.resolver = None

    def on_mount(self):
        self.run_worker(self._main_flow, exclusive=True)

    async def _main_flow(self):
        from .downloader import MajorPlayDownloader
        from .resolver import IdlixResolver

        self.resolver = IdlixResolver()

        url = self.initial_url
        while True:
            if not url:
                result = await self.push_screen_wait(
                    HomeScreen(self.resolver)
                )
                if result == "__search__":
                    result = await self.push_screen_wait(
                        SearchScreen(
                            self.resolver.search
                        )
                    )
                if isinstance(result, str):
                    # "__back__" from the search screen: home again.
                    continue
                if not result:
                    self.exit(1)
                    return
                url = self._page_url(result)
                if not url:
                    self.exit(1)
                    return

            downloader = MajorPlayDownloader()
            self.active_downloader = downloader
            downloader.ui = TextualUI(self)
            ok = await self.push_screen_wait(
                DownloadScreen(
                    url,
                    downloader,
                    config_url=self.config_url,
                    season=self.season,
                    episode=self.episode,
                )
            )
            self.active_downloader = None

            if ok is None:
                # Back from the menus: return to the home screen.
                url = None
                self.config_url = None
                self.season = None
                self.episode = None
                continue

            choice = await self.push_screen_wait(
                ListModalScreen(
                    "Download finished",
                    ["Home", "Exit"],
                    "Success." if ok else "Failed.",
                    default=0,
                )
            )
            if choice == 0:
                url = None
                self.config_url = None
                self.season = None
                self.episode = None
                continue

            self.exit(0 if ok else 1)
            return

    @staticmethod
    def _page_url(item: dict[str, Any]) -> str | None:
        from .resolver import ORIGIN

        slug = item.get("slug")
        if not slug:
            return None
        kind = (
            "series"
            if item.get("contentType") in ("tv_series", "series")
            else "movie"
        )
        return f"{ORIGIN}/{kind}/{quote(slug)}"

    # -- routing called from the download worker thread -------------------
    def write_log(self, level: str, message: str):
        if self.progress_screen is not None:
            self.progress_screen.write_log(level, message)
        else:
            self.log(message)

    def update_video_info(self, fields: dict[str, Any]):
        if self.progress_screen is not None:
            self.progress_screen.update_info(fields)

    def begin_progress(self, label: str, total: int, stage: str = "video"):
        if self.progress_screen is not None:
            self.progress_screen.begin_progress(label, total, stage)

    def advance_progress(self, stage: str, amount: int = 1):
        if self.progress_screen is not None:
            self.progress_screen.advance_progress(stage, amount)

    def finish_progress(self, stage: str = "video"):
        if self.progress_screen is not None:
            self.progress_screen.finish_progress(stage)

    def notify_download_done(self, success: bool):
        self.bell()
        if self.progress_screen is not None:
            self.notify(
                "Download finished" if success else "Download failed",
                title="IDLIX",
                severity="information" if success else "error",
            )
        from threading import Thread

        Thread(
            target=desktop_notify,
            args=("IDLIX Downloader", "Download finished" if success else "Download failed"),
            daemon=True,
        ).start()

    # -- app-level actions --------------------------------------------------
    def action_quit_app(self):
        running = (
            self.progress_screen is not None and not self.progress_screen.done
        )
        question = (
            "Download in progress. Quit and cancel?"
            if running
            else "Quit the application?"
        )

        def _confirm(result):
            if result:
                if self.active_downloader is not None:
                    self.active_downloader.request_cancel()
                self.exit(0)

        self.push_screen(ConfirmScreen(question), _confirm)

    def action_help(self):
        self.push_screen(HelpScreen())


# ---------------------------------------------------------------------------
# Textual UI bridge (called from the download worker thread)
# ---------------------------------------------------------------------------
class TextualUI:
    def __init__(self, app: DownloaderApp):
        self.app = app

    def _ask(self, screen: Screen):
        future = concurrent.futures.Future()

        def callback(result):
            if not future.done():
                future.set_result(result)

        self.app.call_from_thread(self.app.push_screen, screen, callback)
        return future.result()

    def log(self, message: str):
        self.log_event("info", message)

    def log_event(self, level: str, message: str):
        self.app.call_from_thread(self.app.write_log, level, message)

    def set_info(self, **fields):
        self.app.call_from_thread(self.app.update_video_info, fields)

    def select_quality(self, labels: list[str], default: int = 0):
        return self._ask(
            ListModalScreen(
                "Select quality", labels, "Video quality", default
            )
        )

    def select_seasons(
        self, title: str, labels: list[str], preselected: list[int] | None = None
    ):
        return self._ask(
            SelectScreen(
                title,
                labels,
                "Space selects a whole season, Enter opens its episode list",
                preselected=preselected,
                drill=True,
                header="Season",
            )
        )

    def select_episodes(
        self, title: str, labels: list[str], season: int, header: str | None = None
    ):
        return self._ask(
            SelectScreen(
                title,
                labels,
                f"Season {season}  ·  Space toggles episodes, a selects all",
                header=header,
            )
        )

    def confirm_resume(self, summary: str):
        index = self._ask(
            ListModalScreen(
                "Previous download found",
                ["Resume", "Start fresh"],
                summary,
                default=0,
            )
        )
        return None if index is None else index == 0

    def confirm_subtitle(self, label: str):
        index = self._ask(
            ListModalScreen(
                "Include subtitle?",
                ["Include", "Skip"],
                label,
                default=0,
            )
        )
        return None if index is None else index == 0

    def select_subtitle(self, labels: list[str], default: int = 0):
        return self._ask(
            ListModalScreen(
                "Select subtitle", labels, "Choose or skip", default
            )
        )

    def start_progress(self, label: str, total: int, stage: str = "video"):
        return _TextualProgress(self.app, label, total, stage)

    @contextmanager
    def status(self, message: str):
        self.set_info(status=message)
        self.log_event("step", message)
        yield

    def notify_done(self, success: bool):
        self.app.call_from_thread(self.app.notify_download_done, success)


class _TextualProgress:
    def __init__(self, app: DownloaderApp, label: str, total: int,
                 stage: str = "video"):
        self.app = app
        self.stage = stage
        app.call_from_thread(app.begin_progress, label, total, stage)

    def advance(self, amount: int = 1):
        self.app.call_from_thread(self.app.advance_progress, self.stage, amount)

    def close(self):
        self.app.call_from_thread(self.app.finish_progress, self.stage)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def run_app(
    initial_url: str | None = None,
    config_url: str | None = None,
    season: int | None = None,
    episode: int | None = None,
) -> int:
    app = DownloaderApp(initial_url, config_url, season, episode)

    # Ctrl+C: Textual never handles KeyboardInterrupt itself, and on Windows
    # the SIGINT would blow through asyncio.run and leave the terminal in
    # raw mode (frozen prompt).  Ask the app to exit gracefully instead.
    previous_sigint = None
    try:
        def _on_sigint(signum, frame):
            try:
                app.exit(return_code=0)
            except Exception:
                pass

        previous_sigint = signal.signal(signal.SIGINT, _on_sigint)
    except (ValueError, OSError):
        previous_sigint = None  # not the main thread / unsupported

    try:
        result = app.run()
    except KeyboardInterrupt:
        result = 0
    finally:
        if previous_sigint is not None:
            try:
                signal.signal(signal.SIGINT, previous_sigint)
            except (ValueError, OSError):
                pass
    return result if isinstance(result, int) else (0 if result else 1)
