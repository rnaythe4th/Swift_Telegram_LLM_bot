"""finbridge/1 framing, credential verification and shared turn scheduler."""
import fcntl
import hashlib
import itertools
import json
import os
import re
import secrets
import socket
import stat
import struct
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID, uuid4

HEADER, REPLY, TEXT, FRAME = 65536, 262144, 64000, 3145728
RECEIPT_LEASE, SWIFT_LEASE = 20, 40


def unique(pairs):
    result = {}
    for key,value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def pack(value):
    return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(",",":"),allow_nan=False).encode()


def read_exact(connection,size,deadline):
    result = bytearray()
    while len(result)<size:
        connection.settimeout(max(.001,deadline-time.monotonic()))
        if time.monotonic()>=deadline:
            raise TimeoutError
        block = connection.recv(min(size-len(result),65536))
        if not block:
            raise ValueError("truncated message")
        result.extend(block)
    return bytes(result)


def read_frame(connection,maximum=HEADER):
    deadline = time.monotonic()+5
    size, = struct.unpack("!I",read_exact(connection,4,deadline))
    if not 0<size<=maximum:
        raise ValueError("frame size")
    value = json.loads(read_exact(connection,size,deadline).decode(),object_pairs_hook=unique)
    if not isinstance(value,dict):
        raise ValueError("object expected")
    return value


def send_frame(connection,value,maximum=HEADER):
    payload = pack(value)
    if not 0<len(payload)<=maximum:
        raise ValueError("frame size")
    connection.sendall(struct.pack("!I",len(payload))+payload)


def peer_uid(connection):
    if not hasattr(socket,"SO_PEERCRED"):
        raise PermissionError("SO_PEERCRED unavailable")
    return struct.unpack("3i",connection.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))[1]


def validate_path(path, owner):
    path = Path(path)
    if not path.is_absolute() or path.parent.resolve()!=path.parent:
        raise PermissionError("socket path")
    home = path.parent.lstat()
    if not stat.S_ISDIR(home.st_mode) or home.st_uid!=owner or stat.S_IMODE(home.st_mode)!=0o750:
        raise PermissionError("socket directory")
    for parent in path.parent.parents:
        item = parent.lstat()
        if not stat.S_ISDIR(item.st_mode) or item.st_uid!=0 or item.st_mode&0o022:
            raise PermissionError("socket ancestor")


def is_v4(value):
    return isinstance(value,str) and UUID(value).version==4 and str(UUID(value))==value


LOGIN_OPS = {"warmup","login_start","login_finish","login_status"}


def validate(value, *, news=False, generic=False):
    op = value.get("op")
    if type(value.get("v")) is not int or value["v"]!=1 or not isinstance(op,str) or op not in {
        "health","submit","status","cancel","ack","warmup","login_start","login_finish","login_status"
    }:
        raise ValueError("operation")
    if op in LOGIN_OPS and (news or generic):
        raise ValueError("operation")
    expected = {"v","op"}
    if op=="warmup":
        expected.add("enabled")
        if type(value.get("enabled")) is not bool:
            raise ValueError("warmup")
    elif op=="login_start":
        expected.add("seconds")
        if type(value.get("seconds")) is not int or not 60<=value["seconds"]<=900:
            raise ValueError("seconds")
    elif op not in {"health","login_finish","login_status"}:
        expected |= {"id","generation"}
        if not is_v4(value.get("id")) or not is_v4(value.get("generation")):
            raise ValueError("operation id")
    if op=="submit":
        expected |= {"kind","prompt","files"}
        kind,prompt,files = value.get("kind"),value.get("prompt"),value.get("files")
        if "deepThink" in value and kind=="vision" and type(value["deepThink"]) is bool:
            expected.add("deepThink")
        kinds = ("news",) if news else ("vision", "text") if generic else ("vision", "text", "insights")
        if kind not in kinds or not isinstance(prompt,str) or not prompt.strip() or "\0" in prompt:
            raise ValueError("prompt")
        if len(prompt.encode())>10500 or len(prompt.encode("utf-16-le"))>24000:
            raise ValueError("prompt size")
        if not isinstance(files,list) or (not 1<=len(files)<=3 if kind=="vision" else bool(files)):
            raise ValueError("files")
        for file in files:
            if not isinstance(file,dict) or set(file)!={"bytes","sha256"} or type(file["bytes"]) is not int or not 1<=file["bytes"]<=FRAME:
                raise ValueError("file length")
            if not isinstance(file["sha256"],str) or not re.fullmatch(r"[a-f0-9]{64}",file["sha256"]):
                raise ValueError("file hash")
    if set(value)!=expected:
        raise ValueError("extra fields")


