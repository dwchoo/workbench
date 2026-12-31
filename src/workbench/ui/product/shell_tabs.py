"""Primary TUI shell tabs. Keep the original Host view and its wire identity intact."""
from __future__ import annotations

import base64
import codecs
from collections import deque
from uuid import UUID

from wcwidth import wcswidth

from workbench.contracts.ui_v1 import ClientType
from workbench.contracts.v1 import PaneId
from .input import PASTE_END, PASTE_START, Mouse, Paste, Passthrough

HOST = PaneId.HOST_SHELL
RESELECT = "대상 변경 · 탭을 다시 선택하세요"
CLOSED_RESELECT = "닫기 완료 · 셸 다시 선택"
STATES = {"remote_login": "로그인", "login": "로그인", "remote_ready": "원격 준비",
          "connecting": "연결 중", "manual": "수동", "ready": "준비", "running": "실행 중",
          "unknown": "미확인", "closed": "종료"}


def _uuid(value):
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    except ValueError:
        return False


class ShellTabs:
    def __init__(self, model):
        self.model = model
        self.selected = "main"
        self.generation = None
        self.tabs = {}
        self.views = {}
        self.main_session = None
        self.legacy = None
        self.early = deque()
        self.early_bytes = 0
        self.unread = set()
        self.pending = {}
        self.created = None
        self.created_generation = None
        self.focus_new = False
        self.creating = None
        self.mode = ""
        self.last_press = None
        self.rename_pending = None
        self.name = ""
        self.target = None
        self.shown = False
        self.sent_sizes = {}
        self.await_state = set()

    @property
    def extra(self):
        return self.selected != "main"

    @property
    def current(self):
        row = self.tabs.get(self.selected, {})
        if self.extra and row.get("generation") != self.generation:
            return {}
        return row

    @property
    def view(self):
        return self.views[self.selected] if self.extra else self.model.panes[HOST]

    def cycle(self, step):
        ids = list(self.tabs)
        if ids:
            i = ids.index(self.selected) if self.selected in ids else (-1 if step > 0 else 0)
            self.select(ids[(i + step) % len(ids)])

    def select(self, sid):
        if sid not in self.tabs or (sid == self.selected and self.current):
            return
        m = self.model
        m._clear_selection()
        m._cancel_ctrl_d()
        m._views.pop(HOST, None)
        if m.scroll_pane is HOST:
            m.exit_scroll()
        m.takeover_prompt = None
        m.stop_confirm = None
        m.kill_confirm_open = False
        self.cancel()
        self.generation = self.tabs[sid]["generation"]
        self.selected = sid
        if m.notice in (RESELECT, CLOSED_RESELECT):
            m.notice = ""
        self.unread.discard(sid)

    def sync(self, snapshot):
        from .model import HOST_SCROLLBACK, PaneScreen, PaneView

        rows = snapshot.get("shell_tabs")
        self.main_session = (snapshot.get("panes") or {}).get(HOST.value, {}).get("session_id")
        if isinstance(rows, list):
            self.legacy = False
        elif self.legacy is None:
            self.legacy = True
        if not isinstance(rows, list):
            self.tabs = {}
            self.cancel()
            return
        tabs = {r["shell_id"]: dict(r) for r in rows if isinstance(r, dict)
                and (r.get("shell_id") == "main" or _uuid(r.get("shell_id")))
                and type(r.get("generation")) is int}
        height, width = self.model.sizes[HOST]
        for sid, row in tabs.items():
            if sid == "main" or self.tabs.get(sid, {}).get("generation") == row["generation"]:
                continue
            screen = PaneScreen(width, height, history=HOST_SCROLLBACK,
                                reply=lambda data, key=sid, gen=row["generation"]: self._reply(key, gen, data))
            view = PaneView(screen, None)
            view.stream = self.model._new_stream(view)
            self.views[sid] = view
        # A vanished selection stays inert until an explicit selection; never redirect typing to main.
        for sid in self.views.keys() - tabs.keys() - {self.selected}:
            del self.views[sid]
        had_selection = bool(self.current)
        self.tabs = tabs
        self.await_state.clear()
        if self.target and self.target != self._target():
            self.shown = False
            self.target = None
        if self.extra and had_selection and not self.current and self.model.notice != CLOSED_RESELECT:
            self.model.notice = RESELECT
        self._finish_creation()
        self.unread.intersection_update(tabs)
        while self.early:
            frame = self.early.popleft()
            self.early_bytes -= len(frame.payload)
            if not self.display(frame, defer=False):
                self.model.on_display(frame)

    def display(self, frame, *, defer=True):
        """Return False only for frames owned by the existing three-pane path."""
        header = frame.header
        sid = header.get("session_id")
        if self.legacy or header.get("pane") != HOST.value or sid == self.main_session or not _uuid(sid):
            return False
        row = self.tabs.get(sid)
        if not row:
            if defer:
                self.early.append(frame)
                self.early_bytes += len(frame.payload)
                while self.early_bytes > 512 * 1024 or len(self.early) > 256:
                    self.early_bytes -= len(self.early.popleft().payload)
                    self.model.notice = "탭 등록 전 출력 일부 누락"
            return True
        if header.get("generation") != row["generation"]:
            return True
        view = self.views[sid]
        identity = (sid, row["generation"])
        for start, end, body in self.model._receive(view, identity, frame.payload):
            self.model._apply(view, identity, bool(header.get("replay")), frame.payload[start:end], body)
        if sid != self.selected:
            self.unread.add(sid)
        return True

    def _reply(self, sid, generation, data):
        # Answer live queries only on their own writable PTY. Never replay stale terminal replies.
        if (not self.model._replaying and self.selected == sid and self.generation == generation
                and self.writable()):
            self.input(data)

    def transitioning(self, sid):
        return sid in self.await_state or any(
            action == "executor_all" or target == sid and action in ("enable", "disable", "close", "executor")
            for action, target in self.pending.values())

    def _request(self, op, sid=None, **fields):
        if op != "new_local":
            sid = sid or self.selected
            if (sid == "main" and op != "rename") or sid not in self.tabs or (op != "resize" and not self.current):
                return
            if op != "resize" and self.transitioning(sid):
                self.model.notice = "이전 탭 요청 확인 중"
                return
            fields.update(shell_id=sid, generation=self.tabs[sid]["generation"])
        rid = self.model._send(ClientType.SHELL_TAB, op=op, **fields)
        self.pending[rid] = (op, sid)
        if op == "new_local":
            self.creating = rid
            self.mode = "creating"
        elif op not in ("resize", "input"):
            self.model.notice = "탭 요청 응답 대기"
        return rid

    def _finish_creation(self):
        if self.created not in self.tabs:
            return
        focus = self.focus_new
        if (self.created_generation is not None
                and self.tabs[self.created]["generation"] != self.created_generation):
            self.cancel()
            self.model.notice = "새 탭 세대 변경 · 다시 선택하세요"
            return
        self.select(self.created)
        self.model.host_panel = None
        if focus:
            self.model.set_focus(HOST)

    def result(self, header):
        request = self.pending.pop(header.get("id"), None)
        if not request:
            return False
        op, sid = request
        if op in ("executor_all", "enable", "disable"):
            self._show_notice_page()
        if op == "close" and not header.get("ok"):
            reason = str(header.get("detail", "")).split(": ")[-1]
            self.model.notice = {
                "shell_busy": "닫기 보류 · 작업과 입력이 끝난 뒤 다시 시도하세요",
                "shell_target_changed": "닫기 취소 · 대상 변경, 탭을 다시 선택하세요",
                "unsupported_shell_action": "닫기를 지원하지 않는 셸입니다",
            }.get(reason, "닫기 거절 · 셸 상태를 확인하세요")
            if self.model.host_panel:
                self.model.host_panel.page = 0
            return True
        if op == "executor_all":
            if header.get("ok") and not header.get("snapshot"):
                self.await_state.update(self.tabs)
            role = header.get("executor")
            if header.get("ok") and role in ("manager", "worker"):
                self.model.notice = f"모든 셸 다음 담당 · {role.title()}"
            else:
                self.model.notice = "모든 셸 담당 변경 거절 · 상태 확인 후 재시도"
            return True
        if op == "rename":
            generation, previous, title = self.rename_pending
            self.rename_pending = None
            row = self.tabs.get(sid)
            if (not row or row["generation"] != generation or header.get("shell_id", sid) != sid
                    or header.get("generation", generation) != generation):
                self.model.notice = "이름 변경 대상이 바뀌었습니다"
            elif not header.get("ok"):
                self.model.notice = "이름 변경 거절 · 상태 확인"
            else:
                if not header.get("snapshot") and row.get("title") == previous:
                    row["title"] = title
                self.model.notice = "이름 변경 요청 완료"
            return True
        if op == "new_local":
            if header.get("id") != self.creating:
                return True
            if not header.get("ok") or not _uuid(header.get("shell_id")):
                self.cancel()
                self.model.notice = "로컬 탭 생성 실패 · 상태 확인"
                return True
        if not header.get("ok"):
            reason = header.get("detail") or header.get("reason") or "대상과 상태 확인"
            self.model.notice = f"{str(sid)[:8]} · {op} 거절 · {reason}"
            if op == "resize":
                self.model.notice += " · 크기 변경 시 재시도"
        elif op == "new_local" and _uuid(header.get("shell_id")):
            self.created = header["shell_id"]
            self.created_generation = header.get("generation")
            self._finish_creation()
        elif op not in ("input", "resize"):
            if not header.get("snapshot"):  # ProductModel already applied an inline snapshot.
                self.await_state.add(sid)
            if op == "close":
                self.model.notice = CLOSED_RESELECT if sid == self.selected else "셸 닫기 완료"
            else:
                self.model.notice = f"{str(sid)[:8]} · 탭 요청 처리됨"

        return True

    def resize(self, rows, cols):
        for sid, row in self.tabs.items():
            if sid == "main" or row.get("state") == "closed":
                continue
            size = (row["generation"], rows, cols)
            if self.sent_sizes.get(sid) != size:
                self.views[sid].screen.resize(lines=rows, columns=cols)
                self._request("resize", sid, rows=rows, cols=cols)
                self.sent_sizes[sid] = size

    def writable(self):
        row = self.current
        if self.transitioning(self.selected):
            return False
        if row.get("kind") == "local" and row.get("ssh_destination"):
            return row.get("state") in ("connecting", "login", "remote_login", "manual", "ready", "remote_ready")
        return (row.get("kind"), row.get("state")) in (
            ("ssh", "manual"), ("local", "ready"), ("local", "manual"))

    def input(self, data):
        """Called only for Host-bound keys, paste or mouse reports. True also consumes refused input."""
        if not self.extra:
            return False
        if not data:
            return True
        if len(data) > 48000:
            self.model.notice = "입력 보류 · 한 번에 48000바이트까지 전송 가능"
        elif self.writable():
            self._request("input", data_b64=base64.b64encode(data).decode("ascii"))
        else:
            self.model.notice = "입력 보류 · 수동 SSH 또는 대기 로컬만 가능"
        return True

    def block_command(self, key):
        from .model import STOP_KEYS
        if self.extra and key in ("K", *STOP_KEYS, "t", "T", "c", "C", "H"):
            self.model.notice = "추가 탭에서 기본 Host 제어 불가"
            return True
        return False

    def cancel(self):
        self.focus_new = False
        self.creating = self.created = self.created_generation = None
        self.mode = self.name = ""
        self.target = None
        self.shown = False

    def _target(self):
        if self.mode == "rename":
            return self.selected, self.current.get("generation"), self.current.get("title")
        return (self.selected, *(self.current.get(k) for k in
                ("generation", "epoch", "state", "command_id", "task_id", "title")))

    def painted(self):
        """Call after successful refresh of an unobscured confirmation."""
        self.shown = bool(self.target and self.target == self._target())

    def _show_notice_page(self):
        if self.model.host_panel and not self.wide:
            self.model.host_panel.page = 0

    def executor(self, role):
        self._show_notice_page()
        if not self.tabs and self.legacy:
            self.model._select_host(role)
            return
        live = [row for row in self.tabs.values() if row.get("state") != "closed"]
        if not live or any(not row.get("epoch") or self.transitioning(row["shell_id"]) for row in live):
            self.model.notice = "모든 셸 상태 확인 후 다시 선택하세요"
            return
        targets = [{key: row[key] for key in ("shell_id", "generation", "epoch")} for row in live]
        rid = self.model._send(ClientType.SHELL_TAB, op="executor_all", executor=role, targets=targets)
        self.pending[rid] = ("executor_all", None)
        self.model.notice = "모든 셸 담당 변경 응답 대기"

    def _rename(self):
        from .model import HostPanel
        if not self.current or self.rename_pending:
            self.model.notice = "대상 또는 이전 요청 확인"
            return
        self.model.host_panel = HostPanel()
        self.mode = "rename"
        self.target = self._target()
        self.decoder = codecs.getincrementaldecoder("utf-8")()
        self.model.notice = ""

    def _edit_name(self, event):
        if self.target != self._target():
            return
        paste = isinstance(event, Paste)
        if paste:
            data = event.data[len(PASTE_START):-len(PASTE_END)]
        elif isinstance(event, Passthrough) and b"\x1b" not in event.data:
            data = event.data
        else:
            return
        try:
            text = self.decoder.decode(data)
        except UnicodeDecodeError:
            self.decoder.reset()
            self.model.notice = "잘못된 문자 · 다시 입력"
            self.name = ""
            return
        if paste and not text.isprintable():
            self.model.notice = "한 줄 이름만 붙여넣기 가능"
            return
        for char in text:
            if char in "\r\n":
                title = self.name.strip()
                if not 1 <= len(title) <= 32 or not title.isprintable():
                    self.model.notice = "이름은 1~32자"
                elif title == self.current.get("title"):
                    self.model.notice = "현재 이름과 같습니다"
                else:
                    if self._request("rename", title=title):
                        self.rename_pending = (self.current["generation"], self.current.get("title"), title)
                        self.cancel()
                        self.model.host_panel = None
                break
            if char in "\b\x7f":
                self.name = self.name[:-1]
            elif char.isprintable():
                if len(self.name) >= 128:
                    self.name = ""
                    self.model.notice = "이름이 너무 깁니다"
                    return
                self.name += char

    def event(self, event):
        """HostPanel key handler. False delegates ordinary scrolling to ProductModel."""
        data = event.data if isinstance(event, Passthrough) else b""
        key = data.lower()
        if self.mode:
            if data == b"\x1b":
                if self.mode == "rename":
                    self.model.host_panel = None
                self.cancel()
            elif self.mode == "rename":
                self._edit_name(event)
            elif self.mode == "creating":
                return True
            elif isinstance(event, Mouse):
                return True
            elif key == b"y":
                if self.shown and self.target == self._target():
                    self._request(self.mode)
                    if self.mode != "close":
                        self.model.host_panel = None
                    self.cancel()
            else:
                self.cancel()
            return True
        if isinstance(event, Mouse):
            panel = self.model.host_panel
            if (not self.model.mouse_capture or event.release or event.button != 0
                    or panel.painted_tabs != self.panel_identity()):
                return True
            panel.painted_tabs = None
            rename_focused = panel.focus_key == b"r"
            panel.focus_key = b""
            if self.wide:
                for y, start, stop, action in panel.hits:
                    if y == event.y - 1 and start <= event.x - 1 < stop:
                        if isinstance(action, bytes):
                            return self.event(Passthrough(action))
                        self.select(action)
                        panel.page = 0
                        break
                return True
            rows = self.visible_tabs()
            if 2 <= event.y <= len(rows) + 1:
                self.select(rows[event.y - 2][1])
                panel.page = 0
            elif event.y == self.model.rows - 1 and 1 <= event.x <= 8 + rename_focused:
                self._rename()
            elif event.y == self.model.rows - 1 and 11 <= event.x <= 18:
                return self.event(Passthrough(b"x"))
            elif event.y == self.model.rows - 1 and 20 <= event.x <= 28:
                return self.event(Passthrough(b"n"))
            return True
        panel = self.model.host_panel
        if data in (b"\t", b"\x1b[Z"):
            keys = (b"", b"m", b"w", b"r", b"x", b"n", b"i")
            panel.focus_key = keys[(keys.index(panel.focus_key) + (1 if data == b"\t" else -1)) % len(keys)]
            return True
        if data in (b"\r", b"\n") and panel and panel.focus_key:
            key = panel.focus_key
        if data == b"\x1b" and panel and panel.page:
            panel.page = 0
            panel.focus_key = b""
            return True
        if data in (b"\x1b[5~", b"\x1b[6~"):
            panel.page = max(0, min(panel.last, panel.page + (1 if data.endswith(b"6~") else -1)))
            return True
        if data in (b"j", b"\x1b[B", b"\x1bOB"):
            data = b"\x1b[C"
        elif data in (b"k", b"\x1b[A", b"\x1bOA"):
            data = b"\x1b[D"
        if key in (b"i", b"\r", b"\n"):
            panel = self.model.host_panel
            if panel:
                panel.page = 0 if panel.page else 1
        elif key == b"r":
            self._rename()
        elif key == b"n":
            self._request("new_local")
        elif data in (b"\x1b[C", b"\x1b[D", b"\x1bOC", b"\x1bOD") and self.tabs:
            self.cycle(1 if data.endswith(b"C") else -1)
            if self.model.host_panel:
                self.model.host_panel.page = 0
                self.model.host_panel.focus_key = b""
        elif key in (b"w", b"m", b"\x17", b"\x07"):
            self.executor("worker" if key in (b"w", b"\x17") else "manager")
        elif key in (b"x", b"e", b"d"):
            self._show_notice_page()
            row = self.current
            if not row and key == b"x":
                return True
            if not self.extra or not row:
                if key == b"x" and not self.extra:
                    self.model.notice = "Host · Esc 후 Ctrl-] Ctrl-k 강제 종료 · 종료 후 Host에서 Enter 재시작"
                else:
                    self.model.notice = "추가 탭에서만 가능"
            elif key == b"x":
                self.mode = "close"
            elif row.get("kind") != "ssh" or row.get("state") == "running":
                self.model.notice = "실행 중이 아닌 SSH 탭 필요"
            elif key == b"e" and row.get("state") == "manual":
                self.mode = "enable"
            elif key == b"d" and row.get("state") == "ready":
                self._request("disable")
            else:
                self.model.notice = "SSH 상태 확인 필요"
            if self.mode:
                self.target = self._target()
                self.shown = False
        else:
            # Leave scrolling and dismiss keys to the parent panel. Consume unbound text locally.
            return isinstance(event, Passthrough) and not data.startswith(b"\x1b") and data != b"q"
        return True

    def lines(self):
        """Fixed-height modal content for the 30x11 minimum. None uses ordinary panel layout."""
        from .model import _clip
        width = self.model.cols - 2
        if self.mode == "creating":
            return ["탭 생성 중 · 입력 보류", "Esc 자동 선택 취소"]
        if not self.mode:
            return None
        if self.target != self._target():
            self.shown = False
            return ["대상 변경 · Esc 취소"]
        title = _clip(str(self.current.get("title") or self.selected), width)
        if self.mode == "rename":
            width = min(68, self.model.cols - 4)
            lines = ["탭 이름 변경 · 1~32자", _clip(f"현재 이름  {title}", width), "새 이름"]
            field = [""]
            for char in self.name + "▏":
                if wcswidth(field[-1] + char) > width:
                    field.append("")
                field[-1] += char
            lines.extend(field[-4:])
            if self.model.notice:
                lines.append(_clip(self.model.notice, width))
            return lines + ["Enter 저장 · Esc 취소"]
        lines = [title, self.selected[:20], self.selected[20:]]
        if self.mode == "enable":
            lines += ["인증을 마친 최상위", "bash/zsh 빈 프롬프트에서만", "한 번 초기화합니다"]
        else:
            lines += ["탭과 연결이 종료됩니다", "작업이 중단되거나", "원격에 남을 수 있습니다"]
        return lines + ["Y 확인 · Esc 취소"]

    def buttons(self, cols):
        """(action, zero-based x, cells, label), leaving room for both executor buttons."""
        from .model import _clip
        if not self.tabs or cols < 30:
            return []
        x = 1
        buttons = []
        for i, (sid, row) in enumerate(self.tabs.items(), 1):
            title = _clip(str(row.get("title") or row.get("kind", "?")), 14)
            if row.get("ssh_destination"):
                title += " SSH " + _clip(str(row["ssh_destination"]), 16)
            mark = "!" if sid in self.unread or row.get("signal") else ""
            label = f"[{i} {title} {STATES.get(row.get('state'), '미확인')}{mark}]"
            width = wcswidth(label)
            if width < 0 or x + width + 3 > cols - 20:
                ids = list(self.tabs)
                index = ids.index(self.selected) + 1 if self.selected in ids else 0
                label = f"[{index}/{len(ids)}]"
                if len(label) > cols - 24:
                    label = "[…]"
                buttons = [("list", 1, len(label), label)]
                x = 1 + len(label)
                break
            buttons.append((sid, x, width, label))
            x += width
        return buttons + [("+", x, 3, "[+]")]

    def click(self, x, cols, previous=None):
        """Only for a fresh left press on the Host title, before starting a divider drag."""
        from .model import HostPanel
        for action, left, width, _ in self.buttons(cols):
            if left <= x < left + width:
                if action == "+":
                    self._request("new_local")
                    self.focus_new = True
                    self.model.notice = "탭 생성 중 · Esc 선택 취소"
                elif action == "list":
                    self.cancel()
                    self.model.host_panel = HostPanel()
                else:
                    self.select(action)
                    now = self.model._last_now
                    target = (action, self.current.get("generation"))
                    if previous and previous[0] == target and 0 <= now - previous[1] <= 0.4:
                        self.last_press = None
                        self.model.host_panel = HostPanel()
                    else:
                        self.last_press = (target, now)
                self.model._prompt_release = True
                return True
        return False

    def other_shared(self):
        return any(sid != self.selected and row.get("executor") == "manager" and row.get("state") != "closed"
                   for sid, row in self.tabs.items())

    @staticmethod
    def sharing(row, compact=False):
        if not row or row.get("state") == "closed":
            return "종료" if row else "미확인"
        if row.get("kind") == "ssh":
            return "자동만" if compact else "SSH 자동 명령 출력만 공유 · 수동·인증 비공유"
        if row.get("executor") == "manager":
            return "M공유중" if compact else "사용자 화면 Manager 공유 중"
        return "비공유" if compact else "사용자 화면 비공유"

    def compact_status(self, first, warning):
        if warning:
            first = first.replace("입력가능", "입력○").replace("입력잠김", "입력×") + " 경고"
        sharing = self.sharing(self.current, True)
        if self.other_shared() and sharing != "M공유중":
            sharing = "타M공유"
        return first, f"{sharing} 모든 셸→M/W Ctrl-] i"

    def sharing_guide(self, sharing, flags):
        width = self.model.cols - 1
        status = f"현재: {sharing}{flags}"
        guide = "모든 셸 전환: M 공유 / W 해제"
        keys = "Ctrl-] i X 닫기"
        if wcswidth(f"{status} | {guide} | {keys}") > width:
            status = f"{self.sharing(self.current, True)}{flags}"
            guide = "모든 셸 전환 M/W"
        return f"{status} | {guide} | {keys}"

    def status(self, warning=""):
        from .model import _clip
        row = self.current
        state = STATES.get(row.get("state"), "미확인")
        focus = self.model.focus.value.split("_")[0].title()
        owner = (row.get("owner") or "?").title() if row.get("state") == "running" else "-"
        role = (row.get("executor") or "?").title()
        title = row.get("title") or "대상 변경"
        entry = "가능" if self.writable() else "잠김"
        width = self.model.cols - 1
        signal = row.get("signal") or ("새 출력" if self.unread else "")
        flags = (" 타M공유" if self.other_shared() else "") + (" 경고" if warning else "")
        if width < 69:
            first = f"초점{focus[0]} 입력{entry} 실행{owner[0]} 다음{role[0]}"
            first, second = self.compact_status(first, warning)
            if wcswidth(second) + 3 <= width:
                second += f" {state} {title}"
        else:
            first = f"focus: {focus} | 입력 {entry} | 실행 {owner} | 다음 {role} | {state}"
            flags = flags.replace("타M공유", "다른 탭 M공유")
            sharing = self.sharing(row)
            second = self.sharing_guide(sharing, flags) + f" | {signal} {title}"
            if row.get("task_id"):
                second += f" | 작업 {row['task_id']} {row.get('task_status') or ''} {row.get('task_summary') or ''}"
        if warning and width >= 69:
            second += " | " + warning
        return _clip(first, width), _clip(second, width)

    @property
    def wide(self):
        return bool(self.tabs and self.model.cols >= 80 and self.model.rows >= 20)

    @property
    def panel_height(self):
        return min(24, self.model.rows - 2, max(18, len(self.tabs) + 12))

    def panel_identity(self):
        return (self.model.rows, self.model.cols, self.model.host_panel.page, self._target(),
                tuple((sid, row["generation"], row.get("epoch"), row.get("title"), row.get("state"))
                      for sid, row in self.tabs.items()))

    def visible_tabs(self):
        ids = list(self.tabs)
        limit = max(1, min(8, self.model.rows // 4))
        if self.wide:
            limit = self.panel_height - 11
        index = ids.index(self.selected) if self.selected in ids else 0
        start = max(0, min(index - limit // 2, len(ids) - limit))
        return list(enumerate(ids[start:start + limit], start + 1))

    def section(self, title):
        label = f"─ {title} "
        width = min(96, self.model.cols - 4) - 6 if self.wide else self.model.cols - 2
        return label + "─" * (width - wcswidth(label))

    def panel_lines(self, details):
        from .model import _clip
        m = self.model
        width = m.cols - 1
        rows = []
        name_width = min(36, width - wcswidth("▶13  ! M  원격 준비"))
        for i, sid in self.visible_tabs():
            row = self.tabs[sid]
            mark = "▶" if sid == self.selected and self.current else " "
            signal = "!" if row.get("signal") or sid in self.unread else " "
            state = STATES.get(row.get("state"), "미확인")
            role = "-" if row.get("state") == "closed" else (row.get("executor") or "?")[0].upper()
            name = _clip(row.get("title") or sid, name_width)
            pad = " " * (name_width - wcswidth(name))
            rows.append(f"{mark}{i:2} {name}{pad} {signal} {role}  {state}")
        panel = m.host_panel
        from .model import HostPanel
        info = HostPanel(page=max(0, panel.page - 1))
        body = info.layout(m.rows - len(rows) - 2, m.cols, "", details, "")[1:-2]
        panel.last = info.last + 1
        panel.page = min(panel.page, panel.last)
        if not panel.page:
            summary = []
            for line in details:
                if line.startswith(("대상 ", "─ ", "모든 셸 ·")) and line != m.notice:
                    break
                summary.append(line)
            body = HostPanel().layout(m.rows - len(rows) - 2, m.cols, "", summary, "")[1:-2]
        heading = f" 셸 상세 · {len(self.tabs)}개"
        page = f"PgUp/Dn {panel.page + 1}/{panel.last + 1}"
        heading += " " * max(1, width - wcswidth(heading + page)) + page
        divider = self.section("선택한 셸" if self.current else "선택 대기")
        scope = "모든 셸  M 공유 / W 해제" if width < 49 else "모든 셸   M Manager (화면 공유)   W Worker (해제)"
        actions = "[R 이름]  [X 닫기] [N 새 셸]"
        guide = "↑↓ Enter목록 Tab Pg↑↓ Esc" if panel.page else "↑↓ Enter정보 Tab Pg↑↓ Esc"
        if panel.focus_key:
            key = panel.focus_key.decode().upper()
            labels = {"M": "Manager", "W": "Worker", "R": "이름", "X": "닫기", "N": "새 셸",
                      "I": "목록" if panel.page else "정보"}
            if key == "R":
                actions = "▶" + actions.replace("]  [", "] [", 1)
            else:
                actions = actions.replace(" [" + key, "▶[" + key)
            scope = scope.replace(" " + key + " ", "▶" + key + " ")
            guide = f"▶[{key} {labels[key]}] Enter 실행 Tab"
        return [heading, *rows, divider, *body, scope, actions, guide]

    def details(self):
        row = self.current
        if not self.tabs:
            return []
        if not row:
            return [] if self.model.notice in (RESELECT, CLOSED_RESELECT) else [RESELECT]
        lines = [f"{row.get('title') or self.selected} · {STATES.get(row.get('state'), '미확인')}",
                 f"실행 {row.get('owner') or '-'} · 다음 {row.get('executor') or '?'}",
                 self.sharing(row)]
        if row.get("ssh_destination"):
            lines.append(f"SSH {row['ssh_destination']}")
        if row.get("kind") == "ssh":
            lines.append("E 초기화 · D 수동 복귀")
        if row.get("task_id"):
            lines.append(f"작업 {row['task_id']} {row.get('task_status') or ''} {row.get('task_summary') or ''}")
        if row.get("signal"):
            lines.append(f"신호 {row['signal']}")
        age = row.get("last_output_age")
        if isinstance(age, (float, int)):
            lines.append(f"마지막 출력 {age:g}초 전")
        if self.other_shared():
            lines.append("다른 탭 Manager 공유 중")
        lines.append(f"대상 {self.selected} · 세대 {row['generation']}")
        if row.get("command_id"):
            lines.append(f"명령 {row['command_id']}")
        if row.get("exit_code") is not None:
            lines.append(f"종료 코드 {row['exit_code']}")
        if row.get("reason"):
            lines.append(str(row["reason"]))
        if not row.get("ssh_destination") and row.get("kind") != "ssh":
            lines.append("SSH 접속  ssh <호스트> 직접 입력")
        lines.extend([self.section("공유 안내"),
                      "모든 셸 · Manager 선택 시 직접 실행 및 사용자 화면 공유",
                      "현재 화면 출력부터 공유", "이전 스크롤 제외 · Worker 전환까지 유지",
                      "SSH 전용 탭은 자동 명령 출력만 공유", "Worker 출력은 Manager가 항상 조회 가능"])
        return lines
