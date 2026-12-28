import json
import os
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from fin_bridge import Job, bind_listener
from fin_worker import Integration
from heavy_resources import Deferred, Gate
from test_worker import FakeBrowser
from worker import Request, Worker, configure_finance, parse_request


class ReusableBrowser(FakeBrowser):
    def __init__(self, path):
        super().__init__(path)
        self.starts = 0
        self.sent_requests = []
        self.supports_attachments = True

    def send(self, request, prepared, stop, progress):
        self.sent_requests.append(request)
        return super().send(request, prepared, stop, progress)

    def verify(self, stop):
        if self.session is None:
            super().verify(stop)
            self.starts += 1


def until(ready):
    stop = time.monotonic()+3
    while not ready():
        if time.monotonic()>stop:
            raise AssertionError("timed out")
        time.sleep(.025)


class FinanceWorkerTests(unittest.TestCase):
    def test_on_demand_restarts_after_cleanup_and_persists(self):
        from dataclasses import replace
        from fin_bridge import validate
        header = dict(v=1, op="warmup", enabled=False)
        validate(header)
        for kwargs in (dict(generic=True), dict(news=True)):
            with self.assertRaises(ValueError):
                validate(header, **kwargs)
        with self.assertRaises(ValueError):
            validate(dict(header, enabled=0))
        with tempfile.TemporaryDirectory() as tmp:
            browser = ReusableBrowser(Path(tmp))
            worker = Worker(browser, idle_seconds=None)
            try:
                until(lambda: worker.health()["browserWarm"])
                worker.set_warmup(False)
                until(lambda: browser.session is None)
            finally:
                worker.shutdown()
            worker = Worker(browser, idle_seconds=None)
            try:
                self.assertFalse(worker.health()["warmup"])
                req = replace(Request(uuid4(),uuid4(),None,None,None,"test"),source="stateless",delete_chat=True)
                self.assertEqual(worker.perform(req, "prepare")["status"], "prepared")
                self.assertIsNotNone(browser.session)
                browser.release.set()
                with patch.object(browser,"delete_chat",create=True) as delete, patch("worker.random.uniform", return_value=0):
                    self.assertEqual(worker.perform(req, "send")["status"], "completed")
                    until(lambda: browser.session is None)
                    delete.assert_called_once()
                self.assertEqual(browser.starts,2)
                worker.set_warmup(True)
                until(lambda: worker.health()["browserWarm"])
                self.assertEqual(browser.starts,3)
                worker.begin_maintenance()
                browser.reject_login = True
                self.assertEqual(worker.end_maintenance(verify=True,account_changed=False,abort=False)["status"],"loginRequired")
                self.assertEqual(worker.health()["status"],"loginRequired")
                worker.set_warmup(False)
                until(lambda: browser.session is None)
                worker.set_warmup(True)
                until(lambda: browser.session is not None)
                self.assertEqual(worker.health()["status"],"loginRequired")
            finally:
                worker.shutdown()

    def test_persistent_run_socket_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/"bridge.sock"
            with socket.socket(socket.AF_UNIX) as old:
                bind_listener(old, path, None)
                with socket.socket(socket.AF_UNIX) as other, self.assertRaises(FileExistsError):
                    bind_listener(other, path, None)
                with old.accept()[0]:
                    pass
            with socket.socket(socket.AF_UNIX) as new:
                bind_listener(new, path, None)
                with socket.socket(socket.AF_UNIX) as client:
                    client.connect(str(path))
                    with new.accept()[0]:
                        pass
            path.unlink()
            path.write_text("keep")
            with socket.socket(socket.AF_UNIX) as other, self.assertRaises(PermissionError):
                bind_listener(other, path, None)
            self.assertEqual(path.read_text(), "keep")

    def test_bad_bridge_configuration_does_not_close_warm_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            browser = ReusableBrowser(root)
            worker = Worker(browser, idle_seconds=None)
            try:
                until(lambda: worker.health().get("browserWarm"))
                session = browser.session
                with patch.dict(os.environ, {"TMPDIR": tmp, "FINBRIDGE_ENABLED": "true"}):
                    configure_finance(worker)
                self.assertIsNone(worker.integration)
                self.assertTrue(worker.health()["browserWarm"])
                self.assertIs(browser.session, session)
            finally:
                worker.shutdown()

    def test_idle_lease_backup_and_empty_chat_use_one_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lock = root/"heavy.lock"
            lock.touch()
            browser = ReusableBrowser(root)
            browser.release.set()
            gate = Gate(lock,test=True)
            worker = Worker(browser,idle_seconds=None,prepared_ttl=.2,heavy_gate=gate)
            try:
                until(lambda:worker.health().get("browserWarm"))
                session = browser.session
                request = Request(uuid4(),uuid4(),None,None,None,"sample",web_search=False)
                self.assertEqual(worker.perform(request,"prepare")["status"],"prepared")
                with self.assertRaises(Deferred):
                    with gate.phase("backup"):
                        self.fail("prepared operation holds heavy work admission")
                until(lambda:worker.health().get("browserWarm"))
                worker.last_activity -= 7200
                with gate.phase("backup"):
                    self.assertIs(browser.session,session)
                    time.sleep(.15)
                worker.marker = uuid4()
                with patch.dict(os.environ,{"TMPDIR":tmp,"FINBRIDGE_ENABLED":"false"}):
                    bridge = Integration(worker,parse_request)
                    original = {"v":1,"id":str(uuid4()),"generation":str(uuid4()),"kind":"vision",
                                "op":"submit","prompt":"Описание витрины","files":[]}
                    sent = []
                    for header in (original,dict(original,id=str(uuid4()),deepThink=False)):
                        job = Job(header,(b"synthetic attachment",),time.monotonic())
                        state,text = bridge.execute(job,lambda:True,lambda:sent.append(True))
                        self.assertEqual(state,"completed")
                        self.assertTrue(text)
                    self.assertEqual(sent,[True,True])
                    self.assertEqual(list(root.glob("llmchat-attachments-*")),[])
                    self.assertEqual(list(bridge.root.glob("attachments-*")),[])
                self.assertTrue(worker.health()["browserWarm"])
                self.assertIs(browser.session,session)
                self.assertEqual(browser.starts,1)
                self.assertEqual(browser.send_count,2)
                self.assertTrue(browser.sent_requests[0].deep_think)
                self.assertFalse(browser.sent_requests[1].deep_think)
                self.assertFalse(browser.sent_requests[0].web_search)
                self.assertEqual(browser.sent_requests[0].attachment_names,("p001.jpg",))
            finally:
                worker.shutdown()

    def test_finance_without_news_still_requires_swift_turn(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            permit = root/"permit"
            marker = uuid4()
            permit.write_text(str(marker))
            permit.chmod(0o600)
            lock = root/"heavy.lock"
            lock.touch()
            worker = Worker(ReusableBrowser(root), idle_seconds=None, heavy_gate=Gate(lock,test=True))
            self.addCleanup(worker.shutdown)
            until(lambda:worker.health().get("browserWarm"))
            worker.marker = marker
            env = {
                "TMPDIR":str(root), "FINBRIDGE_ENABLED":"true", "FINBRIDGE_NEWS_ENABLED":"false",
                "FINBRIDGE_NEWS_SOCKET":str(root/"news.sock"), "FINBRIDGE_TURNS":"true",
                "FINBRIDGE_UID":str(os.geteuid()+1), "FINBRIDGE_GID":str(os.getegid()),
                "FINBRIDGE_PRIVATE_MOUNT":str(root), "FINBRIDGE_PERMIT_FILE":str(permit),
                "FINBRIDGE_SOCKET":str(root/"finance.sock"),
            }
            with patch.dict(os.environ,env), patch.object(Path,"is_mount",return_value=True), \
                    patch("fin_worker.finance_attachment_root",return_value=root/"ram"), \
                    patch("fin_bridge.validate_path"):
                with patch.dict(os.environ,{"FINBRIDGE_TURNS":"false"}), self.assertRaises(ValueError):
                    Integration(worker,parse_request)
                bridge = Integration(worker,parse_request)
                try:
                    self.assertEqual(bridge.dispatcher.health()["status"],"ready")
                    self.assertIsNone(bridge.news_server)
                    self.assertTrue((root/"finance.sock").is_socket())
                    request = Request(uuid4(),uuid4(),None,None,None,"sample")
                    self.assertFalse(bridge.allows(request,"send",None))
                    ticket = bridge.turns.acquire("swift",str(request.id))
                    self.assertTrue(bridge.allows(request,"send",ticket.token))
                    self.assertIsNone(bridge.turns.acquire("finance",str(uuid4())))
                finally:
                    bridge.close()
                self.assertFalse((root/"finance.sock").exists())
                with patch.dict(os.environ, {"FINBRIDGE_NEWS_ENABLED": "true",
                                             "FINBRIDGE_AINEWS_UID": str(os.geteuid()+2),
                                             "FINBRIDGE_NEWS_GID": str(os.getegid())}):
                    bridge = Integration(worker, parse_request)
                    try:
                        self.assertTrue(bridge.coordinated())
                        self.assertFalse(bridge.news_coordinated())
                        self.assertEqual(bridge.dispatcher.health()["status"], "ready")
                        self.assertEqual(bridge.news_server.dispatcher.health()["status"], "unavailable")
                    finally:
                        bridge.close()

    def test_isolated_news_requests_and_competing_turns(self):
        from fin_bridge import Turns, validate
        job = dict(v=1,op="submit",id=str(uuid4()),generation=str(uuid4()),
                   kind="news",prompt="digest",files=[])
        validate(job,news=True)
        with self.assertRaises(ValueError):
            validate(job)
        with self.assertRaises(ValueError):
            validate(dict(job,kind="text"),news=True)
        with self.assertRaises(ValueError):
            validate(dict(job,deepThink=False),news=True)
        photo = dict(job,kind="vision",files=[{"bytes":1,"sha256":"0"*64}])
        validate(dict(photo,deepThink=False))
        with self.assertRaises(ValueError):
            validate(dict(photo,deepThink=0))
        turns = Turns(lambda: True)
        swift = turns.acquire("swift","1")
        self.assertIsNone(turns.acquire("news","2"))
        self.assertIsNone(turns.acquire("finance","3"))
        turns.release("swift","1",swift.token)
        news = turns.acquire("news","2")
        self.assertIsNone(turns.acquire("finance","3"))
        turns.release("news","2",news.token)
        self.assertTrue(turns.acquire("finance","3"))

    def test_fifo_reserves_position_at_submission_and_runs_without_polling(self):
        from fin_bridge import Dispatcher, Turns

        ready = threading.Event()
        turns = Turns(ready.is_set)
        seen = []
        health = lambda: {"status": "ready", "browserWarm": True, "supportsAttachments": True}

        def execute(job, allowed, mark_sent):
            self.assertTrue(allowed())
            mark_sent()
            seen.append(job.prompt)
            return "completed", job.prompt

        finance = Dispatcher(turns, health, execute, lambda: "binding", lambda: True)
        news = Dispatcher(turns, health, execute, lambda: "binding", lambda: True, source="news")
        for dispatcher in (finance, news):
            self.addCleanup(dispatcher.thread.join, 2)
            self.addCleanup(dispatcher.stop.set)

        def submit(dispatcher, prompt, kind):
            header = dict(v=1, op="submit", id=str(uuid4()), generation=dispatcher.generation,
                          kind=kind, prompt=prompt, files=[])
            result = dispatcher.handle(header, ())
            self.assertEqual(result["status"], "queued")
            return header

        first = submit(finance, "first", "text")
        second = submit(news, "second", "news")
        self.assertIsNone(turns.acquire("swift", "third"))
        ready.set()
        until(lambda: finance.jobs[first["id"]].state == "completed" and
              news.jobs[second["id"]].state == "completed")
        self.assertEqual(seen, ["first", "second"])
        self.assertTrue(turns.acquire("swift", "third"))
        self.assertEqual(finance.handle(first, ())["text"], "first")
        self.assertEqual(seen, ["first", "second"])

    def test_fifo_expiration_and_retry(self):
        from fin_bridge import Turns, SWIFT_LEASE

        now = [0]
        turns = Turns(lambda: True, clock=lambda: now[0])
        first = turns.acquire("finance", "first")
        self.assertIsNone(turns.acquire("swift", "second"))
        self.assertIsNone(turns.acquire("news", "third"))
        turns.defer("finance", "first", first.token)
        self.assertIsNone(turns.acquire("swift", "second"))
        self.assertEqual(turns.acquire("finance", "first"), first)
        turns.release("finance", "first", first.token)
        now[0] += SWIFT_LEASE - 1
        self.assertIsNone(turns.acquire("news", "third"))
        now[0] += 2
        self.assertIsNotNone(turns.acquire("news", "third"))

    def test_registered_clients_work_without_finbot_and_isolate_results(self):
        from fin_bridge import Client, validate

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            lock = root / "heavy.lock"
            lock.touch()
            browser = ReusableBrowser(root)
            browser.release.set()
            worker = Worker(browser, idle_seconds=None, heavy_gate=Gate(lock, test=True))
            try:
                until(lambda: worker.health().get("browserWarm"))
                worker.marker = uuid4()
                registrations = [dict(id=name, uid=os.geteuid()+index+1, gid=os.getegid() or 1,
                                      socket=str(root / (name + ".sock")), providers=["deepseek"])
                                 for index, name in enumerate(("alpha", "beta"))]
                env = {"TMPDIR": str(root), "FINBRIDGE_ENABLED": "false", "FINBRIDGE_TURNS": "true",
                       "AI_WEB_PRIVATE_MOUNT": str(root), "AI_WEB_CLIENTS": json.dumps(registrations)}
                with patch.dict(os.environ, env), patch.object(Path, "is_mount", return_value=True), \
                        patch("fin_worker.finance_attachment_root", return_value=root / "ram"), \
                        patch("fin_bridge.validate_path"):
                    bridge = Integration(worker, parse_request)
                    try:
                        self.assertIsNone(bridge.server)
                        self.assertEqual(len(bridge.client_servers), 2)
                        first, second = [server.dispatcher for server in bridge.client_servers]
                        for server in bridge.client_servers:
                            server.verify = lambda connection, uid=server.allowed_uid: uid
                        alpha = Client(root / "alpha.sock", os.geteuid(), verify=lambda _: os.geteuid())
                        beta = Client(root / "beta.sock", os.geteuid(), verify=lambda _: os.geteuid())
                        self.assertEqual(alpha.request("health")["generation"], first.generation)
                        self.assertEqual(beta.request("health")["generation"], second.generation)
                        identifier = str(uuid4())
                        header = dict(v=1, op="submit", id=identifier, generation=first.generation,
                                      kind="text", prompt="alpha", files=[])
                        self.assertEqual(alpha.request("submit", id=identifier, generation=first.generation,
                                                       kind="text", prompt="alpha")["status"], "queued")
                        other = dict(header, generation=second.generation, prompt="beta")
                        self.assertEqual(beta.request("submit", id=identifier, generation=second.generation,
                                                      kind="text", prompt="beta")["status"], "queued")
                        until(lambda: all(d.jobs[identifier].state == "completed" for d in (first, second)))
                        self.assertEqual(alpha.request("status", id=identifier, generation=first.generation)["text"], "alpha")
                        self.assertEqual(beta.request("status", id=identifier, generation=second.generation)["text"], "beta")
                        self.assertEqual(first.handle(header, ())["text"], "alpha")
                        self.assertEqual(second.handle(other, ())["text"], "beta")
                        self.assertEqual(second.handle(header, ())["status"], "accountChanged")
                        self.assertEqual(browser.send_count, 2)
                        self.assertEqual(browser.starts, 1)
                        bridge.client_servers[0].verify = lambda _: registrations[1]["uid"]
                        with self.assertRaises((OSError, ValueError)):
                            alpha.request("health")
                        with self.assertRaises(ValueError):
                            validate({"v": 1, "op": "login_status"}, generic=True)
                        with self.assertRaises(ValueError):
                            validate(dict(header, kind="insights"), generic=True)
                    finally:
                        bridge.close()
            finally:
                worker.shutdown()

    def test_registered_job_survives_client_silence_past_legacy_lease(self):
        from fin_bridge import Dispatcher, Turns, RECEIPT_LEASE

        ready = threading.Event()
        now = [0]
        clock = lambda: now[0]
        turns = Turns(ready.is_set, clock=clock)
        health = lambda: {"status": "ready", "browserWarm": True}
        dispatcher = Dispatcher(turns, health, lambda job, *_: ("completed", job.prompt),
                                lambda: "binding", lambda: True, clock=clock,
                                source="client:alpha", job_lifetime=420, renew_on_status=False)
        self.addCleanup(dispatcher.thread.join, 2)
        self.addCleanup(dispatcher.stop.set)
        header = dict(v=1, op="submit", id=str(uuid4()), generation=dispatcher.generation,
                      kind="text", prompt="accepted", files=[])
        self.assertEqual(dispatcher.handle(header, ())["status"], "queued")
        now[0] += RECEIPT_LEASE + 1
        ready.set()
        until(lambda: dispatcher.jobs[header["id"]].state == "completed")
        self.assertEqual(dispatcher.handle(header, ())["text"], "accepted")
