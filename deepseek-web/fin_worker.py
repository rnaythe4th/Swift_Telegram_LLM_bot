"""Adapter imported by llmchat's existing worker. No driver is constructed here."""
from functools import partial
import json
import os
import re
import shutil
import stat
import threading
import time
from pathlib import Path
from uuid import UUID, uuid4

from browser import finance_attachment_root
from fin_bridge import Dispatcher, Server, Turns
from heavy_resources import participating


def private(path, directory=False):
    mode = path.lstat()
    correct = stat.S_ISDIR(mode.st_mode) if directory else stat.S_ISREG(mode.st_mode) and mode.st_nlink==1
    if not correct or mode.st_uid!=os.geteuid() or mode.st_mode&0o077:
        raise PermissionError("finance integration storage")


class Integration:
    def __init__(self, worker, request_parser):
        self.worker,self.request_parser = worker,request_parser
        self.swift_seen = False
        self.news_server = None
        self.client_servers = []
        clients = json.loads(os.getenv("AI_WEB_CLIENTS", "[]"))
        if not isinstance(clients, list) or len(clients) > 8:
            raise ValueError("AI Web clients")
        self.clients = clients
        # Opt out explicitly. A missing socket alone still means legacy heartbeat mode.
        self.news_enabled = os.getenv("FINBRIDGE_NEWS_ENABLED") != "false"
        self.news_socket = os.getenv("FINBRIDGE_NEWS_SOCKET") if self.news_enabled else None
        self.news_peer = (None,0)
        self.epoch = str(uuid4())
        self.reserved = set()
        self.lock = threading.Lock()
        self.turns = Turns(self.idle)
        parent = Path(os.environ["TMPDIR"])
        private(parent,True)
        self.root = parent/"finbridge"
        self.root.mkdir(mode=0o700,exist_ok=True)
        private(self.root,True)
        for marker in self.root.glob("attachments-*"):
            try:
                batch = UUID(marker.name.removeprefix("attachments-"))
                private(marker)
                directory = parent/f"llmchat-attachments-{batch}"
                if directory.exists():
                    private(directory,True)
                    shutil.rmtree(directory)
                marker.unlink()
            except (OSError,ValueError):
                continue
        self.enabled = os.getenv("FINBRIDGE_ENABLED")=="true"
        self.dispatcher = self.server = None
        self.login = None
        self.attachment_root = parent
        if self.enabled or self.clients:
            # Firefox needs a real path for upload, but receipt bytes must not reach persistent storage.
            if not Path("/dev/shm").is_mount():
                raise PermissionError("shared browser requires a RAM attachment mount")
            self.attachment_root = finance_attachment_root()
            self.attachment_root.mkdir(mode=0o700,exist_ok=True)
            private(self.attachment_root,True)
            for directory in self.attachment_root.glob("llmchat-attachments-*"):
                UUID(directory.name.removeprefix("llmchat-attachments-"))
                private(directory,True)
                shutil.rmtree(directory)

            if worker.idle_seconds is not None or not worker.heavy_gate or getattr(worker.browser,"is_api",False):
                raise ValueError("shared browser requires no idle timer and memory admission")
            mount = (os.environ["FINBRIDGE_PRIVATE_MOUNT"] if self.enabled else
                     os.getenv("AI_WEB_PRIVATE_MOUNT") or os.environ["FINBRIDGE_PRIVATE_MOUNT"])
            protected = Path(mount).resolve()
            if not protected.is_mount() or parent!=parent.resolve() or not parent.is_relative_to(protected):
                raise PermissionError("shared attachment mount")
        if self.enabled:
            self.fin_uid = int(os.environ["FINBRIDGE_UID"])
            if self.news_enabled:
                self.ainews_uid = int(os.environ["FINBRIDGE_AINEWS_UID"])
            elif os.getenv("FINBRIDGE_TURNS") != "true":
                raise ValueError("finance-only integration requires coordinated Swift")
            self.socket_group = int(os.environ["FINBRIDGE_GID"])
            if self.fin_uid in {0,os.geteuid()}:
                raise ValueError("separate restricted finance uid required")
            permit = Path(os.environ["FINBRIDGE_PERMIT_FILE"])
            private(permit)
            self.permit = UUID(permit.read_text().strip())
            from fin_login import Maintenance
            self.login = Maintenance()
            self.dispatcher = Dispatcher(self.turns,worker.health,partial(self.execute, delete_chat=True),
                                         self.binding,self.coordinated,
                                         login=self.login, set_warmup=worker.set_warmup)
            try:
                self.server = Server(os.getenv("FINBRIDGE_SOCKET","/run/llmchat-fin/bridge.sock"),
                                     self.fin_uid,self.dispatcher,gid=self.socket_group)
                if self.news_socket:
                    if self.ainews_uid in {0,self.fin_uid,os.geteuid()}:
                        raise ValueError("distinct news uid required")
                    news = Dispatcher(self.turns,worker.health,self.execute,self.binding,
                                      self.news_coordinated,source="news")
                    try:
                        self.news_server = Server(self.news_socket,self.ainews_uid,news,
                            gid=int(os.environ["FINBRIDGE_NEWS_GID"]),news_peer=self.observe_news)
                    except Exception:
                        news.stop.set()
                        raise
            except (OSError, ValueError, KeyError):
                if self.server:
                    self.server.close()
                self.dispatcher.stop.set()
                raise
        try:
            self.register_clients()
        except (OSError, ValueError, KeyError, TypeError):
            self.close()
            raise

    def register_clients(self):
        if not self.clients:
            return
        if os.getenv("FINBRIDGE_TURNS") != "true":
            raise ValueError("AI Web clients require coordinated Swift")
        used_ids = set()
        used_uids = {0, os.geteuid()}
        if self.enabled:
            used_uids.add(self.fin_uid)
            if self.news_enabled:
                used_uids.add(self.ainews_uid)
        for client in self.clients:
            if not isinstance(client, dict) or set(client) != {"id", "uid", "gid", "socket", "providers"}:
                raise ValueError("AI Web client fields")
            name, uid, gid = client["id"], client["uid"], client["gid"]
            if (not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", name)
                    or name in used_ids or type(uid) is not int or uid <= 0 or uid in used_uids
                    or type(gid) is not int or gid <= 0 or not isinstance(client["socket"], str)
                    or client["providers"] != ["deepseek"]):
                raise ValueError("AI Web client registration")
            used_ids.add(name)
            used_uids.add(uid)
            dispatcher = Dispatcher(self.turns, self.worker.health, self.execute,
                                    self.account_binding, lambda: True, source="client:" + name,
                                    job_lifetime=420, renew_on_status=False)
            try:
                server = Server(client["socket"], uid, dispatcher, gid=gid, generic=True)
            except Exception:
                dispatcher.stop.set()
                raise
            self.client_servers.append(server)

    def account_binding(self):
        if self.worker.marker is None:
            return None
        return str(self.worker.marker), self.worker.gate_revision

    def idle(self):
        health = self.worker.health()
        return health["status"]=="ready" and (self.worker.idle_seconds is not None or health.get("browserWarm") or health.get("warmup") is False)

    def binding(self):
        if not self.enabled or self.worker.marker!=self.permit:
            return None
        return str(self.worker.marker),self.worker.gate_revision

    def observe_news(self,pid):
        # Linux hidepid=2 prevents reading another service's /proc. Bind its
        # heartbeat to the UID and PID authenticated by the kernel on connect.
        # A heartbeat rewrite can be observed between truncate and write.
        # Only renew the short lease after a complete, verified sample.
        if participating("/run/bot-resources/ainews.heartbeat",self.ainews_uid,
                         self.worker.heavy_gate.path,peer_pid=pid):
            self.news_peer = (pid,time.monotonic())

    def coordinated(self):
        if not self.news_enabled:
            # Swift requests must acquire a turn even before the first hello.
            return True
        if self.news_socket:
            # Socket clients participate through the same scheduler. Their
            # absence cannot disable finance or Swift.
            return True

        return self.swift_seen and participating(
            "/run/bot-resources/ainews.heartbeat",self.ainews_uid,self.worker.heavy_gate.path
        )

    def news_coordinated(self):
        pid, stamp = self.news_peer
        return pid is not None and time.monotonic() - stamp < 8

    def route(self,action,payload):
        if action=="hello":
            if payload!={"version":1}:
                raise ValueError
            self.swift_seen = True
            return {"version":1,"status":"ready"}
        if type(payload.get("version")) is not int or payload["version"]!=1:
            raise ValueError
        identifier = str(UUID(payload["operationID"]))
        if action=="acquire":
            if set(payload)!={"version","operationID"}:
                raise ValueError
            ticket = self.turns.acquire("swift",identifier)
            return {"version":1,"status":"granted" if ticket else "waiting","token":ticket.token if ticket else None}
        if action in {"renew","release"} and set(payload)=={"version","operationID","token"} and isinstance(payload["token"],str):
            method = self.turns.renew if action=="renew" else self.turns.release
            ok = method("swift",identifier,payload["token"])
            return {"version":1,"status":"granted" if ok else "expired"}
        raise ValueError

    def allows(self,request,action,token):
        with self.lock:
            if request.id in self.reserved:
                return False
        if action in {"status","cancel"}:
            return True
        if not self.swift_seen and not self.enabled and not self.clients:
            return True
        if (self.enabled and not self.clients and self.news_enabled and not self.news_socket
                and not self.swift_seen and not self.dispatcher.jobs):
            return True  # Legacy Swift works until handshake. Finance stays unavailable.
        return self.turns.owns("swift",str(request.id),token)

    def execute(self,job,allowed,mark_sent,*,delete_chat=False):
        from dataclasses import replace
        worker = self.worker
        if not self.idle() or not allowed():
            return "busy",None
        operation = uuid4()
        with self.lock:
            self.reserved.add(operation)
            if len(self.reserved)>2048:
                # The Worker cache keeps only a bounded recent window. Never
                # evict a current operation or a still-cached finance ID.
                with worker.lock:
                    keep = set(worker.results)
                self.reserved.intersection_update(keep|{operation})
        directory = marker = None
        stop = threading.Event()
        cancelled = threading.Event()
        names = [f"p{i+1:03}.jpg" for i in range(len(job.blocks))]
        payload = {"version":1,"operationID":str(operation),"accountEpoch":self.epoch,
                   "accountMarker":str(worker.marker),"prompt":job.prompt,
                   "deepThink":job.deep_think,"webSearch":False,"attachmentNames":names}
        def make(action,values=payload):
            return replace(self.request_parser(values, action), source="stateless",
                           attachments_in_ram=bool(self.enabled or self.clients), delete_chat=delete_chat)
        prepare = make("prepare")
        def watch():
            while not stop.wait(.2):
                if not allowed():
                    cancelled.set()
                    worker.perform(prepare,"cancel")
                    return
        watcher = threading.Thread(target=watch,daemon=True)
        try:
            if names:
                if shutil.disk_usage(self.attachment_root).free<sum(map(len,job.blocks))+16*1024**2:
                    return "rejected",None
                batch = uuid4()
                marker = self.root/f"attachments-{batch}"
                fd = os.open(marker,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
                os.close(fd)
                directory = self.attachment_root/f"llmchat-attachments-{batch}"
                directory.mkdir(mode=0o700)
                for index,(name,block) in enumerate(zip(names,job.blocks)):
                    target = directory/str(index)
                    target.mkdir(mode=0o700)
                    fd = os.open(target/name,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
                    with os.fdopen(fd,"wb") as stream:
                        stream.write(block)
            watcher.start()
            ready = worker.perform(prepare,"prepare")
            if ready["status"]!="prepared":
                mapped = {"busy":"busy","inputTooLong":"inputTooLong","loginRequired":"loginRequired",
                          "attachmentsUnavailable":"attachmentsUnavailable","cancelled":"cancelled"}
                return mapped.get(ready["status"],"unavailable"),None
            if cancelled.is_set() or not allowed():
                worker.perform(prepare,"cancel")
                return "cancelled",None
            sent = self.root/"potential-send.jsonl"
            journal = os.open(sent,os.O_APPEND|os.O_WRONLY|os.O_CREAT|os.O_NOFOLLOW,0o600)
            with os.fdopen(journal,"a") as stream:
                private(sent)
                stream.write(json.dumps({"id":job.id,"operation":str(operation),"epoch":self.epoch,
                                         "digest":job.digest.hex(),"time":int(time.time())})+"\n")
                stream.flush()
                os.fsync(stream.fileno())
            mark_sent()
            request = make("send",dict(payload,attachmentBatchID=str(batch))) if names else make("send")
            response = worker.perform(request,"send")
            if not allowed() or cancelled.is_set():
                return "cancelled",None
            if response["status"]=="completed" and response["accepted"] and response["operationID"]==str(operation):
                return "completed",response.get("text")
            if response["status"] in {"quota","loginRequired","attachmentsUnavailable","inputTooLong"}:
                return response["status"],None
            return "uncertain",None
        finally:
            stop.set()
            if watcher.ident is not None:
                watcher.join(2)
            try:
                worker.perform(prepare,"cancel")
            finally:
                if directory and directory.exists():
                    shutil.rmtree(directory)
                if marker:
                    marker.unlink(missing_ok=True)

    def close(self):
        for server in self.client_servers:
            server.close()
        if self.login:
            self.login.close()
        if self.news_server:
            self.news_server.close()
        if self.server:
            self.server.close()
