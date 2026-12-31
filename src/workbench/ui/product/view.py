"""curses drawing of a :class:`ProductModel` (reuses the G1 cell/colour mapping)."""
from __future__ import annotations

import curses

from wcwidth import wcswidth

from workbench.contracts.v1 import PaneId
from workbench.ui.product.layout import DEFAULT_LAYOUT, Layout
from workbench.ui.product.model import HELP_LINES, PROMPT_LINES, PROMPT_NO, PROMPT_YES, ProductModel, pane_boxes
from workbench.ui.terminal_g1.app import _ColorPairs, _attributes


def pane_rects(rows: int, cols: int, layout: Layout = DEFAULT_LAYOUT,
               zoom: PaneId | None = None,
               active_agent: PaneId = PaneId.MANAGER_OMP) -> dict[PaneId, tuple[int, int, int, int]]:
    """Visible full-width agent tab and host boxes, or one zoomed pane."""
    return pane_boxes(rows, cols, layout, zoom, active_agent)


_KEPT_FORMAT = frozenset("\u200d")  # ZWJ: keeps emoji sequences in titles and notices intact


def _drawable(ch: str) -> str:
    """``ch`` itself, or a space for anything non-printable: control characters and invisible or bidi format
    characters (U+202E, U+2066, U+200B ...) that untrusted text could use to spoof what is shown. Printable
    combining marks and variation selectors stay; of the format characters only ZWJ is kept."""
    return ch if ch.isprintable() or ch in _KEPT_FORMAT else " "


def _clip_cells(text: str, width: int) -> str:
    """The longest prefix of ``text`` that fits ``width`` terminal cells, control characters blanked to
    spaces; a wide character that would straddle the limit is dropped, zero-width characters cost no cell."""
    out, used = [], 0
    for ch in map(_drawable, text):
        size = max(wcswidth(ch), 0)
        if used + size > width:
            break
        out.append(ch)
        used += size
    return "".join(out)


def _put(win: curses.window, y: int, x: int, text: str, width: int, attr: int = 0) -> None:
    clipped = _clip_cells(text, max(0, width))  # curses counts characters, so clip by cells first
    try:
        win.addnstr(y, x, clipped, len(clipped), attr)
    except curses.error:
        pass


