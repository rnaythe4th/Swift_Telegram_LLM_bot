"""Shared Linux heavy-operation admission. Install this module with each service."""
import fcntl
import os
import stat
import threading
import time
from collections import deque
from contextlib import contextmanager
from pathlib import Path


class Deferred(RuntimeError):
    pass


def memory_mib():
    try:
        lines = Path("/proc/meminfo").read_text().splitlines()
        available = next(int(line.split()[1])//1024 for line in lines if line.startswith("MemAvailable:"))
        groups = [line.split(":",2)[2] for line in Path("/proc/self/cgroup").read_text().splitlines()
                  if line.startswith("0::")]
        if groups:
            root = Path("/sys/fs/cgroup").resolve()
            current = (root/groups[0].lstrip("/")).resolve()
            if current.is_relative_to(root):
                for group in (current,*current.parents):
                    if not group.is_relative_to(root):
                        break
                    maximum,usage = group/"memory.max",group/"memory.current"
                    if maximum.is_file() and usage.is_file():
                        raw = maximum.read_text().strip()
                        if raw != "max":
                            available = min(available,max(0,int(raw)-int(usage.read_text()))//1024**2)
        return available
    except (OSError,ValueError,StopIteration):
        return None


def boot_time():
    if hasattr(time,"CLOCK_BOOTTIME"):
        return time.clock_gettime(time.CLOCK_BOOTTIME)
    return time.monotonic()


class Memory:
    def __init__(self, measure=memory_mib, reserve=None, margin=None):
        self.measure = measure
        self.reserve = int(os.environ.get("MEM_RESERVE_MIB","384")) if reserve is None else reserve
        self.margin = int(os.environ.get("MEM_HYSTERESIS_MIB","96")) if margin is None else margin
        if self.reserve<0 or self.margin<0:
            raise ValueError("invalid memory reserve")
        self.samples = deque(maxlen=6)
        self.paused = set()
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.sample,daemon=True,name="memory-sampling")
        self.thread.start()

    def sample(self):
        while not self.stop.is_set():
            now = boot_time()
            value = self.measure()
            with self.lock:
                if self.samples and now-self.samples[-1][0]>3.5:
                    self.samples.clear()
                self.samples.append((now,value))
            self.stop.wait(2)

    def admit(self, phase, extra):
        current = self.measure()
        with self.lock:
            minimum = self.reserve+extra+(self.margin if phase in self.paused else 0)
            count = 6 if phase in self.paused else 3
            values = [value for _,value in list(self.samples)[-count:]]+[current]
            fresh = self.samples and boot_time()-self.samples[-1][0]<=3.5
            if len(values)<count+1 or not fresh:
                return False
            ok = all(value is not None and value>=minimum for value in values)
            if ok:
                self.paused.discard(phase)
            else:
                self.paused.add(phase)
            return ok


class Gate:
    def __init__(self,path, memory=None, *, test=False):
        self.path = Path(path)
        self.memory = memory
        self.test = test

    @contextmanager
    def phase(self, expectation, *, wait=0):
        cutoff = time.monotonic()+wait
        extra = None
        if not self.test:
            raw = os.environ.get(expectation,"")
            if not raw.isdecimal() or not self.memory:
                raise Deferred("memory calibration")
            extra = int(raw)
        parent = self.path.parent.lstat()
        if not self.test and (parent.st_uid != 0 or parent.st_mode & 0o022 or not stat.S_ISDIR(parent.st_mode)
                              or self.path.parent != self.path.parent.resolve()):
            raise Deferred("lock directory")
        fd = os.open(self.path,os.O_RDWR|os.O_NOFOLLOW|os.O_CLOEXEC)
        try:
            file = os.fstat(fd)
            if not stat.S_ISREG(file.st_mode) or file.st_nlink!=1 or not self.test and (
                file.st_uid!=0 or stat.S_IMODE(file.st_mode)!=0o660
            ):
                raise Deferred("lock file")
            while True:
                try:
                    fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                except BlockingIOError:
                    pass
                else:
                    actual = self.path.lstat()
                    if (actual.st_dev,actual.st_ino)!=(file.st_dev,file.st_ino):
                        raise Deferred("lock replaced")
                    if self.test or self.memory.admit(expectation,extra):
                        break
                    fcntl.flock(fd,fcntl.LOCK_UN)
                if time.monotonic()>=cutoff:
                    raise Deferred("heavy operation delayed")
                time.sleep(min(.25,max(0,cutoff-time.monotonic())))
            yield
        finally:
            os.close(fd)


def proc_start(pid):
    return int(Path(f"/proc/{pid}/stat").read_text().rsplit(")",1)[1].split()[19])


class Heartbeat:
    def __init__(self,path,lock):
        self.path,self.lock = Path(path),Path(lock)
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.write,daemon=True,name="coordination-heartbeat")
        self.thread.start()

    def write(self):
        while not self.stop.is_set():
            try:
                fd = os.open(self.path,os.O_WRONLY|os.O_NOFOLLOW|os.O_CLOEXEC)
                try:
                    node = os.fstat(fd)
                    lock = self.lock.lstat()
                    if not stat.S_ISREG(node.st_mode) or node.st_nlink!=1 or node.st_uid!=os.geteuid():
                        return
                    data = f"1 {os.getpid()} {proc_start(os.getpid())} {lock.st_dev} {lock.st_ino} {time.monotonic():.3f}\n"
                    os.ftruncate(fd,0)
                    os.write(fd,data.encode())
                finally:
                    os.close(fd)
            except (OSError,ValueError,IndexError):
                return
            self.stop.wait(2)


def participating(path,uid,lock_path,*,peer_pid=None):
    try:
        path = Path(path)
        root = path.parent.lstat()
        if path.parent!=path.parent.resolve() or root.st_uid!=0 or root.st_mode&0o022:
            return False
        fd = os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_CLOEXEC|os.O_NONBLOCK)
        try:
            file = os.fstat(fd)
            if not stat.S_ISREG(file.st_mode) or file.st_nlink!=1 or file.st_uid!=uid or file.st_mode&0o022:
                return False
            version,pid,start,dev,inode,stamp = os.read(fd,256).decode().split()
            lock = Path(lock_path).lstat()
            return (version=="1" and (int(dev),int(inode))==(lock.st_dev,lock.st_ino) and
                    0<=time.monotonic()-float(stamp)<8 and
                    (int(pid)==peer_pid if peer_pid is not None else proc_start(int(pid))==int(start)))
        finally:
            os.close(fd)
    except (OSError,ValueError,IndexError):
        return False