def jpeg_size(block):
    if not block.startswith(b"\xff\xd8") or not block.endswith(b"\xff\xd9"):
        raise ValueError("JPEG")
    pos = 2
    while pos+9<=len(block):
        if block[pos]!=255:
            break
        marker = block[pos+1]
        if marker==255:
            pos += 1
            continue
        length = int.from_bytes(block[pos+2:pos+4],"big")
        if length<2 or pos+2+length>len(block):
            break
        if marker in {192,193,194} and length>=8:
            h,w = struct.unpack("!HH",block[pos+5:pos+9])
            if 0<h<=2048 and 0<w<=2048:
                return w,h
            break
        pos += 2+length
    raise ValueError("JPEG size")


class Client:
    def __init__(self,path,uid,*,verify=None):
        self.path,self.uid,self.verify = Path(path),uid,verify

    def request(self,op,files=(),timeout=30,**fields):
        header = dict(v=1,op=op,**fields)
        if op=="submit":
            header["files"] = [{"bytes":len(block),"sha256":hashlib.sha256(block).hexdigest()} for block in files]
        validate(header)
        if self.verify is None:
            validate_path(self.path,self.uid)
            mode = self.path.lstat()
            if not stat.S_ISSOCK(mode.st_mode) or mode.st_uid!=self.uid or stat.S_IMODE(mode.st_mode)!=0o660:
                raise PermissionError("socket ownership")
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as conn:
            conn.settimeout(timeout)
            conn.connect(str(self.path))
            if (self.verify or peer_uid)(conn)!=self.uid:
                raise PermissionError("wrong bridge peer")
            send_frame(conn,header)
            for block in files:
                conn.sendall(block)
            conn.shutdown(socket.SHUT_WR)
            result = read_frame(conn,REPLY)
        if result.get("version")!=1 or not isinstance(result.get("status"),str):
            raise ValueError("wrong reply")
        if op not in {"health",*LOGIN_OPS} and (result.get("id")!=fields["id"] or type(result.get("mayHaveSent")) is not bool):
            raise ValueError("wrong operation reply")
        if op=="login_start" and result["status"]=="maintenance":
            if (not isinstance(result.get("host"),str) or type(result.get("port")) is not int
                    or not isinstance(result.get("password"),str) or type(result.get("expiresIn")) is not int):
                raise ValueError("wrong login reply")
        if result["status"]=="completed" and (
            not isinstance(result.get("text"),str) or not 0<len(result["text"].encode())<=TEXT
        ):
            raise ValueError("result text")
        return result


@dataclass
class Ticket:
    source: str
    id: str
    expires: float
    number: int
    token: str = field(default_factory=lambda:secrets.token_urlsafe(24))


