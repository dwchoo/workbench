"""Pure product-UI state: pane screens, backend state, key commands. No curses, no sockets."""
from __future__ import annotations

import base64
import binascii
import codecs
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
import os
import re
import time
from typing import Any, Protocol

from wcwidth import wcswidth

from workbench.contracts import ui_v1
from workbench.contracts.ui_v1 import ClientType
from workbench.contracts.v1 import PaneId
from workbench.terminal.vt_g1.screen import STRING_MAX, TerminalScreen, make_stream
from workbench.ui.product.input import (PASTE_END, PREFIX, PASTE_START, Command, InputParser, Mouse, PageScroll, Paste,
                                       PasteRejected, Passthrough, _sequence_length)
from workbench.ui.status_workbench.projection import _plain, summary_compatibility_text
from workbench.ui.product.shell_tabs import ShellTabs
from workbench.ui.product.layout import DEFAULT_LAYOUT, Layout, clamp_height, top_height

_PRIVATE_MODE = re.compile(rb"\x1b\[\?([0-9;]*)([hl])")
_GRAB_DROPPED = object()  # a held press whose pane went away: its motion/release are swallowed
PROMPT_LINES = ("직접 입력할까요?", "에이전트가 Host 사용 중", "승인 뒤 다시 입력하세요")
PROMPT_YES, PROMPT_NO = "[ 예(Y) ]", "[ 아니요(N) ]"
PROMPT_BUTTONS_COLS = 24  # both buttons and the two-cell gap
PROMPT_FOOTER = "직접 입력 확인: y/예 클릭 = 인수 · n/Esc/아니요 = 취소 · 처음 입력은 전송되지 않음"
PROMPT_CANCELLED_NOTICE = "직접 입력 취소 — 입력한 키는 전송되지 않음"
PROMPT_SENT_NOTICE = "인수 요청 중 — 승인되면 다시 입력하세요 (처음 입력은 전송되지 않음)"
PROMPT_PENDING_NOTICE = "인수 처리 중 — 응답 뒤 다시 입력하세요"
PROMPT_DONE_NOTICE = "직접 입력 가능: 인수됨 — 다시 입력하세요"
_PARTIAL_MODE = re.compile(rb"\x1b(?:\[(?:\?[0-9;]*)?)?$")
# p27-cd69-review-01 P2-2: OSC 52 bodies are found on receipt. Plain (ESC ] 52 ;) and tmux-wrapped
# (ESC P tmux; ESC ESC ] 52 ;) bodies both start after ``52;`` and end at BEL, ESC, CAN or SUB, as in the stream.
_OSC52_PREFIX = b"\x1b]52;"
_OSC52_START = re.compile(re.escape(_OSC52_PREFIX))
_OSC52_STOP = re.compile(rb"[\x07\x1b\x18\x1a]")