def draw(win: curses.window, model: ProductModel, colors: _ColorPairs) -> None:
    rows, cols = win.getmaxyx()
    model.shell_tabs.shown = False
    win.erase()
    if model.menu_open:
        model.menu_draw_failed = True
    if model.too_small():
        _cursor(False)
        _put(win, 0, 0, f"terminal too small ({cols}x{rows}); resize", cols - 1)
        win.refresh()
        return
    # Dim at draw time. A later whole-row chgat strips the ACS flag from box glyphs.
    dim = curses.A_DIM if model.menu_open or (model.host_panel and model.shell_tabs.wide) else 0
    line1, line2 = model.status_lines()
    _put(win, 0, 0, line1, cols - 1, dim or curses.A_BOLD)
    _put(win, 1, 0, line2, cols - 1, dim or (curses.A_BOLD | curses.A_REVERSE if model.isolation_warning() else 0))
    for pane, (top, left, height, width) in model.visible_boxes().items():
        focused = pane is model.focus
        border = curses.A_BOLD if focused and not dim else curses.A_DIM
        try:
            win.addch(top, left, curses.ACS_ULCORNER, border)
            win.addch(top + height - 1, left, curses.ACS_LLCORNER, border)
            win.addch(top, left + width - 1, curses.ACS_URCORNER, border)
            win.addch(top + height - 1, left + width - 1, curses.ACS_LRCORNER, border)
            for x in range(left + 1, left + width - 1):
                win.addch(top, x, curses.ACS_HLINE, border)
                win.addch(top + height - 1, x, curses.ACS_HLINE, border)
            for y in range(top + 1, top + height - 1):
                win.addch(y, left, curses.ACS_VLINE, border)
                win.addch(y, left + width - 1, curses.ACS_VLINE, border)
        except curses.error:
            pass
        if pane is PaneId.HOST_SHELL:
            buttons = model.host_buttons()
            for role, y, x, label in buttons:
                active = role == model.host_control().get("executor")
                _put(win, y, x, label, len(label), dim or (curses.A_BOLD | (curses.A_REVERSE if active else 0)))
            tabs = model.shell_tabs.buttons(width)
            for action, x, cells, label in tabs:
                active = action in (model.shell_tabs.selected, "list")
                _put(win, top, left + x, label, cells, dim or (curses.A_BOLD | (curses.A_REVERSE if active else 0)))
            if tabs and model.scrolled(pane):
                _, x, cells, _ = tabs[-1]
                _put(win, top, left + x + cells, " [SCROLL]", max(0, width - 20 - x - cells), curses.A_BOLD)
            if not tabs:
                _put(win, top, left + 2, model.pane_title(pane), width - (23 if buttons else 4),
                     curses.A_BOLD | (curses.A_REVERSE if focused else 0))
        else:
            for tab, tab_left, tab_width, label in model.agent_tabs():
                attr = curses.A_BOLD | curses.A_REVERSE if tab is model.active_agent else curses.A_DIM
                _put(win, top, tab_left, label, tab_width, dim or attr)
        screen = model.view_for(pane).screen
        inner_rows, inner_cols = height - 2, width - 2
        selected = model.selection_spans(pane, inner_rows)  # drag-to-copy highlight (reverse video)
        for y, line in enumerate(model.pane_lines(pane, inner_rows)):
            span = selected.get(y)
            for x in range(min(inner_cols, screen.columns)):
                cell = line.get(x, screen.default_char)
                if not cell.data:
                    continue
                cell_width = wcswidth(cell.data)
                if cell_width < 0 or x + cell_width > inner_cols:
                    continue
                attr = _attributes(cell, colors)
                if span is not None and span[0] <= x + max(cell_width, 1) - 1 and x <= span[1]:
                    attr ^= curses.A_REVERSE
                try:
                    win.addstr(top + 1 + y, left + 1 + x, cell.data, dim or attr)
                except curses.error:
                    pass
        _draw_exit_notice(win, model, pane, top, left, height, width)
    if model.host_panel and model.shell_tabs.wide:
        from .shell_panel import dashboard, dialog
        _cursor(False)
        tabs = model.shell_tabs
        model.host_panel.painted_tabs = None
        frame = dialog(tabs) if tabs.mode else dashboard(tabs)
        if (rows, cols) == (model.rows, model.cols) and _draw_shell_frame(win, colors, frame):
            if tabs.mode:
                tabs.painted()
            else:
                model.host_panel.hits = tuple(frame.hits)
                model.host_panel.painted_tabs = tabs.panel_identity()
        return
    if model.host_panel and model.shell_tabs.mode == "rename":
        _cursor(False)
        _draw_rename(win, model, rows, cols)
    elif model.host_panel:
        _cursor(False)
        win.erase()
        if model.shell_tabs.mode:
            try:
                for y, line in enumerate(model.panel_lines()):
                    if y >= rows or _clip_cells(line, cols - 1) != line:
                        return
                    if line:
                        win.addnstr(y, 0, line, len(line), curses.A_BOLD if y == 0 else 0)
                win.refresh()
            except curses.error:
                return
            model.shell_tabs.painted()
            return
        if model.shell_tabs.tabs:
            model.host_panel.painted_tabs = None
            accent = _shell_color(colors, "cyan")
            entries = model.shell_tabs.visible_tabs()
            try:
                for y, line in enumerate(model.panel_lines()):
                    text = _clip_cells(line, cols - 1)
                    attr = 0
                    if y == 0:
                        attr = curses.A_REVERSE | curses.A_BOLD
                    elif 1 <= y <= len(entries):
                        if entries[y - 1][1] == model.shell_tabs.selected and model.shell_tabs.current:
                            attr = curses.A_REVERSE | curses.A_BOLD | accent
                    elif text.startswith("─ ") or y >= rows - 3:
                        attr = curses.A_BOLD | accent
                    elif y == len(entries) + 2:
                        attr = curses.A_BOLD
                    if text:  # ncurses rejects addnwstr("", 0). erase() already cleared padding rows.
                        win.addnstr(y, 0, text, len(text), attr)
                win.refresh()
            except curses.error:
                return
            model.host_panel.painted_tabs = model.shell_tabs.panel_identity()
            return
        for y, line in enumerate(model.panel_lines()):
            _put(win, y, 0, line, cols - 1, curses.A_REVERSE if y == 0 or y >= rows - 2 else 0)
    elif model.help_open:
        _cursor(False)
        _draw_help(win, rows, cols)
    elif model.takeover_prompt is not None:
        _cursor(False)
        _draw_takeover_prompt(win, model)
        _put(win, rows - 1, 0, model.footer(), cols - 1, curses.A_BOLD)
    elif model.kill_confirm_open:
        _cursor(False)
        _draw_box(win, rows, cols, model.kill_confirm_lines())
        _put(win, rows - 1, 0, model.footer(), cols - 1, curses.A_BOLD)
    elif model.stop_confirm_open:
        _cursor(False)
        _draw_box(win, rows, cols, model.stop_confirm_lines())
        _put(win, rows - 1, 0, model.footer(), cols - 1, curses.A_BOLD)
    elif model.pause_confirm_open:
        _cursor(False)
        _draw_box(win, rows, cols, model.pause_confirm_lines())
        _put(win, rows - 1, 0, model.footer(), cols - 1, curses.A_BOLD)
    elif model.menu_open:
        _cursor(False)
        from .shell_panel import palette
        if (rows, cols) == (model.rows, model.cols) and _draw_shell_frame(win, colors, palette(model)):
            model.menu_draw_failed = False
            return
        win.erase()
        _put(win, 0, 0, "명령 메뉴 갱신 중 · Esc 취소", cols - 1, curses.A_BOLD)
    else:
        _cursor(not model.scrolled(model.focus) and not model.view_for(model.focus).screen.cursor.hidden)
        _put(win, rows - 1, 0, model.footer(), cols - 1, curses.A_BOLD if model.notice else 0)
        _place_cursor(win, model, rows, cols)
    try:
        win.refresh()
    except curses.error:
        pass