class Turns:
    def __init__(self, ready, clock=time.monotonic):
        self.ready,self.clock = ready,clock
        self.lock = threading.RLock()
        self.tickets = {}
        self.sequence = itertools.count()
        self.active = None

    def _expire(self, now):
        for key, entry in list(self.tickets.items()):
            if entry.expires <= now and entry is not self.active:
                self.tickets.pop(key)
        if self.active and self.active.expires <= now and self.ready():
            self.tickets.pop((self.active.source, self.active.id), None)
            self.active = None

    def enqueue(self, source, identifier, duration=None):
        """Reserve a FIFO position at admission, without starting browser work."""
        with self.lock:
            now = self.clock()
            self._expire(now)
            key = source, identifier
            ticket = self.tickets.get(key)
            if duration is None:
                duration = SWIFT_LEASE if source == "swift" else RECEIPT_LEASE
            if ticket is None:
                if len(self.tickets) >= 18:
                    return None
                ticket = Ticket(source, identifier, now + duration, next(self.sequence))
                self.tickets[key] = ticket
            ticket.expires = now + duration
            return ticket

    def acquire(self, source, identifier, duration=None):
        with self.lock:
            ticket = self.enqueue(source, identifier, duration)
            if ticket is None:
                return None
            if self.active is ticket:
                return ticket
            if self.active or not self.ready():
                return None
            if next(iter(self.tickets.values())) is not ticket:
                return None
            self.active = ticket
            return ticket

    def defer(self, source, identifier, token):
        """Release the browser after a temporary refusal, keeping queue order."""
        with self.lock:
            ticket = self.active
            if ticket and (ticket.source, ticket.id, ticket.token) == (source, identifier, token):
                self.active = None

    def owns(self,source,identifier,token):
        with self.lock:
            ticket = self.active
            return bool(ticket and (ticket.source,ticket.id)==(source,identifier) and token
                        and secrets.compare_digest(ticket.token,token) and ticket.expires>self.clock())

    def renew(self,source,identifier,token):
        with self.lock:
            if not self.owns(source,identifier,token):
                return False
            self.active.expires = self.clock()+(SWIFT_LEASE if source=="swift" else RECEIPT_LEASE)
            return True

    def release(self,source,identifier,token=None):
        with self.lock:
            key = source,identifier
            ticket = self.tickets.get(key)
            if ticket is not None and ticket is self.active:
                if token!=ticket.token:
                    return False
                self.active = None
            self.tickets.pop(key,None)
            return True


class Job:
    def __init__(self,header,blocks,now,lifetime=RECEIPT_LEASE):
        self.id,self.prompt,self.kind = header["id"],header["prompt"],header["kind"]
        self.deep_think = header.get("deepThink",True)
        self.digest = hashlib.sha256(pack(header)).digest()
        self.blocks = blocks
        self.expires = now+lifetime
        self.state = "queued"
        self.sent = False
        self.stop = threading.Event()
        self.text = None

    def response(self):
        value = {"version":1,"id":self.id,"status":self.state,"mayHaveSent":self.sent}
        if self.state=="completed":
            value["text"] = self.text
        return value


