"""Time-limited interactive DeepSeek login window exposed over finbridge."""
import queue
import re
import subprocess
import sys
import threading
import time
from pathlib import Path


LINE = re.compile(r"^VNC on ([0-9A-Za-z.:\[\]-]+):(\d+)\. One-time password: (\S+)$")


def close_pipe(process):
    if process is not None and process.stdout is not None:
        try:
            process.stdout.close()
        except OSError:
            pass


class Maintenance:
    def __init__(self, script=None, *, clock=time.monotonic):
        self.script = Path(script) if script is not None else Path(__file__).with_name("maintenance.py")
        self.clock = clock
        self.lock = threading.Lock()
        self.session = None
        self.process = None

    def _stop_locked(self):
        process, self.process = self.process, None
        if process is not None and process.poll() is None:
            try:
                process.terminate()
                process.wait(timeout=8)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    process.kill()
                except OSError:
                    pass
                try:
                    process.wait(timeout=3)
                except (OSError, subprocess.TimeoutExpired):
                    pass
        close_pipe(process)
        self.session = None

    def _cleanup_locked(self):
        if self.process is not None and self.process.poll() is not None:
            close_pipe(self.process)
            self.process = None
            self.session = None
        if self.session is not None and self.session["expires"] <= self.clock():
            self._stop_locked()

    def _view_locked(self, status):
        session = self.session
        if session is None:
            return {"version": 1, "status": "closed"}
        return {
            "version": 1,
            "status": status,
            "host": session["host"],
            "port": session["port"],
            "password": session["password"],
            "expiresIn": max(0, int(session["expires"] - self.clock())),
        }

    def start(self, seconds=480, timeout=60):
        with self.lock:
            self._cleanup_locked()
            if self.session is not None and self.process is not None and self.process.poll() is None:
                return self._view_locked("maintenance")
            if not self.script.is_file():
                return {"version": 1, "status": "unavailable"}
            try:
                process = subprocess.Popen(
                    [sys.executable, str(self.script), "start", "--seconds", str(seconds)],
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
                    start_new_session=True,
                )
            except OSError:
                return {"version": 1, "status": "unavailable"}
            self.process = process
            lines = []
            messages = queue.Queue()

            def read():
                try:
                    for line in process.stdout:
                        messages.put(line)
                finally:
                    messages.put(None)

            threading.Thread(target=read, daemon=True, name="login-window-output").start()
            deadline = time.monotonic() + timeout
            found = None
            while time.monotonic() < deadline:
                try:
                    line = messages.get(timeout=max(0.01, min(0.25, deadline - time.monotonic())))
                except queue.Empty:
                    if process.poll() is not None:
                        break
                    continue
                if line is None:
                    break
                lines.append(line)
                match = LINE.match(line.strip())
                if match:
                    found = match.groups()
                    break
            if found is None:
                if process.poll() is None:
                    self._stop_locked()
                else:
                    close_pipe(process)
                    self.process = None
                return {"version": 1, "status": "unavailable", "detail": "".join(lines).strip()[-300:]}
            host, port, password = found
            self.session = {
                "host": host,
                "port": int(port),
                "password": password,
                "expires": self.clock() + seconds,
            }
            return self._view_locked("maintenance")

    def finish(self, timeout=80):
        with self.lock:
            self._cleanup_locked()
            if not self.script.is_file():
                return {"version": 1, "status": "unavailable"}
            process = self.process
            status = "unavailable"
            try:
                for attempt in range(3):
                    try:
                        result = subprocess.run(
                            [sys.executable, str(self.script), "finish"],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=timeout,
                        )
                    except (OSError, subprocess.TimeoutExpired):
                        return {"version": 1, "status": "unavailable"}
                    output = result.stdout.strip()
                    if result.returncode == 0:
                        status = "ready"
                        break
                    paused = re.search(r"Worker is still paused \((\w+)\)", output)
                    status = paused.group(1) if paused else "unavailable"
                    if status not in {"loginRequired", "busy", "maintenance", "unavailable", "accountChanged"}:
                        status = "unavailable"
                    if status != "busy" or attempt == 2:
                        break
                    time.sleep(2)
            finally:
                if process is not None:
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        try:
                            process.terminate()
                            process.wait(timeout=4)
                        except (OSError, subprocess.TimeoutExpired):
                            pass
                    close_pipe(process)
                self.process = None
                self.session = None
            return {"version": 1, "status": status}

    def status(self):
        with self.lock:
            self._cleanup_locked()
            if self.session is not None and self.process is not None and self.process.poll() is None:
                return self._view_locked("maintenance")
            return {"version": 1, "status": "closed"}

    def close(self):
        with self.lock:
            self._stop_locked()
