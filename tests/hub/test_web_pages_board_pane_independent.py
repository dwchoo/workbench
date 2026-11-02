"""WBX-E3 independent adversarial verification (test_designer) of the pane widgets in the Board workspace.

Expected values come from the contract, not from the worker's tests: web-board-ux SPEC s5 "트랙 E" (화면 WBX-D64, 입력
WBX-D61, 크기 WBX-D60, Pane 동작 API, 실패와 경계 WBX-D67, 보안 AC-47), the TUI's ``_send_input`` rule, ticket WBX-E3.

Part 1 (seams S1/S6): the served frame and the static files against each other (``FrameTests``), the project page's
"작업 공간에서 열기" link (``ProjectLinkTests``). Part 2: a real Hub (``wb hub start`` through ``PaneHubCase``), real
backends with the fake OMP or the Hub SPEC S4 contract fixture backend, and one headless Google Chrome driven over
the DevTools protocol (the harness of ``test_web_pages_board_independent``). Chrome, the Hub, every backend and every temp
dir are owned by the test and removed by identity. The node half of this verification is
``js/board_pane_independent.test.mjs``. Run with ``discover -s tests/hub -p 'test_web_pages_board_pane_independent.py'``.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import unittest
import uuid
from urllib.parse import quote

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(REPO / 'src'))
sys.path.insert(0, str(HERE))

import test_web_pages_board as board_tests  # noqa: E402  (module imports: their test classes stay uncollected here)
import test_web_pages_board_independent as d2  # noqa: E402
import test_web_pages_projects as project_tests  # noqa: E402
from test_board_pane import PaneHubCase  # noqa: E402

STATIC = REPO / 'src/workbench/hub/web/static'
SPEC = (REPO / 'docs/features/web-board-ux/SPEC.md').read_text()
CHROME = d2.CHROME
NOTICE = 'Ctrl-d는 OMP를 종료할 수 있습니다 — 2초 안에 Ctrl-d를 한 번 더 누르면 전달'


def comments_removed(text: str) -> str:
    return re.sub(r'(?m)^\s*//.*$|/\*.*?\*/', '', text, flags=re.S)


# ======================================================================================================
# Part 1: S1/S6 markup, static files, contract strings
# ======================================================================================================

class FrameTests(board_tests.BoardPageCase):
    async def test_board_pane_module_is_served_and_imported_by_board_js_and_is_pure(self):
        response = await self.get('/static/board-pane.js', cookies=self.cookies)
        self.assertEqual(response.status, 200)
        self.assertIn('javascript', response.headers['Content-Type'])
        self.assertIn("script-src 'self'", response.headers['Content-Security-Policy'])
        board_js = (STATIC / 'board.js').read_text()
        self.assertRegex(board_js, r'import \* as Pane from "\./board-pane\.js"')
        code = comments_removed(response.body_text)
        self.assertEqual(re.findall(r'from\s+"([^"]+)"', code), ['./board-state.js'], 'its only import')
        for forbidden in (r'\bdocument\b', r'\bwindow\b', r'\blocation\b', r'setTimeout', r'setInterval', r'Date\.now', r'localStorage',
                          r'\bfetch\s*\(', r'WebSocket', r'\.innerHTML\b', r'insertAdjacentHTML', r'\beval\s*\(', r'new\s+Function',
                          r'https?://', r'wss?://'):
            self.assertIsNone(re.search(forbidden, code), f'board-pane.js is pure logic: {forbidden}')

    async def test_the_page_is_still_only_a_frame_with_no_inline_code_and_no_project_text(self):
        response, dom = await self.page()
        self.assertEqual([attrs.get('src') for attrs in dom.tags('script')][-1], '/static/board.js')
        self.assertTrue(all(attrs.get('src') for attrs in dom.tags('script')), 'no inline script')
        self.assertNotIn('style=', response.body_text)
        self.assertNotRegex(response.body_text, r'\son[a-z]+\s*=')
        self.assertEqual(response.body_text.count('id="board-projects"'), 1)
        self.assertEqual(response.body_text.count('id="board-projects-note"'), 1)
        heading = re.findall(r'<h2>([^<]*)</h2>', response.body_text)
        self.assertEqual(heading.count('프로젝트'), 1, heading)
        csp = response.headers['Content-Security-Policy']
        script_src = re.search(r"script-src ([^;]*)", csp).group(1)
        self.assertEqual(script_src.strip(), "'self'")
        self.assertNotIn('unsafe-inline', script_src)

    def test_the_contract_sentences_in_board_pane_js_equal_the_tui_and_the_spec(self):
        node = shutil.which('node')
        if node is None:
            self.skipTest('node is not installed')
        script = ('import * as P from "%s";console.log(JSON.stringify({notice:P.CTRL_D_NOTICE,ms:P.CTRL_D_CONFIRM_MS,kill:P.KILL_CONFIRM_TEXT,'
                  'size:P.SIZE_NOTE,stop:P.actionPlan("stop",{pane:"host",busy:false,actions:["stop"],command:{command_id:"c",label:"L",owner:"O"}}).confirm,'
                  'old:P.coverFor({state:"too_old",project_id:"p",message:""},{gone:false,action:null}).text}));' % (STATIC / 'board-pane.js').as_uri())
        done = subprocess.run([node, '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
        self.assertEqual(done.returncode, 0, done.stderr)
        shown = json.loads(done.stdout)
        from workbench.hub.board.panes import MESSAGES
        from workbench.ui.product import model
        self.assertEqual(shown['notice'], model.CTRL_D_NOTICE)
        self.assertEqual(shown['ms'] / 1000, model.CTRL_D_CONFIRM_SECONDS)
        spec_kill = re.search(r'(host terminal과 그 안의 process를 바로 끝냅니다\. 실행 중인 manager 명령은 결과를 알 수 없게 됩니다)', SPEC).group(1)
        self.assertEqual(shown['kill'], spec_kill)
        spec_stop_tail = re.search(r'을 중지합니다\. (SIGINT 뒤 끝나지 않으면 SIGTERM, SIGKILL로 이어집니다)', SPEC).group(1)
        self.assertEqual(shown['stop'], f'L(O 명령)을 중지합니다. {spec_stop_tail}')
        self.assertIn('TUI가 크기를 정함', SPEC)
        self.assertEqual(shown['size'], 'TUI가 크기를 정함')
        self.assertEqual(shown['old'], MESSAGES['too_old'], 'the page and the Hub say the same about an older backend')


class ProjectLinkTests(project_tests.ProjectsCase):
    async def test_the_link_is_one_plain_anchor_with_the_registered_id_only(self):
        response, page = await self.page(f'/projects/{self.a}')
        self.assertEqual(response.status, 200)
        anchors = [attrs for tag, attrs in page.elements if tag == 'a' and '#open=' in (attrs.get('href') or '')]
        self.assertEqual(anchors, [{'href': f'/board#open={self.a}'}], 'no target, no handler, nothing else')
        self.assertEqual(response.body_text.count('#open='), 1)
        self.assertEqual(response.body_text.count('작업 공간에서 열기'), 1)

    async def test_a_hostile_project_name_is_escaped_and_cannot_reach_the_link(self):
        name = '"><script>alert(1)</script><img src=x onerror=alert(2)> \'q\''
        self.rows = [project_tests.hub_row(name, self.a, power='on')]
        response, page = await self.page(f'/projects/{self.a}')
        self.assertEqual(response.status, 200)
        self.assertNotIn('<script>alert', response.body_text)
        self.assertNotIn('<img src=x', response.body_text)
        self.assertNotRegex(response.body_text, r'<[a-z]+[^>]*onerror')
        self.assertEqual([attrs.get('href') for tag, attrs in page.elements if tag == 'a' and '#open=' in (attrs.get('href') or '')],
                         [f'/board#open={self.a}'])

    async def test_no_link_for_an_unregistered_or_differently_cased_or_crafted_id_and_none_when_the_list_cannot_be_read(self):
        for path in (f'/projects/{uuid.uuid4()}', f'/projects/{self.a.upper()}', '/projects/%3Cimg%20src%3Dx%3E', '/projects/..%2Fboard',
                     f'/projects/{self.a}%0a'):
            with self.subTest(path=path):
                response, page = await self.page(path)
                self.assertEqual(response.status, 404, path)
                self.assertNotIn('#open=', response.body_text)
                self.assertNotIn('<img src=x', response.body_text)
        self.list_error = RuntimeError('boom')
        response, _page = await self.page(f'/projects/{self.a}')
        self.assertNotIn('#open=', response.body_text, 'a project whose registration cannot be confirmed is not offered')


# ======================================================================================================
# Part 2: real Hub, real backend, real headless Chrome
# ======================================================================================================

PANES = ('manager', 'worker', 'host')
PANE_WIDGETS = '.board-widget[data-terminal*=":"]'  # the Board's own agent and shell widgets have no colon in their id

CARDS_JS = """(() => [...document.querySelectorAll('.board-widget')].map(e => {
  const q = s => e.querySelector(s), r = e.getBoundingClientRect(), cover = q('.widget-cover');
  return {id: e.dataset.terminal, name: q('.widget-name').textContent, status: q('.widget-status').textContent,
    note: q('.widget-note') ? q('.widget-note').textContent : null, noteKind: q('.widget-note') ? q('.widget-note').dataset.kind || '' : null,
    others: q('.widget-others').textContent, size: q('.widget-size') ? q('.widget-size').textContent : null,
    coverHidden: cover.hidden, coverText: q('.cover-text').textContent,
    link: q('.cover-link') && !q('.cover-link').hidden ? q('.cover-link').getAttribute('href') : null,
    classes: e.className, focused: e.classList.contains('is-focused'),
    buttons: Object.fromEntries([...e.querySelectorAll('.pane-btn')].map(b => [b.dataset.action, !b.disabled])),
    rect: [r.x, r.y, r.width, r.height], imgs: e.querySelectorAll('img, script, svg').length,
    scroll: (() => { const s = q('.widget-scroll'); return [s.scrollWidth - s.clientWidth, s.scrollHeight - s.clientHeight]; })()};
}))()"""


class QuietChrome(d2.Chrome):
    """The D2 harness Chrome without the host's AT-SPI bus. With the session bus reachable, headless Chrome 154's browser process
    aborts ("out_of_range was thrown ... basic_string", ATK hyperlink assertions before it) as soon as a widget with a project name
    of 47 characters or more is shown at 375 px (reproduced with a 47-character ASCII name; a 31-character one is fine). With
    the bus unreachable the same page runs. Environment, not the page: page-side injections of long names did not reproduce it."""

    async def start(self):
        real_popen = subprocess.Popen

        def popen(args, **kwargs):
            kwargs['env'] = {**os.environ, 'NO_AT_BRIDGE': '1', 'GTK_A11Y': 'none',
                                  'DBUS_SESSION_BUS_ADDRESS': 'unix:path=/nonexistent/bus', 'AT_SPI_BUS_ADDRESS': 'unix:path=/nonexistent/bus'}
            return real_popen(args, **kwargs)

        d2.subprocess.Popen = popen
        try:
            await super().start()
        finally:
            d2.subprocess.Popen = real_popen


@unittest.skipUnless(CHROME, 'google-chrome is not installed')
class PaneChromeTests(PaneHubCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls):
        omp_dir = Path(f'/tmp/omp-workbench-{os.getuid()}')
        cls.omp_dir, cls.omp_before = omp_dir, (len(os.listdir(omp_dir)) if omp_dir.exists() else None)

    @classmethod
    def tearDownClass(cls):
        if cls.omp_before is not None:
            after = len(os.listdir(cls.omp_dir)) if cls.omp_dir.exists() else 0
            assert after == cls.omp_before, f'{cls.omp_dir} entries {cls.omp_before} -> {after}'

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.chrome = QuietChrome()
        self.addAsyncCleanup(self.stop_chrome)
        await self.chrome.start()

    async def stop_chrome(self):
        left = await self.chrome.close()
        self.assertEqual(left, [], 'no Chrome process of ours is left')

    # -- helpers -----------------------------------------------------------------------------------------
    def named_project(self, folder: str, name: str, *, on: bool = True) -> tuple[Path, str]:
        root, project_id = self.box.project(folder)
        self.entries.append({**self.box.entry(root, project_id), 'name': name})
        self.box.register(*self.entries)
        if on:
            self.box.power_on(root, project_id)
        return root, project_id

    async def page(self, viewport=(1400, 1900)):
        return await self.chrome.new_page(self.base_url, self.cookie, viewport)

    async def open_board(self, page, fragment: str = '', *, widgets: int | None = None):
        await page.goto(f'{self.base_url}/board{fragment}')
        await page.wait_for("document.querySelectorAll('#board-projects > li').length > 0", 15)
        if widgets is not None:
            await page.wait_for(f"document.querySelectorAll('{PANE_WIDGETS}').length === {widgets}", 15)

    async def cards(self, page):
        return {card['id']: card for card in await page.eval(CARDS_JS)}

    async def wait_running(self, page, ids, timeout=60):
        expr = ' && '.join(f"[...document.querySelectorAll('.board-widget')].some(e => e.dataset.terminal === {json.dumps(i)} && "
                           f"e.querySelector('.widget-status').textContent.startsWith('실행 중'))" for i in ids)
        await page.wait_for(expr, timeout, 'running')

    @staticmethod
    def binary_sent(page, pane_id: str) -> list[bytes]:
        suffix = '/' + quote(pane_id, safe='')
        return [base64.b64decode(binary) for url, direction, _text, binary in page.frames
                if direction == 'sent' and binary is not None and (url or '').endswith(suffix)]

    @staticmethod
    def json_sent(page, pane_id: str, kind: str) -> list[dict]:
        return page.sent_json(quote(pane_id, safe=''), kind)

    @staticmethod
    def json_recv(page, pane_id: str, kind: str) -> list[dict]:
        return page.recv_json(quote(pane_id, safe=''), kind)

    async def focus_term(self, page, pane_id: str):
        await page.eval(f"document.querySelector('.board-widget[data-terminal=\"{pane_id}\"] .xterm-helper-textarea').focus()")

    async def ctrl_d(self, page):
        for kind in ('rawKeyDown', 'keyUp'):
            await page.send('Input.dispatchKeyEvent', type=kind, key='d', code='KeyD', windowsVirtualKeyCode=68, modifiers=2)
        await asyncio.sleep(0.25)

    async def paste(self, page, pane_id: str, text: str):
        await page.eval(f"""(() => {{ const ta = document.querySelector('.board-widget[data-terminal="{pane_id}"] .xterm-helper-textarea');
          const dt = new DataTransfer(); dt.setData('text/plain', {json.dumps(text)});
          ta.dispatchEvent(new ClipboardEvent('paste', {{clipboardData: dt, bubbles: true, cancelable: true}})); }})()""")
        await asyncio.sleep(0.25)

    async def clean(self, page, label='', refused_api_calls=False):
        """No CSP violation, no uncaught exception, no console error. ``refused_api_calls``: the scenario made the Hub refuse an
        action on purpose; Chrome logs that 4xx as 'Failed to load resource' (not an app error) and only those are skipped."""
        self.assertEqual(await page.eval('window.__csp'), [], f'{label}: CSP violations')
        errors = page.errors
        if refused_api_calls:
            errors = [e for e in errors if not re.match(r'log: Failed to load resource: the server responded with a status of 4\d\d .*/api/board/panes/', e)]
        self.assertEqual(errors, [], f'{label}: uncaught errors / console errors')

    async def stored_layout(self, page) -> dict:
        text = await page.eval("localStorage.getItem('wb.board.layout')")
        return json.loads(text)['widgets'] if text else {}

    def tui_client(self, root: Path, size):
        from workbench.backend.client import UiClient
        pid, ticks, record = self.box.backend_ref(root)
        client = UiClient(Path(record['ui_socket']), name='workbench-ui', timeout=10, expected_process={'pid': pid, 'start_ticks': ticks})
        answer = client.attach(size)
        self.assertTrue(answer['ok'], answer)
        return client

    # -- scenarios ------------------------------------------------------------------------------------------
    async def test_01_open_fragment_opens_exactly_three_widgets_for_a_registered_id_only_and_a_hostile_name_stays_text(self):
        hostile = '<img src=x onerror=window.__pwn=1> "q"'
        _root, alpha = self.named_project('alpha', hostile)
        _root_b, beta = self.named_project('beta', 'beta', on=False)
        self.start_hub()
        # crafted fragments: nothing opens, nothing is thrown
        for crafted in (alpha.upper(), str(uuid.uuid4()), '<img src=x>', alpha + 'x', alpha + '%0a', f'{alpha}&open={beta}'):
            page = await self.page()
            await self.open_board(page, f'#open={crafted}')
            await asyncio.sleep(0.6)
            self.assertEqual(await page.eval("[...document.querySelectorAll('.board-widget[data-terminal*=\":\"]')].map(e => e.dataset.terminal)"), [], crafted)
            self.assertFalse([k for k in await self.stored_layout(page) if ':' in k], crafted)
            await self.clean(page, f'crafted {crafted}')
            await page.close()
            self.chrome.pages.remove(page)
        page = await self.page()
        await self.open_board(page, f'#open={alpha}', widgets=3)
        cards = {i: c for i, c in (await self.cards(page)).items() if ':' in i}
        self.assertEqual(sorted(cards), sorted(f'{alpha}:{pane}' for pane in PANES))
        self.assertEqual({c['name'] for c in cards.values()}, {f'{hostile} · {pane}' for pane in PANES})
        self.assertEqual([i for i, c in cards.items() if c['focused']], [f'{alpha}:manager'])
        self.assertEqual(await page.eval("document.activeElement.closest('.board-widget') && document.activeElement.closest('.board-widget').dataset.terminal"),
                         f'{alpha}:manager', 'the keyboard is in the manager widget')
        self.assertEqual(await page.eval("location.hash + '|' + location.pathname"), '|/board', 'the fragment is used up')
        stored = await self.stored_layout(page)
        self.assertEqual(sorted(k for k in stored if ':' in k), sorted(cards))
        self.assertTrue(all(stored[k]['visible'] for k in cards))
        self.assertFalse([k for k in stored if k.startswith(beta)], 'only the asked project')
        await self.wait_running(page, cards)
        self.assertEqual(await page.eval('window.__pwn'), None)
        self.assertEqual(await page.eval("document.querySelectorAll('img').length"), 0, 'a project name is text in widget, panel and aria')
        group = await page.eval("""[...document.querySelectorAll('#board-projects > li')].map(li => ({id: li.dataset.project,
          name: li.querySelector('.panel-name').textContent, state: li.querySelector('.panel-state').textContent,
          adds: [...li.querySelectorAll('[data-add]')].map(b => b.textContent + '|' + b.getAttribute('aria-label'))}))""")
        self.assertEqual([g['id'] for g in group], [alpha, beta])
        self.assertEqual(group[0]['name'], hostile)
        self.assertEqual([g['state'] for g in group], ['켜짐', '꺼짐'])
        self.assertEqual([a.split('|')[0] for a in group[0]['adds']], list(PANES))
        # this browser's layout survives a reload; the Hub knows nothing of it
        await page.reload()
        await page.wait_for(f"document.querySelectorAll('{PANE_WIDGETS}').length === 3", 15)
        # Their sockets are attached before the registration goes: a handshake still in flight when it goes is answered
        # 404 (the pane is no longer registered), which Chrome logs as a console error; that race is not this case.
        await page.wait_for(f"[...document.querySelectorAll('{PANE_WIDGETS}')].every(e => {{ const t = "
                            "e.querySelector('.widget-status').textContent; return t.startsWith('실행 중') && "
                            "!t.includes('연결 중') && !t.includes('연결 없음'); })", 30, 'pane sockets attached')
        # the registration disappears: the stored entries of that project are dropped and nothing is thrown
        self.entries = [e for e in self.entries if e['project_id'] != alpha]
        self.box.register(*self.entries)
        await page.reload()
        await page.wait_for("document.querySelectorAll('#board-projects > li').length === 1", 15)
        await asyncio.sleep(0.5)
        self.assertEqual(await page.eval(f"document.querySelectorAll('{PANE_WIDGETS}').length"), 0)
        await self.clean(page, 'open fragment')

    async def test_02_ctrl_d_double_press_only_in_manager_and_worker_other_input_and_focus_cancel_host_is_plain(self):
        _root, alpha = self.named_project('alpha', 'alpha')
        self.start_hub()
        page = await self.page()
        await self.open_board(page, f'#open={alpha}', widgets=3)
        mgr, wrk, hst = (f'{alpha}:{pane}' for pane in PANES)
        await self.wait_running(page, (mgr, wrk, hst))
        # worker: Ctrl-d then another key: nothing but the key goes
        await self.focus_term(page, wrk)
        await self.ctrl_d(page)
        self.assertEqual(self.binary_sent(page, wrk), [], 'the first Ctrl-d is held')
        self.assertEqual((await self.cards(page))[wrk]['note'], NOTICE)
        await page.type_text('a')
        await asyncio.sleep(0.25)
        self.assertEqual(self.binary_sent(page, wrk), [b'a'])
        self.assertEqual((await self.cards(page))[wrk]['note'], '', 'the sentence ends with the cancel')
        # after the cancel a Ctrl-d is a first again, and the 2 s window really ends
        await self.ctrl_d(page)
        await asyncio.sleep(2.4)
        self.assertEqual((await self.cards(page))[wrk]['note'], '', 'window over: the sentence is gone')
        await self.ctrl_d(page)
        self.assertEqual(self.binary_sent(page, wrk), [b'a'], 'late: not a confirmation')
        self.assertEqual((await self.cards(page))[wrk]['note'], NOTICE)
        # a paste cancels and goes
        await self.paste(page, wrk, 'zz')
        self.assertEqual(self.binary_sent(page, wrk), [b'a', b'zz'])
        self.assertEqual((await self.cards(page))[wrk]['note'], '')
        # moving the focus to another widget drops it
        await self.ctrl_d(page)
        self.assertEqual((await self.cards(page))[wrk]['note'], NOTICE)
        await self.focus_term(page, mgr)
        await asyncio.sleep(0.25)
        self.assertEqual((await self.cards(page))[wrk]['note'], '', 'focus moved: the held Ctrl-d is dropped')
        await self.focus_term(page, wrk)
        await self.ctrl_d(page)
        self.assertEqual(self.binary_sent(page, wrk), [b'a', b'zz'], 'so this one is a first again')
        self.assertNotIn(b'\x04', self.binary_sent(page, wrk))
        # the manager: two Ctrl-d inside the window deliver exactly one
        await self.focus_term(page, mgr)
        await self.ctrl_d(page)
        self.assertEqual(self.binary_sent(page, mgr), [])
        await self.ctrl_d(page)
        self.assertEqual(self.binary_sent(page, mgr), [b'\x04'])
        # the host: Ctrl-d goes at once, as typed, and is never announced (the shell exits on it: the widget then offers 재시작)
        await self.focus_term(page, hst)
        await self.ctrl_d(page)
        self.assertEqual(self.binary_sent(page, hst), [b'\x04'], 'a host widget holds nothing')
        self.assertNotEqual((await self.cards(page))[hst]['note'], NOTICE)
        self.assertEqual(await page.eval("document.querySelectorAll('.board-widget img').length"), 0)
        await self.clean(page, 'ctrl-d')

    async def test_03_buttons_follow_actions_takeover_kill_and_restart_use_the_real_api_and_reset_clears_exactly_once(self):
        _root, alpha = self.named_project('alpha', 'alpha')
        self.start_hub()
        page = await self.page()
        await self.open_board(page, f'#open={alpha}', widgets=3)
        mgr, wrk, hst = (f'{alpha}:{pane}' for pane in PANES)
        await self.wait_running(page, (mgr, wrk, hst))
        cards = await self.cards(page)
        self.assertEqual(sorted(cards[mgr]['buttons']), ['restart'], 'a manager widget has no host button')
        self.assertEqual(sorted(cards[wrk]['buttons']), ['restart'])
        self.assertEqual(sorted(cards[hst]['buttons']), sorted(['takeover_request', 'takeover_confirm', 'handoff', 'stop', 'kill', 'restart']))
        self.assertEqual(cards[mgr]['buttons']['restart'], False)
        self.assertEqual(self.host_owner(alpha), 'user', 'a fresh host shell is owned by the user')
        self.assertTrue(cards[hst]['buttons']['handoff'])
        self.assertFalse(cards[hst]['buttons']['takeover_request'], 'the user already owns it')
        self.assertFalse(cards[hst]['buttons']['takeover_confirm'])
        self.assertTrue(cards[hst]['buttons']['kill'])
        self.assertFalse(cards[hst]['buttons']['stop'], 'no command, no stop')
        self.assertFalse(cards[hst]['buttons']['restart'], 'alive: nothing to restart')
        status, reply = await self.api('GET', '/api/board', csrf=False)
        listed = {v['id']: v for p in reply['projects'] for v in p['panes']}
        self.assertEqual(sorted(a for a, on in cards[hst]['buttons'].items() if on), sorted(listed[hst]['actions']), 'buttons == the Hub\'s actions')
        # 넘기기 through the real route (the id's colon is %3A in the path); the answer, whichever it is, lands in this widget only
        await page.eval(f"document.querySelector('.board-widget[data-terminal=\"{hst}\"] [data-action=handoff]').click()")
        await page.wait_for(f"document.querySelector('.board-widget[data-terminal=\"{hst}\"] .widget-note').textContent !== ''", 20)
        cards = await self.cards(page)
        posts = [r['url'] for r in page.requests if r['method'] == 'POST' and '/api/board/panes/' in r['url']]
        self.assertEqual(posts, [f'{self.base_url}/api/board/panes/{alpha}%3Ahost/handoff'])
        self.assertTrue(re.search('[가-힣]', cards[hst]['note']), cards[hst]['note'])
        self.assertEqual((cards[mgr]['note'], cards[wrk]['note']), ('', ''))
        # 강제 종료: the dialog first, cancel sends nothing, confirm sends one request
        kill = f"document.querySelector('.board-widget[data-terminal=\"{hst}\"] [data-action=kill]').click()"
        before = len([r for r in page.requests if r['url'].endswith('/kill')])
        await page.eval(kill)
        await page.wait_for("document.getElementById('board-confirm').open", 5)
        self.assertIn('host terminal과 그 안의 process를 바로 끝냅니다', await page.eval("document.getElementById('board-confirm-text').textContent"))
        await page.eval("document.getElementById('board-confirm-cancel').click()")
        await asyncio.sleep(0.4)
        self.assertEqual(len([r for r in page.requests if r['url'].endswith('/kill')]), before, 'cancel: nothing was sent')
        await page.eval(kill)
        await page.wait_for("document.getElementById('board-confirm').open", 5)
        await page.eval("document.getElementById('board-confirm-ok').click()")
        await page.wait_for(f"document.querySelector('.board-widget[data-terminal=\"{hst}\"] .widget-status').textContent.startsWith('종료됨')", 20)
        kills = [r for r in page.requests if r['url'].endswith('/kill')]
        self.assertEqual(len(kills), before + 1)
        self.assertEqual(json.loads(kills[-1]['body']), {'confirm': True})
        cards = await self.cards(page)
        self.assertTrue(cards[hst]['buttons']['restart'], 'an exited host offers 재시작')
        self.assertFalse(cards[hst]['buttons']['kill'])
        # 재시작: the Hub's reset reaches the widget and the terminal is cleared exactly once for it
        await page.eval("window.__resets = 0; const orig = Terminal.prototype.reset; Terminal.prototype.reset = function () { window.__resets += 1; return orig.apply(this, arguments); };")
        hub_resets = len(self.json_recv(page, hst, 'reset'))
        await page.eval(f"document.querySelector('.board-widget[data-terminal=\"{hst}\"] [data-action=restart]').click()")
        await page.wait_for(f"document.querySelector('.board-widget[data-terminal=\"{hst}\"] .widget-status').textContent.startsWith('실행 중')", 30)
        await asyncio.sleep(1.0)
        sent_by_hub = len(self.json_recv(page, hst, 'reset')) - hub_resets
        self.assertEqual(await page.eval('window.__resets'), sent_by_hub, 'one terminal clear per reset message')
        self.assertEqual(sent_by_hub, 1, 'a pane restart is announced by exactly one reset')
        await self.clean(page, 'buttons', refused_api_calls=True)

    async def test_04_cover_states_off_too_old_unreachable_and_recovery_when_the_backend_returns(self):
        from workbench.hub.board.panes import MESSAGES, REFUSED
        beta_root, beta = self.named_project('beta', 'beta <b>off</b>', on=False)
        _r, old, _log = self.fixture('old', replies_json={'share_attach': {'ok': False, 'reason': 'unsupported_type'}})
        _r2, bad, _log2 = self.fixture('bad', replies_json={'share_attach': {'ok': False, 'reason': 'not_attached'}})
        self.start_hub()
        pages = {}
        for project_id in (beta, old, bad):  # one browser context per project: three widgets each, none waiting for another
            pages[project_id] = await self.page()
            await self.open_board(pages[project_id], f'#open={project_id}', widgets=3)
            await pages[project_id].wait_for(f"[...document.querySelectorAll('{PANE_WIDGETS}')].every(e => !e.querySelector('.cover-link').hidden)", 60)
        cards = {}
        for project_id, tab in pages.items():
            cards.update({i: c for i, c in (await self.cards(tab)).items() if ':' in i})
        for pane in PANES:
            self.assertEqual(cards[f'{beta}:{pane}']['coverText'], MESSAGES['off'])
            self.assertEqual(cards[f'{old}:{pane}']['coverText'], MESSAGES['too_old'])
            self.assertIn('연결하지 못했습니다', cards[f'{bad}:{pane}']['coverText'])
            for project_id in (beta, old, bad):
                self.assertEqual(cards[f'{project_id}:{pane}']['link'], f'/projects/{project_id}')
        page = pages[beta]
        self.assertEqual(await page.eval("document.querySelectorAll('.board-widget b').length"), 0, 'a name is text')
        self.assertEqual(sorted(cards[f'{beta}:host']['buttons']) and [a for a, on in cards[f'{beta}:host']['buttons'].items() if on], [], 'a project that is off offers no action')
        # typing into a pane the Hub cannot reach is refused with the Hub's own sentence, in that widget only
        old_page = pages[old]
        await self.focus_term(old_page, f'{old}:manager')
        await old_page.type_text('x')
        await old_page.wait_for(f"document.querySelector('.board-widget[data-terminal=\"{old}:manager\"] .widget-note').textContent !== ''", 10)
        cards = {i: c for i, c in (await self.cards(old_page)).items() if ':' in i}
        self.assertEqual(cards[f'{old}:manager']['note'], REFUSED['pane_unavailable'])
        self.assertEqual(cards[f'{old}:manager']['noteKind'], 'error')
        self.assertEqual([i for i, c in cards.items() if ':' in i and c['note'] != '' and i != f'{old}:manager'], [])
        # the backend returns: the covers go and the panes run, without a reload
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, self.box.power_on, beta_root, beta)
        await self.wait_running(page, [f'{beta}:{pane}' for pane in PANES], 90)
        cards = await self.cards(page)
        for pane in PANES:
            self.assertTrue(cards[f'{beta}:{pane}']['coverHidden'], pane)
        self.assertFalse((await self.cards(old_page))[f'{old}:manager']['coverHidden'], 'the other projects are unaffected')
        for project_id, tab in pages.items():
            await self.clean(tab, f'covers {project_id}', refused_api_calls=True)

    async def test_05_with_a_tui_attached_the_widget_sends_no_resize_says_so_and_draws_letterbox_or_scroll(self):
        root, alpha = self.named_project('alpha', 'alpha')
        self.start_hub()
        page = await self.page()
        await self.open_board(page, f'#open={alpha}', widgets=3)
        mgr, wrk, hst = (f'{alpha}:{pane}' for pane in PANES)
        await self.wait_running(page, (mgr, wrk, hst))
        own = self.json_sent(page, wrk, 'hello')[-1]['size']
        loop = asyncio.get_running_loop()
        resizes = lambda: sum(len(self.json_sent(page, i, 'resize')) for i in (mgr, wrk, hst))
        await asyncio.sleep(2.5)  # the widgets settle: their first measurement may still be flushed after the attach
        base = resizes()
        for tui_size in ((own[0] + 12, own[1] + 40), (6, 20)):
            tui = await loop.run_in_executor(None, self.tui_client, root, tui_size)
            try:
                await page.wait_for(f"[...document.querySelectorAll('.widget-size')].every(e => e.textContent === 'TUI가 크기를 정함')", 20)
                await self.focus_term(page, wrk)
                await page.type_text('q')
                await asyncio.sleep(1.2)
                server = self.json_recv(page, wrk, 'size')
                self.assertTrue(server, 'the Hub reports the pane size')
                rows, cols = server[-1]['rows'], server[-1]['cols']
                cards = await self.cards(page)
                bigger = rows > own[0] or cols > own[1]
                expect = 'fit-scroll' if bigger else 'fit-letterbox' if (rows < own[0] or cols < own[1]) else ''
                got = [c for c in ('fit-scroll', 'fit-letterbox') if c in cards[wrk]['classes'].split()]
                self.assertEqual(got, [expect] if expect else [], f'server {rows}x{cols} in a widget of {own}')
                if bigger:
                    self.assertGreater(max(cards[wrk]['scroll']), 0, 'a bigger terminal scrolls inside the widget')
                self.assertEqual(resizes(), base, f'no resize frame while the TUI owns the size ({tui_size}) {[(i[-6:], self.json_sent(page, i, "resize"), self.json_sent(page, i, "hello")) for i in (mgr, wrk, hst)]} own={own} server={(rows, cols)}')
            finally:
                await loop.run_in_executor(None, tui.close)
            await page.wait_for("[...document.querySelectorAll('.widget-size')].every(e => e.textContent === '')", 20)
        self.assertEqual(resizes(), base, 'nor when the TUI leaves')
        await self.clean(page, 'size')

    async def test_06_narrow_375_one_widget_at_a_time_no_horizontal_overflow_and_buttons_reachable(self):
        _root, alpha = self.named_project('alpha', 'alpha with a rather long project name for a narrow screen')
        self.start_hub()
        page = await self.page((375, 900))
        await self.open_board(page, f'#open={alpha}', widgets=1)
        mgr, wrk, hst = (f'{alpha}:{pane}' for pane in PANES)
        await self.wait_running(page, [mgr])
        self.assertEqual((await self.cards(page))[mgr]['focused'], True)
        await page.eval("document.getElementById('board-panel-toggle').click()")
        await page.wait_for("!document.getElementById('board-panel').hidden", 5)
        rows = await page.eval("[...document.querySelectorAll('#board-projects .pane-row')].map(r => [r.dataset.pane, r.querySelector('button').textContent])")
        self.assertEqual(sorted(r[0] for r in rows), sorted([mgr, wrk, hst]), 'the pane widgets of this browser are in the list')
        self.assertEqual([r[1] for r in rows if r[0] == mgr], ['보는 중'])
        await page.eval(f"document.querySelector('#board-projects .pane-row[data-pane=\"{hst}\"] button').click()")
        await page.wait_for(f"document.querySelectorAll('.board-widget').length === 1 && !!document.querySelector('.board-widget[data-terminal=\"{hst}\"]')", 10)
        await self.wait_running(page, [hst])
        await asyncio.sleep(0.5)
        metrics = await page.eval("""(() => { const e = document.querySelector('.board-widget'); const r0 = e.getBoundingClientRect();
          return {sw: document.documentElement.scrollWidth, w: innerWidth, widget: {left: r0.left, right: r0.right},
            buttons: [...e.querySelectorAll('.pane-btn')].map(b => { const r = b.getBoundingClientRect(); return [b.dataset.action, r.left, r.right, r.width]; }),
            title: e.querySelector('.widget-name').getBoundingClientRect().right}; })()""")
        self.assertLessEqual(metrics['sw'], 375, 'no horizontal page scroll')
        self.assertGreaterEqual(metrics['widget']['left'], -1)
        self.assertLessEqual(metrics['widget']['right'], 376)
        for action, left, right, width in metrics['buttons']:
            self.assertTrue(left >= -1 and right <= 376 and width > 20, f'{action} is inside the screen: {left}..{right}')
        self.assertLessEqual(metrics['title'], 376)
        await self.clean(page, 'narrow')

    async def test_07_back_navigation_hides_pane_widgets_until_checked_and_korean_ime_reaches_the_pane_once_in_order(self):
        _root, alpha = self.named_project('alpha', 'alpha')
        self.start_hub()
        page = await self.page()
        await self.open_board(page, f'#open={alpha}', widgets=3)
        mgr, wrk, hst = (f'{alpha}:{pane}' for pane in PANES)
        await self.wait_running(page, (mgr, wrk, hst))
        # IME in a pane widget (xterm's helper textarea must not be clamped): composition steps like the D2 scenario
        jamo = {'안': ['ㅇ', '아', '안'], '녕': ['ㄴ', '녀', '녕'], '하': ['ㅎ', '하'], '세': ['ㅅ', '세'], '요': ['ㅇ', '요']}
        await self.focus_term(page, wrk)
        await page.type_text('echo ')
        for syllable in '안녕하세요':
            for step in jamo[syllable]:
                await page.send('Input.imeSetComposition', text=step, selectionStart=len(step), selectionEnd=len(step))
                await asyncio.sleep(0.05)
            await page.send('Input.insertText', text=syllable)
            await asyncio.sleep(0.08)
        await page.type_text('\r')
        await asyncio.sleep(1.0)
        self.assertEqual(b''.join(self.binary_sent(page, wrk)).decode('utf-8', 'replace'), 'echo 안녕하세요\r',
                         'the pane received the Korean text once, in order')
        # leave and come back with Back: the page is hidden while the session is checked, then the pane widgets are back
        await page.goto(f'{self.base_url}/dashboard')
        await page.wait_for("document.readyState === 'complete'", 10)
        await page.eval('history.back()')
        await page.wait_for(f"location.pathname === '/board' && document.querySelectorAll('{PANE_WIDGETS}').length === 3", 20)
        await page.wait_for("!document.documentElement.classList.contains('wb-checking')", 10)
        samples = d2.BoardWorkspaceChromeTests.since_restore(await page.eval('window.__samples'))
        self.assertTrue(samples)
        for _t, cls, visibility, path in samples:
            if cls and 'wb-checking' in cls:
                self.assertEqual(visibility, 'hidden', f'{path}: hidden while checking')
        await self.wait_running(page, (mgr, wrk, hst))
        await self.clean(page, 'back')

    async def test_08_open_question_an_unreadable_registry_answers_an_empty_projects_list_and_must_not_wipe_the_stored_pane_widgets(self):
        _root, alpha = self.named_project('alpha', 'alpha')
        self.start_hub()
        page = await self.page()
        await self.open_board(page, f'#open={alpha}', widgets=3)
        await self.wait_running(page, [f'{alpha}:{pane}' for pane in PANES])
        wanted = sorted(k for k in await self.stored_layout(page) if ':' in k)
        self.assertEqual(len(wanted), 3)
        registry = self.box.hub_state / 'registry.json'
        good = registry.read_text()
        try:
            registry.write_text('{ not json')
            status, reply = await self.api('GET', '/api/board', csrf=False)
            self.assertEqual(status, 200, reply)
            self.assertIsNone(reply['projects'], 'precondition: the Hub answers null (+ projects_error) for an unreadable registry')
            self.assertEqual(reply['projects_error'], 'registry_unreadable')
            await page.reload()
            await page.wait_for("!!document.getElementById('board-reset-layout')", 10)
            await asyncio.sleep(0.8)
            await page.eval("document.getElementById('board-reset-layout').click()")  # any save of this browser's layout
            await asyncio.sleep(0.3)
        finally:
            registry.write_text(good)
        after = sorted(k for k in await self.stored_layout(page) if ':' in k)
        self.assertEqual(after, wanted, 'one unreadable-registry answer must not erase the stored pane widgets')

    async def test_09_many_pane_widgets_in_one_page_connect_without_refused_handshakes(self):
        """Nine pane widgets plus the Board's own: the page opens at most four sockets at a time, so the Hub's per-session
        limit on connections that have not said hello yet (8, SPEC s4) must never answer 429 to a page that obeys it."""
        ids = []
        for number in range(3):
            _r, project_id, _log = self.fixture(f'old{number}', replies_json={'share_attach': {'ok': False, 'reason': 'unsupported_type'}})
            ids.append(project_id)
        self.start_hub()
        page = await self.page((1400, 4200))
        await self.open_board(page)
        await asyncio.sleep(1.0)  # the Board's own sockets are attached: a quiet start
        layout = {'v': 1, 'widgets': {}}
        for index, project_id in enumerate(ids):
            for offset, pane in enumerate(PANES):
                layout['widgets'][f'{project_id}:{pane}'] = {'x': offset * 4, 'y': 20 + index * 10, 'w': 4, 'h': 10, 'visible': True}
        await page.eval(f"localStorage.setItem('wb.board.layout', {json.dumps(json.dumps(layout))})")
        page.errors.clear()
        await page.reload()
        await page.wait_for(f"document.querySelectorAll('{PANE_WIDGETS}').length === 9", 20)
        await page.wait_for(f"[...document.querySelectorAll('{PANE_WIDGETS}')].every(e => !e.querySelector('.cover-link').hidden)", 60)
        await asyncio.sleep(1.0)
        self.assertEqual([e for e in page.errors if '429' in e], [], 'no handshake was refused')
        await self.clean(page, 'many widgets')


if __name__ == '__main__':
    unittest.main()
