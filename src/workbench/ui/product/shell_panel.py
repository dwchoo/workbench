"""Cell-aligned shell dialogs. Draw, hit testing and text use the same spans."""
from __future__ import annotations

from wcwidth import wcswidth

from .model import HostPanel, _clip
from .shell_tabs import STATES


class Frame:
    def __init__(self, model, width, height):
        self.focus_key = model.host_panel.focus_key if model.host_panel else None
        self.width, self.height = width, height
        self.top = (model.rows - height) // 2
        self.left = (model.cols - width) // 2
        self.hits = []
        self.caret = None
        self.spans = [[] for _ in range(height)]
        self.rule(0, "╭", "╮")
        self.rule(height - 1, "╰", "╯")

    def rule(self, y, start="├", end="┤", split=0, joint="┬"):
        bar = "─" * (self.width - 2)
        if split:
            bar = bar[:split - 1] + joint + bar[split:]
        self.put(y, 0, start + bar + end, "line")

    def put(self, y, x, text, style="", width=None):
        if width is not None:
            text = _clip(text, width)
            text += " " * (width - wcswidth(text))
        self.spans[y].append((x, text, style))

    def hit(self, y, x, width, action):
        self.hits.append((self.top + y, self.left + x, self.left + x + width, action))

    def key(self, y, x, label, style="accent"):
        key = label[1].lower().encode()
        if key == self.focus_key:
            self.put(y, x - 1, "▶", "accent")
            style = "banner"
        self.put(y, x, label, style)
        self.hit(y, x, wcswidth(label), key)

    def rows(self):
        for y, parts in enumerate(self.spans):
            if parts and parts[0][0] == 0:
                yield parts
                continue
            row = [(0, "│", "line")]
            cursor = 1
            for x, text, style in sorted(parts):
                if x > cursor:
                    row.append((cursor, " " * (x - cursor), ""))
                row.append((x, text, style))
                cursor = x + wcswidth(text)
            if cursor < self.width - 1:
                row.append((cursor, " " * (self.width - 1 - cursor), ""))
            row.append((self.width - 1, "│", "line"))
            yield row

    def lines(self):
        return ["".join(text for _, text, _ in row) for row in self.rows()]


def status(row):
    state = row.get("state")
    tone = "ready" if state in ("ready", "remote_ready") else "muted" if state == "closed" else "warning"
    return "● " + STATES.get(state, "미확인"), tone


