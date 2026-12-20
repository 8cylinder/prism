import dataclasses
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import ClassVar, Literal

from rich.text import Text
from rich.traceback import Traceback
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingsMap, BindingType
from textual.containers import Container, VerticalScroll
from textual.css.query import NoMatches, WrongType
from textual.reactive import var
from textual.widgets import Footer, Header, Input, ListItem, ListView, Static

from prism.config import AppConfig, Shortcut
from prism.renderers import RENDERERS, SourceCodeRenderer

# Constants
FileListState = Literal["narrow", "wide", "hidden"]
ViewMode = Literal["source", "markdown"]
DEFAULT_SYNTAX_THEME = "github-dark"
DEFAULT_TRACEBACK_THEME = "github-dark"

DEFAULT_BINDINGS = [
    Binding("f", "toggle_files", "Toggle Files"),
    Binding("e", "edit_file", "Edit File"),
    Binding("n,j", "next_item", "Next Match", key_display="↓|n|j"),
    Binding("p,k", "prev_item", "Previous Match", key_display="↑|p|k"),
    Binding("right,i", "next_file", "Next File", show=True, key_display="→|i"),
    Binding("left,u", "prev_file", "Previous File", key_display="←|u"),
    Binding("w", "toggle_wrap", "Wrap"),
    Binding("r", "toggle_view_mode", "Render"),
    Binding("slash", "search", "Find"),
    Binding("ctrl+n", "search_next", "Find Next", show=False, priority=True),
    Binding(
        "ctrl+p", "search_prev", "Find Previous", show=False, priority=True
    ),
    Binding(
        "escape", "clear_search", "Clear Search", show=False, priority=True
    ),
    Binding("q", "quit", "Quit"),
]


def bindings_from_shortcuts(
    shortcuts: tuple[Shortcut, ...] | None,
) -> list[Binding]:
    """Convert configured shortcuts into Textual bindings."""
    if shortcuts is None:
        return list(DEFAULT_BINDINGS)
    return [
        Binding(
            key=shortcut.key,
            action=shortcut.action,
            description=shortcut.description,
            show=shortcut.show,
            key_display=shortcut.key_display,
            priority=shortcut.priority,
        )
        for shortcut in shortcuts
    ]


SEARCH_ACTIONS = {"search_next", "search_prev", "clear_search"}


def find_mode_bindings(bindings: list[Binding]) -> list[Binding]:
    """Return the bindings active while the Find input is open."""
    search_bindings = [
        dataclasses.replace(binding, show=True, priority=True)
        for binding in bindings
        if binding.action in SEARCH_ACTIONS
    ]
    return [
        Binding(
            "enter",
            "accept_search",
            "Accept Search",
            priority=True,
        ),
        *search_bindings,
    ]


SCROLL_OFFSET_RATIO = 3
MATCH_HIGHLIGHT_COLOR = "bright_white"
MATCH_HIGHLIGHT_BGCOLOR = "orange4"
OTHER_MATCH_HIGHLIGHT_COLOR = "orange3"
OTHER_MATCH_HIGHLIGHT_BGCOLOR = "#3d2b00"
VERTICAL_BAR_COLOR = "#304759"

# Search (find) highlighting
SEARCH_MATCH_HIGHLIGHT_COLOR = "white"
SEARCH_MATCH_HIGHLIGHT_BGCOLOR = "dark_red"
SEARCH_CURRENT_HIGHLIGHT_COLOR = "white"
SEARCH_CURRENT_HIGHLIGHT_BGCOLOR = "bright_red"


def snip(string: str, length: int) -> str:
    """Shorten a string to the specified length with ellipsis.

    If the string is longer than length, inserts the unicode ellipsis character
    (…) at 1/3 from the start and truncates from both sides.
    """
    if len(string) <= length:
        return string
    ellipsis = "…"
    chars_to_show = length - len(ellipsis)
    start_chars = chars_to_show // 3
    end_chars = chars_to_show - start_chars
    if start_chars > 0 and end_chars > 0:
        return string[:start_chars] + ellipsis + string[-end_chars:]
    return ellipsis


@dataclasses.dataclass
class FileData:
    file: Path
    line_num: int
    match_string: str
    column: int = 0  # Column position of match (0 if unknown)


