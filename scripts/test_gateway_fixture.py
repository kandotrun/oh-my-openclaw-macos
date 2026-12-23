import http.client
import importlib.util
from pathlib import Path
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("gateway_fixture", Path(__file__).with_name("gateway-fixture.py"))
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)


class FixtureConcurrencyTests(unittest.TestCase):
    def client(self):
        client = fixture.Client.__new__(fixture.Client)
        client.lock = threading.RLock()
        client.seq = 0
        client.admitted = True
        client.stopped = set()
        client.finished = set()
        client.server = SimpleNamespace(messages={"session": []})
        return client

    def test_invalid_patch_keys_leave_sessions_unchanged(self):
        client = self.client()
        client.server.sessions = {"session": {"label": "original"}}
        frames = []
        client.send = frames.append
        for selector in ({}, {"key": "missing"}, {"key": []}, {"key": {}}):
            with self.subTest(selector=selector):
                client.dispatch({"type": "req", "id": "bad", "method": "sessions.patch",
                                 "params": {**selector, "label": "invalid"}})
                self.assertEqual(frames.pop()["error"]["code"], "INVALID_REQUEST")
                self.assertEqual(client.server.sessions, {"session": {"label": "original"}})
        client.dispatch({"type": "req", "id": "good", "method": "sessions.patch",
                         "params": {"key": "session", "label": "updated"}})
        self.assertTrue(frames.pop()["ok"])
        self.assertEqual(client.server.sessions["session"]["label"], "updated")

    def test_bad_title_does_not_create_a_session(self):
        client = self.client()
        client.server.sessions = {}
        frames = []
        client.send = frames.append
        for title in (None, 5, [], {}):
            with self.subTest(title=title):
                client.dispatch({"type": "req", "id": "bad", "method": "sessions.create",
                                 "params": {"titleSource": title}})
                reply = frames.pop()
                self.assertFalse(reply["ok"])
                self.assertEqual(reply["error"]["code"], "INVALID_REQUEST")
                self.assertEqual(client.server.sessions, {})
        client.dispatch({"type": "req", "id": "new", "method": "sessions.create"})
        self.assertEqual(frames.pop()["payload"]["session"]["displayName"], "New chat")
        self.assertEqual(len(client.server.sessions), 1)

    def test_chat_abort_rejects_invalid_params_without_mutating_state(self):
        client = self.client()
        frames = []
        client.send = frames.append
        invalid_cases = [
            {},
            {"sessionKey": "session"},
            {"runId": "", "sessionKey": "session"},
            {"runId": None, "sessionKey": "session"},
            {"runId": 5, "sessionKey": "session"},
            {"runId": [], "sessionKey": "session"},
            {"runId": {}, "sessionKey": "session"},
            {"runId": "run-1"},
            {"runId": "run-1", "sessionKey": ""},
            {"runId": "run-1", "sessionKey": None},
            {"runId": "run-1", "sessionKey": 5},
            {"runId": "run-1", "sessionKey": []},
        ]
        for params in invalid_cases:
            with self.subTest(params=params):
                frames.clear()
                client.dispatch({"type": "req", "id": "bad-abort", "method": "chat.abort", "params": params})
                self.assertEqual(len(frames), 1)
                self.assertFalse(frames[0]["ok"])
                self.assertEqual(frames[0]["error"]["code"], "INVALID_REQUEST")
                self.assertEqual(client.stopped, set())

    def test_malformed_params_allow_a_followup_request(self):
        client = self.client()
        frames = []
        client.send = frames.append
        for params in (None, [], "invalid", False):
            with self.subTest(params=params):
                frames.clear()
                client.dispatch({"type": "req", "id": "bad", "method": "chat.history", "params": params})
                self.assertEqual(frames[-1]["id"], "bad")
                self.assertEqual(frames[-1]["error"]["code"], "INVALID_REQUEST")
        client.dispatch({"type": "req", "id": "next", "method": "health"})
        self.assertEqual(frames[-1]["id"], "next")
        self.assertTrue(frames[-1]["ok"])

    def test_history_pages_reach_older_records_once_in_timeline_order(self):
        client = self.client()
        client.server.sessions = {"session": {"sessionId": "current"}}
        client.server.messages["session"] = [{"id": i} for i in range(5)]
        frames = []
        client.send = frames.append
        for offset, expected in [(0, [3, 4]), (2, [1, 2]), (4, [0]), (5, [])]:
            client.dispatch({"type": "req", "id": "page", "method": "chat.history",
                             "params": {"sessionKey": "session", "offset": offset, "limit": 2}})
            page = frames.pop()["payload"]
            self.assertEqual([row["id"] for row in page["messages"]], expected)
            self.assertEqual(page["hasMore"], offset < 4)
            self.assertEqual(page["nextOffset"], offset + len(expected))
            self.assertEqual(page["sessionId"], "current")
        self.assertEqual(len(client.server.messages["session"]), 5)

    def test_history_rejects_invalid_page_sizes_and_offsets(self):
        client = self.client()
        client.server.sessions = {"session": {"sessionId": "current"}}
        frames = []
        client.send = frames.append
        for invalid in [{"limit": 0}, {"offset": -1}, {"limit": True}, {"offset": "1"}]:
            client.dispatch({"type": "req", "id": "bad", "method": "chat.history",
                             "params": {"sessionKey": "session", **invalid}})
            self.assertEqual(frames.pop()["error"]["code"], "INVALID_REQUEST")

    def test_history_rejects_missing_unknown_and_non_string_session_keys(self):
        client = self.client()
        client.server.sessions = {"session": {"sessionId": "current"}}
        frames = []
        client.send = frames.append
        for selector in ({}, {"sessionKey": "missing"}, {"sessionKey": None},
                         {"sessionKey": 5}, {"sessionKey": []}, {"sessionKey": {}}):
            with self.subTest(selector=selector):
                client.dispatch({"type": "req", "id": "bad-history", "method": "chat.history",
                                 "params": selector})
                reply = frames.pop()
                self.assertFalse(reply["ok"])
                self.assertEqual(reply["error"]["code"], "INVALID_REQUEST")
        client.dispatch({"type": "req", "id": "good-history", "method": "chat.history",
                         "params": {"sessionKey": "session"}})
        reply = frames.pop()
        self.assertTrue(reply["ok"])
        self.assertEqual(reply["payload"]["sessionId"], "current")

    def test_abort_after_completion_does_not_emit_a_second_terminal_state(self):
        client = self.client()
        frames = []
        client.send = frames.append
        with patch.object(fixture.time, "sleep"):
            client.respond({"idempotencyKey": "done", "sessionKey": "session"})
        self.assertEqual(frames[-1]["payload"]["state"], "final")
        frames.clear()

        client.dispatch({"type": "req", "id": "late", "method": "chat.abort",
                         "params": {"sessionKey": "session", "runId": "done"}})

        self.assertEqual([frame["type"] for frame in frames], ["res"])
        self.assertFalse(frames[0]["payload"]["aborted"])
        self.assertNotIn("done", client.stopped)

    def test_retried_abort_emits_only_one_terminal_event(self):
        client = self.client()
        frames = []
        client.send = frames.append
        for request in ("first", "retry"):
            client.dispatch({"type": "req", "id": request, "method": "chat.abort",
                             "params": {"sessionKey": "session", "runId": "run"}})

        events = [frame["payload"]["state"] for frame in frames if frame["type"] == "event"]
        replies = [(frame["id"], frame["payload"]["aborted"]) for frame in frames if frame["type"] == "res"]
        self.assertEqual(events, ["aborted"])
        self.assertEqual(replies, [("first", True), ("retry", False)])

    def test_abort_during_last_pause_has_no_later_final_or_history(self):
        client = self.client()
        frames = []
        client.send = frames.append
        pauses = 0

        def paused(_):
            nonlocal pauses
            pauses += 1
            if pauses == 4:
                client.dispatch({"type": "req", "id": "stop", "method": "chat.abort", "params": {"runId": "run", "sessionKey": "session"}})

        with patch.object(fixture.time, "sleep", side_effect=paused):
            client.respond({"idempotencyKey": "run", "sessionKey": "session"})
        states = [frame["payload"].get("state") for frame in frames if frame.get("event") == "chat"]
        self.assertIn("aborted", states)
        self.assertNotIn("final", states)
        self.assertEqual(client.server.messages["session"], [])

    def test_sequence_assignment_and_delivery_share_the_same_lock(self):
        client = self.client()
        first_ready = threading.Event()
        second_delivered = threading.Event()
        frames = []

        def send(frame):
            if frame["seq"] == 1:
                first_ready.set()
                second_delivered.wait(timeout=0.2)
            frames.append(frame)
            if frame["seq"] == 2:
                second_delivered.set()

        client.send = send
        first = threading.Thread(target=client.emit, args=("first", {}))
        second = threading.Thread(target=client.emit, args=("second", {}))
        first.start()
        self.assertTrue(first_ready.wait(timeout=2))
        second.start()
        first.join(timeout=2)
        second.join(timeout=2)
        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual([frame["seq"] for frame in frames], [1, 2])

    def test_pairing_mode_rejects_connect_with_a_shell_safe_request_id(self):
        client = self.client()
        client.admitted = False
        client.timestamp = 1
        client.server.pairing = True
        frames = []
        client.send = frames.append
        client.dispatch({"type": "req", "id": "connect", "method": "connect", "params": {
            "minProtocol": 4, "maxProtocol": 4, "role": "operator", "scopes": ["operator.read"],
            "client": {"id": "gateway-client", "mode": "ui", "platform": "macos", "deviceFamily": "Mac"},
            "device": {"nonce": "fixture-challenge", "signedAt": 1, "id": "a" * 64}}})
        self.assertFalse(frames[0]["ok"])
        self.assertEqual(frames[0]["error"]["code"], "NOT_PAIRED")
        self.assertEqual(frames[0]["error"]["details"], {"code": "PAIRING_REQUIRED", "requestId": "req-fixture-1"})
        self.assertFalse(client.admitted)

    def connect(self, client, frames):
        client.admitted = False
        client.timestamp = 1
        client.server.pairing = False
        client.send = frames.append
        client.dispatch({"type": "req", "id": "connect", "method": "connect", "params": {
            "minProtocol": 4, "maxProtocol": 4, "role": "operator", "scopes": ["operator.read"],
            "client": {"id": "gateway-client", "mode": "ui", "platform": "macos", "deviceFamily": "Mac", "instanceId": "device-1"},
            "device": {"nonce": "fixture-challenge", "signedAt": 1, "id": "a" * 64}}})

    def test_hello_presence_names_this_connection_as_the_fixture_owner(self):
        client = self.client()
        frames = []
        self.connect(client, frames)
        hello = frames[0]["payload"]
        [row] = [row for row in hello["snapshot"]["presence"] if row["connectionId"] == hello["server"]["connId"]]
        self.assertEqual(row["instanceId"], "device-1")
        self.assertEqual(row["user"]["identity"], {"type": "profile", "id": "fixture-owner"})

    def test_chat_send_stamps_the_owner_on_the_user_record(self):
        client = self.client()
        client.server.sessions = {"session": {"sessionId": "current"}}
        client.send = [].append
        with patch.object(fixture.Client, "respond"):
            client.dispatch({"type": "req", "id": "send", "method": "chat.send", "params": {
                "sessionKey": "session", "message": "hi", "idempotencyKey": "run-1"}})
        [record] = client.server.messages["session"]
        self.assertEqual(record["__openclaw"]["id"], "run-1")
        # The client reconciles its local copy with the stored row through this key.
        self.assertEqual(record["__openclaw"]["idempotencyKey"], "run-1:user")
        self.assertEqual(record["__openclaw"]["senderIdentity"], {"type": "profile", "id": "fixture-owner"})

    def test_chat_send_rejects_invalid_params_before_acknowledging(self):
        client = self.client()
        client.server.sessions = {"session": {"sessionId": "current"}}
        frames = []
        client.send = frames.append
        invalid_cases = [
            {"idempotencyKey": "run-1", "message": "hi"},
            {"sessionKey": "missing", "idempotencyKey": "run-1", "message": "hi"},
            {"sessionKey": None, "idempotencyKey": "run-1", "message": "hi"},
            {"sessionKey": [], "idempotencyKey": "run-1", "message": "hi"},
            {"sessionKey": {}, "idempotencyKey": "run-1", "message": "hi"},
            {"sessionKey": "session", "message": "hi"},
            {"sessionKey": "session", "idempotencyKey": "", "message": "hi"},
            {"sessionKey": "session", "idempotencyKey": 5, "message": "hi"},
            {"sessionKey": "session", "idempotencyKey": [], "message": "hi"},
            {"sessionKey": "session", "idempotencyKey": "run-1"},
            {"sessionKey": "session", "idempotencyKey": "run-1", "message": None},
            {"sessionKey": "session", "idempotencyKey": "run-1", "message": 5},
            {"sessionKey": "session", "idempotencyKey": "run-1", "message": []},
        ]
        with patch.object(fixture.threading, "Thread") as thread_cls:
            for params in invalid_cases:
                with self.subTest(params=params):
                    frames.clear()
                    client.dispatch({"type": "req", "id": "bad-send", "method": "chat.send", "params": params})
                    self.assertEqual(len(frames), 1)
                    self.assertFalse(frames[0]["ok"])
                    self.assertEqual(frames[0]["error"]["code"], "INVALID_REQUEST")
                    self.assertEqual(client.server.messages, {"session": []})
                    thread_cls.assert_not_called()

    def test_chat_send_does_not_persist_message_when_ack_fails(self):
        client = self.client()
        client.server.sessions = {"session": {"sessionId": "current"}}

        def broken_send(_frame):
            raise OSError("socket closed")

        client.send = broken_send
        with patch.object(fixture.threading, "Thread") as thread_cls:
            with self.assertRaises(OSError):
                client.dispatch({"type": "req", "id": "send-err", "method": "chat.send",
                                 "params": {"sessionKey": "session", "idempotencyKey": "run-err", "message": "hello"}})
            self.assertEqual(client.server.messages, {"session": []})
            thread_cls.assert_not_called()

    def test_shared_mode_seeds_a_peer_message_in_the_main_thread(self):
        self.assertEqual(fixture.initial_messages(shared=False), {})
        [peer] = fixture.initial_messages(shared=True)["agent:fixture:main"]
        self.assertEqual(peer["role"], "user")
        self.assertEqual(peer["__openclaw"]["senderName"], "Peer Person")
        self.assertEqual(peer["__openclaw"]["senderIdentity"], {"type": "profile", "id": "fixture-peer"})

    def test_shared_mode_has_the_teammate_answer_once_my_run_settles(self):
        client = self.client()
        client.server.shared = True
        client.server.messages = {"agent:fixture:main": []}
        client.send = [].append
        with patch.object(fixture.time, "sleep"):
            client.respond({"idempotencyKey": "run-1", "sessionKey": "agent:fixture:main"})
        reply = client.server.messages["agent:fixture:main"][-1]
        self.assertEqual(reply["content"][0]["text"], "Thanks, I'll review it.")
        self.assertEqual(reply["__openclaw"]["senderIdentity"], {"type": "profile", "id": "fixture-peer"})

    def test_access_mode_sends_an_upgrade_without_the_service_token_to_a_login_page(self):
        self.assertIsNone(fixture.access_refusal({}, required=False))
        refusal = fixture.access_refusal({"cf-access-client-id": fixture.ACCESS_TOKEN["cf-access-client-id"]}, required=True)
        self.assertTrue(refusal.startswith(b"HTTP/1.1 302 "))
        self.assertIn(b"Location: https://fixture.cloudflareaccess.com/", refusal)
        self.assertIsNone(fixture.access_refusal(dict(fixture.ACCESS_TOKEN), required=True))

    def test_signin_mode_refuses_a_connect_that_no_person_stands_behind(self):
        # Access let a service token through, so the trusted-proxy Gateway finds no user to authenticate.
        client = self.client()
        client.server.signin = fixture.access_fixture.AccessFixture(61234)
        client.person = False
        frames = []
        self.connect(client, frames)
        self.assertFalse(frames[0]["ok"])
        self.assertEqual(frames[0]["error"]["code"], "INVALID_REQUEST")
        self.assertEqual(frames[0]["error"]["details"]["authReason"], "trusted_proxy_user_missing")
        self.assertFalse(client.admitted)

    def test_signin_mode_admits_the_person_and_answers_the_access_rpcs(self):
        client = self.client()
        client.server.signin = fixture.access_fixture.AccessFixture(61234)
        client.person = True
        frames = []
        self.connect(client, frames)
        self.assertEqual(frames[0]["payload"]["type"], "hello-ok")
        client.dispatch({"type": "req", "id": "audit", "method": "fixture.accessAudit", "params": {}})
        client.dispatch({"type": "req", "id": "expire", "method": "fixture.expireAccess", "params": {}})
        self.assertEqual(frames[1]["payload"], {"leaks": [], "cliRequests": 0})
        self.assertEqual(frames[2]["payload"], {"expired": 0})

    def test_the_access_rpcs_exist_only_in_signin_mode(self):
        client = self.client()
        frames = []
        client.send = frames.append
        for method in ("fixture.accessAudit", "fixture.expireAccess"):
            client.dispatch({"type": "req", "id": method, "method": method, "params": {}})
        self.assertEqual([frame["error"]["code"] for frame in frames], ["INVALID_REQUEST", "INVALID_REQUEST"])

    def test_signin_mode_answers_plain_requests_as_cloudflare_access_on_the_gateway_port(self):
        server = fixture.Server(("127.0.0.1", 0), fixture.Client)
        port = server.server_address[1]
        server.signin = fixture.access_fixture.AccessFixture(port)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        try:
            metadata = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            metadata.request("HEAD", "/", headers={"cf-access-metadata-request": "true"})
            answer = metadata.getresponse()
            self.assertEqual(answer.status, 200)
            self.assertEqual(answer.getheader("cf-access-metadata").count("."), 2)
            metadata.close()
            keys = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            keys.request("GET", "/cdn-cgi/access/certs")
            answer = keys.getresponse()
            self.assertEqual(answer.status, 200)
            self.assertIn("fixture-rfc7515", answer.read().decode())
            keys.close()
        finally:
            server.shutdown()
            server.server_close()

    def test_question_mode_holds_one_pending_question_in_the_main_thread(self):
        client = self.client()
        client.server.question = True
        frames = []
        client.send = frames.append
        client.dispatch({"type": "req", "id": "list", "method": "question.list", "params": {}})
        self.assertTrue(frames[0]["ok"])
        [record] = frames[0]["payload"]["questions"]
        self.assertEqual((record["status"], record["sessionKey"], record["agentId"]), ("pending", "agent:fixture:main", "fixture"))
        self.assertEqual(len(record["questions"]), 1)


if __name__ == "__main__":
    unittest.main()