def _shell_color(colors, fg, bg="default"):
    try:
        number = colors.pair(fg, bg) if hasattr(colors, "pair") else 0
        return curses.color_pair(number) if number else 0
    except (curses.error, ValueError, OverflowError):
        return 0


def _draw_shell_frame(win, colors, frame):
    def pair(fg, bg="default"):
        return _shell_color(colors, fg, bg)

    bold = curses.A_BOLD
    styles = {"": 0, "bold": bold, "muted": curses.A_DIM, "line": pair("cyan"),
              "accent": bold | pair("cyan"), "ready": bold | pair("green"),
              "warning": bold | pair("brown"), "danger": bold | pair("red"), "selected": bold | curses.A_REVERSE,
              "banner": bold | (pair("black", "cyan") or curses.A_REVERSE)}
    try:
        margin = " " * (frame.width + 2)
        for y in (frame.top - 1, frame.top + frame.height):
            win.addnstr(y, frame.left - 1, margin, len(margin), 0)
        for y, spans in enumerate(frame.rows(), frame.top):
            win.addnstr(y, frame.left - 1, " ", 1, 0)
            win.addnstr(y, frame.left + frame.width, " ", 1, 0)
            for x, text, style in spans:
                if text:
                    if _clip_cells(text, frame.width - x) != text:
                        return False
                    win.addnstr(y, frame.left + x, text, len(text), styles[style])
        if frame.caret:
            win.move(*frame.caret)
        win.refresh()
    except curses.error:
        return False
    return True


