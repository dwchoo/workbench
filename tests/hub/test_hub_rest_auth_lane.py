"""WBX-B1 verifier finding: API key checks never wait behind operations, and never starve them.

Seam S2 (``support/rest_hub.py`` real key store, ``hub.sqlite3`` and inbox + ``support/rest_client.py``), and the
real :class:`workbench.hub.rest.InternalListener` for the system key. Expected values: web-board-ux SPEC "외부 요청
API" concurrency (one key has at most 4 calls answered at once, the rest wait, ``busy`` 503 only after the bounded
wait; other keys are not held up): a key's authentication decision (401, 404 ``not_found``, 405) is not a call of
another key's slots or of the operation workers, and a stream of refused keys does not queue in front of an
authenticated key's operation. Run with ``discover -s tests/hub -p 'test_hub_rest*.py'``.
"""
from __future__ import annotations

import base64
from pathlib import Path
import secrets
import sys
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from support.rest_client import RestClient  # noqa: E402
from support.rest_hub import RestHub  # noqa: E402
from workbench.hub import rest  # noqa: E402

DECISION_BOUND = 1.0  # seconds for an authentication decision while every operation worker is held


def wrong_secret(key: str) -> str:
    """The same well-formed key id with another secret: the store looks the row up and refuses it."""
    return key[:15] + base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b'=').decode('ascii')


class SaturatedCase(unittest.TestCase):
    """Two keys each hold their 4 slots with operations that do not finish until ``gate`` is set: all 8 operation
    workers are busy."""

    def setUp(self):
        self.hub = RestHub(self)
        self.gate = threading.Event()
        self.addCleanup(self.gate.set)
        entered = threading.Semaphore(0)
        original = self.hub.inbox.list_requests

        def held(*args, **kwargs):
            entered.release()
            self.gate.wait(30)
            return original(*args, **kwargs)
        patcher = mock.patch.object(self.hub.inbox, 'list_requests', side_effect=held)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.threads: list = []
        self.addCleanup(self._join)
        self.replies: list = []
        for name in ('hold-a', 'hold-b'):
            key = self.hub.key(name)
            for _ in range(4):
                self.background(lambda key=key: self.replies.append(self.hub.rest(key).get('/requests')))
        for _ in range(8):
            self.assertTrue(entered.acquire(timeout=10), 'the holding operations did not start')

    def background(self, function) -> threading.Thread:
        thread = threading.Thread(target=function, daemon=True)
        thread.start()
        self.threads.append(thread)
        return thread

    def _join(self):
        self.gate.set()
        for thread in self.threads:
            thread.join(30)

    def timed(self, client: RestClient, method: str, path: str):
        started = time.monotonic()
        try:
            reply = client.raw(method, '/api/v1' + path)
        except TimeoutError:
            self.fail(f'{method} {path}: no answer within {client.timeout} s while the operations are held')
        return reply, time.monotonic() - started