PANES = (PaneId.MANAGER_OMP, PaneId.WORKER_OMP, PaneId.HOST_SHELL)
TITLES = {PaneId.MANAGER_OMP: "MANAGER OMP", PaneId.WORKER_OMP: "WORKER OMP", PaneId.HOST_SHELL: "HOST SHELL"}
HEADER_ROWS, FOOTER_ROWS = 2, 1
MIN_ROWS, MIN_COLS = 11, 30  # 11 rows: 8 body rows = two 4-row panes (borders + 2 text rows) top and bottom
SCROLLBACK = 1000  # OMP panes
HOST_SCROLLBACK = 5000  # host shell history lines kept for scroll mode (C-D58)
FEED_CHUNK_BYTES = 1024  # one pyte feed step: ~10 ms for `yes` output, so the slice time budget holds
FEED_SLICE_BYTES = 64 * 1024  # pyte work per loop iteration (bytes) ...
FEED_SLICE_SECONDS = 0.02  # ... or seconds, whichever comes first
CATCHUP_BACKLOG_BYTES = 256 * 1024  # unfed backlog per pane that triggers UI catch-up
CATCHUP_KEEP_BYTES = 64 * 1024  # newest bytes kept (and fed) when catching up
# p27-cd69-review-02: unfed OSC 52 body bytes left out of the catch-up accounting, per pane, at most; beyond it
# body bytes count like other output (a catch-up drops them with a "copy skipped" notice), so memory stays bounded
CLIP_BACKLOG_MAX = 2 * STRING_MAX
CATCHUP_NOTE_SECONDS = 10.0
WHEEL_LINES = 3  # history lines (or alternate-screen arrow keys) per mouse-wheel notch
MAX_COPY_BYTES = 1024 * 1024  # drag-to-copy: larger selections are refused (C-D62)
# C-D69 (1): an OMP pane's OSC 52 body (Pc;Pd) longer than base64 of MAX_COPY_BYTES (+ room for Pc) is refused
OSC52_MAX_BYTES = 4 * -(-MAX_COPY_BYTES // 3) + 16
OSC52_PANES = (PaneId.MANAGER_OMP, PaneId.WORKER_OMP)  # never the host shell (C-D69 (1))
_OSC52_SELECTIONS = frozenset(b"cpqs01234567")
AUTOSCROLL_SECONDS = 0.05  # while a drag is held outside the pane, its history scrolls one line per this interval
TMUX_HINT = " (tmux: set -g allow-passthrough on / set -s set-clipboard on)"
ALT_SCREEN_MODES = {47, 1047, 1049}
MOUSE_TRACKING_MODES = {1000, 1002, 1003}  # one tracking-mode state, like a real terminal (see _track_bracketed)
MOTION_MODES = {1002, 1003}  # the pane's app asked for motion reports (1002: while pressed, 1003: any)
_TRACKED_MODES = {1, 1006} | MOUSE_TRACKING_MODES | ALT_SCREEN_MODES
RESIZE_STEP_ROWS = 1  # prefix Up/Down moves the agent/host divider by one row
RESIZE_REPEAT_SECONDS = 1.0  # bare arrows keep resizing this long after the last prefix+arrow / repeated arrow
DRAG_RESIZE_DEBOUNCE = 0.1  # while a divider is dragged, resize frames go out at most this often (+ one on release)
_ARROWS = {"\x1b[A": "up", "\x1bOA": "up", "\x1b[B": "down", "\x1bOB": "down",
           "\x1b[C": "right", "\x1bOC": "right", "\x1b[D": "left", "\x1bOD": "left"}
# IME-neutral prefix commands: Korean IMEs hold letters in a preedit buffer, but Ctrl combos, digits, punctuation,
# arrows, Tab/Enter/Esc/Space pass through. Ctrl-h/i/j/m/[ collide with Backspace/Tab/LF/Enter/Esc, so handoff and
# mouse use Ctrl-o / Ctrl-e instead; confirm uses Ctrl-y (yes), so Ctrl-c stays an unknown key (an interrupt reflex
# must not confirm a takeover). The plain letters keep working in English mode.
CTRL_ALIASES = {"\x11": "q", "\x14": "t", "\x19": "c", "\x0f": "H", "\x12": "r", "\x05": "m", "\x1a": "z",
                "\x0b": "K",  # Ctrl-k: host terminal kill (C-D63); 0x0b collides with no other key here
                "\x10": "p",  # Ctrl-p: automation pause/resume (CW-18 U5); 0x10 collides with no other key here
                "\x18": "x"}  # Ctrl-x: stop the running Workbench command (CS-O10); 0x18 collides with no other key here
HANGUL_HINT = "한글 입력 상태: Ctrl-] 뒤 자모 + Space (예: ㅂ Space = q detach), Ctrl 조합(Ctrl-] Ctrl-q), Ctrl-] Space 메뉴"
DETACH_MOVED = "detach는 이제 Ctrl-] q (Ctrl-q) — d / Ctrl-d 는 더 이상 detach가 아닙니다"
CTRL_D = 0x04
CTRL_D_CONFIRM_SECONDS = 2.0  # a second Ctrl-d to the same OMP pane within this time is delivered (OMP exits on Ctrl-d)
SELECTION_EVICTED_NOTICE = "선택한 내용이 스크롤 기록에서 밀려나 복사하지 않았습니다"
RESTARTABLE = PANES  # panes that Enter restarts once exited: both OMP panes (C-D62) and the host shell (C-D63)
RESTARTING_NOTICE = "다시 시작 중…"
RESTARTING_SHELL_MODE = "재시작 중 (shell 입력 받지 않음)"  # status line while the host shell restarts (keys are dropped)
EXITED_KEYS_NOTICE = "OMP 종료됨 — Enter로 새 세션을 시작합니다 (다른 입력은 전달되지 않음)"
HOST_EXITED_KEYS_NOTICE = "host terminal 종료됨 — Enter로 새 shell을 시작합니다 (다른 입력은 전달되지 않음)"
# host terminal force kill (C-D63): prefix K / Ctrl-k opens a confirmation; only the k forms confirm
KILL_KEYS = ("K", "k")  # the command key after CTRL_ALIASES (Ctrl-k -> K; plain k only confirms)
KILL_CONFIRM_LINES = ("host terminal 강제 종료 확인", "",
                      "host terminal을 강제 종료합니다. 실행 중인 process가 모두 종료됩니다.",
                      "k: 종료 · Esc/다른 키: 취소")
KILL_MANAGER_WARNING = "manager가 사용 중입니다 — 진행 중인 명령은 결과 불명으로 남습니다"
KILL_CONFIRM_FOOTER = "host terminal 강제 종료 확인: k(Ctrl-k·ㅏ) = 종료 · Esc/다른 키 = 취소 · 키는 pane으로 전달되지 않음"
KILL_CANCELLED_NOTICE = "확인이 취소되었습니다 — k 한 번만 눌러 확인"  # extra bytes with the confirm key (auto-repeat, typing, paste)
KILLING_NOTICE ="host terminal 강제 종료 중…"
PAUSE_CANCELLED_NOTICE = "확인이 취소되었습니다 — p 한 번만 눌러 확인"
PAUSING_NOTICE = "자동화 일시정지 요청 중…"
RESUMING_NOTICE = "자동화 재개 요청 중… (대조 완료로 전달)"
AUTOMATION_PENDING_NOTICE = "자동화 일시정지/재개 요청 처리 중…"
KILLED_NOTICE = "host terminal 강제 종료됨 — Enter로 새 shell"
# shown below the numbered command menu: the menu cycle (digits 1-9,0, arrows) stays the 10 items above, so this row is
# reached by Ctrl-k (the same key as after the prefix) instead of a digit
KILL_MENU_ROW = ("host terminal 강제 종료 (확인 후 실행)", "K", "Ctrl-k")
# automation pause/resume (CW-18 U5, C-D66): prefix p / Ctrl-p / jamo ㅔ opens a confirmation; only the p forms confirm
PAUSE_KEYS = ("p", "P")  # the command key after CTRL_ALIASES (Ctrl-p -> p; ㅔ -> p via the jamo table)
PAUSE_CONFIRM_LINES = ("자동화 일시정지 확인", "", "자동화를 일시정지합니다 (p: 확인)",
                       "새 자동 작업이 시작되지 않고 manager 턴 중단을 요청합니다.", "p: 확인 · Esc/다른 키: 취소")
RESUME_CONFIRM_LINES = ("자동화 재개 확인", "", "대조 후 재개합니다 (p: 확인)",
                        "일시정지 중 바뀐 상태를 확인(대조)한 뒤에만 확인하세요.", "p: 확인 · Esc/다른 키: 취소")
PAUSE_CONFIRM_FOOTER = "자동화 일시정지 확인: p(Ctrl-p·ㅔ) = 확인 · Esc/다른 키 = 취소 · 키는 pane으로 전달되지 않음"
RESUME_CONFIRM_FOOTER = "자동화 재개(대조 후) 확인: p(Ctrl-p·ㅔ) = 확인 · Esc/다른 키 = 취소 · 키는 pane으로 전달되지 않음"
PAUSE_MENU_ROW = ("자동화 일시정지 / 재개 (확인 후 실행)", "p", "Ctrl-p")
# stop the Workbench command running in the host terminal (CS-O10): prefix x / Ctrl-x / jamo ㅌ opens a confirmation;
# only the x forms confirm. The target is the command the backend snapshot names (panes.host_shell.command); programs
# the user started in the shell are not targets (Ctrl+C reaches them, prefix K ends the whole shell).
STOP_KEYS = ("x", "X")  # the command key after CTRL_ALIASES (Ctrl-x -> x; ㅌ -> x via the jamo table)
STOP_LABEL_COLS = 60  # the command text in the confirmation is cut to this display width
STOP_CONFIRM_FOOTER = "명령 중지 확인: x(Ctrl-x·ㅌ) = 중지 · Esc/다른 키 = 취소 · 키는 pane으로 전달되지 않음"
STOP_CANCELLED_NOTICE = "확인이 취소되었습니다 — x 한 번만 눌러 확인"
STOP_NO_COMMAND_NOTICE = ("중지할 Workbench 명령이 없습니다 — 직접 실행한 프로그램은 Ctrl+C, "
                          "host terminal 전체는 prefix Ctrl-k")
STOP_ALREADY_NOTICE = "명령 중지 진행 중 — 종료 확인을 기다리세요"
STOPPING_NOTICE = "명령 중지 요청 중…"
STOP_RUNNING_NOTICE = "명령 중지 중… (SIGINT → SIGTERM → SIGKILL, 최대 약 20초) — 결과는 여기에 표시됩니다"
STOP_MENU_ROW = ("Workbench 명령 중지 (확인 후 실행)", "x", "Ctrl-x")
SUMMARY_MAX_COLS = 40  # the Task summary in the status line is shortened to at most this display width
SUMMARY_MIN_COLS = 8
WORKER_TEXT = {"idle": "대기", "busy": "작업 중"}
# C-D70 (2): a worker report waits because the manager's composer is not empty.
REPORT_WAIT_TEXT = "worker 보고 대기 중: manager 입력창을 비우면 전달됩니다"
# C-D70 fix-03: a worker report queued while no manager OMP session is connected (delivered to the next session)
REPORT_WAIT_NO_MANAGER_TEXT = "worker 보고 대기 중: manager OMP가 꺼져 있음 (다시 시작하면 전달)"
REPORT_WAIT_REASON_TEXT = {"manager_editor_not_empty": REPORT_WAIT_TEXT,
                           "manager_session_not_connected": REPORT_WAIT_NO_MANAGER_TEXT}
# C-D70 (3): how long the status line shows a worker restart the manager asked for.
MANAGER_RESTART_SHOWN_SECONDS = 120
REASON_MAX_COLS = 40
TASK_KIND_TEXT = {"experiment": "실험", "work": "작업"}
# command-stop: who asked for the stop that ended an experiment run (``last_result.stopped_by``)
STOPPED_BY_TEXT = {"user": "사용자", "manager": "Manager", "worker": "Worker"}
STOPPED_BY_MAX_COLS = 20
# command-stop: Task line notes for the Task's host commands (never the command id or log path)
HOST_COMMAND_RUNNING_STATES = ("running", "stopping")  # "unknown" (a stop not confirmed ended) has its own note
HOST_COMMAND_RUNNING_NOTE = "명령 실행 중"
HOST_COMMAND_UNAVAILABLE_NOTE = "명령 확인 불가"
HOST_COMMAND_UNCONFIRMED_NOTE = "명령 종료 미확인"
# "finished" with a run that failed to start is shown as 시작 실패 (smoke-02 E4; see task_text)
TASK_STATUS_TEXT = {"dispatched": "전달됨", "starting": "시작 중", "running": "실행 중", "waiting_report": "보고 대기",
                    "held": "보류", "cancelling": "취소 중", "finished": "보고 완료", "blocked": "막힘", "closed": "종료"}
TASK_HELD_TEXT = {"host_terminal_busy": "host terminal 사용 중",
                  # p27-cd68-fix-03 (review-02 P3 (1)): the worker's own terminal command; nothing for the user to clear
                  "host_terminal_busy:worker_terminal_command": "worker 명령 실행 중 (끝나면 시작)",
                  # CW-19 (C-D71): admission holds and the restart hold of TaskFlow
                  "boot_confirmation_required": "부팅 확인 대기",
                  "metadata_unavailable": "metadata 저장 장애",
                  "model_hold:worker": "worker 모델 오류 보류",
                  "model_hold:manager": "manager 모델 오류 보류"}
# CW-19: the status line after a restart or reboot (C-D58: the UI only shows the boot confirmation wait)
BOOT_WAIT_TEXT = "재부팅 확인 대기: python -m workbench confirm-boot (그 전에는 자동 동작 보류)"
BOOT_UNKNOWN_TEXT = "boot 확인 대기: python -m workbench confirm-boot (boot marker 확인 불가)"
# p27-cw19-fix-01: the start-up reconcile itself failed (not a reboot): the same confirmation, its own reason
BOOT_RECONCILE_FAILED_TEXT = "재시작 대조 실패 확인 대기: python -m workbench confirm-boot (그 전에는 자동 동작 보류)"
STARTUP_TEXT = {"same_boot_crash": "backend 비정상 종료 뒤 재시작", "same_boot_unverified_stop": "종료 미확인 뒤 재시작",
                "same_boot_clean_stop": "backend 재시작", "reboot": "재부팅 뒤 시작", "boot_unknown": "boot 불명 뒤 시작"}
# CW-16 O3: the restart line is shown at most this long, and only this long once nothing is left to decide (no open
# Task, no previous-backend process alive); `status --json` keeps the record. Live survivors stay listed.
STARTUP_SHOWN_SECONDS = 120
STARTUP_SETTLED_SECONDS = 15
# host-shell held reasons that mean user jobs (or a state left unknown by them) keep the handoff / automation held
JOB_HELD_REASONS = ("manual_jobs", "unknown_or_manual_residue")
# held reasons in a refusal notice, in plain Korean (unknown codes are shown as they are)
HELD_REASON_TEXT = {**TASK_HELD_TEXT,
                    "host_terminal_busy:worker_terminal_command": "worker 명령 실행 중",
                    "manual_jobs": "host shell에 사용자 job이 남아 있음",
                    "unknown_or_manual_residue": "host shell 상태를 확인할 수 없음",
                    "paused": "자동화 일시정지 중",
                    "target_not_connected": "상대 OMP가 연결되지 않음"}
JOB_HELD_HINT = ("해제: prefix t,c로 인수 → jobs 종료(fg/kill) → host shell에서 wb-handoff 다시 실행 → "
                 "prefix Ctrl-o로 manager에 반환 → prefix t,c로 다시 인수(빈 prompt)")
JOB_HELD_TASK_NOTE = "jobs 정리: prefix t,c 인수 → wb-handoff → prefix Ctrl-o → prefix t,c 재인수"
TASK_CLOSED_TEXT = {"done": "완료", "cancelled": "취소됨", "superseded_by_new_task": "새 작업으로 대체"}
INTERRUPTION_TEXT = {"requesting": "중단 요청 중", "requested": "중단 요청됨", "confirmed": "중단 확인됨",
                     "unknown": "중단 확인 불명", "request_failed": "중단 요청 실패"}
CTRL_D_NOTICE = "Ctrl-d는 OMP를 종료할 수 있습니다 — 2초 안에 Ctrl-d를 한 번 더 누르면 전달"
# (command key, label, letter form, Ctrl form); menu digits are 1..9 then 0 in this order
MENU_ITEMS = (
    ("[", "scroll 모드 (지나간 출력 보기)", "[", ""),
    ("z", "focus pane 확대/복원", "z", "Ctrl-z"),
    ("t", "host shell 인수 요청", "t", "Ctrl-t"),
    ("c", "인수 확인 (요청 후)", "c", "Ctrl-y"),
    ("H", "host shell을 manager에게 되돌리기(handoff)", "H", "Ctrl-o"),
    ("r", "focus pane 다시 그리기", "r", "Ctrl-r"),
    ("m", "마우스 캡처 켜기/끄기", "m", "Ctrl-e"),
    ("=", "배치 초기화", "=", ""),
    ("F1", "도움말", "F1", ""),
    ("q", "detach (backend와 PTY는 계속 실행)", "q", "Ctrl-q"),
)
PALETTE = MENU_ITEMS + (
    ("K", *KILL_MENU_ROW), ("p", *PAUSE_MENU_ROW), ("x", *STOP_MENU_ROW),
    ("i", "셸 상세 · 담당 설정", "i", ""),
    ("1", "Manager 탭", "1", ""), ("2", "Worker 탭", "2", ""),
    ("3", "Host 셸", "3", ""), ("h", "이전 탭", "h", ""), ("l", "다음 탭", "l", ""),
    ("j", "아래 셸", "j", ""), ("k", "위 마지막 agent", "k", ""), ("\t", "탭 순환", "Tab", ""),
    ("\x1b[A", "위쪽 높이 줄이기", "↑", ""), ("\x1b[B", "위쪽 높이 늘리기", "↓", ""),
    ("\x1b[D", "Manager 탭으로 이동", "←", ""), ("\x1b[C", "Worker 탭으로 이동", "→", ""),
    ("\x1b[5~", "이전 페이지 스크롤", "PgUp", ""),
)
PALETTE_LABELS = {0: "출력 기록 보기", 1: "현재 창 확대 / 복원", 2: "셸 입력 인수 요청",
                 3: "인수 확인", 4: "Manager에게 셸 반환", 5: "현재 창 다시 그리기",
                 9: "연결 해제 · 작업 유지", 10: "강제 종료 · Host 셸 (확인)"}
MENU_DIGITS = "1234567890"
CATCHUP_NUDGE_SECONDS = 0.5  # repaint nudges while catch-ups repeat under a sustained flood: at most this often

# Kinds of queued display output. Each is accounted separately so every loop decision is O(1).
REPLAY = "replay"  # attach replay (header replay=true): fed completely, never trimmed; blocks catch-up while pending
TAIL = "tail"  # the kept tail of a catch-up: fed quietly (no query replies); a later catch-up may replace it
LIVE = "live"  # live output: counted in ``backlog_bytes``; subject to catch-up
CLIP_NONE, CLIP_COUNTED, CLIP_EXEMPT = 0, 1, 2  # backlog item: not in an OSC 52 body / in one, counted / not counted

# Provisional key choices (UR-UX will review). Shown only in the help overlay.
HELP_LINES = (
    "Workbench 키 안내",
    "",
    "prefix = Ctrl-]   (그 외 모든 키는 focus된 pane에 원본 그대로 전달)",
    "  prefix prefix   prefix 바이트(0x1d)를 그대로 전송",
    "  prefix 1/2/3    Manager 탭 / Worker 탭 / host shell로 focus",
    "  prefix Tab      현재 영역 탭 순환 · h/l 이전/다음 탭 · j 셸 / k 마지막 agent",
    "  prefix t        host shell 사용자 인수 요청      (한글 입력 상태: prefix Ctrl-t)",
    "  prefix c        인수 확인 (요청 후)              (prefix Ctrl-y)",
    "  prefix H        host shell을 manager에게 되돌리기(handoff)  (prefix Ctrl-o)",
    "  prefix r        focus pane 다시 그리기 요청      (prefix Ctrl-r)",
    "  prefix [        scroll 모드: focus pane의 지나간 출력 보기 (prefix PgUp 도 진입+한 페이지 위)",
    "  prefix m        마우스 캡처 켜기/끄기 (켜져 있으면 드래그: 복사 · 터미널 자체 선택은 Shift+드래그)  (prefix Ctrl-e)",
    "  prefix q        detach (backend와 PTY는 계속 실행)  (prefix Ctrl-q)",
    "  OMP pane의 Ctrl-d는 종료 방지: 2초 안에 한 번 더 누르면 전달 (host shell은 즉시)",
    "  종료된 OMP pane(종료됨 안내): 그 pane에서 Enter = 새 OMP 세션으로 다시 시작 (이전 대화는 새 OMP에서 /resume)",
    "  host shell 종료 시: Enter = 새 shell 시작 · prefix Ctrl-k / K = host terminal 강제 종료 (확인 필요)",
    "  prefix p        자동화 일시정지 / 재개(대조 후) (확인 필요)  (prefix Ctrl-p · 한글: ㅔ Space)",
    "  prefix x        실행 중인 Workbench 명령 중지 (확인 필요, 직접 실행한 프로그램은 Ctrl+C)  (prefix Ctrl-x · 한글: ㅌ Space)",
    "  prefix ?        명령 메뉴 · / 검색 · 메뉴 9 도움말",
    "  prefix Space    명령 메뉴: ↑/↓+Enter 또는 숫자 1-9/0 (Esc 취소) — 글자 키 없이 쓸 수 있음",
    "한글 IME: Ctrl-] 뒤 자모 + Space 로 영문 키 명령 (예: ㅂ Space = q detach, ㅋ = z; scroll 모드도 ㅓ/ㅏ/ㅎ/ㅂ),",
    "  또는 Ctrl을 누른 채 명령 키(Ctrl-] Ctrl-q), 숫자·Tab·[ = ? 방향키는 그대로, Ctrl-] Space 메뉴 (Ctrl-h/m/i/[ 는 제외)",
    "",
    "바로 scroll (모드 없음): 마우스 휠(해당 pane, 3줄) · Shift+PgUp/Shift+PgDn (focus pane 한 페이지)",
    "  스크롤한 pane에 입력/붙여넣기하면 자동으로 live 복귀 (다른 pane 위치는 유지)",
    "  앱이 마우스 추적을 켠 pane은 휠/클릭이 앱으로 전달, alt-screen 앱은 휠 → ↑/↓, 클릭 = focus",
    "  추적 안 하는 pane(OMP·shell)에서 드래그 = 선택, 놓으면 복사(OSC 52; 위/아래로 끌면 자동 스크롤)",
    "  tmux/herdr 안: 휠·Shift+PgUp/PgDn 그대로 동작 (tmux mouse on/off, herdr 설정 변경 불필요)",
    "  키가 가로채이면 prefix PgUp / prefix [ (Ctrl-]는 tmux·herdr prefix Ctrl-b와 겹치지 않음)",
    "scroll 모드 (키는 pane으로 전달되지 않음, 새 출력이 와도 보던 위치 유지):",
    "  PgUp/PgDn 한 페이지   ↑/↓ (k/j) 한 줄   Home/g 맨 위   End/G 맨 아래(live)   q/Esc 종료",

    "배치: 위 = Manager / Worker 탭 한 개, 아래 = host shell 전체 폭.",
    "  탭 전환: 탭 이름 클릭 · prefix ←/→ Manager/Worker · prefix ↑/↓ 위|host 높이 조절",
    "  (prefix 방향키 뒤 1초간 방향키 반복 가능)  prefix z(Ctrl-z) focus pane 확대/복원  prefix = 배치 초기화",
    "focus 변경은 host 입력 owner를 바꾸지 않는다.",
)

# scroll-mode keys (raw bytes typed while scroll mode is on); anything else is ignored, never forwarded
_SCROLL_KEYS = {
    b"\x1b[5~": "pgup", b"\x1b[6~": "pgdn", b"\x1b[A": "up", b"\x1bOA": "up", b"\x1b[B": "down",
    b"\x1bOB": "down", b"\x1b[H": "home", b"\x1b[1~": "home", b"\x1bOH": "home", b"\x1b[7~": "home",
    b"\x1b[F": "end", b"\x1b[4~": "end", b"\x1bOF": "end", b"\x1b[8~": "end",
    b"k": "up", b"j": "down", b"g": "home", b"G": "end", b"q": "quit", b"Q": "quit", b"\x1b": "quit",
}


def _clip(text: str, width: int) -> str:
    """Shorten ``text`` to at most ``width`` display columns, ending in an ellipsis when shortened."""
    if wcswidth(text) <= width:
        return text
    out, used = [], 0
    for ch in text:
        size = max(wcswidth(ch), 0)
        if used + size > width - 1:
            break
        out.append(ch)
        used += size
    return "".join(out) + "…"


def _safe_tail(segment: bytes, keep: int) -> bytes:
    """Newest ``keep`` bytes, advanced to a boundary: after a newline, else at an ESC that starts a sequence."""
    if len(segment) <= keep:
        return bytes(segment)
    return _align(bytes(segment[-keep:]), before=bytes(segment[-keep - 1:-keep]))


def _align(tail: bytes, before: bytes | None = None) -> bytes:
    """``tail`` cut out of a longer stream, advanced to a safe start (see ``_safe_tail``).

    ``before`` is the byte just before the cut when known: a leading ``\\`` is
    dropped only when it is the second half of a split ``ESC \\`` (``before`` is
    ESC, or unknown). A bounded loop (o1-fix-03): any number of string
    terminators in the tail is fine.
    """
    newline = tail.find(b"\n")
    if newline >= 0:
        return tail[newline + 1:]
    if tail[:1] == b"\\" and before in (None, b"\x1b"):
        tail = tail[1:]  # the cut fell between the ESC and the \ of a string terminator
    at = tail.find(b"\x1b")
    if at >= 0 and tail[at + 1:at + 2] == b"\\":
        # ESC \ (ST) ends a string the cut started inside (e.g. a tmux-wrapped notification): start after it
        # (and after any terminators right behind it; a loop, so any number of them is fine).
        start = at + 2
        while tail[start:start + 2] == b"\x1b\\":
            start += 2
        return tail[start:]
    if at >= 0 and tail[at + 1:at + 2] == b"\x1b":
        at += 1  # a tmux-doubled ESC: the cut is inside a passthrough; its inner sequence starts here
    if at >= 0:
        return tail[at:]
    while tail and tail[0] & 0xC0 == 0x80:
        tail = tail[1:]  # no boundary: at least do not start in the middle of a UTF-8 character
    return tail


def _identity(frame: ui_v1.Frame) -> tuple[Any, Any]:
    return (frame.header.get("session_id"), frame.header.get("generation"))


class Sender(Protocol):
    def send(self, kind: ClientType, payload: bytes = b"", **fields: Any) -> str: ...


def _tiled_boxes(rows: int, cols: int, layout: Layout) -> dict[PaneId, tuple[int, int, int, int]]:
    body = max(2, rows - HEADER_ROWS - FOOTER_ROWS)
    top_h = top_height(body, layout.row_ratio)
    bottom_height = max(1, body - top_h)
    bottom = HEADER_ROWS + top_h
    return {PaneId.MANAGER_OMP: (HEADER_ROWS, 0, top_h, max(1, cols)),
            PaneId.WORKER_OMP: (HEADER_ROWS, 0, top_h, max(1, cols)),
            PaneId.HOST_SHELL: (bottom, 0, bottom_height, max(1, cols))}


def _zoom_box(rows: int, cols: int) -> tuple[int, int, int, int]:
    return (HEADER_ROWS, 0, max(2, rows - HEADER_ROWS - FOOTER_ROWS), max(1, cols))


def pane_boxes(rows: int, cols: int, layout: Layout = DEFAULT_LAYOUT,
               zoom: PaneId | None = None,
               active_agent: PaneId = PaneId.MANAGER_OMP) -> dict[PaneId, tuple[int, int, int, int]]:
    """Visible boxes: the active full-width agent tab above the host, or one zoomed pane."""
    if zoom is not None:
        return {zoom: _zoom_box(rows, cols)}
    boxes = _tiled_boxes(rows, cols, layout)
    return {active_agent: boxes[active_agent], PaneId.HOST_SHELL: boxes[PaneId.HOST_SHELL]}


def pane_inner_sizes(rows: int, cols: int, layout: Layout = DEFAULT_LAYOUT,
                     zoom: PaneId | None = None) -> dict[PaneId, tuple[int, int]]:
    """(rows, cols) of each pane's terminal area inside its border.

    A hidden (zoomed-away) pane keeps the size it has in the un-zoomed layout, so un-zooming needs no resize for it.
    """
    boxes = _tiled_boxes(rows, cols, layout)
    if zoom is not None:
        boxes[zoom] = _zoom_box(rows, cols)
    return {pane: (max(1, height - 2), max(1, width - 2)) for pane, (_, _, height, width) in boxes.items()}


class _CountingDeque(deque):
    """History ``top`` queue that counts every line pushed, so a scrolled view can hold its place."""

    pushed = 0

    def append(self, item: Any) -> None:
        self.pushed += 1
        super().append(item)

    def extend(self, items: Any) -> None:
        for item in items:
            self.append(item)


class PaneScreen(TerminalScreen):
    """TerminalScreen whose history queue counts pushes (also after alternate-screen swaps)."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._count_history()

    resets = 0  # full resets (RIS, session replacement) so far: a selection made before one is void

    def reset(self) -> None:
        self.resets += 1
        super().reset()

    def _restore(self, state: dict[str, object]) -> None:
        super()._restore(state)
        self._count_history()

    def _count_history(self) -> None:
        top = self.history.top
        if not isinstance(top, _CountingDeque):
            self.history = self.history._replace(top=_CountingDeque(top, maxlen=top.maxlen))


@dataclass
class _ScrollView:
    queue: Any  # the history queue the anchor refers to
    anchor: int  # absolute history line index at the top edge of the view (pushed - offset)


@dataclass
class _Selection:
    """A drag-to-copy selection in pane content coordinates: (absolute history line, column) pairs.

    The absolute line is ``history.pushed - offset + row``, so it keeps pointing at the same output while the
    view scrolls or new lines arrive. ``queue`` ties it to the history it was made on.
    """

    pane: PaneId
    queue: Any
    anchor: tuple[int, int]
    cursor: tuple[int, int]
    dragging: bool = True
    edge: int = 0  # -1 = pointer above the pane's inner area, 1 = below, 0 = inside
    column: int = 0  # last pointer column (clamped), used by the auto-scroll tick
    next_scroll: float = float("-inf")
    resets: int = 0  # the pane screen's reset count when the selection began

    @property
    def moved(self) -> bool:
        return self.anchor != self.cursor

    def span(self) -> tuple[tuple[int, int], tuple[int, int]]:
        return (self.anchor, self.cursor) if self.anchor <= self.cursor else (self.cursor, self.anchor)


@dataclass
class PaneView:
    screen: TerminalScreen
    stream: Any
    identity: tuple[Any, Any] | None = None
    # DECSET/DECRST 2004 is tracked on receipt (not on feed), so dropped output needs no re-scan.
    bracketed: bool | None = None  # last received DECSET/DECRST 2004; None = never seen
    modes: set = field(default_factory=set)  # DECSET modes seen on receipt: 1 (DECCKM), 1000/1002/1003/1006, 47/1047/1049
    tail: bytes = b""  # possibly split private-mode sequence at the end of the previous received chunk
    received_identity: tuple[Any, Any] | None = None  # identity of the last received frame (2004 tracking)
    # (identity, kind, memoryview, CLIP_*: in an OSC 52 body, and whether out of the accounting) received, not fed
    backlog: deque = field(default_factory=deque)
    backlog_bytes: int = 0  # unfed LIVE bytes (outside OSC 52 bodies): the catch-up accounting
    clip_bytes: int = 0  # unfed LIVE bytes inside OSC 52 bodies: cheap to feed (never drawn), never trigger catch-up
    clip_body: int | None = None  # receipt: bytes of the OSC 52 body being received; None outside one
    clip_carry: bytes = b""  # receipt: a possibly split ``ESC ] 52 ;`` at the end of the previous received chunk
    replay_bytes: int = 0  # unfed REPLAY bytes
    tail_bytes: int = 0  # unfed TAIL bytes
    clipboard: Callable[[bytes | None], None] | None = None  # OSC 52 writes of this pane (OMP panes only)
    skipped_bytes: int = 0  # total bytes the UI skipped while catching up
    catchup_until: float = 0.0  # monotonic time until which the indicator is shown
    nudge_after: float = 0.0  # no repaint nudge before this monotonic time
    nudge_due: bool = False  # a catch-up still owes the pane a repaint nudge

    @property
    def mouse_tracking(self) -> bool:
        return bool(self.modes & MOUSE_TRACKING_MODES)

    @property
    def alt_screen(self) -> bool:
        return bool(self.modes & ALT_SCREEN_MODES)

    def count(self, kind: str, size: int, body: int = CLIP_NONE) -> None:
        if kind is LIVE and body == CLIP_EXEMPT:
            self.clip_bytes += size
        elif kind is LIVE:
            self.backlog_bytes += size
        elif kind is REPLAY:
            self.replay_bytes += size
        else:
            self.tail_bytes += size


@dataclass
class HostPanel:
    focus_key: bytes = b""
    painted_tabs: tuple | None = None
    hits: tuple = ()
    page: int = 0
    last: int = 0

    def layout(self, rows: int, cols: int, title: str, details: list[str], actions: str) -> list[str]:
        lines = []
        for text in details:
            start = used = 0
            for index, char in enumerate(text):
                size = max(0, wcswidth(char))
                if used + size > cols - 2:
                    lines.append(text[start:index])
                    start, used = index, 0
                used += size
            if text:
                lines.append(text[start:])
        height = rows - 3
        self.last = max(0, (len(lines) - 1) // height)
        self.page = min(self.page, self.last)
        start = self.page * height
        body = lines[start:start + height]
        return [f"{title} {self.page + 1}/{self.last + 1}", *body, *([""] * (height - len(body))),
                actions, "↑↓ 페이지 · Esc 닫기"]


class ProductModel:
    def __init__(self, sender: Sender, rows: int, cols: int, *, clock: Callable[[], float] = time.time,
                 monotonic: Callable[[], float] = time.monotonic, environ: Mapping[str, str] | None = None):
        self.sender = sender
        self._environ = environ  # None: the process environment, read when a copy happens (TMUX)
        self._sel: _Selection | None = None  # drag-to-copy selection (dragging, or kept highlighted after the copy)
        self._out = b""  # terminal bytes the app loop writes (OSC 52); the model never touches the terminal
        self.clock = clock
        self._mono = monotonic
        self.rows, self.cols = rows, cols
        self.focus = PaneId.MANAGER_OMP
        self.active_agent = PaneId.MANAGER_OMP
        self.state: dict[str, Any] = {}
        self.last_seen: float | None = None
        self.notice = ""
        self.help_open = False
        self.menu_open = False
        self.menu_index = 0
        self.menu_warning = ""
        self.menu_draw_failed = False
        self.menu_help = None
        self.menu_query = None
        self.menu_decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self.host_panel: HostPanel | None = None
        self.host_request = ""
        self.kill_confirm_open = False  # host terminal kill confirmation (C-D63): modal like the menu
        self.pause_confirm: str | None = None  # automation "pause" / "resume" confirmation (CW-18 U5): same kind of modal
        self.stop_confirm: dict[str, str] | None = None  # command stop confirmation (CS-O10): the command shown {command_id, owner, label}
        self._mode: PaneId | None = None  # explicit scroll mode (prefix [): keys drive the view, never the pane
        self._views: dict[PaneId, _ScrollView] = {}  # panes whose view is scrolled back (wheel, Shift+PgUp, mode)
        self.mouse_capture = True  # outer-terminal mouse reporting wanted (prefix m toggles; the app loop applies it)
        self._mouse_reassert = False  # prefix r: the app loop re-sends the outer mouse mode once
        self.quit = False
        self.closed_reason: str | None = None
        self.takeover_prompt: dict[str, Any] | None = None  # AC-T05 '직접 입력할까요?': {target} copied when shown
        self._prompt_release = False  # the click that decided the prompt: its motion/release reach no pane
        self.parser = InputParser()
        self.pending: dict[str, tuple[ClientType, PaneId | None]] = {}
        self._replaying = False
        self.layout = DEFAULT_LAYOUT  # agent/host height ratio; legacy width is ignored
        self.zoom: PaneId | None = None  # the zoomed pane (always the focus pane) or None
        self.layout_dirty = False  # the app persists the layout (ui-layout.json) when this is set
        self._drag_offset: int | None = None  # grabbed row relative to the host border
        self._mouse_grab: tuple[PaneId, Any] | None = None  # (tracking pane, its session) of the held press (AC-T01)
        self._repeat_until: float | None = None  # bare arrows resize until then (tmux-like repeat)
        self._last_now = 0.0
        self._restarting: dict[PaneId, Any] = {}  # OMP pane -> its generation when the restart was requested (C-D62)
        self._ctrl_d: tuple[PaneId, float] | None = None  # (OMP pane, deadline) of a Ctrl-d held for confirmation
        self._unsent: set[PaneId] = set()  # panes whose current inner size was not sent to the backend yet
        self._last_resize_sent = float("-inf")
        self.sizes = pane_inner_sizes(rows, cols)
        self.panes: dict[PaneId, PaneView] = {}
        for pane in PANES:
            r, c = self.sizes[pane]
            screen = PaneScreen(c, r, history=HOST_SCROLLBACK if pane is PaneId.HOST_SHELL else SCROLLBACK,
                                reply=lambda data, pane=pane: self._query_reply(pane, data))
            view = PaneView(screen, None)
            if pane in OSC52_PANES:
                view.clipboard = lambda body, pane=pane: self._pane_clipboard(pane, body)
            view.stream = self._new_stream(view)
            self.panes[pane] = view
        self.shell_tabs = ShellTabs(self)

    def view_for(self, pane: PaneId) -> PaneView:
        return self.shell_tabs.view if pane is PaneId.HOST_SHELL else self.panes[pane]

    @staticmethod
    def _new_stream(view: PaneView) -> Any:
        return make_stream(view.screen, clipboard=view.clipboard, clipboard_max=OSC52_MAX_BYTES)

    # -- sending ---------------------------------------------------------
    def _send(self, kind: ClientType, payload: bytes = b"", pane: PaneId | None = None, **fields: Any) -> str:
        if pane is PaneId.HOST_SHELL and self.shell_tabs.extra and kind in (ClientType.INPUT, ClientType.PASTE):
            self.shell_tabs.input(payload)
            return ""
        if kind in (ClientType.INPUT, ClientType.PASTE) and pane is not None and self.pane_exited(pane):
            return ""  # nothing typed reaches an exited OMP pane; Enter restarts it instead (C-D62)
        if pane is not None:
            fields["pane"] = pane.value
        request_id = self.sender.send(kind, payload, **fields)
        self.pending[request_id] = (kind, pane)
        return request_id

    def _query_reply(self, pane: PaneId, data: bytes) -> None:
        # Terminal query answers (DSR/DA) go to the pane like a real terminal would.
        # Replayed history must not re-answer old queries (no duplicate input).
        if self._replaying or not data:
            return
        if pane is PaneId.HOST_SHELL and self.shell_tabs.extra:
            # This callback belongs to the original Host screen, never to the selected tab.
            return
        request_id = self._send(ClientType.INPUT, data, pane)
        if request_id:
            self.pending[request_id] = (ClientType.INPUT, None)  # quiet: refusals are not shown

    # -- backend frames --------------------------------------------------
    def touch(self) -> None:
        self.last_seen = self.clock()

    def apply_snapshot(self, snapshot: dict[str, Any], *, adopt_focus: bool = False) -> None:
        self.state = snapshot
        self.shell_tabs.sync(snapshot)
        if not self.too_small() and not self.drag_active:
            self.shell_tabs.resize(*self.sizes[PaneId.HOST_SHELL])
        self.touch()
        if adopt_focus or not any(k is ClientType.FOCUS for k, _ in self.pending.values()):
            before = self.focus
            try:
                self.focus = PaneId(snapshot.get("focus", self.focus.value))
            except ValueError:
                pass
            if self.focus is not before:
                self._clear_selection()
        if self._ctrl_d is not None and self._ctrl_d[0] is not self.focus:
            self._cancel_ctrl_d()  # a backend-driven focus change drops a held Ctrl-d
        if self._mode is not None and self._mode is not self.focus:
            self.exit_scroll()  # a backend-driven focus change leaves scroll mode, like prefix 1/2/3
        self._sync_focus()
        self._sync_restarts()
        self._check_prompt()

    def attach_done(self, snapshot: dict[str, Any]) -> None:
        self.apply_snapshot(snapshot, adopt_focus=True)

    def on_display(self, frame: ui_v1.Frame) -> None:
        """Synchronous path (attach replay, tests): feed the frame now."""
        if self.shell_tabs.display(frame):
            self.touch()
            return
        pane = self._display_pane(frame)
        if pane is None:
            return
        view, identity = self.panes[pane], _identity(frame)
        self._note_new_session(pane, identity)
        payload = memoryview(frame.payload)
        for start, end, body in self._receive(view, identity, frame.payload):
            self._apply(view, identity, bool(frame.header.get("replay")), bytes(payload[start:end]), body)

    def _display_pane(self, frame: ui_v1.Frame) -> PaneId | None:
        self.touch()
        try:
            return PaneId(frame.header.get("pane"))
        except ValueError:
            return None

    def _note_new_session(self, pane: PaneId, identity: tuple[Any, Any]) -> None:
        """Output of a newer session/generation than the one the last state calls exited: the pane was restarted
        (C-D62) and is live now, without waiting for the next periodic state push (its start-up queries and typed
        keys must not be dropped)."""
        if pane not in RESTARTABLE or identity[0] is None:
            return
        info = self.state.get("panes", {}).get(pane.value)
        if not isinstance(info, dict) or info.get("alive"):
            return
        session, generation = info.get("session_id"), info.get("generation")
        newer = generation is not None and isinstance(identity[1], int) and identity[1] > generation
        if newer or (session is not None and identity[0] != session):
            info["alive"] = True
            info["exit_status"] = None
            self._restarting.pop(pane, None)
            if self.notice == RESTARTING_NOTICE:
                self.notice = ""

    def _receive(self, view: PaneView, identity: tuple[Any, Any], payload: bytes) -> list[tuple[int, int, bool]]:
        """Receipt-time bookkeeping, once per received byte: 2004 state of the pane's current session.

        Returns ``payload`` as ``(start, end, in an OSC 52 body)`` segments (p27-cd69-review-01 P2-2).
        """
        if view.received_identity is not None and identity != view.received_identity:
            view.bracketed, view.tail = None, b""  # the pane's process/session was replaced
            view.modes.clear()
            view.clip_body, view.clip_carry = None, b""
        view.received_identity = identity
        self._track_bracketed(view, payload)
        segments: list[tuple[int, int, bool]] = []
        at = 0
        for start, end in self._clip_ranges(view, payload):
            if start > at:
                segments.append((at, start, False))
            segments.append((start, end, True))
            at = end
        if at < len(payload):
            segments.append((at, len(payload), False))
        return segments

    @staticmethod
    def _clip_ranges(view: PaneView, payload: bytes) -> list[tuple[int, int]]:
        """The ranges of ``payload`` inside OSC 52 bodies (plain or tmux-wrapped), also across chunks.

        Like the stream, a body ends at BEL, ESC, CAN or SUB, and is given up after STRING_MAX bytes.
        """
        carry, view.clip_carry = view.clip_carry, b""
        data = carry + payload if carry else payload
        offset, n = len(carry), len(data)
        ranges: list[tuple[int, int]] = []
        i = 0
        while i < n:
            if view.clip_body is None:
                match = _OSC52_START.search(data, i)
                if match is None:
                    esc = data.rfind(b"\x1b", max(i, n - len(_OSC52_PREFIX) + 1))
                    if esc >= 0 and _OSC52_PREFIX.startswith(data[esc:]):
                        view.clip_carry = data[esc:]
                    break
                i, view.clip_body = match.end(), 0  # a complete prefix never stays in the carry: i >= offset
                continue
            limit = min(n, i + STRING_MAX - view.clip_body)
            match = _OSC52_STOP.search(data, i, limit)
            stop = limit if match is None else match.start()
            if stop > i:
                ranges.append((i - offset, stop - offset))
                view.clip_body += stop - i
            if match is not None or view.clip_body >= STRING_MAX:
                view.clip_body = None  # ended (the terminator is ordinary output) or given up like the stream
            i = stop
        return ranges

    def _apply(self, view: PaneView, identity: tuple[Any, Any], quiet: bool, payload: bytes,
               body: bool = False) -> None:
        """Feed pyte. ``quiet``: replayed/skipped-ahead output must not answer (stale) terminal queries.

        ``body``: ``payload`` is inside an OSC 52 body; skipped when the stream did not see that body begin
        (it started over inside it: catch-up), so it is never drawn as base64 (p27-cd69-review-01 P2-2).
        """
        if view.identity is not None and identity != view.identity:
            view.screen.reset()  # the pane's process/session was replaced
            view.stream = self._new_stream(view)  # o1-fix-02: no escape/string state carries over
            self._history_cleared(view)
        view.identity = identity
        if body and not view.stream.in_clipboard_body:
            return
        self._replaying = quiet
        view.stream.quiet = quiet  # C-D69 (1): replayed/skipped-ahead output never copies
        try:
            view.stream.feed(payload)
        finally:
            self._replaying = False
            view.stream.quiet = False
        self._sync_scroll()

    # -- decoupled intake: drain the socket fast, feed pyte in bounded slices ----
    def enqueue_display(self, frame: ui_v1.Frame) -> None:
        if self.shell_tabs.display(frame):
            self.touch()
            return
        pane = self._display_pane(frame)
        if pane is None or not frame.payload:
            return
        view, identity = self.panes[pane], _identity(frame)
        self._note_new_session(pane, identity)
        segments = self._receive(view, identity, frame.payload)
        # backend replay is bounded by its retained tail: never part of the catch-up accounting; nor are OSC 52
        # bodies (p27-cd69-review-01 P2-2: a /copy up to the 1 MiB cap must not be dropped by a catch-up)
        kind = REPLAY if frame.header.get("replay") else LIVE
        payload = memoryview(frame.payload)
        for start, end, body in segments:
            if not body:
                parts = [(start, end, CLIP_NONE)]
            elif kind is not LIVE:
                parts = [(start, end, CLIP_COUNTED)]
            else:  # at most CLIP_BACKLOG_MAX body bytes wait outside the accounting
                split = min(end, start + max(0, CLIP_BACKLOG_MAX - view.clip_bytes))
                parts = [(start, split, CLIP_EXEMPT), (split, end, CLIP_COUNTED)]
            for a, b, clip in parts:
                if b > a:
                    view.backlog.append((identity, kind, payload[a:b], clip))
                    view.count(kind, b - a, clip)

    def has_backlog(self) -> bool:
        return any(view.backlog for view in self.panes.values())

    def feed_pending(self, *, max_bytes: int = FEED_SLICE_BYTES, max_seconds: float = FEED_SLICE_SECONDS) -> bool:
        """Feed queued output for at most ``max_bytes``/``max_seconds``; True while a backlog remains."""
        for pane in PANES:  # O(1) per pane: counters only, no backlog scan
            view = self.panes[pane]
            # attach replay is fed completely first; live backlog (and an unfinished catch-up tail) may be dropped
            if view.backlog_bytes > CATCHUP_BACKLOG_BYTES and not view.replay_bytes:
                self._catch_up(pane)
        deadline = time.monotonic() + max_seconds
        fed, progress = 0, True
        while progress and fed < max_bytes and time.monotonic() < deadline:
            progress = False
            for pane in PANES:
                view = self.panes[pane]
                if not view.backlog:
                    continue
                identity, kind, payload, body = view.backlog[0]
                step = FEED_SLICE_BYTES if body else FEED_CHUNK_BYTES  # an OSC 52 body never reaches pyte
                chunk = bytes(payload[:step])
                if len(payload) > step:
                    view.backlog[0] = (identity, kind, payload[step:], body)  # memoryview: O(1) slice
                else:
                    view.backlog.popleft()
                view.count(kind, -len(chunk), body)
                self._apply(view, identity, kind is not LIVE, chunk, body)
                fed += len(chunk)
                progress = True
        for pane in PANES:  # a rate-limited nudge is sent later, at the latest once the pane's backlog is fed
            view = self.panes[pane]
            if view.nudge_due and (not view.backlog or time.monotonic() >= view.nudge_after):
                self._nudge(pane)
        return self.has_backlog()

    def _catch_up(self, pane: PaneId) -> None:
        """Drop the older backlog, reset this pane's screen and feed only the newest tail.

        Cost is bounded by the kept tail, not by the backlog: the tail is collected by walking from the
        newest item; older items are dropped without being joined (2004 state was tracked on receipt).
        A previous, unfinished catch-up tail is dropped like live output. The display is a view: backend
        state and its retained tail are untouched. The pane application is asked to repaint through the
        usual resize nudge (rate limited while catch-ups repeat).
        """
        view = self.panes[pane]
        pending = view.backlog_bytes + view.clip_bytes + view.tail_bytes
        newest = view.backlog[-1][0]
        # a copy is lost when an OSC 52 body is queued (dropped, or in the quiet tail) or still being received
        copy_lost = view.clip_body is not None or any(item[3] for item in view.backlog)
        parts: list[tuple[memoryview, bool]] = []
        size, cut, before = 0, False, None
        for identity, _, payload, body in reversed(view.backlog):
            if identity != newest:
                break  # keep only what belongs to the newest session (its start is a natural boundary)
            room = CATCHUP_KEEP_BYTES - size
            if len(payload) > room:
                parts.append((payload[len(payload) - room:], body))
                before = bytes(payload[len(payload) - room - 1:len(payload) - room])
                cut = True  # older output of this session is dropped: start the tail at a safe boundary
                break
            parts.append((payload, body))
            size += len(payload)
        parts.reverse()
        segment = b"".join(part for part, _ in parts)
        tail = _align(segment, before=before) if cut else segment
        # the tail keeps its OSC 52 body marks: a body the new stream did not see begin is skipped, never drawn
        skip, at, kept = len(segment) - len(tail), 0, deque()
        for part, body in parts:
            end = at + len(part)
            if end > skip:
                kept.append((newest, TAIL, memoryview(tail)[max(at, skip) - skip:end - skip], body))
            at = end
        dropped = self._history_cleared(view)
        view.screen.reset()
        view.stream = self._new_stream(view)
        view.backlog = kept  # stale queries not answered
        view.backlog_bytes, view.clip_bytes, view.tail_bytes = 0, 0, len(tail)
        view.skipped_bytes += pending - len(tail)
        now = time.monotonic()
        view.catchup_until = now + CATCHUP_NOTE_SECONDS
        self.notice = (f"[{self._pane_name(pane)}] 출력 따라잡음: {pending - len(tail)} bytes 건너뜀"
                       + (" · 복사 건너뜀" if copy_lost and pane in OSC52_PANES else "")
                       + (" · scroll 보기는 live로 복귀" if dropped else ""))
        view.nudge_due = True
        if now >= view.nudge_after:
            self._nudge(pane)

    def _nudge(self, pane: PaneId) -> None:
        view = self.panes[pane]
        view.nudge_due = False
        view.nudge_after = time.monotonic() + CATCHUP_NUDGE_SECONDS
        self.redraw(pane)

    def catching_up(self, pane: PaneId) -> bool:
        return time.monotonic() < self.panes[pane].catchup_until

    def on_state(self, snapshot: dict[str, Any]) -> None:
        self.apply_snapshot(snapshot)

    def on_result(self, header: dict[str, Any]) -> None:
        self.touch()
        kind, pane = self.pending.pop(header.get("id"), (None, None))
        if header.get("final") is True:  # the final outcome of a stop (CS-O10): its request was answered by an ack already
            self._stop_outcome(header)
            return
        if header.get("snapshot"):
            self.apply_snapshot(header["snapshot"])
        if self.shell_tabs.result(header):
            return
        if kind is ClientType.SET_HOST_EXECUTOR:
            self.host_request = ""
            control = header.get("host_control")
            if header.get("ok") and isinstance(control, dict):
                self.host_info()["host_control"] = control
                self.notice = "다음 담당 변경 완료"
            else:
                self.notice = "담당 변경 거부 · 상태 확인 후 다시 선택"
            return
        shell = header.get("shell")
        if header.get("ok") and isinstance(shell, dict):
            host = self.state.get("panes", {}).get(PaneId.HOST_SHELL.value)
            if isinstance(host, dict):
                host["shell"] = shell
                host["input_owner"] = shell.get("input_owner", host.get("input_owner"))
        if kind is ClientType.RESTART_PANE and not header.get("ok") and pane is not None:
            self._restarting.pop(pane, None)  # refused: Enter may try again
            if self.notice == RESTARTING_NOTICE:
                self.notice = ""
        if kind is ClientType.RESTART_PANE and header.get("ok") and pane is PaneId.HOST_SHELL:
            host = self.state.get("panes", {}).get(PaneId.HOST_SHELL.value)
            if isinstance(host, dict) and header.get("input_owner") in ("user", "manager"):
                host["input_owner"] = header["input_owner"]
        if header.get("ok"):
            if kind is ClientType.KILL_PANE:
                survivors = header.get("survivors")
                left = f" (종료되지 않은 process {len(survivors)}개)" if isinstance(survivors, (list, tuple)) and survivors else ""
                self.notice = KILLED_NOTICE + left
            elif kind is ClientType.TAKEOVER_REQUEST:
                if isinstance(shell, dict) and not shell.get("takeover_requested"):
                    owner = shell.get("input_owner") or self.input_owner()
                    self.notice = f"인수 요청이 기록되지 않음 — 이미 host 입력 owner={owner}"
                else:
                    self.notice = "인수 요청됨 — prefix c 로 확인"
            elif kind is ClientType.TAKEOVER_CONFIRM:
                self.notice = "인수 확인됨: host 입력 owner 변경"
            elif kind is ClientType.TAKEOVER_CURRENT:
                self.notice = PROMPT_DONE_NOTICE
            elif kind is ClientType.HANDOFF:
                self.notice = "host shell을 manager에게 되돌림"
            elif kind in (ClientType.PAUSE, ClientType.RESUME):
                self._automation_result(kind, header.get("automation"))
            elif kind is ClientType.STOP_COMMAND:
                self.notice = STOP_RUNNING_NOTICE  # accepted: the outcome follows as a final result
            return
        if kind is ClientType.INPUT and pane is None:
            return  # terminal-query reply refused; not a user action
        what = {ClientType.PASTE: "붙여넣기", ClientType.INPUT: "입력",
                                         ClientType.RESTART_PANE: "재시작", ClientType.KILL_PANE: "강제 종료",
                                         ClientType.PAUSE: "일시정지", ClientType.RESUME: "재개",
                                         ClientType.STOP_COMMAND: "명령 중지",
                                         ClientType.TAKEOVER_CURRENT: "직접 입력 인수"}.get(kind, str(kind.value if kind else "요청"))
        target = f" [{self._pane_name(pane)}]" if pane else ""
        text = f"{what} 거부{target}: {header.get('reason')}: {header.get('detail') or ''}".rstrip(": ")
        held = self._held_reasons(header)
        if held:
            text += f" (보류: {', '.join(HELD_REASON_TEXT.get(r) or r for r in held)})"
            if any(r in JOB_HELD_REASONS for r in held):
                text += f" · {JOB_HELD_HINT}"
        self.notice = text
        if kind is ClientType.TAKEOVER_CURRENT:
            # The shell may already have changed hands mid-way: never guess, refresh once (no takeover retry).
            self._send(ClientType.SNAPSHOT)
            self.notice = f"{text} · 인수 실패 — Host 상태 재확인 중, 입력 가능 여부를 확인한 뒤 다시 입력하세요"

    def _automation_result(self, kind: ClientType, automation: Any) -> None:
        """A pause/resume answer carries the automation state at once; the rest finishes in a later state push."""
        if isinstance(automation, dict):
            merged = dict(self._automation())
            merged.update(automation)
            self.state["automation"] = merged
        state = self._automation().get("state")
        if kind is ClientType.PAUSE:
            self.notice = "자동화 일시정지됨" if state == "paused" else "자동화 일시정지 요청됨 — 진행은 상태줄에서 확인"
        elif state == "resuming":
            self.notice = "자동화 재개 진행 중"
        elif state in ("paused", "pausing"):
            self.notice = "자동화 재개 요청됨 — 아직 일시정지 상태입니다"
        else:
            self.notice = "자동화 재개됨"

    def _held_reasons(self, header: dict[str, Any]) -> list[str]:
        for source in (header.get("shell"), self.host_info().get("shell"), header):
            reasons = source.get("held_reasons") if isinstance(source, dict) else None
            if isinstance(reasons, (list, tuple)) and reasons:
                return [str(r) for r in reasons]
        return []

    def on_closing(self, header: dict[str, Any]) -> None:
        self.closed_reason = str(header.get("reason") or "closed")
        self.takeover_prompt = None  # nothing is confirmed over a closed connection
        self.notice = f"backend가 연결을 닫음: {self.closed_reason}"

    # -- user input ------------------------------------------------------
    def handle_input(self, data: bytes, *, now: float | None = None) -> bool:
        """Parse and act on typed bytes; True when an event was handled (the caller redraws)."""
        self._last_now = self._mono() if now is None else now
        self.parser.jamo_keys = (self._mode is not None or self._confirm_open()
                                 or self.takeover_prompt is not None)  # a lone jamo is its 2-set letter key
        return self._handle_events(self.parser.feed(data, now=now))

    def flush_input(self, *, now: float | None = None) -> bool:
        """Release held partial input (e.g. a lone Esc); True when an event was handled (the caller redraws)."""
        self._last_now = self._mono() if now is None else now
        self.parser.jamo_keys = (self._mode is not None or self._confirm_open()
                                 or self.takeover_prompt is not None)
        expired = self._repeat_until is not None and self._last_now >= self._repeat_until
        if expired:
            self._repeat_until = None  # the resize-repeat hint leaves the footer
        if self._ctrl_d is not None and self._last_now > self._ctrl_d[1]:
            self._cancel_ctrl_d()  # the confirmation window is over: the first Ctrl-d stays dropped
            expired = True
        return self._handle_events(self.parser.flush(now=now)) or expired

    @staticmethod
    def _track_bracketed(view: PaneView, payload: bytes) -> None:
        data = view.tail + payload if view.tail else payload
        for match in _PRIVATE_MODE.finditer(data):
            enable = match.group(2) == b"h"
            for param in match.group(1).split(b";"):
                if param == b"2004":
                    view.bracketed = enable
                elif param.isdigit() and int(param) in MOUSE_TRACKING_MODES:
                    view.modes -= MOUSE_TRACKING_MODES  # a set replaces the mode, any reset turns tracking off
                    if enable:
                        view.modes.add(int(param))
                elif param.isdigit() and int(param) in _TRACKED_MODES:
                    (view.modes.add if enable else view.modes.discard)(int(param))
        # a split sequence can only start at the last ESC (its remaining bytes contain none): O(suffix)
        at = data.rfind(b"\x1b")
        view.tail = bytes(data[at:]) if at >= 0 and _PARTIAL_MODE.match(data, at) else b""

    def _bracketed_paste(self, pane: PaneId) -> bool:
        # Strip the markers only once the pane's application has turned DECSET 2004 off;
        # a never-observed state keeps the whole frame (fail-safe for the backend paste contract).
        # The sh (dash) fallback host shell never supports it: strip unless 2004h was observed.
        bracketed = self.view_for(pane).bracketed
        if pane is PaneId.HOST_SHELL and self.shell_tabs.extra:
            return bracketed is True
        if pane is PaneId.HOST_SHELL and (self.host_info().get("shell") or {}).get("kind") == "sh":
            return bracketed is True
        return bracketed is not False

    def _handle_events(self, events: list) -> bool:
        handled = self._handle_event_list(events)
        if self.menu_open and self.parser.prefix_active:
            self._close_menu()  # the prefix key alone closes the menu (its label says so)
            self.parser.cancel_prefix()  # ... and is spent: the next key is ordinary input again
            handled = True
        return handled

    def _handle_event_list(self, events: list) -> bool:
        menu_chunk = self.menu_open
        if menu_chunk and any(isinstance(e, (Paste, PasteRejected)) for e in events):
            self.menu_warning = "메뉴 붙여넣기 차단 Esc"
            return True
        kill_chunk = self._confirm_open()  # an open confirmation judges the whole chunk (C-D63 review R3)
        chunk_keys = self._confirm_keys()
        single = len(events) == 1
        panel = self.host_panel
        if (panel and len(events) == 2 and all(isinstance(e, Mouse) for e in events)
                and not events[0].release and events[1].release and not self.shell_tabs.mode):
            events = events[:1]
            single = True
        editing_name = self.shell_tabs.mode == "rename"
        prompt_seen = self.takeover_prompt is not None  # a chunk that met the prompt reaches no pane afterwards
        prompt_shown = prompt_seen  # only a prompt already drawn before this chunk can be answered by it
        for event in events:
            if self._repeat_until is not None:
                if self._last_now >= self._repeat_until or self._mode is not None:
                    self._repeat_until = None
                elif isinstance(event, Passthrough):
                    remaining = self._repeat_arrows(event.data)
                    if not remaining:
                        continue  # every key was a resize-repeat arrow: nothing goes to the pane
                    event = Passthrough(remaining)
                    self._repeat_until = None
                elif not isinstance(event, Mouse):
                    self._repeat_until = None
            if self._ctrl_d is not None and not self._continues_ctrl_d(event):
                self._cancel_ctrl_d()  # any other key, a paste or a command drops the held first Ctrl-d
            if not isinstance(event, Mouse):
                self.shell_tabs.last_press = None
                self._clear_selection()  # the next key (or paste, command, page scroll) ends the highlight
            if prompt_seen or self.takeover_prompt is not None:
                prompt_seen = True
                if self.takeover_prompt is not None and prompt_shown:
                    self._prompt_event(event, single=single)
                elif isinstance(event, Mouse) and event.release:
                    self._prompt_release = False  # the click's release was spent here
                continue  # the rest of the chunk that opened (unseen) or answered the prompt is dropped
            if kill_chunk:
                if self._confirm_open():
                    self._confirm_event(event, single=single)
                elif not single and self._confirm_starts(event, chunk_keys):
                    self.notice = self._cancelled_notice(chunk_keys)
                continue  # the rest of a multi-event chunk after the decision is dropped: no pane sees it
            if self._confirm_open():
                self._confirm_event(event, single=True)
                continue
            if self.shell_tabs.focus_new:
                if single and isinstance(event, Passthrough) and event.data == b"\x1b":
                    self.shell_tabs.cancel()
                    self.notice = "새 탭 자동 선택 취소"
                continue
            if panel or self.host_panel:
                if not single or self.parser.prefix_active:
                    self.shell_tabs.shown = False
                if editing_name:
                    if self.shell_tabs.mode == "rename":
                        self.shell_tabs.event(event)
                    continue
                if panel and single and not self.parser.prefix_active:
                    self._panel_event(event)
                continue
            if menu_chunk or self.menu_open:
                if self.menu_open:
                    menu_chunk = True
                    self._menu_event(event)
                continue
            if isinstance(event, Command):
                self.help_open = False
                self._end_drag()
                self._repeat_until = None
                self._command(event.key)
            elif isinstance(event, Mouse):
                if not self.help_open:  # the overlay is closed by keys only
                    self._mouse(event)
            elif isinstance(event, PageScroll):
                self.help_open = False
                self.scroll_by(event.direction * self._page(self.focus), self.focus)
            elif isinstance(event, PasteRejected):
                self.help_open = False
                self.notice = f"붙여넣기 거부: paste_too_large: {event.reason}"
            elif isinstance(event, Paste) and self._mode is not None:
                self.help_open = False
                self.notice = "scroll 모드: 붙여넣기는 pane으로 전달되지 않음 (q로 종료)"
            elif isinstance(event, Paste) and self.pane_exited(self.focus):
                self.help_open = False
                self.notice = self._exited_keys_notice(self.focus)
            elif isinstance(event, Paste):
                self.help_open = False  # the paste is delivered, not swallowed by the overlay
                if self._host_gate(event):
                    continue
                data = event.data
                if not self._bracketed_paste(self.focus):
                    data = data[len(PASTE_START):-len(PASTE_END)]  # app did not enable DECSET 2004
                self._live_for_input()
                self._send(ClientType.PASTE, data, self.focus)
            elif self.help_open:
                self.help_open = False  # any other key just closes the overlay
            elif isinstance(event, Passthrough) and self._mode is not None:
                self._scroll_input(event.data)  # scroll mode: keys drive the view, never the pane
            elif isinstance(event, Passthrough):
                if self._host_gate(event):
                    continue
                self._send_input(event.data)
        return bool(events)

    # -- host input hold and the direct-input prompt (AC-T04/T05) -------------------------------------------------
    def _prompt_offered(self) -> bool:
        """The backend offers ``takeover_current`` for exactly this managed run (and nothing else holds the host)."""
        info = self.host_info()
        shell = info.get("shell") or {}
        return (self.input_owner() == "manager" and not info.get("automation_hold")
                and not shell.get("takeover_requested") and self.takeover_target() is not None)

    def _host_gate(self, event: Any) -> bool:
        """True when a typed key/paste for the host is held here: the prompt opens or the hold reason is shown.

        The triggering input is never stored or replayed. A lone Ctrl-C keeps its existing path."""
        if self.focus is not PaneId.HOST_SHELL or self.pane_exited(PaneId.HOST_SHELL):
            return False
        if isinstance(event, Passthrough) and event.data == b"\x03":
            return False
        block = self.host_input_block()
        if block is None:
            return False
        self._cancel_ctrl_d()
        if self._pending_kind(ClientType.TAKEOVER_CURRENT):
            self.notice = PROMPT_PENDING_NOTICE
        elif not self.shell_tabs.extra and self._prompt_offered():
            self.takeover_prompt = {"target": self.takeover_target()}
            self.notice = ""
        else:
            self.notice = f"Host 입력 보류: {block[0]} · {block[1]} (입력은 전송되지 않음)"
        return True

    def _prompt_invalid(self, shown: dict[str, Any]) -> str:
        if self.closed_reason:
            return "연결 종료"
        if self.focus is not PaneId.HOST_SHELL:
            return "포커스 이동"
        if self.pane_exited(PaneId.HOST_SHELL) or PaneId.HOST_SHELL in self._restarting:
            return "Host 종료·재시작"
        if not self._prompt_offered() or self.takeover_target() != shown.get("target"):
            return "실행 대상 변경"
        return ""

    def _check_prompt(self) -> None:
        """Close the prompt as soon as what it asks about is no longer current."""
        if self.takeover_prompt is None:
            return
        reason = self._prompt_invalid(self.takeover_prompt)
        if reason:
            self.takeover_prompt = None
            self._prompt_release = True  # a click in flight over the closed prompt reaches no pane
            self.notice = f"직접 입력 확인 닫힘: {reason} — 입력은 전송되지 않음"

    def _decide_prompt(self, yes: bool) -> None:
        shown, self.takeover_prompt = self.takeover_prompt, None
        if shown is None:
            return
        if not yes:
            self.notice = PROMPT_CANCELLED_NOTICE
            return
        reason = self._prompt_invalid(shown)
        if reason:
            self.notice = f"인수하지 않음: {reason} — 입력은 전송되지 않음"
        elif self._pending_kind(ClientType.TAKEOVER_CURRENT):
            self.notice = PROMPT_PENDING_NOTICE
        else:
            self._send(ClientType.TAKEOVER_CURRENT, target=dict(shown["target"]))  # the run shown, never a newer one
            self.notice = PROMPT_SENT_NOTICE

    def _prompt_event(self, event: Any, *, single: bool) -> None:
        """While the prompt is open nothing reaches a pane: y/click 예, n/Esc/click 아니요; a prefix command cancels."""
        if isinstance(event, Mouse):
            if not (event.button & (3 | 32 | 64) or event.release):
                hit = self._prompt_hit(event.x, event.y)
                if hit is not None:
                    self._prompt_release = True
                    self._decide_prompt(hit)
            return
        if isinstance(event, Command):
            self.takeover_prompt = None
            self.notice = PROMPT_CANCELLED_NOTICE
            self.help_open = False
            self._command(event.key)
            return
        if isinstance(event, Passthrough):
            data = event.data
            if data == b"\x1b" or (single and data in (b"n", b"N")):
                self._decide_prompt(False)
                return
            if single and data in (b"y", b"Y"):
                self._decide_prompt(True)
                return
        self.notice = PROMPT_FOOTER

    def takeover_box(self) -> tuple[int, int, int, int]:
        """(top, left, height, width) of the prompt, centred; fits the 30x11 minimum."""
        width = min(self.cols - 2, 32)
        height = len(PROMPT_LINES) + 3
        return max(0, (self.rows - height) // 2), max(0, (self.cols - width) // 2), height, width

    def takeover_buttons(self) -> tuple[tuple[int, int, int], tuple[int, int, int]]:
        """0-based (row, first column, end column) of the 예 and 아니요 buttons."""
        top, left, height, width = self.takeover_box()
        row = top + height - 2
        start = left + max(0, (width - PROMPT_BUTTONS_COLS) // 2)
        yes_end = start + wcswidth(PROMPT_YES)
        no_start = yes_end + 2
        return (row, start, yes_end), (row, no_start, no_start + wcswidth(PROMPT_NO))

    def _prompt_hit(self, x: int, y: int) -> bool | None:
        if self.too_small():
            return None
        for answer, (row, start, end) in zip((True, False), self.takeover_buttons()):
            if y - 1 == row and start <= x - 1 < end:
                return answer
        return None

    def _continues_ctrl_d(self, event: Any) -> bool:
        """Events that leave a held Ctrl-d alone: mouse reports and keys that are about to reach the focus pane."""
        if isinstance(event, Mouse):
            return True
        return (isinstance(event, Passthrough) and not self.menu_open and not self.help_open and self._mode is None)

    def _cancel_ctrl_d(self) -> None:
        if self._ctrl_d is not None:
            self._ctrl_d = None
            if self.notice == CTRL_D_NOTICE:
                self.notice = ""

    def _send_input(self, data: bytes) -> None:
        """Send typed bytes to the focus pane. Ctrl-d to an OMP pane needs a second press (OMP exits on it)."""
        pane = self.focus
        if self.pane_exited(pane):
            self._exited_input(pane, data)
            return
        if pane is PaneId.HOST_SHELL or CTRL_D not in data:
            if self._ctrl_d is not None:
                self._cancel_ctrl_d()
            self._live_for_input()
            self._send(ClientType.INPUT, data, pane)
            return
        out = bytearray()
        i = 0
        while i < len(data):
            byte = data[i]
            # ESC 0x04 (Alt+Ctrl-d) is ONE key: held / delivered whole, never split into a lone ESC + Ctrl-d
            key = data[i:i + 2] if byte == 0x1B and data[i + 1:i + 2] == bytes((CTRL_D,)) else bytes((byte,))
            i += len(key)
            if key[-1] != CTRL_D:
                if self._ctrl_d is not None:
                    self._cancel_ctrl_d()  # the byte after a held Ctrl-d cancels it; the byte itself goes through
                out.append(byte)
                continue
            held, self._ctrl_d = self._ctrl_d, None
            if held is not None and held[0] is pane and self._last_now <= held[1]:
                out += key  # confirmed: exactly the key pressed second is delivered, whole
                if self.notice == CTRL_D_NOTICE:
                    self.notice = ""
            else:
                self._ctrl_d = (pane, self._last_now + CTRL_D_CONFIRM_SECONDS)
                self.notice = CTRL_D_NOTICE
        if out:
            self._live_for_input()
            self._send(ClientType.INPUT, bytes(out), pane)

    def _exited_keys_notice(self, pane: PaneId) -> str:
        if pane in self._restarting:
            return RESTARTING_NOTICE
        return HOST_EXITED_KEYS_NOTICE if pane is PaneId.HOST_SHELL else EXITED_KEYS_NOTICE

    def _exited_input(self, pane: PaneId, data: bytes) -> None:
        """Typed bytes for an exited pane: only Enter counts (one restart request); the rest is dropped."""
        self._cancel_ctrl_d()
        if pane in self._restarting:
            return  # a restart is already pending: no duplicate request
        if b"\r" not in data and b"\n" not in data:
            self.notice = self._exited_keys_notice(pane)
            return
        generation = (self.state.get("panes", {}).get(pane.value) or {}).get("generation")
        self._send(ClientType.RESTART_PANE, pane=pane)
        self._restarting[pane] = generation
        self.notice = RESTARTING_NOTICE

    def _sync_restarts(self) -> None:
        """A pending restart ends when the snapshot shows the pane alive or on a newer generation."""
        panes = self.state.get("panes", {})
        for pane, generation in list(self._restarting.items()):
            info = panes.get(pane.value)
            if isinstance(info, dict) and (info.get("alive") or info.get("generation") != generation):
                del self._restarting[pane]
                if self.notice == RESTARTING_NOTICE:
                    self.notice = ""

    def _repeat_arrows(self, data: bytes) -> bytes:
        """Consume leading arrow keys as divider moves during resize repeat; returns the rest (forwarded normally)."""
        while len(data) >= 3 and data[:3].decode("latin-1") in _ARROWS:
            self._resize_arrow(_ARROWS[data[:3].decode("latin-1")])
            self._repeat_until = self._last_now + RESIZE_REPEAT_SECONDS
            data = data[3:]
        return data

    def _close_menu(self):
        self.menu_open = False
        self.menu_help = self.menu_query = None
        self.menu_warning = ""
        self.menu_draw_failed = False
        self.menu_decoder.reset()

    def _menu_event(self, event: Any) -> None:
        """While the menu is open no event reaches a pane; prefix (plus its key) cancels, Esc cancels."""
        if isinstance(event, Command):
            self._close_menu()  # prefix cancels; the key after it is not run
        elif isinstance(event, Passthrough):
            self._menu_input(event.data)
        elif isinstance(event, (Paste, PasteRejected)):
            self.menu_warning = "메뉴 붙여넣기 차단 Esc"

    def palette_geometry(self):
        width, height = min(86, self.cols - 4), min(23, self.rows - 2)
        compact = width < 60
        return width, height, compact, max(1, height - (7 if compact else 8))

    def palette_items(self):
        query = (self.menu_query or "").casefold()
        return [(i, (key, PALETTE_LABELS.get(i, label), letter, alias))
                for i, (key, label, letter, alias) in enumerate(PALETTE)
                if query in " ".join((label, PALETTE_LABELS.get(i, label), letter, alias)).casefold()]

    def _menu_input(self, data: bytes) -> None:
        if self.menu_draw_failed:
            if data == b"\x1b":
                self._close_menu()
            return
        if self.menu_help is not None:
            page = self.menu_help
            if re.fullmatch(rb"[hjkl]+", data):
                for key in data:
                    step = 1 if key in b"jl" else -1
                    page.page = max(0, min(page.last, page.page + step))
                return
            if data in (b"\x1b[B", b"\x1b[6~", b"\x1bOB"):
                page.page = min(page.page + 1, page.last)
            elif data in (b"\x1b[A", b"\x1b[5~", b"\x1bOA"):
                page.page = max(0, page.page - 1)
            elif data in (b"\x1b", b"\r", b"q"):
                self.menu_help = None
            return
        if self.menu_query is None and re.fullmatch(rb"[hjkl]+", data):
            size = self.palette_geometry()[-1]
            count = len(PALETTE)
            for key in data:
                if key in b"jk":
                    self.menu_index = (self.menu_index + (1 if key == ord("j") else -1)) % count
                elif key == ord("h"):
                    self.menu_index = max(0, self.menu_index - size)
                else:
                    self.menu_index = min(count - 1, self.menu_index + size)
            return
        navigation = re.fullmatch(rb"(?:\x1b(?:\[|O)[AB])+(?:[\r\n])?", data)
        if self.menu_query is None and len(data) > 1 and not navigation and not data.startswith(b"/"):
            return
        i = 0
        while i < len(data) and self.menu_open and self.menu_help is None:
            byte = data[i]
            if byte == 0x1B:
                rest = data[i:]
                length = _sequence_length(rest) if len(rest) > 1 else 0
                if length == 0:
                    self._close_menu()  # a lone Esc closes the menu
                    return
                seq = rest[:length]
                if seq in (b"\x1b[A", b"\x1bOA"):
                    self.menu_index = (self.menu_index - 1) % max(1, len(self.palette_items()))
                elif seq in (b"\x1b[B", b"\x1bOB"):
                    self.menu_index = (self.menu_index + 1) % max(1, len(self.palette_items()))
                i += length
                continue
            i += 1
            if byte in (0x0D, 0x0A):
                items = self.palette_items()
                if items and (len(data) == 1 or navigation):
                    self._menu_run(items[self.menu_index][0])
            elif self.menu_query is not None:
                if byte in (8, 127):
                    self.menu_decoder.reset()
                    self.menu_query = self.menu_query[:-1]
                elif byte >= 32 and len(self.menu_query) < 64:
                    self.menu_query += self.menu_decoder.decode(bytes([byte]))
                self.menu_index = 0
            elif byte == ord("/"):
                self.menu_query = ""
                self.menu_index = 0
            elif byte == PREFIX:
                self._close_menu()
            elif self.host_control() and byte in (ord("i"), 0x09):
                self._close_menu()
                self._command("i")
            elif byte == 0x0B:  # Ctrl-k: the kill row below the numbered list (IME-neutral, like the other Ctrl keys)
                self._close_menu()
                self._command("K")
            elif byte == 0x10:  # Ctrl-p: the pause/resume row below it
                self._close_menu()
                self._command("p")
            elif byte == 0x18:  # Ctrl-x: the command stop row below it
                self._close_menu()
                self._command("x")
            elif 0x30 <= byte <= 0x39 and chr(byte) in MENU_DIGITS:
                self._menu_run(MENU_DIGITS.index(chr(byte)))
            # Unbound keys stay in the palette.

    def _menu_run(self, index: int) -> None:
        if index == 8:
            self.menu_help = HostPanel()
            return
        self._close_menu()
        self._command(PALETTE[index][0])

    def menu_lines(self) -> list[str]:
        lines = ["명령 메뉴 (Ctrl-] Space)   ↑/↓ + Enter 또는 숫자 · Esc / Ctrl-] 취소", ""]
        if self.host_control():
            lines[1] = "  i/Tab Host 상세·담당"
        for index, (original, (_, label, letter, ctrl)) in enumerate(self.palette_items()):
            keys = f"Ctrl-] {letter}" + (f" / Ctrl-] {ctrl}" if ctrl else "")
            label = PALETTE[original][1]
            shortcut = MENU_DIGITS[original] if original < 10 else ctrl or letter
            lines.append(f"{'>' if index == self.menu_index else ' '} {shortcut}  {label}   [{keys}]")
        lines += ["", "focus: Ctrl-] 1/2/3 · Tab   탭 전환: Ctrl-] ←/→ · 높이: Ctrl-] ↑/↓   literal prefix: Ctrl-] Ctrl-]",
                  "한글 입력 상태에서는 글자 키 대신 Ctrl 조합이나 이 메뉴를 쓰세요"]
        return lines

    # -- host terminal force kill (C-D63) --------------------------------------------------------------
    def _manager_in_use(self) -> bool:
        info = self.host_info()
        return self.input_owner() == "manager" or bool(info.get("manager_command_in_flight"))

    def kill_confirm_lines(self) -> list[str]:
        lines = list(KILL_CONFIRM_LINES)
        if self._manager_in_use():
            lines.insert(3, KILL_MANAGER_WARNING)
        return lines

    def _pending_kind(self, kind: ClientType) -> bool:
        return any(pending_kind is kind for pending_kind, _ in self.pending.values())

    def _open_kill_confirm(self) -> None:
        """prefix K: ask before killing the host terminal; nothing reaches any pane meanwhile."""
        if self._pending_kind(ClientType.KILL_PANE):
            self.notice = KILLING_NOTICE
            return
        self.kill_confirm_open = True
        self.notice = ""
        self._cancel_ctrl_d()

    # -- confirmation modals (host terminal kill, automation pause/resume) ---------------------------------------
    @property
    def pause_confirm_open(self) -> bool:
        return self.pause_confirm is not None

    @property
    def stop_confirm_open(self) -> bool:
        return self.stop_confirm is not None

    def _confirm_open(self) -> bool:
        return self.kill_confirm_open or self.pause_confirm is not None or self.stop_confirm is not None

    def _confirm_keys(self) -> tuple[str, ...]:
        """The command letters that confirm the modal now open (empty when none is)."""
        if self.kill_confirm_open:
            return KILL_KEYS
        if self.stop_confirm is not None:
            return STOP_KEYS
        return PAUSE_KEYS if self.pause_confirm is not None else ()

    @staticmethod
    def _confirm_starts(event: Any, keys: tuple[str, ...]) -> bool:
        """True when the event is (or starts with) a confirm form: the letter, its Ctrl form or (via the parser) its jamo."""
        if not keys:
            return False
        if isinstance(event, Command):
            if keys == KILL_KEYS and event.key == "k":
                return False
            return CTRL_ALIASES.get(event.key, event.key) in keys
        raw = tuple(k.encode() for k in keys) + tuple(c.encode() for c, k in CTRL_ALIASES.items() if k == keys[0])
        return isinstance(event, Passthrough) and event.data[:1] in raw

    @staticmethod
    def _cancelled_notice(keys: tuple[str, ...]) -> str:
        if keys == KILL_KEYS:
            return KILL_CANCELLED_NOTICE
        return STOP_CANCELLED_NOTICE if keys == STOP_KEYS else PAUSE_CANCELLED_NOTICE

    def _confirm_event(self, event: Any, *, single: bool = True) -> None:
        """While a confirmation is open no event reaches a pane: only one confirm key on its own confirms.

        ``single`` is False when the input chunk held more than that one event, and a Passthrough must be exactly one
        confirm key: 'kk' / 'kill' / 'k'+Enter (auto-repeat, typing, an unbracketed paste) cancel (C-D63 review R3).
        A lone prefix leaves it open (so ``Ctrl-] K`` pressed twice confirms); the key after it decides."""
        keys = self._confirm_keys()
        starts = self._confirm_starts(event, keys)
        if isinstance(event, Passthrough):
            confirmed = starts and len(event.data) == 1
        else:
            confirmed = starts  # a prefix command is one key; paste, mouse and page scroll never confirm
        confirmed = confirmed and single
        which, shown = self.pause_confirm, self.stop_confirm
        self.kill_confirm_open = False
        self.pause_confirm = None
        self.stop_confirm = None
        if confirmed and keys == KILL_KEYS:
            self._send(ClientType.KILL_PANE, pane=PaneId.HOST_SHELL)
            self.notice = KILLING_NOTICE
        elif confirmed and keys == STOP_KEYS and shown is not None:
            self._send(ClientType.STOP_COMMAND, command_id=shown["command_id"])  # the id shown, never a newer one
            self.notice = STOPPING_NOTICE
        elif confirmed and which == "resume":
            self._send(ClientType.RESUME, reconciled=True)
            self.notice = RESUMING_NOTICE
        elif confirmed:
            self._send(ClientType.PAUSE)
            self.notice = PAUSING_NOTICE
        else:
            self.notice = self._cancelled_notice(keys) if starts else ""

    # -- Workbench command stop (CS-O10) ---------------------------------------------------------------------------
    def _host_command(self) -> dict[str, Any] | None:
        """The Workbench command the snapshot says runs in the host terminal; None unless it is well formed."""
        found = self.host_info().get("command")
        if isinstance(found, dict) and isinstance(found.get("command_id"), str) and found["command_id"]:
            return found
        return None

    def stop_confirm_lines(self) -> list[str]:
        shown = self.stop_confirm or {}
        owner = _plain(shown.get("owner")) or "?"
        label = _plain(shown.get("label")) or "(이름 없음)"  # no control characters: wcswidth -1 would skip the clip
        return ["Workbench 명령 중지 확인", "",
                f"{_clip(label, STOP_LABEL_COLS)}  ({_clip(owner, 20)} 명령)",
                "SIGINT를 보내고 종료하지 않으면 10초 뒤 SIGTERM, 5초 뒤 SIGKILL로 이어집니다.",
                "x: 중지 · Esc/다른 키: 취소"]

    def _open_stop_confirm(self) -> None:
        """prefix x: ask before stopping the Workbench command in the host terminal; nothing reaches any pane meanwhile."""
        if self._pending_kind(ClientType.STOP_COMMAND):
            self.notice = STOPPING_NOTICE
            return
        found = self._host_command()
        if found is None:
            self.notice = STOP_NO_COMMAND_NOTICE
            return
        if found.get("state") == "stopping":
            self.notice = STOP_ALREADY_NOTICE
            return
        label = found.get("label")
        owner = found.get("owner")
        self.stop_confirm = {"command_id": found["command_id"], "owner": owner if isinstance(owner, str) else "",
                             "label": label if isinstance(label, str) else ""}
        self.notice = ""
        self._cancel_ctrl_d()

    def _stop_outcome(self, header: dict[str, Any]) -> None:
        """The final answer of a stop (a ``final`` result frame): never a success unless the command exited."""
        stop = header.get("stop")
        stop = stop if isinstance(stop, dict) else {}
        status = stop.get("status")
        reason = stop.get("reason") or header.get("reason")
        detail = stop.get("detail")
        why = f"{reason}: {detail}" if reason and detail else (reason or detail or "")
        if status == "exited":
            code, name = stop.get("exit_code"), stop.get("signal_name")
            self.notice = ("명령 중지됨 — 종료 코드 " + (str(code) if code is not None else "?")
                           + (f" ({name})" if name else ""))
        elif status == "unknown":
            self.notice = "명령 중지 결과 불명 — 종료를 확인하지 못했습니다" + (f": {why}" if why else "")
        elif status == "stopping":
            self.notice = STOP_ALREADY_NOTICE
        elif status == "already_exited":
            code = stop.get("exit_code")
            self.notice = "이미 끝난 명령입니다 — 중지할 것이 없음" + (f" (종료 코드 {code})" if code is not None else "")
        elif status == "not_found":
            self.notice = f"명령 중지 대상 없음 — 이미 끝났거나 알 수 없는 명령: {why}".rstrip(": ")
        elif status == "refused":
            self.notice = f"명령 중지 거부: {why}".rstrip(": ")
        elif status == "error":
            self.notice = f"명령 중지 실패: {why}".rstrip(": ")
        else:
            self.notice = "명령 중지 결과를 해석하지 못했습니다 — 명령이 아직 실행 중일 수 있습니다"

    # -- automation pause / resume (CW-18 U5) ---------------------------------------------------------------------
    def _automation(self) -> dict[str, Any]:
        value = self.state.get("automation")
        return value if isinstance(value, dict) else {}

    def pause_confirm_lines(self) -> list[str]:
        return list(RESUME_CONFIRM_LINES if self.pause_confirm == "resume" else PAUSE_CONFIRM_LINES)

    def _open_pause_confirm(self) -> None:
        """prefix p: ask before pausing (running) or resuming (paused, after reconciliation); nothing reaches a pane."""
        if self._pending_kind(ClientType.PAUSE) or self._pending_kind(ClientType.RESUME):
            self.notice = AUTOMATION_PENDING_NOTICE
            return
        automation = self._automation()
        state = automation.get("state")
        if state in ("pausing", "resuming"):
            self.notice = f"자동화 {'일시정지' if state == 'pausing' else '재개'} 진행 중 — 완료를 기다리세요"
            return
        if state == "paused" or automation.get("paused") is True:
            self.pause_confirm = "resume"
        elif isinstance(state, str) and state:
            self.pause_confirm = "pause"
        else:
            self.notice = "자동화 상태를 알 수 없어 일시정지/재개를 열 수 없습니다"
            return
        self.notice = ""
        self._cancel_ctrl_d()

    def _command(self, key: str) -> None:
        key = CTRL_ALIASES.get(key, key)
        if self.shell_tabs.block_command(key):
            return
        if any(ord(ch) >= 128 for ch in key):
            self.notice = HANGUL_HINT  # IME text right after the prefix: never guessed, never forwarded
        elif key in ("i", "I") and not self.too_small():
            self.host_panel = HostPanel()
        elif key in (" ", "?"):
            self.menu_help = None
            self.menu_query = None
            self.menu_decoder.reset()
            self.menu_open, self.menu_index, self.menu_warning = True, 0, ""
        elif key in _ARROWS:
            self._resize_arrow(_ARROWS[key])
            self._repeat_until = self._last_now + RESIZE_REPEAT_SECONDS
        elif key == "z":
            self.toggle_zoom()
        elif key == "=":
            self.reset_layout()
        elif key in ("1", "2", "3"):
            self.set_focus(PANES[int(key) - 1])
        elif key in ("h", "l", "\t"):
            if self.focus is PaneId.HOST_SHELL and not self.shell_tabs.tabs and key == "\t":
                self.set_focus(PaneId.MANAGER_OMP)
            elif self.focus is PaneId.HOST_SHELL:
                self.shell_tabs.cycle(-1 if key == "h" else 1)
            else:
                self.set_focus(PaneId.WORKER_OMP if self.focus is PaneId.MANAGER_OMP else PaneId.MANAGER_OMP)
        elif key in ("j", "k"):
            self.set_focus(PaneId.HOST_SHELL if key == "j" else self.active_agent)
        elif key in "qQ" and len(key) == 1:
            self.quit = True
        elif key in ("d", "D", "\x04"):
            self.notice = DETACH_MOVED  # the old detach keys send nothing to any pane
        elif key in "tT" and len(key) == 1:
            self._send(ClientType.TAKEOVER_REQUEST)
        elif key in "cC" and len(key) == 1:
            self._send(ClientType.TAKEOVER_CONFIRM)
        elif key == "H":
            self._send(ClientType.HANDOFF)
        elif key in "rR" and len(key) == 1:
            self.redraw(self.focus)
            self._mouse_reassert = True
        elif key == "[":
            self.enter_scroll()
        elif key == "\x1b[5~":  # prefix PgUp: scroll mode + one page up
            self.enter_scroll()
            self.scroll_by(self._page())
        elif key in "mM" and len(key) == 1:
            self.mouse_capture = not self.mouse_capture
            self.notice = ("마우스 캡처 켜짐: 휠 스크롤 · 클릭 focus · 드래그: 복사 (터미널 자체 선택은 Shift+드래그)" if self.mouse_capture
                           else "마우스 캡처 꺼짐: 터미널 텍스트 선택 가능 (prefix m 으로 다시 켬)")
        elif key in ("F1", "\x1bOP", "\x1b[11~"):
            self.help_open = True
        elif key in KILL_KEYS:
            self._open_kill_confirm()
        elif key in PAUSE_KEYS:
            self._open_pause_confirm()
        elif key in STOP_KEYS:
            self._open_stop_confirm()
        else:
            self.notice = f"알 수 없는 prefix 명령 {key!r} (Ctrl-] Space 메뉴 · Ctrl-] ? 메뉴)"

    def set_focus(self, pane: PaneId) -> None:
        self.exit_scroll()  # leaves scroll mode; panes scrolled directly keep their position
        self._cancel_ctrl_d()
        self._clear_selection()
        self.focus = pane
        self._send(ClientType.FOCUS, pane=pane)
        self.notice = ""
        self._sync_focus()
        self._check_prompt()

    # -- shared drawing and mouse geometry ------------------------------------------------------------
    def visible_boxes(self) -> dict[PaneId, tuple[int, int, int, int]]:
        return pane_boxes(self.rows, self.cols, self.layout, self.zoom, self.active_agent)

    def _editor_label(self, role: str) -> str:
        bridge = self.state.get("bridge")
        peer = bridge.get(role) if isinstance(bridge, dict) else None
        if isinstance(peer, dict) and peer.get("connected") is True:
            if peer.get("editor_state") == "empty":
                return "초안 없음"
            if peer.get("editor_state") == "draft":
                return "작성 중"
        return "입력 미확인"

    def agent_tabs(self) -> list[tuple[PaneId, int, int, str]]:
        """Pane, left column, cell width and label for the shared agent-tab border."""
        if self.zoom is PaneId.HOST_SHELL:
            return []
        agents = (PaneId.MANAGER_OMP, PaneId.WORKER_OMP)
        labels = {pane: f" {self._pane_name(pane)} " for pane in agents}
        inactive = agents[1] if self.active_agent is agents[0] else agents[0]
        available = max(1, self.cols - 5 - wcswidth(labels[inactive]))
        title = self.pane_title(self.active_agent)
        role = "manager" if self.active_agent is PaneId.MANAGER_OMP else "worker"
        extended = f"{title}· {self._editor_label(role)} "
        if wcswidth(extended) <= available:
            title = extended
        active_width = min(max(wcswidth(labels[self.active_agent]), wcswidth(title)), available)
        left = 2
        tabs = []
        for pane in agents:
            width = active_width if pane is self.active_agent else wcswidth(labels[pane])
            label = title if pane is self.active_agent else labels[pane]
            tabs.append((pane, left, width, label))
            left += width + 1
        return tabs

    def _pane_at(self, x: int, y: int) -> tuple[PaneId, int, int] | None:
        """(pane, column, row) with 1-based pane-local coordinates for a 1-based terminal cell; None off the panes."""
        if self.too_small():
            return None
        col, row = x - 1, y - 1
        for pane, (top, left, height, width) in self.visible_boxes().items():
            if top < row < top + height - 1 and left < col < left + width - 1:
                return pane, col - left, row - top
        return None  # border, header or footer

    def _mouse(self, event: Mouse) -> None:
        previous = self.shell_tabs.last_press
        if not event.release:
            self.shell_tabs.last_press = None
        if not self.mouse_capture:
            return  # late report after the user turned capture off
        if self._prompt_release:
            if event.release or event.button & 32:
                self._prompt_release = not event.release
                return  # the motion/release of the click that answered the prompt
            self._prompt_release = False
        if self._selection_mouse(event):
            return  # motion / release of a drag-to-copy selection (also over borders and other panes)
        if self._grab_mouse(event):
            return  # motion / release of a press an app received: never leaks to another pane (AC-T01)
        if not event.button & (32 | 64) and not event.release:
            self._clear_selection()  # any press ends a kept highlight
        if event.y == HEADER_ROWS + 1 and not self.too_small() and not self.drag_active:
            for pane, left, width, _ in self.agent_tabs():
                if left <= event.x - 1 < left + width:
                    if event.button == 0 and not event.release and pane is not self.focus:
                        self.set_focus(pane)
                    return
        if not self.drag_active and not self.too_small():
            host = self.visible_boxes().get(PaneId.HOST_SHELL)
            if (host and event.y - 1 == host[0] and event.button == 0 and not event.release
                    and self.shell_tabs.click(event.x - 1 - host[1], host[3], previous)):
                return
            for role, y, x, label in self.host_buttons():
                if event.y - 1 == y and x <= event.x - 1 < x + len(label):
                    if event.button == 0 and not event.release:
                        self._prompt_release = True
                        self.shell_tabs.executor(role)
                    return
        if self._divider_mouse(event):
            return  # divider press/drag/release: never delivered to a pane, never a focus change
        hit = self._pane_at(event.x, event.y)
        if hit is None:
            return
        pane, column, row = hit
        view, button = self.view_for(pane), event.button
        # Host keys are held (agent run, no owner): a click only focuses; no report or wheel key reaches the shell.
        passive = pane is PaneId.HOST_SHELL and self.host_input_block() is not None
        if button & 64:  # wheel: 64 = up (older output), 65 = down; 66/67 = horizontal (ignored)
            if button & 3 > 1 or event.release:
                return
            direction = 1 if button & 3 == 0 else -1
            if pane in self._views:
                self.scroll_by(direction * WHEEL_LINES, pane)  # a scrolled-back view keeps the wheel until live
            elif view.mouse_tracking and not passive:
                self._forward_mouse(pane, event, column, row)
            elif view.alt_screen and not passive:  # xterm alternate-scroll: the wheel becomes arrow keys
                arrow = (b"\x1bOA" if direction > 0 else b"\x1bOB") if 1 in view.modes else (
                    b"\x1b[A" if direction > 0 else b"\x1b[B")
                self._send(ClientType.INPUT, arrow * WHEEL_LINES, pane)
            else:
                self.scroll_by(direction * WHEEL_LINES, pane)
        elif view.mouse_tracking and not passive:
            if button & 32 and not self._wants_motion(view, button):
                return  # the outer terminal reports motion (1002); this app did not ask for it
            if button & 3 == 0 and not button & 32 and not event.release and pane is not self.focus:
                self.set_focus(pane)  # AC-T01: a left click focuses first, then the app gets its press
            if not button & 32 and not event.release:
                self._mouse_grab = (pane, view.received_identity)  # motion and the release follow this press only
            self._forward_mouse(pane, event, column, row)
        elif button & 3 == 0 and not button & 32 and not event.release:
            if pane is not self.focus:
                self.set_focus(pane)  # left click focuses (same as prefix 1/2/3)
            self._begin_selection(pane, column - 1, row - 1)  # ... and may start a drag-to-copy selection

    def _grab_mouse(self, event: Mouse) -> bool:
        """Deliver motion/release of a forwarded press to the pressed pane, clamped to its inner area."""
        grab = self._mouse_grab
        if grab is None or event.button & 64:
            return False
        if not event.release and not event.button & 32:
            self._mouse_grab = None  # a fresh press: handled normally
            return False
        if event.release:
            self._mouse_grab = None
        pane, identity = grab
        box = self.visible_boxes().get(pane)
        view = self.view_for(pane)
        if (box is None or not view.mouse_tracking or view.received_identity != identity
                or (pane is PaneId.HOST_SHELL and self.host_input_block() is not None)):
            self._mouse_grab = None if event.release else (pane, _GRAB_DROPPED)  # swallow until the release
            return True  # pane hidden, tracking off, session replaced or input held: drop, never re-route
        if event.button & 32 and not self._wants_motion(view, event.button):
            return True
        top, left, height, width = box
        column = min(max(event.x - 1 - left, 1), max(1, width - 2))
        row = min(max(event.y - 1 - top, 1), max(1, height - 2))
        self._forward_mouse(pane, event, column, row)
        return True

    @staticmethod
    def _wants_motion(view: PaneView, button: int) -> bool:
        if not view.modes & MOTION_MODES:
            return False
        return 1003 in view.modes or button & 3 != 3  # 1002: motion only while a button is held

    def take_mouse_reassert(self) -> bool:
        """True once after prefix r: the app loop re-sends the outer mouse mode (a multiplexer may have reset it)."""
        wanted, self._mouse_reassert = self._mouse_reassert, False
        return wanted

    def _forward_mouse(self, pane: PaneId, event: Mouse, column: int, row: int) -> None:
        """Re-encode the report in pane-local coordinates the way the pane's application asked for it."""
        if 1006 in self.view_for(pane).modes:
            data = f"\x1b[<{event.button};{column};{row}{'m' if event.release else 'M'}".encode()
        elif column > 223 or row > 223:
            return  # the legacy X10 encoding cannot express it
        else:
            code = (event.button | 3) if event.release else event.button
            data = b"\x1b[M" + bytes((32 + code, 32 + column, 32 + row))
        self._send(ClientType.INPUT, data, pane)

    # -- drag-to-copy (C-D62): selection in pane content coordinates, copy through OSC 52 --------------------------
    def _view_top(self, pane: PaneId) -> int:
        """Absolute history line shown on the first row of ``pane``'s inner area."""
        return self._history(pane).pushed - self.scroll_offset(pane)

    def _selection(self) -> _Selection | None:
        sel = self._sel
        if sel is not None and (self._history(sel.pane) is not sel.queue
                                or self.view_for(sel.pane).screen.resets != sel.resets):
            self._sel = sel = None  # alternate-screen swap / reset (RIS): the content the selection pointed at is gone
        if sel is not None:
            sel = self._clamp_to_history(sel)
        return sel

    def _clamp_to_history(self, sel: _Selection) -> _Selection | None:
        """Rows trimmed out of the scrollback under a selection are dropped from it (never copied as other text);
        a selection with no row left is cancelled."""
        queue = self._history(sel.pane)
        base = queue.pushed - len(queue)  # the oldest absolute line that still exists
        if min(sel.anchor[0], sel.cursor[0]) >= base:
            return sel
        if max(sel.anchor[0], sel.cursor[0]) < base:
            self._sel = None
            if sel.moved:
                self.notice = SELECTION_EVICTED_NOTICE
            return None
        if sel.anchor[0] < base:
            sel.anchor = (base, 0)
        if sel.cursor[0] < base:
            sel.cursor = (base, 0)
        return sel

    def _clear_selection(self) -> None:
        self._sel = None

    def _begin_selection(self, pane: PaneId, column: int, row: int) -> None:
        cell = (self._view_top(pane) + row, column)
        self._sel = _Selection(pane, self._history(pane), cell, cell, column=column,
                               resets=self.view_for(pane).screen.resets)

    def _selection_mouse(self, event: Mouse) -> bool:
        """Motion and release of a drag in progress. True when the event was consumed."""
        sel, button = self._selection(), event.button
        if sel is None or not sel.dragging or button & 64:
            return False
        if not event.release and not button & 32:
            return False  # another press: a fresh click (the old drag is dropped by the caller)
        if sel.pane not in self.visible_boxes():
            self._sel = None
            return True
        self._follow(sel, event, scroll=not event.release)
        if event.release or button & 3:  # release, or motion with the left button no longer held (lost release)
            sel.dragging = False
            self._finish_selection(sel)
        return True

    def _follow(self, sel: _Selection, event: Mouse, *, scroll: bool) -> None:
        """Move the selection's end to the pointer, clamped to the pane's inner area; scroll past its edges."""
        top, left, height, width = self.visible_boxes()[sel.pane]
        rows, cols = max(1, height - 2), max(1, width - 2)
        row = (event.y - 1) - top - 1
        sel.column = min(max((event.x - 1) - left - 1, 0), cols - 1)
        sel.edge = -1 if row < 0 else 1 if row >= rows else 0
        self._extend(sel, min(max(row, 0), rows - 1), rows, scroll=scroll)

    def _extend(self, sel: _Selection, row: int, rows: int, *, scroll: bool) -> None:
        now = self._mono()
        if sel.edge and scroll and now >= sel.next_scroll:
            sel.next_scroll = now + AUTOSCROLL_SECONDS
            self.scroll_by(-sel.edge, sel.pane)  # above: older output (+1), below: towards live (-1)
        if sel.edge:
            row = 0 if sel.edge < 0 else rows - 1
        sel.cursor = (self._view_top(sel.pane) + row, sel.column)

    def autoscroll_tick(self) -> bool:
        """The app loop calls this every iteration: a drag held outside its pane keeps scrolling. True on a step."""
        sel = self._selection()
        if sel is None or not sel.dragging or not sel.edge or self._mono() < sel.next_scroll:
            return False
        boxes = self.visible_boxes()
        if sel.pane not in boxes:
            return False
        rows = max(1, boxes[sel.pane][2] - 2)
        self._extend(sel, 0, rows, scroll=True)
        return True

    def _finish_selection(self, sel: _Selection) -> None:
        if not sel.moved:
            self._sel = None  # a click without movement is only a focus click
            return
        text = self._selection_text(sel)
        if not text.strip():
            self.notice = "선택 영역이 비어 있어 복사하지 않음"
            return
        data = text.encode()
        if len(data) > MAX_COPY_BYTES:
            self.notice = f"복사 거부: 선택이 1 MiB를 넘음 ({len(data)} bytes)"
            return
        self._copy(data, f"복사됨: {len(text)}자")

    def _copy(self, data: bytes, notice: str) -> None:
        """Queue ``data`` for the outer terminal clipboard (OSC 52, selection c); the app loop writes it."""
        osc = b"\x1b]52;c;" + base64.b64encode(data) + b"\x07"
        environ = os.environ if self._environ is None else self._environ
        tmux = bool(environ.get("TMUX"))
        # inside tmux the plain sequence works with `set -s set-clipboard on`; the passthrough copy with `set -g allow-passthrough on`
        self._out += osc + (b"\x1bPtmux;" + osc.replace(b"\x1b", b"\x1b\x1b") + b"\x1b\\" if tmux else b"")
        self.notice = notice + (TMUX_HINT if tmux else "")

    def _pane_clipboard(self, pane: PaneId, body: bytes | None) -> None:
        """C-D69 (1): an OMP pane wrote OSC 52 (e.g. OMP ``/copy``): forward a clipboard write like a drag copy.

        Only live output reaches here (the stream is quiet for replay and catch-up tails). Reads (``?``),
        malformed or invalid base64 and empty data are ignored; data over MAX_COPY_BYTES is refused, never cut.
        """
        if pane not in OSC52_PANES or self._replaying:
            return
        if body is None:
            self.notice = f"[{self._pane_name(pane)}] 복사 거부: 1 MiB를 넘음"
            return
        selection, sep, data = body.partition(b";")
        if not sep or not set(selection) <= _OSC52_SELECTIONS or data == b"?":
            return
        try:
            decoded = base64.b64decode(data + b"=" * (-len(data) % 4), validate=True)
        except (binascii.Error, ValueError):
            return
        if not decoded:
            return
        if len(decoded) > MAX_COPY_BYTES:
            self.notice = f"[{self._pane_name(pane)}] 복사 거부: 1 MiB를 넘음 ({len(decoded)} bytes)"
            return
        self._copy(decoded, f"[{self._pane_name(pane)}] 복사됨: {len(decoded.decode('utf-8', 'replace'))}자")

    def take_output(self) -> bytes:
        """Terminal bytes queued for the app loop to write (OSC 52 copy); empty when there are none."""
        out, self._out = self._out, b""
        return out

    def _selection_text(self, sel: _Selection) -> str:
        pane = sel.pane
        queue = self._history(pane)
        history, pushed = list(queue), queue.pushed
        base = pushed - len(history)
        screen = self.view_for(pane).screen
        (first, first_col), (last, last_col) = sel.span()
        rows = []
        for line_no in range(first, last + 1):
            if line_no < pushed:
                line = history[line_no - base] if 0 <= line_no - base < len(history) else {}
            else:
                line = screen.buffer.get(line_no - pushed, {}) if line_no - pushed < screen.lines else {}
            start = first_col if line_no == first else 0
            end = last_col if line_no == last else screen.columns - 1
            if start > 0 and start in line and not line[start].data and line.get(start - 1) is not None:
                start -= 1  # began on the trailing half of a wide character: include the character
            cells = (line.get(x, screen.default_char).data for x in range(start, end + 1))
            rows.append("".join(cells).rstrip(" "))
        return "\n".join(rows)

    def selection_spans(self, pane: PaneId, rows: int) -> dict[int, tuple[int, int]]:
        """Highlighted cells per visible row of ``pane``: {row: (first column, last column)} (inclusive)."""
        sel = self._selection()
        if sel is None or sel.pane is not pane or not sel.moved:
            return {}
        (first, first_col), (last, last_col) = sel.span()
        top, columns = self._view_top(pane), self.view_for(pane).screen.columns
        spans = {}
        for y in range(rows):
            line_no = top + y
            if first <= line_no <= last:
                spans[y] = (first_col if line_no == first else 0, last_col if line_no == last else columns - 1)
        return spans

    # -- scrolling (view only: never mutates the live pyte screen or cursor) -------------------------------
    def _history(self, pane: PaneId) -> _CountingDeque:
        return self.view_for(pane).screen.history.top

    @property
    def scroll_pane(self) -> PaneId | None:
        """The pane in explicit scroll mode (prefix [); panes scrolled directly are not 'in' the mode."""
        return self._mode

    def scrolled(self, pane: PaneId) -> bool:
        """True while ``pane``'s view is behind (or held apart from) its live screen."""
        self._sync_scroll()
        return pane in self._views

    def _live_for_input(self) -> None:
        """Typing/pasting into a directly scrolled pane first returns its view to live (no extra key needed)."""
        self._views.pop(self.focus, None)

    def _open_view(self, pane: PaneId) -> _ScrollView:
        queue = self._history(pane)
        view = self._views.get(pane)
        if view is None or view.queue is not queue:
            view = self._views[pane] = _ScrollView(queue, queue.pushed)  # offset 0: exactly the live screen
        return view

    def enter_scroll(self, pane: PaneId | None = None) -> None:
        pane = pane or self.focus
        if self._mode is not None and self._mode is not pane:
            self.exit_scroll()
        self._open_view(pane)  # an already scrolled pane keeps its place
        self._mode = pane
        self.notice = ""

    def exit_scroll(self) -> None:
        """Leave scroll mode; that pane shows its live screen again. Directly scrolled panes are untouched."""
        if self._mode is not None:
            self._views.pop(self._mode, None)
        self._mode = None

    def _history_cleared(self, view: PaneView) -> bool:
        """The pane's history was wiped (catch-up or a replaced session): its scrolled view returns to live."""
        pane = next(p for p, v in self.panes.items() if v is view)
        if self._sel is not None and self._sel.pane is pane:
            self._sel = None  # its content is gone
        if pane not in self._views:
            return False
        self._views.pop(pane)
        if self._mode is pane:
            self._mode = None
        self.notice = f"[{self._pane_name(pane)}] 출력 기록이 초기화되어 live로 복귀"
        return True

    def _sync_scroll(self) -> None:
        # alternate-screen switches replace the history queue: the view no longer refers to anything
        for pane, view in list(self._views.items()):
            if self._history(pane) is not view.queue:
                del self._views[pane]
                if self._mode is pane:
                    self._mode = None

    def scroll_offset(self, pane: PaneId | None = None) -> int:
        """Lines the view is behind the live screen (0 = live), clamped to the history that still exists."""
        self._sync_scroll()
        pane = pane or self._mode or self.focus
        view = self._views.get(pane)
        if view is None:
            return 0
        queue = view.queue
        offset = min(max(queue.pushed - view.anchor, 0), len(queue))
        view.anchor = queue.pushed - offset  # new output does not move the view; evicted lines clamp it
        return offset

    def scroll_history(self, pane: PaneId | None = None) -> int:
        self._sync_scroll()
        pane = pane or self._mode or self.focus
        return len(self._history(pane)) if pane in self._views else 0

    def scroll_by(self, lines: int, pane: PaneId | None = None) -> None:
        """Positive = further back in history, negative = towards live. Reaching live ends a direct scroll."""
        pane = pane or self._mode or self.focus
        self._sync_scroll()
        if pane not in self._views:
            if lines <= 0 or not len(self._history(pane)):
                return
            self._open_view(pane)
        view = self._views[pane]
        target = min(max(self.scroll_offset(pane) + lines, 0), len(view.queue))
        view.anchor = view.queue.pushed - target
        if not target and pane is not self._mode:
            del self._views[pane]

    def _page(self, pane: PaneId | None = None) -> int:
        pane = pane or self._mode or self.focus
        return max(1, self.sizes[pane][0] - 1)

    def _scroll_input(self, data: bytes) -> None:
        index = 0
        while index < len(data):
            length = 1
            if data[index] == 0x1B and index + 1 < len(data):
                length = _sequence_length(data[index:]) or len(data) - index
            key = _SCROLL_KEYS.get(bytes(data[index:index + length]))
            index += length
            if key == "quit":
                self.exit_scroll()
                return
            if key == "pgup":
                self.scroll_by(self._page())
            elif key == "pgdn":
                self.scroll_by(-self._page())
            elif key == "up":
                self.scroll_by(1)
            elif key == "down":
                self.scroll_by(-1)
            elif key == "home":
                self.scroll_by(self.scroll_history())
            elif key == "end":
                self.scroll_by(-self.scroll_history())

    def pane_lines(self, pane: PaneId, rows: int) -> list[Any]:
        """The ``rows`` lines to draw for ``pane``: cell mappings with ``.get(x, default_char)``.

        Live: the screen buffer. While ``pane`` is scrolled: a window over history + the live screen,
        built from copies of references (the screen itself is only read).
        """
        screen = self.view_for(pane).screen
        offset = self.scroll_offset(pane) if pane in self._views else 0
        if not offset:
            return [screen.buffer.get(y, {}) for y in range(min(rows, screen.lines))]
        history = list(self._history(pane))
        start, lines = len(history) - offset, []
        for index in range(start, start + rows):
            if index < len(history):
                lines.append(history[index])
            else:
                row = index - len(history)
                lines.append(screen.buffer.get(row, {}) if row < screen.lines else {})
        return lines

    # -- layout / resize -------------------------------------------------
    def too_small(self) -> bool:
        return self.rows < MIN_ROWS or self.cols < MIN_COLS

    def resize(self, rows: int, cols: int, *, force: bool = False) -> None:
        if self.host_panel and (rows, cols) != (self.rows, self.cols):
            self.host_panel.painted_tabs = None
            self.host_panel.page = 0
            self.shell_tabs.shown = False
        self.rows, self.cols = rows, cols
        self.pause_confirm = None  # ... and the automation pause/resume one (CW-18 U5)
        self.kill_confirm_open = False  # a resize cancels the host-shell kill confirmation (C-D63): like any non-confirm input
        self.stop_confirm = None  # ... and the command stop one (CS-O10)
        if self.too_small():
            self._end_drag()
            return
        self._relayout(force=force)

    def _relayout(self, *, force: bool = False, defer: bool = False, send: bool = True) -> None:
        """Recompute the pane sizes (window resize, split move, zoom); resize the screens; send per-pane frames.

        ``defer`` (a divider drag) sends at most once per ``DRAG_RESIZE_DEBOUNCE``; ``flush_resizes`` sends the rest.
        Scroll positions are kept: a scrolled view is clamped to the history that still exists on the next read.
        """
        if self.too_small():
            return
        sizes = pane_inner_sizes(self.rows, self.cols, self.layout, self.zoom)
        for pane in PANES:
            r, c = sizes[pane]
            if force or sizes[pane] != self.sizes[pane]:
                self._sel = None  # cell positions change with the size
                # p27-overprint-01: a height shrink may scroll rows into the history; a scrolled view keeps its offset
                offset = self.scroll_offset(pane) if pane in self._views else None
                self.panes[pane].screen.resize(lines=r, columns=c)
                view = self._views.get(pane)
                if offset is not None and view is not None and view.queue is self._history(pane):
                    view.anchor = view.queue.pushed - offset
                if send:
                    self._unsent.add(pane)
        self.sizes = sizes
        self._sync_scroll()
        if send:
            self.flush_resizes(final=not defer)

    def flush_resizes(self, *, final: bool = False) -> None:
        """Send the pending per-pane resize frames (actual inner sizes). Rate limited while a divider is dragged."""
        if not self._unsent or self.too_small():
            return
        now = self._mono()
        if not final and self._drag_offset is not None and now - self._last_resize_sent < DRAG_RESIZE_DEBOUNCE:
            return
        for pane in PANES:
            if pane in self._unsent:
                r, c = self.sizes[pane]
                self._send(ClientType.RESIZE, pane=pane, rows=r, cols=c)
        self.shell_tabs.resize(*self.sizes[PaneId.HOST_SHELL])
        self._unsent.clear()
        self._last_resize_sent = now

    # -- adjustable splits (C-D59) ---------------------------------------------------------------------
    @property
    def drag_active(self) -> bool:
        return self._drag_offset is not None

    @property
    def resize_repeat_active(self) -> bool:
        return self._repeat_until is not None and self._last_now < self._repeat_until

    def set_layout_state(self, layout: Layout, zoom: bool) -> None:
        """Adopt a stored layout before attach: sizes only, nothing is sent (``after_attach`` sends every pane)."""
        self.layout = layout
        self.zoom = self.focus if zoom else None
        self._relayout(send=False)

    def take_layout_state(self) -> tuple[Layout, bool]:
        self.layout_dirty = False
        return self.layout, self.zoom is not None

    def _divider_state(self) -> tuple[int, int]:
        body = max(2, self.rows - HEADER_ROWS - FOOTER_ROWS)
        return top_height(body, self.layout.row_ratio), body

    def _set_split(self, size: int, *, defer: bool = False) -> bool:
        """Move the agent/host divider to a clamped top-row height."""
        top_h, body = self._divider_state()
        size = clamp_height(body, size)
        if size == top_h:
            return False
        self.layout = Layout(self.layout.col_ratio, size / body)
        self.layout_dirty = True
        self._relayout(defer=defer)
        self.notice = f"분할: 위 {size * 100 // body}% / host {100 - size * 100 // body}%"
        return True

    def _resize_arrow(self, arrow: str) -> None:
        if self.too_small():
            return
        if arrow in ("left", "right") and self.zoom is not PaneId.HOST_SHELL:
            pane = PaneId.MANAGER_OMP if arrow == "left" else PaneId.WORKER_OMP
            if pane is not self.focus:
                self.set_focus(pane)
            return
        if self.zoom is not None:
            self.notice = "확대 중: prefix z 로 복원한 뒤 경계를 조절하세요"
            return
        top_h, _ = self._divider_state()
        moved = self._set_split(top_h + (RESIZE_STEP_ROWS if arrow == "down" else -RESIZE_STEP_ROWS))
        if not moved:
            self.notice = "더 이상 조절할 수 없음: pane 최소 크기"

    def toggle_zoom(self) -> None:
        """Show only the focused pane over the whole body (others hidden), or restore the split."""
        self.zoom = None if self.zoom is not None else self.focus
        self.layout_dirty = True
        self._relayout()
        self.notice = f"[{self._pane_name(self.zoom)}] 확대 — prefix z 로 복원" if self.zoom is not None else "확대 해제"

    def reset_layout(self) -> None:
        """prefix =: default split, no zoom."""
        self.layout, self.zoom, self.layout_dirty = DEFAULT_LAYOUT, None, True
        self._relayout()
        self.notice = "배치 초기화"

    def _sync_focus(self) -> None:
        """Follow agent focus and keep the last selected tab while the host has focus."""
        if self.focus in (PaneId.MANAGER_OMP, PaneId.WORKER_OMP):
            self.active_agent = self.focus
        if self.zoom is not None and self.zoom is not self.focus:
            self.zoom = self.focus
            self.layout_dirty = True
            self._relayout()

    def _divider_hit(self, x: int, y: int) -> int | None:
        """Return the grab offset for either of the two facing borders."""
        if self.zoom is not None or self.too_small():
            return None
        col, row = x - 1, y - 1
        top_h, _ = self._divider_state()
        bottom = HEADER_ROWS + top_h  # first row of the host shell box
        if row in (bottom - 1, bottom) and 0 <= col < self.cols:
            return row - bottom
        return None

    def _drag_to(self, y: int) -> None:
        if self._drag_offset is not None:
            self._set_split(y - 1 - self._drag_offset - HEADER_ROWS, defer=True)

    def abort_drag(self) -> None:
        """Forget a drag in progress without sending anything (the UI is leaving)."""
        self._drag_offset = None

    def _end_drag(self) -> None:
        if self._drag_offset is not None:
            self._drag_offset = None
            self.flush_resizes(final=True)

    def _divider_mouse(self, event: Mouse) -> bool:
        """Divider press starts a drag, motion moves it, release ends it. True when the event was consumed."""
        button = event.button
        if button & 64:
            return False  # wheel: normal pane handling (borders are not panes)
        if self._drag_offset is not None:
            if event.release:
                self._drag_to(event.y)
                self._end_drag()
                return True
            if button & 32:  # motion; left button still held?
                if button & 3 == 0:
                    self._drag_to(event.y)
                else:
                    self._end_drag()  # the release report was lost
                return True
            self._end_drag()  # another press: handled below as a fresh event
        hit = self._divider_hit(event.x, event.y)
        if hit is None:
            return False
        if button & 3 == 0 and not button & 32 and not event.release:
            self._drag_offset = hit
        return True

    def redraw(self, pane: PaneId) -> None:
        """Nudge the application's window size so it repaints at the real size."""
        r, c = self.sizes[pane]
        if pane is PaneId.HOST_SHELL and self.shell_tabs.extra:
            self.shell_tabs.sent_sizes.pop(self.shell_tabs.selected, None)
            self.shell_tabs.resize(r, c)
            return
        self._send(ClientType.RESIZE, pane=pane, rows=max(1, r - 1), cols=c)
        self._send(ClientType.RESIZE, pane=pane, rows=r, cols=c)

    def after_attach(self) -> None:
        self._unsent.clear()
        for pane in PANES:
            r, c = self.sizes[pane]
            self._send(ClientType.RESIZE, pane=pane, rows=r, cols=c)
        for pane in PANES:
            self.redraw(pane)

    # -- status text -----------------------------------------------------
    def host_info(self) -> dict[str, Any]:
        return self.state.get("panes", {}).get(PaneId.HOST_SHELL.value) or {}

    def input_owner(self) -> str:
        owner = self.host_info().get("input_owner")
        return owner if owner in {"user", "manager"} else "unknown"

    def takeover_target(self) -> dict[str, Any] | None:
        """A copy of the backend's ``shell.takeover_target`` for the verified managed run, else None."""
        target = (self.host_info().get("shell") or {}).get("takeover_target")
        if isinstance(target, dict) and set(target) == {"generation", "request_id", "owner_epoch"}:
            return dict(target)
        return None

    def host_input_block(self) -> tuple[str, str] | None:
        """(reason, recovery) while typed keys must not reach the host shell; None when the user may type."""
        info = self.host_info()
        if self.shell_tabs.extra:
            return None if self.shell_tabs.writable() else ("탭 입력 잠김", "Ctrl-] i 상태 확인")
        if not info or self.pane_exited(PaneId.HOST_SHELL):
            return None  # nothing known yet / exited: the existing paths decide
        if info.get("automation_hold"):
            return "자동화가 실험 시작을 입력 중", "잠시 뒤 다시 입력"
        owner = self.input_owner()
        shell = info.get("shell") or {}
        unconfirmed = not shell.get("takeover_confirmed")
        if owner == "user":
            if shell.get("takeover_requested") and unconfirmed and shell.get("phase") == "experiment_started":
                return "인수 요청됨 · 확인 대기", "prefix c(Ctrl-] c) 로 확인"
            if shell.get("parent_mode") == "control_wait" and unconfirmed and not shell.get("request_id"):
                return "wb-handoff 뒤 manager 제어 대기", "prefix t(Ctrl-] t) 로 인수 요청"
            return None
        if owner == "manager":
            who = "Worker" if info.get("operated_by") == "worker" else "Manager"
            if shell.get("takeover_requested"):
                return "인수 요청됨 · 확인 대기", "prefix c(Ctrl-] c) 로 확인"
            if self.takeover_target() is not None:
                return f"{who} 실행 중", "입력하면 직접 입력 확인"
            return f"{who} 사용 중 · 실행 대상 확인 불가", "prefix t(Ctrl-] t) 로 인수 요청"
        return "host 입력 owner 확인 불가", "상태 갱신 대기 · prefix t 로 인수 요청"

    def shown_owner(self) -> str:
        """The host owner as shown: ``worker`` while the worker's terminal command runs (smoke-01 P2).

        The shell is claimed by the manager side then (managed dispatch), so
        ``input_owner`` (used for takeover logic) stays ``manager``.
        """
        owner = self.input_owner()
        if owner == "manager" and self.host_info().get("operated_by") == "worker":
            return "worker"
        return owner

    def pane_status(self, pane: PaneId) -> str:
        info = self.state.get("panes", {}).get(pane.value)
        if not info:
            return "unknown"
        if info.get("alive"):
            return "alive"
        code = info.get("exit_status")
        return f"exited({code})" if code is not None else "exited"

    def pane_exited(self, pane: PaneId) -> bool:
        """A pane whose process the backend reports as not alive (OMP: C-D62, host shell: C-D63)."""
        if pane is PaneId.HOST_SHELL and self.shell_tabs.extra:
            return False  # closed extra tabs must not invoke Enter-to-restart on main
        if pane not in RESTARTABLE:
            return False
        info = self.state.get("panes", {}).get(pane.value)
        return isinstance(info, dict) and not info.get("alive")

    def restart_notice(self, pane: PaneId) -> str | None:
        """Text drawn inside an exited pane (OMP: C-D62, host shell: C-D63); None for a live pane."""
        if not self.pane_exited(pane):
            return None
        if pane in self._restarting:
            return RESTARTING_NOTICE
        code = self.state["panes"][pane.value].get("exit_status")
        if pane is PaneId.HOST_SHELL:
            return f"host terminal 종료됨 (exit {'?' if code is None else code}) — Enter: 새 shell 시작"
        return (f"OMP 종료됨 (exit {'?' if code is None else code}) — Enter: 새 세션으로 다시 시작 · "
                "이전 대화는 새 OMP에서 /resume")

    def restart_notice_lines(self, pane: PaneId, cols: int) -> list[str]:
        """``restart_notice`` word-wrapped to ``cols`` display cells (long words are cut); empty when none."""
        text = self.restart_notice(pane)
        if text is None:
            return []
        cols, lines, current = max(1, cols), [], ""
        for word in text.split():
            while wcswidth(word) > cols:  # a word wider than the pane is cut
                cut = len(word)
                while cut > 1 and wcswidth(word[:cut]) > cols:
                    cut -= 1
                if current:
                    lines.append(current)
                    current = ""
                lines.append(word[:cut])
                word = word[cut:]
            joined = f"{current} {word}" if current else word
            if wcswidth(joined) <= cols:
                current = joined
            else:
                lines.append(current)
                current = word
        if current:
            lines.append(current)
        return lines

    def _pane_name(self, pane: PaneId) -> str:
        """Use the attached Backend's engines. Older snapshots retain the original names."""
        backend = self.state.get("backend") or {}
        engines = backend.get("engines") or {}
        if pane is PaneId.WORKER_OMP and engines.get("worker") == "pi":
            return "WORKER PI"
        if pane is PaneId.MANAGER_OMP and engines.get("manager") == "pi":
            return "MANAGER PI"
        return TITLES[pane]

    def pane_title(self, pane: PaneId) -> str:
        extra = ""
        if pane is PaneId.HOST_SHELL:
            extra = f" owner={self.shown_owner()}"
            block = self.host_input_block()
            if block is not None:
                extra += f" · 입력 보류: {block[0]}"
        note = " 따라잡음" if self.catching_up(pane) else ""
        if self.pane_exited(pane):
            note += " 다시 시작 중…" if pane in self._restarting else " 종료됨 (Enter: 다시 시작)"
        scroll = ""
        if self.scrolled(pane):
            offset = self.scroll_offset(pane)
            history = self.scroll_history(pane)
            where = f"live보다 {offset}줄 위/{history}" if offset else f"live 끝/{history}"
            scroll = f" [SCROLL {where}]"
        zoom = " [ZOOM]" if pane is self.zoom else ""
        return (f" {self._pane_name(pane)}{zoom}{scroll}{' *FOCUS*' if pane is self.focus else ''} "
                f"{self.pane_status(pane)}{extra}{note} ")

    def host_buttons(self) -> list[tuple[str, int, int, str]]:
        box = self.visible_boxes().get(PaneId.HOST_SHELL)
        if not box or not self.host_control():
            return []
        y, left, _, width = box
        return [("manager", y, left + width - 20, "[Manager]"),
                ("worker", y, left + width - 10, "[Worker]")]

    def _select_host(self, role: str) -> None:
        control = self.host_control()
        if not control or self.host_request or role == control["executor"]:
            return
        self.host_request = self._send(ClientType.SET_HOST_EXECUTOR, executor=role, epoch=control["epoch"])
        self.notice = "담당 변경 응답 대기"
        self.host_panel = None

    def _panel_event(self, event: Any) -> None:
        panel = self.host_panel
        if (self.shell_tabs.tabs or self.shell_tabs.mode) and self.shell_tabs.event(event):
            return
        data = event.data if isinstance(event, Passthrough) else b""
        if data in (b"\x1b", b"q") or isinstance(event, Command):
            self.host_panel = None
        elif data in (b"\x1b[B", b"\x1bOB"):
            panel.page = min(panel.page + 1, panel.last)
        elif data in (b"\x1b[A", b"\x1bOA"):
            panel.page = max(0, panel.page - 1)
        elif data in (b"w", b"W", b"\x17"):
            self._select_host("worker")
        elif data in (b"m", b"M", b"\x07"):
            self._select_host("manager")

    def panel_lines(self) -> list[str]:
        panel = self.host_panel
        if modal := self.shell_tabs.lines():
            return modal
        if self.shell_tabs.wide:
            from .shell_panel import dashboard
            return dashboard(self.shell_tabs).lines()
        details = self.shell_details()
        if self.shell_tabs.tabs:
            return self.shell_tabs.panel_lines(details)
        actions = "M Manager(공유) · W Worker" if self.host_control() else "Host 상태 및 복구 안내"
        return panel.layout(self.rows, self.cols, "Host 상세", details, actions)

    def shell_details(self) -> list[str]:
        control = self.host_control()
        details = self.shell_tabs.details()
        if self.shell_tabs.tabs and not self.shell_tabs.wide and self.notice:
            details.insert(0, self.notice)
        if control and not self.shell_tabs.tabs:
            if control["executor"] == "manager":
                details.extend(["Manager 직접 실행 가능", "사용자 화면 공유 중", "Worker 전환까지 유지"])
            else:
                details.extend(["사용자 화면 비공유", "Manager 선택 시 직접 실행", "및 사용자 화면 공유"])
            details.append("현재 화면 출력부터 공유 · 이전 스크롤 제외")
            details.append("Worker 출력은 Manager가 항상 조회 가능")
        if self.shell_tabs.tabs:
            details.append(self.shell_tabs.section("시스템 상태"))
            if self.boot_wait_text() or self.store_error_text() or self.isolation_warning() or self.important_log_warning():
                details.append("경고 · 아래 복구 안내 확인")
        details.extend([f"Manager {self._editor_label('manager')}", f"Worker {self._editor_label('worker')}",
                        "OMP 흐린 추천 문구는 초안에 포함되지 않습니다"])
        if not self.shell_tabs.tabs:
            details.extend([self.notice, *self.status_lines()])
        details.extend([*(self.host_input_block() or ()), *self.status_details()])
        return details

    def status_lines(self) -> tuple[str, str]:
        control = self.host_control()
        warning = (self.boot_wait_text() or self.store_error_text() or self.isolation_warning()
                   or self.important_log_warning())
        if self.shell_tabs.extra:
            return self.shell_tabs.status(warning)
        if not control:
            return self.status_details()
        focus = self._pane_name(self.focus).split()[0].title()
        blocked = self.host_input_block() or self.pane_exited(PaneId.HOST_SHELL)
        entry = "잠김" if blocked else "가능"
        command = self._host_command()
        owner = str(command.get("owner") or "?").title() if command else "-"
        role = control["executor"].title()
        shared = role == "Manager"
        other = " 타M공유" if self.shell_tabs.other_shared() else ""
        first = f"초점{focus[0]} 입력{entry} 실행{owner[0]} 다음{role[0]}"
        second = ("M공유중" if shared else "비공유") + other + (" 경고" if warning else "") + " Ctrl-] i"
        if self.shell_tabs.tabs and self.cols < 70:
            first, second = self.shell_tabs.compact_status(first, warning)
        if self.cols >= 70:
            other = other.replace("타M공유", "다른 탭 M공유")
            first = f"focus: {self._pane_name(self.focus)} | Host 입력 {entry} | 실행 {owner} | 다음 {role}"
            sharing = "사용자 화면 Manager 공유 중" if shared else "사용자 화면 비공유"
            second = sharing + other + (" | 경고" if warning else "") + " | Ctrl-] i 상세·담당"
            if self.shell_tabs.tabs:
                sharing = ("종료" if self.pane_exited(PaneId.HOST_SHELL)
                           else self.shell_tabs.sharing(self.shell_tabs.current))
                second = self.shell_tabs.sharing_guide(sharing, other + (" 경고" if warning else ""))
            automation = _plain(self._automation().get("state")) or "?"
            first += f" | 자동화: {automation}"
            if task := self.task_text():
                first += " | " + task
            if blocked:
                second += " | " + (blocked[0] if isinstance(blocked, tuple) else "Host 종료")
            for item in (self.usage_text(), self.automation_text(include_store_error=False),
                         self.recovery_text(include_boot=False, compact_compatibility=True),
                         f"backend: {self.state.get('phase', '?')}", self.worker_text()):
                if item:
                    if wcswidth(second) <= wcswidth(first):
                        second += " | " + item
                    else:
                        first += " | " + item
            if warning:
                second += " | " + warning
        return _clip(first, self.cols - 1), _clip(second, self.cols - 1)

    def host_control(self) -> dict[str, Any]:
        if self.shell_tabs.extra:
            return self.shell_tabs.current
        control = self.shell_tabs.current or self.host_info().get("host_control")
        if (isinstance(control, dict) and control.get("executor") in ("worker", "manager")
                and isinstance(control.get("epoch"), str) and control["epoch"]):
            return control
        return {}

    def status_details(self) -> tuple[str, str]:
        shell = self.host_info().get("shell") or {}
        mode = RESTARTING_SHELL_MODE if PaneId.HOST_SHELL in self._restarting else shell.get("parent_mode", "unknown")
        automation = _plain(self._automation().get("state")) or "unknown"
        bridge = self.state.get("bridge")
        bridge = bridge if isinstance(bridge, dict) else {}

        def peer(role: str) -> str:
            value = bridge.get(role)
            return "?" if not isinstance(value, dict) else ("ok" if value.get("connected") else "down")

        seen = "없음"
        if self.last_seen is not None:
            age = max(0, int(self.clock() - self.last_seen))
            seen = f"{time.strftime('%H:%M:%S', time.localtime(self.last_seen))} ({age}s 전)"
        worker = self.worker_text()
        line1 = (f"focus: {self._pane_name(self.focus)} | host 입력 owner: {self.shown_owner()} | "
                 f"shell mode: {mode}" + (f" | worker: {worker}" if worker else "") + f" | 자동화: {automation}")
        important_warning = self.important_log_warning()
        if important_warning:
            line1 = f"{important_warning} | {line1}"
        line2 = (f"backend: {self.state.get('phase', 'unknown')} | bridge manager={peer('manager')} "
                 f"worker={peer('worker')} | 마지막 확인 {seen} | Ctrl-] ? 메뉴")
        extra = " | ".join(part for part in (self.recovery_text(include_boot=False, compact_compatibility=True), self.task_text(),
                                             self.usage_text(), self.automation_text(include_store_error=False))
                           if part)
        if extra:
            line2 = f"{extra} | {line2}"
        warning = self.isolation_warning()
        if warning:
            line2 = f"{warning} | {line2}"
        store_error = self.store_error_text()
        if store_error:  # CW-16 B3 F2: a pause/resume that was not stored stays visible at 170 columns
            line2 = f"{store_error} | {line2}"
        boot_wait = self.boot_wait_text()
        if boot_wait:  # VM F2: the safety wait comes first, so a narrow terminal still shows it
            line2 = f"{boot_wait} | {line2}"
        return line1, line2

    def important_log_warning(self) -> str:
        """Persistent catalog warning from observed file count, never an ack flag."""
        important = self.state.get("important_logs")
        if not isinstance(important, dict):
            return ""
        count = important.get("databaseCount")
        if important.get("countState") == "known" and type(count) is int:
            if count >= 2:
                return (f"경고 중요 로그 DB {count}개 · {important.get('totalPhysicalBytes')} bytes "
                        "(logs important status / delete-db --db UUID)")
            return ""
        return "경고 중요 로그 DB 수·용량 미확인 (logs important status)"

    def important_summary_text(self) -> str:
        important = self.state.get("important_logs")
        summary = important.get("summary") if isinstance(important, dict) else None
        if not isinstance(summary, dict):
            return ""
        state = summary.get("state")
        if state == "error":
            return "중요 로그 요약 오류 (logs important status)"
        if state == "delayed":
            return "중요 로그 요약 지연 (logs important status)"
        if state == "unknown":
            return "중요 로그 요약 상태 미확인"
        return ""

    def important_compatibility_text(self, *, compact: bool = False) -> str:
        important = self.state.get("important_logs")
        if not isinstance(important, dict):
            return ""
        return summary_compatibility_text(important.get("compatibility"), compact=compact)

    # -- CW-18 U5: current Task / worker / automation (all fields optional; unknown values are shown as sent) --------
    def worker_text(self) -> str:
        """대기 / 작업 중 from the snapshot ``worker``; empty when an older backend sends none."""
        worker = self.state.get("worker")
        if not isinstance(worker, dict):
            return ""
        state = _plain(worker.get("state"))
        return WORKER_TEXT.get(state) or state or "?"

    def task_text(self) -> str:
        """``작업: 실험 "summary" [실행 중 · host terminal 사용 중]`` for the snapshot ``task`` (current, else last)."""
        task = self.state.get("task")
        if not isinstance(task, dict):
            return ""
        kind = _plain(task.get("kind"))
        status = _plain(task.get("status"))
        status_text = TASK_STATUS_TEXT.get(status) or status or "?"
        if status == "closed":
            reason = _plain(task.get("closed_reason"))
            status_text = f"종료({TASK_CLOSED_TEXT.get(reason) or reason})" if reason else status_text
        notes = []
        held = _plain(task.get("held_reason"))
        last = task.get("last_result") if isinstance(task.get("last_result"), dict) else {}
        if status == "finished" and (held.startswith("start_failed:")
                                     or _plain(last.get("outcome")) in ("start_failed", "not_started")):
            # CW-18 smoke-02 E4: the run never started, so nothing was reported.
            status_text = "시작 실패"
            held = held.removeprefix("start_failed:") or _plain(last.get("error")) or _plain(last.get("reason"))
        elif status == "finished" and _plain(last.get("outcome")) == "stopped":
            # command-stop: the run was ended by a stop, not by a report.
            stopped_by = last.get("stopped_by")
            who = _plain(stopped_by) if isinstance(stopped_by, str) else ""
            who = STOPPED_BY_TEXT.get(who) or _clip(who, STOPPED_BY_MAX_COLS)
            status_text = f"중지됨({who})" if who else "중지됨"
        if held:
            notes.append(TASK_HELD_TEXT.get(held) or held)
            if held == "host_terminal_busy" and any(r in JOB_HELD_REASONS for r in self._held_reasons({})):
                notes.append(JOB_HELD_TASK_NOTE)
        if task.get("cancel_requested") is True and status != "cancelling":
            notes.append("취소 요청됨")
        commands = task.get("host_commands") if isinstance(task.get("host_commands"), list) else ()
        states = {item["state"] for item in commands if isinstance(item, dict) and isinstance(item.get("state"), str)}
        if task.get("host_commands_unavailable") is True:
            notes.append(HOST_COMMAND_UNAVAILABLE_NOTE)  # "cannot be read" must not look like "nothing runs"
        elif states & set(HOST_COMMAND_RUNNING_STATES):
            notes.append(HOST_COMMAND_RUNNING_NOTE)
        elif "unknown" in states:
            notes.append(HOST_COMMAND_UNCONFIRMED_NOTE)  # a stop was sent but the end is not confirmed
        tail = f" [{' · '.join([status_text] + notes)}]"
        head = f"작업: {TASK_KIND_TEXT.get(kind) or kind or '?'}"
        summary = _plain(task.get("summary"))
        if summary:
            summary = _clip(summary, max(SUMMARY_MIN_COLS, min(SUMMARY_MAX_COLS, self.cols // 3)))
            head += f' "{summary}"'
        return head + tail

    def usage_text(self) -> str:
        """C-AC-21 (CW-16 D-B2-3), short: ``사용량: 재시도 1/3 · 점검 2 · 모델 미확인`` while there is a Task.

        A model token count is shown only when the snapshot has an integer; otherwise ``미확인``.
        """
        usage = self.state.get("usage")
        if not isinstance(usage, dict) or not isinstance(self.state.get("task"), dict):
            return ""

        def count(value: object) -> int | None:
            return value if type(value) is int and value >= 0 else None

        parts = []
        retries, limit = count(usage.get("retries_used")), count(usage.get("retry_limit"))
        if retries is not None:
            parts.append(f"재시도 {retries}/{limit if limit is not None else '?'}")
        reviews = count(usage.get("review_count"))
        if reviews is not None:
            parts.append(f"점검 {reviews}")
        model = usage.get("model") if isinstance(usage.get("model"), dict) else {}
        observed, estimated = count(model.get("tokens_observed")), count(model.get("tokens_estimated"))
        if observed is not None:
            parts.append(f"모델 {observed} tok")
        elif estimated is not None:
            parts.append(f"모델 ~{estimated} tok(추정)")
        else:
            parts.append("모델 미확인")
        return "사용량: " + " · ".join(parts)

    def boot_wait_text(self) -> str:
        """CW-19: the boot confirmation wait (its text names why), else empty."""
        boot = self.state.get("boot")
        if not isinstance(boot, dict) or boot.get("confirmation_required") is not True:
            return ""
        reason = boot.get("reason")
        if reason == "reconcile_failed":
            return BOOT_RECONCILE_FAILED_TEXT
        if reason in ("boot_marker_unknown", "boot_record_unreadable"):
            return BOOT_UNKNOWN_TEXT
        return BOOT_WAIT_TEXT

    def backend_recovery_text(self, *, include_boot: bool = True, compact_compatibility: bool = False) -> str:
        """CW-19: boot confirmation wait, restart reconcile, previous survivors and fault holds (all optional)."""
        parts: list[str] = []
        boot_wait = self.boot_wait_text() if include_boot else ""
        if boot_wait:
            parts.append(boot_wait)
        startup = self.state.get("startup")
        if isinstance(startup, dict):
            survivors = [item for item in startup.get("survivors") or () if isinstance(item, dict)
                         and item.get("state") in ("alive", "stop_unconfirmed")]
            at = startup.get("at")
            age = self.clock() - at if isinstance(at, (int, float)) and not isinstance(at, bool) else None
            task = self.state.get("task")
            task_open = isinstance(task, dict) and task.get("status") not in (None, "closed")
            settled = not task_open and not survivors
            label = STARTUP_TEXT.get(_plain(startup.get("classification")))
            if label and age is not None and age <= (STARTUP_SETTLED_SECONDS if settled else STARTUP_SHOWN_SECONDS):
                run = startup.get("run") if isinstance(startup.get("run"), dict) else {}
                state = _plain(run.get("state"))
                note = {"interrupted_by_reboot": " · 이전 run 중단됨(결과 불명)",
                        "outcome_unknown": " · 이전 run 결과 불명(재실행 없음)"}.get(state, "")
                lost = startup.get("outbox_lost_count")
                if isinstance(lost, int) and not isinstance(lost, bool) and lost > 0:
                    note += f" · 보내지 못한 메시지 {lost}건"
                parts.append(label + note)
            if survivors:
                parts.append(f"이전 backend의 process {len(survivors)}개 남음 (status·manager 확인)")
        holds = self.state.get("holds")
        reasons = [_plain(item.get("reason")) for item in holds or () if isinstance(item, dict)]
        for reason in reasons:
            if reason == "metadata_unavailable":
                parts.append("metadata 저장 장애: 새 자동 작업 보류 (실행·관측 계속)")
            elif reason.startswith("model_hold:"):
                parts.append(f"모델 오류({reason.split(':', 1)[1]}): 자동 작업 보류, 실험·관측 계속")
        faults = self.state.get("faults")
        raw = faults.get("raw_log") if isinstance(faults, dict) else None
        if isinstance(raw, dict) and raw.get("text"):
            parts.append(_plain(raw.get("text")))
        summary = self.important_summary_text()
        if summary:
            parts.append(summary)
        compatibility = self.important_compatibility_text(compact=compact_compatibility)
        if compatibility:
            parts.append(compatibility)
        important = self.state.get("important_logs")
        if isinstance(important, dict) and important.get("state") in ("unavailable", "capture_unknown",
                                                                       "busy", "corrupt", "physical_full"):
            parts.append(f"중요 로그 저장 상태 {important['state']} (logs important status)")
        return " · ".join(parts)

    def recovery_text(self, *, include_boot: bool = True, compact_compatibility: bool = False) -> str:
        """C-D70: a worker report waiting on the manager's composer, and a worker restart the manager asked for."""
        parts = []
        backend = self.backend_recovery_text(include_boot=include_boot, compact_compatibility=compact_compatibility)
        if backend:
            parts.append(backend)
        recovery = self.state.get("recovery")
        wait = recovery.get("report_wait") if isinstance(recovery, dict) else None
        if isinstance(wait, dict):
            count = wait.get("count")
            more = f" ({count}건)" if isinstance(count, int) and not isinstance(count, bool) and count > 1 else ""
            reason = wait.get("reason")
            text = REPORT_WAIT_REASON_TEXT.get(reason) if isinstance(reason, str) else None
            parts.append((text or REPORT_WAIT_TEXT) + more)
        info = self.state.get("panes", {}).get(PaneId.WORKER_OMP.value)
        restart = info.get("restart") if isinstance(info, dict) else None
        if isinstance(restart, dict) and restart.get("requester") == "manager" and restart.get("state") == "restarted":
            at = restart.get("at")
            recent = isinstance(at, (int, float)) and not isinstance(at, bool) \
                and self.clock() - at <= MANAGER_RESTART_SHOWN_SECONDS
            if recent:
                reason = _clip(_plain(restart.get("reason")), REASON_MAX_COLS)
                parts.append(f"worker 재시작됨 (manager 요청{': ' + reason if reason else ''})")
        return " · ".join(parts)

    def store_error_text(self) -> str:
        """The automation pause/resume state that could not be stored (snapshot ``automation.persistence_error``)."""
        automation = self._automation()
        if not automation.get("persistence_error"):
            return ""
        paused = automation.get("state") in ("paused", "pausing") or automation.get("paused") is True
        return "일시정지 저장 오류(재시작 시 유지 안 될 수 있음)" if paused else "자동화 상태 저장 오류"

    def automation_text(self, *, include_store_error: bool = True) -> str:
        """Review timer / held reason / interruption / refused resume of the snapshot ``automation``."""
        automation = self._automation()
        state = automation.get("state")
        paused = state in ("paused", "pausing") or automation.get("paused") is True
        parts: list[str] = []
        if state == "held":
            tick = automation.get("tick")
            problems = tick.get("problems") if isinstance(tick, dict) else None
            why = _plain(automation.get("detail")) or (
                _plain(", ".join(str(p) for p in problems)) if isinstance(problems, (list, tuple)) else "")
            parts.append(f"보류: {why}" if why else "보류")
        if state == "pausing":
            parts.append("일시정지 중")
        elif state == "resuming":
            parts.append("재개 중")
        review = automation.get("review")
        if not paused and isinstance(review, dict) and review.get("applies") is True:
            if review.get("status") == "delayed":
                why = _plain(review.get("reason"))
                count = review.get("coalesced_count")
                merged = f" (합침 {count})" if isinstance(count, int) and not isinstance(count, bool) and count > 0 else ""
                parts.append(f"대조 지연: {why or '?'}{merged}")
            else:
                due = review.get("next_due_in_seconds")
                interval = review.get("interval_seconds")
                if isinstance(due, (int, float)) and not isinstance(due, bool):
                    every = f"{int(interval)}s " if isinstance(interval, (int, float)) and not isinstance(interval, bool) else ""
                    parts.append(f"{every}대조 {int(max(0, due))}s 후")
        if paused:
            if state == "paused":
                parts.append("일시정지됨")
            interruption = automation.get("interruption")
            if isinstance(interruption, dict):
                text = INTERRUPTION_TEXT.get(_plain(interruption.get("state")))
                if text:
                    parts.append(text)
            resume = automation.get("resume")
            if isinstance(resume, dict) and resume.get("outcome") == "refused":
                parts.append(f"재개 거부: {_plain(resume.get('reason')) or '?'}")
        if include_store_error and automation.get("persistence_error"):
            parts.append("저장 오류")
        return " · ".join(parts)

    def isolation_warning(self) -> str | None:
        """The backend's OMP isolation warning (snapshot ``omp_isolation``) once its check found a problem."""
        isolation = self.state.get("omp_isolation")
        if not isinstance(isolation, dict) or not isolation.get("checked") or isolation.get("state") == "ok":
            return None
        state = isolation.get("state") or "unknown"
        detail = isolation.get("warning") or "no detail"
        return f"경고 OMP 격리 {state}: {detail}"

    def footer(self) -> str:
        if self.closed_reason:
            return self.notice
        if self.takeover_prompt is not None:
            return PROMPT_FOOTER
        if self.kill_confirm_open:
            return KILL_CONFIRM_FOOTER
        if self.pause_confirm is not None:
            return RESUME_CONFIRM_FOOTER if self.pause_confirm == "resume" else PAUSE_CONFIRM_FOOTER
        if self.stop_confirm is not None:
            return STOP_CONFIRM_FOOTER
        if self.menu_open:
            return self.menu_warning or self.notice or "명령 메뉴: / 검색 · ↑/↓ + Enter · Esc 취소 · 키는 pane으로 전달되지 않음"
        if self.parser.prefix_active:
            return ("prefix… Space 메뉴 · 한글 IME는 Ctrl+q/t/y(확인)/o(handoff)/r/e(mouse)/z/x(명령 중지) · 1/2/3 Tab [ = ? · "
                    "영문 q t c H r m z x · h/l 탭 j/k 영역 · ←↑↓→ 탭·높이 · Ctrl-] 한 번 더 = 리터럴")
        if self.resize_repeat_active:
            return (f"{self.notice} · " if self.notice else "") + "←↑↓→ 탭 전환·높이 조절 · 다른 키는 종료 후 그대로 처리"
        if self._mode is not None:
            return self.notice or ("SCROLL: PgUp/PgDn ↑/↓ Home/End (g/G) 이동 · q/Esc 종료 · "
                                   "키는 pane으로 전달되지 않음")
        if self.scrolled(self.focus):
            return self.notice or "SCROLL: 휠/Shift+PgUp·PgDn 이동 · 입력하면 live로 복귀"
        default = "원본 키는 focus pane으로 그대로 전달됩니다 · Ctrl-] Space 메뉴 · Ctrl-] q/Ctrl-q = detach"
        if self.shell_tabs.tabs:
            default = "Ctrl-] i 상세 · X 닫기 · R 이름 · 모든 셸 M Manager(화면 공유) / W Worker · " + default
        if self.mouse_capture:
            default += " · 휠/Shift+PgUp 스크롤 · 드래그: 복사 · Shift+드래그: 터미널 선택"
        return self.notice or default