def _draw_exit_notice(win: curses.window, model: ProductModel, pane: PaneId, top: int, left: int, height: int,
                      width: int) -> None:
    """Exited OMP pane (C-D62): its last screen stays; the notice fills the bottom inner rows (reverse video)."""
    inner_rows, inner_cols = height - 2, width - 2
    lines = model.restart_notice_lines(pane, inner_cols)[-max(1, inner_rows // 2):]
    for i, line in enumerate(lines):
        y = top + height - 1 - len(lines) + i
        _put(win, y, left + 1, line + " " * max(0, inner_cols - wcswidth(line)), inner_cols,
             curses.A_BOLD | curses.A_REVERSE)


def _place_cursor(win: curses.window, model: ProductModel, rows: int, cols: int) -> None:
    top, left, height, width = model.visible_boxes()[model.focus]
    screen = model.view_for(model.focus).screen
    # A hidden caret (Pi/OMP draw their own) still moves: the outer terminal anchors IME preedit there (AC-T03).
    if model.scrolled(model.focus) or model.pane_exited(model.focus):
        return
    try:
        win.move(top + 1 + min(height - 3, max(0, screen.cursor.y)),
                 left + 1 + min(width - 3, max(0, screen.cursor.x)))
    except curses.error:
        pass


def _draw_takeover_prompt(win: curses.window, model: ProductModel) -> None:
    """The small direct-input prompt (AC-T05) at the geometry the model hit-tests clicks with."""
    top, left, height, width = model.takeover_box()
    for y in range(height):
        _put(win, top + y, left, " " * width, width, curses.A_REVERSE)
    for i, line in enumerate(PROMPT_LINES):
        _put(win, top + 1 + i, left + 2, line, width - 4, curses.A_REVERSE | (curses.A_BOLD if i == 0 else 0))
    for label, (row, start, end) in zip((PROMPT_YES, PROMPT_NO), model.takeover_buttons()):
        _put(win, row, start, label, end - start, curses.A_BOLD)


def _draw_help(win: curses.window, rows: int, cols: int) -> None:
    width = min(cols - 2, max(len(line) for line in HELP_LINES) + 4)
    height = min(rows - 2, len(HELP_LINES) + 2)
    top, left = max(0, (rows - height) // 2), max(0, (cols - width) // 2)
    for y in range(height):
        _put(win, top + y, left, " " * width, width, curses.A_REVERSE)
    for i, line in enumerate(HELP_LINES[:height - 2]):
        _put(win, top + 1 + i, left + 2, line, width - 4, curses.A_REVERSE)


def _draw_rename(win: curses.window, model: ProductModel, rows: int, cols: int) -> None:
    lines = model.panel_lines()
    width = min(72, cols)
    height = len(lines) + 2
    host = model.visible_boxes().get(PaneId.HOST_SHELL)
    center = host[0] + host[2] // 2 if host else rows // 2
    top = max(0, min(rows - height, center - height // 2))
    left = (cols - width) // 2
    for y in range(top, top + height):
        _put(win, y, left, " " * width, width, curses.A_REVERSE)
    for index, line in enumerate(lines):
        attr = curses.A_REVERSE | (curses.A_BOLD if index == 0 else 0)
        if index == 3:
            _put(win, top + 1 + index, left + 2, " " * (width - 4), width - 4)
            attr = curses.A_BOLD
        _put(win, top + 1 + index, left + 2, line, width - 4, attr)


def _draw_box(win: curses.window, rows: int, cols: int, lines: list[str]) -> None:
    """A centred reverse-video box of text lines (the host terminal kill confirmation, C-D63)."""
    width = min(cols - 2, max(wcswidth(line) for line in lines) + 4)
    height = min(rows - 2, len(lines) + 2)
    top, left = max(0, (rows - height) // 2), max(0, (cols - width) // 2)
    for y in range(height):
        _put(win, top + y, left, " " * width, width, curses.A_REVERSE)
    for i, line in enumerate(lines[:height - 2]):
        _put(win, top + 1 + i, left + 2, line, width - 4, curses.A_REVERSE | (curses.A_BOLD if i == 0 else 0))


def _cursor(visible: bool) -> None:
    """The hardware caret follows the focused pane's cursor visibility (hidden while help is open)."""
    try:
        curses.curs_set(1 if visible else 0)
    except curses.error:
        pass