class Dispatcher:
    def __init__(self, turns, health, execute, binding, coordinated, *, clock=time.monotonic, source="finance",
                 login=None, set_warmup=None, job_lifetime=RECEIPT_LEASE, renew_on_status=True):
        self.source = source
        self.job_lifetime = job_lifetime
        self.renew_on_status = renew_on_status
        self.login = login
        self.set_warmup = set_warmup
        self.turns,self.health_fn,self.execute = turns,health,execute
        self.binding,self.coordinated,self.clock = binding,coordinated,clock
        self.lock = threading.Condition()
        self.bound = binding()
        self.generation = str(uuid4())
        self.jobs = {}
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.work,daemon=True,name="fin-dispatcher")
        self.thread.start()

    def health(self):
        upstream = self.health_fn()
        current = self.binding()
        coordinated = self.coordinated()
        with self.lock:
            if current != self.bound:
                self.generation = str(uuid4())
                self.bound = current
                for job in self.jobs.values():
                    job.stop.set()
            status = upstream["status"]
            if current is None:
                status = "accountChanged"
            elif not coordinated:
                status = "unavailable"
            elif status=="ready" and upstream.get("warmup",True) and not upstream.get("browserWarm"):
                status = "warming"
            return {"version":1,"status":status,"photos":bool(upstream.get("supportsAttachments")),
                    **({"visionDeepThink":True} if self.source=="finance" else {}),
                    **({"warmup":upstream["warmup"]} if "warmup" in upstream else {}),
                    "browserWarm":bool(upstream.get("browserWarm")),"coordinated":coordinated,
                    "generation":self.generation,"provider":"deepseek",
                    "browserRunning":bool(upstream.get("browserRunning")),
                    **({"diagnostic":upstream["diagnostic"]} if upstream.get("diagnostic") else {})}

    def handle(self,header,blocks):
        op = header["op"]
        if op=="warmup":
            if self.set_warmup is None:
                return {"version":1,"status":"unavailable"}
            return self.set_warmup(header["enabled"])
        if op in LOGIN_OPS:
            if self.login is None:
                return {"version":1,"status":"unavailable"}
            if op=="login_start":
                return self.login.start(header["seconds"])
            if op=="login_finish":
                return self.login.finish()
            return self.login.status()
        health = self.health()
        if op=="health":
            return health
        identifier = header["id"]
        def answer(status,sent=False):
            return {"version":1,"id":identifier,"status":status,"mayHaveSent":sent}
        with self.lock:
            if header["generation"]!=self.generation:
                return answer("accountChanged",op!="submit")
            job = self.jobs.get(identifier)
            if op=="submit":
                if job:
                    return job.response() if job.digest==hashlib.sha256(pack(header)).digest() else answer("rejected")
                if health["status"] not in {"ready","busy","warming"}:
                    return answer(health["status"])
                if any(j.state=="queued" for j in self.jobs.values()) or len(self.jobs)>=128:
                    return answer("busy")
                if header["kind"]=="vision" and not health["photos"]:
                    return answer("attachmentsUnavailable")
                if self.turns.enqueue(self.source, identifier, self.job_lifetime) is None:
                    return answer("busy")
                job = self.jobs[identifier] = Job(header,blocks,self.clock(),self.job_lifetime)
                self.lock.notify()
                return job.response()
            if not job:
                return answer("uncertain",True)
            if (op == "status" and self.renew_on_status and job.state in {"queued", "running"}
                    and not job.sent and job.expires > self.clock()):
                job.expires = self.clock() + self.job_lifetime
                if job.state == "queued":
                    self.turns.enqueue(self.source, identifier, self.job_lifetime)
            if op=="cancel":
                job.stop.set()
            if op=="ack" and job.state not in {"queued","running"}:
                job.text = None
                job.state = "cancelled"
            return job.response()

    def work(self):
        while not self.stop.is_set():
            available = self.health()
            now = self.clock()
            with self.lock:
                pending = []
                for identifier,job in list(self.jobs.items()):
                    if job.state=="queued" and (job.expires<=now or job.stop.is_set()):
                        job.state,job.blocks,job.expires = "cancelled",(),now+600
                        self.turns.release(self.source,identifier)
                    elif job.state=="queued" and available["status"] not in {"ready","busy","warming"}:
                        # A paused provider cannot hold the global queue hostage.
                        job.state,job.blocks,job.expires = available["status"],(),now+600
                        self.turns.release(self.source,identifier)
                    elif job.state=="queued":
                        pending.append(job)
                    elif job.state!="running" and job.expires<now:
                        self.jobs.pop(identifier)
                if not pending or available["status"] not in {"ready","busy","warming"}:
                    self.lock.wait(.25)
                    continue
                job = pending[0]
            ticket = self.turns.acquire(self.source, job.id, self.job_lifetime)
            if ticket is None:
                self.stop.wait(.2)
                continue
            with self.lock:
                if job.stop.is_set() or job.expires<=self.clock():
                    self.turns.release(self.source,job.id,ticket.token)
                    continue
                job.state = "running"
            def still_allowed():
                return (not job.stop.is_set() and (job.sent or job.expires>self.clock())
                        and self.binding()==self.bound and self.coordinated())
            def mark_sent():
                with self.lock:
                    job.sent = True
            try:
                status,text = self.execute(job,still_allowed,mark_sent)
                if status=="completed" and (not isinstance(text,str) or not 0<len(text.encode())<=TEXT):
                    status,text = "rejected",None
            except Exception:
                status,text = ("uncertain" if job.sent else "unavailable"),None
            with self.lock:
                if status=="busy" and not job.sent and still_allowed() and job.expires>self.clock():
                    self.turns.defer(self.source,job.id,ticket.token)
                    job.state = "queued"
                else:
                    self.turns.release(self.source,job.id,ticket.token)
                    job.state,job.text,job.blocks,job.expires = status,text,(),self.clock()+600
            self.stop.wait(.15)