def dashboard(tabs):
    m = tabs.model
    w, h = min(96, m.cols - 4), tabs.panel_height
    frame = Frame(m, w, h)
    split = w * 2 // 5
    panel = m.host_panel
    info = HostPanel(page=max(0, panel.page - 2))
    details = [tabs.section("선택한 셸"), *m.shell_details()]
    body = info.layout(h - 7, w - 4, "", details, "")[1:-2]
    panel.last = info.last + 2
    panel.page = min(panel.page, panel.last)
    title = f"  ◆  셸 상세    {len(tabs.tabs)}개"
    page = f"{'정보' if panel.page else '개요'}   {panel.page + 1} / {panel.last + 1}  "
    frame.put(1, 1, title + " " * (w - 2 - wcswidth(title + page)) + page, "banner")
    frame.rule(2, split=0 if panel.page else split)
    if panel.page == 1:
        information(frame, tabs)
    elif panel.page:
        for y, line in enumerate(body, 3):
            frame.put(y, 3, line, "accent" if line.startswith("─ ") else "", w - 6)
    else:
        overview(frame, tabs, split)
    warning = m.boot_wait_text() or m.store_error_text() or m.isolation_warning() or m.important_log_warning()
    frame.rule(h - 7, split=0 if panel.page else split, joint="┴")
    message = "경고 · " + warning if warning else m.notice
    if warning and m.notice:
        message = _clip(message, (w - 9) // 2) + " │ " + m.notice
    if message:
        frame.put(h - 6, 3, message, "warning", w - 6)
    else:
        frame.put(h - 6, 3, "Manager 선택 시 사용자 화면 공유  ·  Worker 전환 시 해제", "muted")
    roles = {r.get("executor") for r in tabs.tabs.values() if r.get("state") != "closed"}
    frame.put(h - 5, 3, "모든 셸 담당", "bold")
    frame.key(h - 5, 18, "[M Manager]", "selected" if roles == {"manager"} else "accent")
    frame.key(h - 5, 32, "[W Worker]", "selected" if roles == {"worker"} else "accent")
    assignment = "혼합" if len(roles) > 1 else (next(iter(roles), None) or "없음").title()
    frame.put(h - 5, 46, f"현재  {assignment}", "muted")
    frame.rule(h - 4)
    frame.key(h - 3, 3, "[R 이름]")
    frame.key(h - 3, 14, "[X 닫기]", "danger")
    frame.key(h - 3, 25, "[N 새 셸]")
    frame.key(h - 3, 38, "[I 개요]" if panel.page else "[I 정보]")
    enter = "실행" if panel.focus_key else "목록" if panel.page else "정보"
    frame.put(h - 2, 3, f"↑↓ j/k 선택   Enter {enter}   Tab 이동   PgUp/Dn 페이지   Esc 뒤로", "muted")
    return frame


def information(frame, tabs):
    row, m = tabs.current, tabs.model
    w = frame.width
    split = w // 2
    for y in range(3, frame.height - 8):
        frame.put(y, split, "│", "line")
    frame.put(3, 3, "─ 선택한 셸", "accent")
    frame.put(3, split + 3, "공유 안내", "accent")
    task = " ".join(str(row.get(k) or "") for k in ("task_id", "task_status", "task_summary")).strip()
    left = [row.get("title") or "선택 대기", row.get("ssh_destination") or "Local",
            "상태  " + status(row)[0], "실행  " + (row.get("owner") or "없음"),
            "작업  " + (task or "없음"), row.get("signal") or ""]
    pid = (m.state.get("backend") or {}).get("pid")
    phase = m.state.get("phase") or (f"PID {pid}" if pid else "상태 미확인")
    right = [tabs.sharing(row), "다음 담당  " + (row.get("executor") or "-").title(),
             "시스템 상태", "Backend  " + str(phase),
             "Manager  " + m._editor_label("manager"), "Worker  " + m._editor_label("worker")]
    if not row:
        left = ["선택 대기"] + [""] * 5
        right[:2] = ["", ""]
    for i, (a, b) in enumerate(zip(left, right), 4):
        frame.put(i, 3, a, "bold" if i == 4 else "", split - 5)
        frame.put(i, split + 3, b, "accent" if i == 6 else "", w - split - 5)


def overview(frame, tabs, split):
    w, h = frame.width, frame.height
    right, space = split + 3, w - split - 6
    for y in range(3, h - 7):
        frame.put(y, split, "│", "line")
    frame.put(3, 3, "셸 담당 이름", "accent")
    frame.put(3, split - 13, "상태", "muted")
    for y, (index, sid) in enumerate(tabs.visible_tabs(), 4):
        frame.hit(y, 2, split - 3, sid)
        row = tabs.tabs[sid]
        active = sid == tabs.selected and tabs.current
        marker = "▶" if active else " "
        alert = "!" if row.get("signal") else "•" if sid in tabs.unread else " "
        name = row.get("title") or row.get("kind", "Shell")
        label, tone = status(row)
        role = "-" if row.get("state") == "closed" else (row.get("executor") or "?")[0].upper()
        frame.put(y, 2, f"{marker} {index:02} {role} {alert} {name}", "selected" if active else "", split - 15)
        frame.put(y, split - 13, label, "selected" if active else tone, 12)
    row = tabs.current
    if not row:
        frame.put(3, right, "선택 대기", "accent")
        return
    frame.put(3, right, row.get("title") or "Shell", "accent", space)
    label, tone = status(row)
    remote = row.get("ssh_destination")
    kind = "SSH" if remote or row.get("kind") == "ssh" else "Local"
    frame.put(4, right, label, tone)
    frame.put(4, right + 14, kind + ("  " + remote if remote else ""), "bold", space - 14)
    frame.put(5, right, "─" * space, "muted")
    owner = (row.get("owner") or "없음").title()
    role = (row.get("executor") or "?").title()
    frame.put(6, right, f"실행  {owner}    다음  {role}", "bold", space)
    frame.put(7, right, tabs.sharing(row), "accent" if role == "Manager" else "", space)
    notes = ["다른 탭 Manager 공유 중"] if tabs.other_shared() else []
    if row.get("task_id"):
        notes.extend(["작업  " + str(row.get("task_status") or row["task_id"]), row.get("task_summary")])
    if row.get("signal"):
        notes.append("신호  " + str(row["signal"]))
    if row.get("kind") == "ssh":
        notes.append("E 초기화 · D 수동 복귀")
    for y, note in enumerate(filter(None, notes), 9):
        if y < h - 7:
            frame.put(y, right, str(note), "", space)


def dialog(tabs):
    lines = tabs.lines()
    rename = tabs.mode == "rename"
    title = {"rename": "이름 변경", "close": "셸 닫기", "enable": "SSH 초기화", "creating": "셸 생성"}[tabs.mode]
    if rename and len(lines) > 1:
        title = lines.pop(0)
    if tabs.mode in ("close", "enable") and len(lines) == 7:
        lines[1:3] = ["ID  " + lines[1] + lines[2]]
    width = 74
    frame = Frame(tabs.model, width, len(lines) + 6)
    frame.put(1, 1, "  ◆  " + title, "banner", width - 2)
    frame.rule(2)
    for y, line in enumerate(lines[:-1], 3):
        style = "bold" if y == 3 else ""
        if rename and y >= 5:
            style = "selected" if line.endswith("▏") else "accent"
            if line.endswith("▏"):
                frame.caret = (frame.top + y, frame.left + 3 + wcswidth(line[:-1]))
        if not rename and y == 4:
            style = "muted"
        frame.put(y, 3, line, style, width - 6)
    frame.rule(frame.height - 3)
    frame.put(frame.height - 2, 3, lines[-1], "danger" if tabs.mode == "close" else "accent")
    return frame


def palette(model):
    from .model import MENU_DIGITS, HELP_LINES
    w, h, compact, size = model.palette_geometry()
    frame = Frame(model, w, h)
    if model.menu_help is not None:
        help_page = model.menu_help
        lines = help_page.layout(h - 3, w - 2, "", list(HELP_LINES), "")
        title = f"  명령 메뉴 · 도움말  {help_page.page + 1}/{help_page.last + 1}"
        frame.put(1, 1, title, "banner", w - 2)
        frame.rule(2)
        for y, line in enumerate(lines[1:-2], 3):
            frame.put(y, 2, line, "", w - 4)
        frame.rule(h - 3)
        guide = "↑↓ k/h↑ j/l↓ Esc 목록" if compact else "↑↓ PgUp/Dn   k/h 이전   j/l 다음   Esc 목록"
        frame.put(h - 2, 2, model.menu_warning or guide, "warning" if model.menu_warning else "accent", w - 4)
        return frame
    items = model.palette_items()
    count = f"{model.menu_index + 1 if items else 0}/{len(items)}"
    title = "  ◆ 명령 메뉴" if compact else "  ◆  명령 메뉴     Ctrl-]  ? / Space"
    frame.put(1, 1, title + " " * (w - wcswidth(title + count) - 4) + count + "  ", "banner")
    query = model.menu_query
    prompt = "/ 검색" if query is None else "검색  " + query + "▏"
    if query is None and not compact:
        prompt += "    키 또는 작업 이름 입력"
    frame.put(2, 2, prompt, "accent", w - 4)
    frame.rule(3)
    if not compact:
        frame.put(4, 2, "바로 분류  prefix 키       작업", "accent")
    start = max(0, min(model.menu_index - size // 2, len(items) - size))
    if not items:
        frame.put(4 if compact else 5, 2, "검색 결과 없음", "warning")
    for y, (idx, (_, label, key, alias)) in enumerate(items[start:start + size], 4 if compact else 5):
        active = y - (4 if compact else 5) + start == model.menu_index
        digit = MENU_DIGITS[idx] if idx < 10 else " "
        marker = "▶" if active else " "
        category = ("제어" if idx in (2, 3, 4, 10, 11, 12) else "탐색" if idx >= 13 else "화면")
        keys = (alias or key) if compact else key + (f" / {alias}" if alias else "")
        left = f"{marker} {digit}   {category}  " if not compact else f"{marker}{category} "
        text = left + keys.ljust(8 if compact else 16) + label
        frame.put(y, 1, text, "selected" if active else "", w - 2)
    frame.rule(h - 3)
    if query is not None:
        guide = "↑↓ 이동 Enter 실행 Esc" if compact else "↑↓ 이동    Enter 실행    Esc 취소"
    elif compact:
        guide = "↑↓ j/k h/l쪽 Enter Esc"
    else:
        guide = "↑↓ j/k 이동  h/l 페이지  Enter 실행  / 검색  Esc 취소"
        if wcswidth(guide + "    숫자 바로 실행") <= w - 4:
            guide += "    숫자 바로 실행"
    frame.put(h - 2, 2, model.menu_warning or guide, "warning" if model.menu_warning else "accent", w - 4)
    return frame