class SaturatedOperationsTests(SaturatedCase):
    def test_a_third_key_gets_its_authentication_decision_promptly(self):
        third = self.hub.key('third')
        cases = [(third, 'GET', '/nope', 404, 'not_found'),
                 (third, 'DELETE', '/projects', 405, 'invalid_input'),
                 (wrong_secret(third), 'GET', '/projects', 401, 'unauthorized'),
                 ('wbk_garbage', 'GET', '/projects', 401, 'unauthorized')]
        for key, method, path, status, code in cases:
            with self.subTest(method=method, path=path, status=status):
                reply, elapsed = self.timed(self.hub.rest(key, timeout=5), method, path)
                self.assertEqual((reply.status, reply.json['error']['code']), (status, code), reply.body)
                self.assertLess(elapsed, DECISION_BOUND)
        self.gate.set()
        self._join()
        self.assertEqual(sorted(reply.status for reply in self.replies), [200] * 8)

    def test_a_third_keys_operation_is_authenticated_at_once_and_answers_when_a_worker_frees(self):
        third = self.hub.key('third')
        box: dict = {}
        self.background(lambda: box.setdefault('reply', self.hub.rest(third).get('/requests')))
        deadline = time.monotonic() + DECISION_BOUND
        used = None
        while used is None and time.monotonic() < deadline:
            self.hub.keys.flush()  # the last use is marked by the key check itself (SPEC: written every 10 s)
            used = self.hub.key_row(third)[0]
            time.sleep(0.02)
        self.assertIsNotNone(used, 'the third key was not checked while the operations were held')
        self.assertNotIn('reply', box)  # its operation still waits for a worker (no busy refusal, no error)
        self.gate.set()
        self._join()
        self.assertEqual(box['reply'].status, 200, box['reply'].body)
        self.assertEqual(sorted(reply.status for reply in self.replies), [200] * 8)

    def test_the_internal_listener_checks_the_system_key_promptly(self):
        listener = rest.InternalListener(self.hub.keys, self.hub.api, clock=lambda: self.hub.now[0])
        self.hub.run(listener.start())
        self.addCleanup(lambda: (self.gate.set(), self.hub.run(listener.stop())))  # held work ends first
        system = self.hub.keys.rotate_system_key('a-000000000001', now=self.hub.now[0]).raw
        for key, status, code in ((system, 404, 'not_found'), (self.hub.key('person'), 401, 'unauthorized')):
            with self.subTest(status=status):
                reply, elapsed = self.timed(RestClient('127.0.0.1', listener.port, key, timeout=5), 'GET', '/nope')
                self.assertEqual((reply.status, reply.json['error']['code']), (status, code), reply.body)
                self.assertLess(elapsed, DECISION_BOUND)


class RefusedKeyFloodTests(unittest.TestCase):
    """``hub.sqlite3`` is one serialized connection; here each of its reads takes 30 ms (a slow disk). Many clients
    keep sending a wrong secret; a valid key's operation, once its key is checked, starts without queueing behind
    those refused checks."""

    OPERATION_BOUND = 0.3  # seconds from the valid key's check to its operation starting

    def test_refused_key_checks_do_not_delay_an_authenticated_operation(self):
        hub = RestHub(self)
        valid = hub.key('valid')
        bad = wrong_secret(hub.key('target'))
        valid_id = valid[4:14]
        db_lock = threading.Lock()
        original_query = hub.db.query

        def slow_query(*args, **kwargs):
            with db_lock:
                time.sleep(0.03)
                return original_query(*args, **kwargs)
        checked: list = []
        original_verify = hub.keys.verify

        def verify(raw, *args, **kwargs):
            principal = original_verify(raw, *args, **kwargs)
            if principal.key_id == valid_id:
                checked.append(time.monotonic())
            return principal
        started: list = []
        original_list = hub.inbox.list_requests

        def list_requests(*args, **kwargs):
            started.append(time.monotonic())
            return original_list(*args, **kwargs)
        stop = threading.Event()
        refused: list = []

        def flood():
            client = hub.rest(bad)
            while not stop.is_set():
                refused.append(client.get('/projects').status)
        with mock.patch.object(hub.db, 'query', side_effect=slow_query), \
                mock.patch.object(hub.keys, 'verify', side_effect=verify), \
                mock.patch.object(hub.inbox, 'list_requests', side_effect=list_requests):
            threads = [threading.Thread(target=flood, daemon=True) for _ in range(24)]
            for thread in threads:
                thread.start()
            try:
                time.sleep(0.5)  # the refused checks are queued
                delays = []
                for _ in range(3):
                    del checked[:], started[:]
                    reply = hub.rest(valid).get('/requests')
                    self.assertEqual(reply.status, 200, reply.body)
                    self.assertEqual((len(checked), len(started)), (1, 1))
                    delays.append(started[0] - checked[0])
            finally:
                stop.set()
                for thread in threads:
                    thread.join(30)
        self.assertTrue(refused)
        self.assertEqual(set(refused), {401})
        self.assertLess(max(delays), self.OPERATION_BOUND, f'operation start delays after the key check: {delays}')


if __name__ == '__main__':
    unittest.main()