def bind_listener(sock, path, gid):
    """Linux Deploy keeps /run across reboots. Recover only our dead socket."""
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        # Serialize the gap between bind and listen, when a probe would see ECONNREFUSED.
        fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            old = path.lstat()
        except FileNotFoundError:
            old = None
        if old is not None:
            if (not stat.S_ISSOCK(old.st_mode) or old.st_uid != os.geteuid()
                    or old.st_nlink != 1 or stat.S_IMODE(old.st_mode) != 0o660
                    or gid is not None and old.st_gid != gid):
                raise PermissionError("unexpected bridge socket")
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                probe.settimeout(1)
                try:
                    probe.connect(str(path))
                except ConnectionRefusedError:
                    if not os.path.samestat(old, path.lstat()):
                        raise PermissionError("bridge socket changed")
                    path.unlink()
                else:
                    raise FileExistsError("bridge already running")
        sock.bind(str(path))
        if gid is not None:
            os.chown(path, -1, gid)
        os.chmod(path, 0o660)
        sock.listen(12)
        return path.lstat()
    finally:
        os.close(directory)


class Server:
    def __init__(self,path,allowed_uid,dispatcher,*,verify=None,gid=None,news_peer=None,generic=False):
        self.news_peer = news_peer
        self.generic = generic
        self.path,self.allowed_uid,self.dispatcher = Path(path),allowed_uid,dispatcher
        self.verify,self.gid = verify,gid
        if verify is None:
            validate_path(path,os.geteuid())
        self.sock = socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
        self.readers = threading.BoundedSemaphore(8)
        self.submitters = threading.BoundedSemaphore(2)
        self.closed = threading.Event()
        try:
            self.node = bind_listener(self.sock, self.path, gid)
        except OSError:
            self.sock.close()
            raise
        self.sock.settimeout(.3)
        self.thread = threading.Thread(target=self.listen,daemon=True,name="fin-socket")
        self.thread.start()

    def listen(self):
        while not self.closed.is_set():
            try:
                conn,_ = self.sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            if not self.readers.acquire(False):
                conn.close()
                continue
            threading.Thread(target=self.receive,args=(conn,),daemon=True).start()

    def receive(self,conn):
        has_slot = False
        try:
            with conn:
                if (self.verify or peer_uid)(conn)!=self.allowed_uid:
                    return
                header = read_frame(conn)
                validate(header,news=self.news_peer is not None,generic=self.generic)
                if self.news_peer and header["op"]=="health":
                    pid,_,_ = struct.unpack("3i",conn.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))
                    self.news_peer(pid)
                blocks = []
                if header["op"]=="submit":
                    has_slot = self.submitters.acquire(False)
                    if not has_slot:
                        return
                    deadline = time.monotonic()+30
                    for spec in header["files"]:
                        block = read_exact(conn,spec["bytes"],deadline)
                        if hashlib.sha256(block).hexdigest()!=spec["sha256"]:
                            return
                        jpeg_size(block)
                        blocks.append(block)
                conn.settimeout(1)
                if conn.recv(1):
                    return
                result = self.dispatcher.handle(header,tuple(blocks))
                conn.settimeout(5)
                send_frame(conn,result,REPLY)
        except (OSError,ValueError,RecursionError):
            pass
        finally:
            if has_slot:
                self.submitters.release()
            self.readers.release()

    def close(self):
        self.closed.set()
        self.sock.close()
        self.thread.join(1)
        self.dispatcher.stop.set()
        if self.path.exists():
            current = self.path.lstat()
            if (current.st_dev,current.st_ino)==(self.node.st_dev,self.node.st_ino):
                self.path.unlink()