class FileListItem(ListItem):
    def __init__(self, file_data: FileData, is_last: bool = False) -> None:
        super().__init__()
        self.data = file_data
        self.is_last = is_last

    def render(self) -> Text:
        """Render the file list item as rich Text."""
        # First line: prefix + filename and line number
        text = Text()

        # Always use full vertical bar for filename
        prefix = "┃ "
        text.append(prefix, style=VERTICAL_BAR_COLOR)

        # Account for prefix and line number suffix when snipping filename
        line_num_str = f":{self.data.line_num}" if self.data.line_num else ""
        available_width = self.size.width - len(prefix) - len(line_num_str)
        filename = snip(self.data.file.name, available_width)
        text.append(filename, style="")
        if self.data.line_num:
            text.append(line_num_str, style="green")

        # Second line: parent directory path (if exists)
        if len(self.data.file.parts) > 1:
            text.append("\n")
            # Use short vertical bar for path on last item, full bar otherwise
            path_prefix = "╹ " if self.is_last else "┃ "
            text.append(path_prefix, style=VERTICAL_BAR_COLOR)
            parent_path = f"{self.data.file.parent}/"
            parent_path = snip(parent_path, self.size.width - len(path_prefix))
            text.append(parent_path, style="dim italic")

        return text


class Prism(App[None]):
    """View files found."""

    CSS_PATH = "css/prism.tcss"
    BINDINGS: ClassVar[list[BindingType]] = list(DEFAULT_BINDINGS)
    ENABLE_COMMAND_PALETTE = False

    file_list_state: var[FileListState] = var("narrow")
    word_wrap: var[bool] = var(False)
    view_mode: var[ViewMode] = var("source")

    def __init__(
        self,
        files: list[FileData],
        config: AppConfig | None = None,
    ) -> None:
        self.files = files
        self._rendering = False  # Flag to prevent re-entrant rendering
        self._code_widget_counter = 0  # Counter for unique widget IDs
        self._current_data: FileData | None = None
        self._search_query = ""  # Active search string
        self._last_search = ""  # Last submitted search string
        self._search_matches: list[
            tuple[int, int, int]
        ] = []  # (line, start, end)
        self._current_match_index = -1
        self._error_title: str | None = None
        shortcuts = config.shortcuts if config is not None else None
        self._normal_bindings = bindings_from_shortcuts(shortcuts)
        self._find_mode_bindings = find_mode_bindings(self._normal_bindings)
        self._search_mode = False
        super().__init__()
        self._bindings = BindingsMap(self._normal_bindings)

    def watch_file_list_state(self, new_state: FileListState) -> None:
        """Called when file_list_state is modified."""
        # Remove all state classes
        self.remove_class("-files-narrow", "-files-wide", "-files-hidden")

        # Add the current state class
        self.add_class(f"-files-{new_state}")

    def watch_word_wrap(self, new_wrap: bool) -> None:
        """Called when word_wrap is modified."""
        # Don't trigger during initial render
        if getattr(self, "_rendering", False):
            return

        # Refresh the current view (only if fully initialized)
        try:
            code_view_container = self.query_one("#code-view", VerticalScroll)
            if not code_view_container.is_mounted:
                return
        except (NoMatches, WrongType):
            return  # Not ready yet

        list_view = self.query_one(ListView)
        if list_view.highlighted_child and isinstance(
            list_view.highlighted_child, FileListItem
        ):
            self.on_list_view_highlighted(
                ListView.Highlighted(list_view, list_view.highlighted_child)
            )

    def watch_view_mode(self, new_mode: ViewMode) -> None:
        """Called when view_mode is modified."""
        # Don't trigger during initial render
        if getattr(self, "_rendering", False):
            return

        # Refresh the current view (only if fully initialized)
        try:
            code_view_container = self.query_one("#code-view", VerticalScroll)
            if not code_view_container.is_mounted:
                return
        except (NoMatches, WrongType):
            return  # Not ready yet

        list_view = self.query_one(ListView)
        if list_view.highlighted_child and isinstance(
            list_view.highlighted_child, FileListItem
        ):
            self.on_list_view_highlighted(
                ListView.Highlighted(list_view, list_view.highlighted_child)
            )

    def compose(self) -> ComposeResult:
        """Compose our UI."""

        # Count occurrences per file to determine if an item is the last
        from collections import Counter

        file_counts = Counter(file_data.file for file_data in self.files)

        items = []
        current_path = None
        color_class = "even"
        file_occurrence: dict[Path, int] = {}

        for file_data in self.files:
            # Alternate color when the file path changes
            if file_data.file != current_path:
                current_path = file_data.file
                color_class = "odd" if color_class == "even" else "even"
                file_occurrence[file_data.file] = 0

            file_occurrence[file_data.file] += 1
            total_count = file_counts[file_data.file]
            current_count = file_occurrence[file_data.file]

            # Determine if this is the last occurrence of this file
            is_last = current_count == total_count

            item = FileListItem(file_data, is_last)
            item.add_class(color_class)
            items.append(item)

        yield Header(show_clock=False)
        with Container():
            yield ListView(*items, id="file-list")
            yield Input(placeholder="Find…", id="search-input")
            yield VerticalScroll(id="code-view")
        yield Footer()

    def on_mount(self) -> None:
        self.animation_level = "none"
        self.query_one(ListView).focus()
        self.title = ""

    def on_list_view_highlighted(self, event: ListView.Highlighted) -> None:
        if not isinstance(event.item, FileListItem):
            return

        # Prevent re-entrant calls during rendering (atomic check-and-set)
        if getattr(self, "_rendering", False):
            return
        self._rendering = True

        data = event.item.data
        try:
            # Clear selection from all items and add to current item
            for item in self.query(FileListItem):
                item.remove_class("selected")
            event.item.add_class("selected")

            event.stop()
            self._current_data = data
            self._render_file(data)
        finally:
            self._rendering = False
            # Set title after rendering flag is cleared to avoid triggering watchers
            error_title = getattr(self, "_error_title", None)
            if error_title:
                self.title = error_title
            else:
                self.title = str(data.file)

    def _render_file(self, data: FileData) -> None:
        """Render ``data`` into the code view, applying any active search."""
        # Get values from reactive variables BEFORE clearing widgets
        # This prevents triggering watchers during widget manipulation
        current_view_mode = self.view_mode
        current_word_wrap = self.word_wrap

        # Recompute search matches for this file
        if self._search_query:
            self._search_matches = self._compute_search_matches(data.file)
            if self._current_match_index >= len(self._search_matches):
                self._current_match_index = 0 if self._search_matches else -1
        else:
            self._search_matches = []
            self._current_match_index = -1

        # Get the code-view container
        code_view_container = self.query_one("#code-view", VerticalScroll)

        try:
            # Find the first renderer that can handle this file
            for renderer in RENDERERS:
                if renderer.can_render(data.file, current_view_mode):
                    # Collect (line_num, match_string) for other entries in this file
                    other_matches = [
                        (fd.line_num, fd.match_string)
                        for fd in self.files
                        if fd.file == data.file
                        and fd.line_num != data.line_num
                        and fd.line_num > 0
                    ]

                    # Render the file
                    _code_view, scroll_y = renderer.render(
                        container=code_view_container,
                        file_path=data.file,
                        line_num=data.line_num,
                        match_string=data.match_string,
                        word_wrap=current_word_wrap,
                        theme=DEFAULT_SYNTAX_THEME,
                        scroll_offset_ratio=SCROLL_OFFSET_RATIO,
                        match_highlight_color=MATCH_HIGHLIGHT_COLOR,
                        match_highlight_bgcolor=MATCH_HIGHLIGHT_BGCOLOR,
                        other_match_highlight_color=OTHER_MATCH_HIGHLIGHT_COLOR,
                        other_match_highlight_bgcolor=OTHER_MATCH_HIGHLIGHT_BGCOLOR,
                        other_matches=other_matches,
                        search_matches=self._search_matches or None,
                        search_current_index=self._current_match_index,
                        search_match_color=SEARCH_MATCH_HIGHLIGHT_COLOR,
                        search_match_bgcolor=SEARCH_MATCH_HIGHLIGHT_BGCOLOR,
                        search_current_color=SEARCH_CURRENT_HIGHLIGHT_COLOR,
                        search_current_bgcolor=SEARCH_CURRENT_HIGHLIGHT_BGCOLOR,
                        search_query=self._search_query,
                    )

                    # Scroll to the current search match if there is one
                    deferred_scroll = False
                    if (
                        0
                        <= self._current_match_index
                        < len(self._search_matches)
                    ):
                        if renderer is SourceCodeRenderer:
                            match_line = self._search_matches[
                                self._current_match_index
                            ][0]
                            scroll_offset = (
                                self.size.height // SCROLL_OFFSET_RATIO
                            )
                            scroll_y = match_line - scroll_offset
                        else:
                            # Rendered output has no source-line mapping, so
                            # scroll once the widget has rendered the highlight.
                            # Avoid an intermediate scroll to the top first.
                            self.call_after_refresh(
                                self._scroll_to_rendered_match, _code_view
                            )
                            deferred_scroll = True

                    # Calculate column position for editor if we have a match
                    if data.match_string and data.line_num > 0:
                        with open(data.file, "r", encoding="utf-8") as f:
                            lines = f.readlines()
                            if data.line_num <= len(lines):
                                line = lines[data.line_num - 1]
                                escaped_pattern = re.escape(data.match_string)
                                match = re.search(escaped_pattern, line)
                                if match:
                                    # Store column position for editor (emacs uses 1-indexed columns)
                                    data.column = match.span()[0] + 1

                    # Scroll to the appropriate position
                    if not deferred_scroll and (
                        data.line_num > 0 or self._search_matches
                    ):
                        code_view_container.scroll_to(
                            y=max(0, scroll_y), animate=False
                        )

                    break  # Stop after first matching renderer

        except (OSError, UnicodeDecodeError, IndexError) as e:
            # OSError: file read errors
            # UnicodeDecodeError: binary files or encoding issues
            # IndexError: line_num out of range

            # Check if widget already exists, if so just update it
            try:
                code_view = code_view_container.query_one("#code", Static)
            except (NoMatches, WrongType):
                # Widget doesn't exist, create and mount it
                code_view = Static(id="code", expand=True)
                code_view_container.mount(code_view)

            # Show user-friendly message for binary files, traceback for other errors
            if isinstance(e, UnicodeDecodeError):
                message = Text()
                message.append("\n\n")
                message.append(
                    "  This file cannot be displayed  \n", style="bold red"
                )
                message.append("\n")
                message.append(f"  {data.file.name}", style="dim")
                message.append(" appears to be a binary file.\n", style="dim")
                code_view.update(message)
                self._error_title: str | None = "Binary file"
            else:
                code_view.update(
                    Traceback(theme=DEFAULT_TRACEBACK_THEME, width=None)
                )
                # Store error for title update after _rendering flag is cleared
                self._error_title = f"ERROR: {type(e).__name__}"
        else:
            self._error_title = None

    def _scroll_to_rendered_match(self, code_view: Static) -> None:
        """Scroll a rendered document to its current search match.

        Rendered view modes do not map matches to source lines, so the
        highlighter records the rendered line of the current match while the
        widget draws. This runs after the refresh that triggered that draw.
        """
        highlighter = getattr(code_view, "_search_highlighter", None)
        if highlighter is None or highlighter.current_match_line is None:
            return
        try:
            code_view_container = self.query_one("#code-view", VerticalScroll)
        except (NoMatches, WrongType):
            return
        scroll_offset = self.size.height // SCROLL_OFFSET_RATIO
        scroll_y = highlighter.current_match_line - scroll_offset
        code_view_container.scroll_to(y=max(0, scroll_y), animate=False)

    def _compute_search_matches(
        self, file_path: Path
    ) -> list[tuple[int, int, int]]:
        """Return (line, start, end) tuples for every match (case-insensitive)."""
        matches: list[tuple[int, int, int]] = []
        if not self._search_query:
            return matches
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                lines = f.readlines()
        except (OSError, UnicodeDecodeError):
            return matches

        pattern = re.compile(re.escape(self._search_query), re.IGNORECASE)
        for line_num, line in enumerate(lines, start=1):
            for match in pattern.finditer(line):
                matches.append((line_num, match.start(), match.end()))
        return matches

    def _refresh_current_view(self) -> None:
        """Re-render the currently displayed file, if any."""
        if self._current_data is None or self._rendering:
            return
        self._rendering = True
        try:
            self._render_file(self._current_data)
        finally:
            self._rendering = False

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "search-input":
            self._update_search(event.value)

    def _set_search_mode(self, active: bool) -> None:
        """Switch between normal and Find-mode bindings."""
        if self._search_mode == active:
            return
        self._search_mode = active
        bindings = self._find_mode_bindings if active else self._normal_bindings
        self._bindings = BindingsMap(bindings)
        self.refresh_bindings()

    def _accept_search(self) -> None:
        """Keep search highlights and return focus to the file list."""
        self.remove_class("-searching")
        self._set_search_mode(False)
        self.query_one(ListView).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "search-input":
            self._accept_search()

    def action_accept_search(self) -> None:
        """Accept the search from the Find input."""
        self._accept_search()

    def _update_search(self, query: str) -> None:
        """Update the active search query and refresh highlights."""
        self._search_query = query
        if query:
            self._last_search = query
        if not query:
            self._search_matches = []
            self._current_match_index = -1
        else:
            file_path = self._current_data.file if self._current_data else None
            self._search_matches = (
                self._compute_search_matches(file_path) if file_path else []
            )
            self._current_match_index = 0 if self._search_matches else -1
        self._refresh_current_view()

    def action_search(self) -> None:
        """Open the search input, defaulting to the last used search string."""
        search_input = self.query_one("#search-input", Input)
        self.add_class("-searching")
        self._set_search_mode(True)
        if self._last_search:
            search_input.value = self._last_search
        search_input.cursor_position = len(search_input.value)
        search_input.focus()
        if self._last_search and self._search_query != self._last_search:
            self._update_search(self._last_search)

    def action_search_next(self) -> None:
        """Move to the next search match."""
        if not self._search_query:
            self.action_search()
            return
        if not self._search_matches:
            return
        self._current_match_index = (self._current_match_index + 1) % len(
            self._search_matches
        )
        self._refresh_current_view()

    def action_search_prev(self) -> None:
        """Move to the previous search match."""
        if not self._search_query:
            self.action_search()
            return
        if not self._search_matches:
            return
        self._current_match_index = (self._current_match_index - 1) % len(
            self._search_matches
        )
        self._refresh_current_view()

    def action_clear_search(self) -> None:
        """Clear the active search and its highlights."""
        was_searching = self.has_class("-searching")
        if not was_searching and not self._search_query:
            return
        self.remove_class("-searching")
        if was_searching:
            self._set_search_mode(False)
        search_input = self.query_one("#search-input", Input)
        search_input.value = ""
        self._search_query = ""
        self._search_matches = []
        self._current_match_index = -1
        self.query_one(ListView).focus()
        self._refresh_current_view()

    def action_toggle_files(self) -> None:
        """Called in response to key binding. Cycles through narrow -> wide -> hidden."""
        if self.file_list_state == "narrow":
            self.file_list_state = "wide"
        elif self.file_list_state == "wide":
            self.file_list_state = "hidden"
        else:  # hidden
            self.file_list_state = "narrow"

    def action_toggle_wrap(self) -> None:
        """Toggle word wrap in the code viewer."""
        self.word_wrap = not self.word_wrap

    def action_toggle_view_mode(self) -> None:
        """Toggle between source and markdown view."""
        self.view_mode = "markdown" if self.view_mode == "source" else "source"

    def action_next_item(self) -> None:
        """Move to the next item in the list."""
        list_view = self.query_one(ListView)
        list_view.action_cursor_down()

    def action_prev_item(self) -> None:
        """Move to the previous item in the list."""
        list_view = self.query_one(ListView)
        list_view.action_cursor_up()

    def action_next_file(self) -> None:
        """Move to the next file in the list."""
        list_view = self.query_one(ListView)
        highlighted_item = list_view.highlighted_child
        if not isinstance(highlighted_item, FileListItem):
            return

        current_file = highlighted_item.data.file
        # Find the index of the first item with a different file after current
        current_index = list_view.index
        if current_index is None:
            return
        children = [
            child
            for child in list_view.children
            if isinstance(child, FileListItem)
        ]
        for i, child in enumerate(children):
            if i > current_index and child.data.file != current_file:
                list_view.index = i
                return

    def action_prev_file(self) -> None:
        """Move to the previous file in the list."""
        list_view = self.query_one(ListView)
        highlighted_item = list_view.highlighted_child
        if not isinstance(highlighted_item, FileListItem):
            return

        current_file = highlighted_item.data.file
        current_index = list_view.index
        if current_index is None:
            return
        children = [
            child
            for child in list_view.children
            if isinstance(child, FileListItem)
        ]
        # Scan backward to find the file group immediately before the current one
        prev_file = None
        for i in range(current_index - 1, -1, -1):
            if children[i].data.file != current_file:
                prev_file = children[i].data.file
                break
        if prev_file is None:
            return
        # Jump to the first occurrence of that file
        for i, child in enumerate(children):
            if child.data.file == prev_file:
                list_view.index = i
                return

    def action_edit_file(self) -> None:
        """Edit the file."""
        list_view: ListView = self.query_one(ListView)
        item = list_view.highlighted_child
        if isinstance(item, FileListItem):
            editor = os.getenv("EDITOR", "nano")
            # Handle editors with arguments (e.g., "emacs -nw")
            editor_parts = shlex.split(editor)

            # Add line number and column support for emacs
            if "emacs" in editor_parts[0].lower() and item.data.line_num:
                if item.data.column:
                    # Jump to specific line and column: +linenum:column
                    editor_parts.append(
                        f"+{item.data.line_num}:{item.data.column}"
                    )
                else:
                    # Jump to line only: +linenum
                    editor_parts.append(f"+{item.data.line_num}")

            editor_parts.append(str(item.data.file))

            with self.suspend():
                # Pass terminal handles explicitly so editor can interact with terminal
                subprocess.run(
                    editor_parts,
                    check=False,
                    stdin=sys.__stdin__,
                    stdout=sys.stdout,
                    stderr=sys.stderr,
                )
