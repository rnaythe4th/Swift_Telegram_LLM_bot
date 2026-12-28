"""Authenticated loopback service and browser operation lifecycle."""

from collections import OrderedDict
from dataclasses import dataclass, field, replace
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import random
import re
import signal
import socket
import tempfile
import threading
import time
from uuid import UUID, uuid4

from browser import Browser, BrowserFailure, CHAT_ID, TAIL, private_directory

LOG = logging.getLogger("deepseek-web")
MAX_HTTP_BYTES = 96_000
MAX_PROMPT_BYTES = 12_000
RESULT_LIMIT = 32
RESULT_TTL = 1800
PREPARED_TTL = 45
BODY_TIMEOUT = 5
WARM_WAIT_SECONDS = 35
WARM_RETRY_SECONDS = 15
AUTH_TOKEN = re.compile(r"[a-zA-Z0-9._~+/=-]{16,256}", re.ASCII)


@dataclass(frozen=True)
class Request:
    id: UUID
    account_epoch: UUID
    account_marker: UUID | None
    remote_id: str | None
    tail: str | None
    prompt: str | None
    candidate_id: str | None = None
    deep_think: bool | None = None
    web_search: bool | None = None
    attachment_names: tuple[str, ...] = ()
    attachment_batch_id: UUID | None = None
    source: str = "swift"
    attachments_in_ram: bool = False
    delete_chat: bool = False

    @property
    def binding(self):
        return (self.account_epoch, self.account_marker, self.remote_id, self.tail,
                self.deep_think, self.web_search, self.attachment_names, self.source, self.attachments_in_ram, self.delete_chat)

    @property
    def search_enabled(self):
        return self.web_search is not False

    @property
    def prompt_digest(self):
        return hashlib.sha256(self.prompt.encode()).digest() if self.prompt else None


@dataclass
class Operation:
    request: Request
    phase: str
    stop: threading.Event = field(default_factory=threading.Event)
    prepared: object = None
    deadline: float = 0
    candidate_id: str | None = None
    accepted: bool = False
    partial_text: str | None = None
    partial_formatted_text: str | None = None
    heavy: object = None


def check_version(payload):
    if not isinstance(payload, dict) or type(payload.get("version")) is not int or payload["version"] != 1:
        raise ValueError


def parse_request(payload, action):
    check_version(payload)
    if set(payload) - {
        "version", "operationID", "accountEpoch", "accountMarker", "remoteChatID", "remoteTail", "prompt",
        "candidateRemoteChatID", "deepThink", "webSearch", "attachmentNames", "attachmentBatchID",
    }:
        raise ValueError
    operation_id = UUID(payload["operationID"])
    account_epoch = UUID(payload["accountEpoch"])
    account_marker = UUID(payload["accountMarker"]) if payload.get("accountMarker") is not None else None
    remote_id, tail, prompt = payload.get("remoteChatID"), payload.get("remoteTail"), payload.get("prompt")
    candidate_id = payload.get("candidateRemoteChatID")
    if any(value is not None and (not isinstance(value, str) or not CHAT_ID.fullmatch(value)) for value in (remote_id, candidate_id)):
        raise ValueError
    if candidate_id is not None and (action not in {"status", "reconcile", "cancel"} or remote_id not in {None, candidate_id}):
        raise ValueError
    if tail is not None and (not isinstance(tail, str) or not TAIL.fullmatch(tail) or remote_id is None):
        raise ValueError
    if action in {"prepare", "send"} and remote_id is not None and tail is None:
        raise ValueError
    if prompt is not None and (not isinstance(prompt, str) or not prompt.strip() or "\x00" in prompt):
        raise ValueError
    if action in {"send", "reconcile"} and prompt is None:
        raise ValueError
    if prompt is not None:
        prompt.encode("utf-8")  # Reject unpaired surrogates before dispatch.
    if any(field in payload and type(payload[field]) is not bool for field in ("deepThink", "webSearch")):
        raise ValueError
    names = payload.get("attachmentNames", [])
    if (not isinstance(names, list) or len(names) > 10
            or any(not isinstance(name, str) or not name or name in {".", ".."} or name != name.strip()
                   or len(name.encode("utf-8")) > 200 or re.search(r"[/\\\x00-\x1f\x7f]", name) for name in names)):
        raise ValueError
    batch_id = UUID(payload["attachmentBatchID"]) if "attachmentBatchID" in payload else None
    if (batch_id is not None) != (action == "send" and bool(names)):
        raise ValueError
    return Request(operation_id, account_epoch, account_marker, remote_id, tail, prompt, candidate_id,
                   deep_think=payload.get("deepThink"), web_search=payload.get("webSearch"),
                   attachment_names=tuple(names), attachment_batch_id=batch_id)


def reply(request, status, accepted=False, **fields):
    return {
        "version": 1, "operationID": str(request.id), "status": status, "accepted": accepted,
        **{key: value for key, value in fields.items() if value is not None},
    }


def write_state(path, value):
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(value)
            file.flush()
            os.fsync(file.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    sync_directory(path.parent)


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Worker:
    def __init__(self, browser, *, prepared_ttl=PREPARED_TTL, idle_seconds=60, heavy_gate=None):
        self.browser = browser
        self.heavy_gate = heavy_gate
        self.integration = None
        self.gate_path = Path(browser.profile) / ".maintenance"
        self.marker_path = Path(browser.profile) / ".account-marker"
        self.marker = UUID(self.marker_path.read_text().strip()) if self.marker_path.exists() else None
        self.gate = self.gate_path.read_text().strip() if self.gate_path.exists() else None
        self.diagnostic = None
        if self.gate == "captchaRequired":
            self.diagnostic = self.gate
            self.gate = "loginRequired"
        if self.gate not in (None, "maintenance", "loginRequired"):
            self.gate = "maintenance"
        self.gate_revision = 0
        self.lock = threading.Condition()
        self.active = None
        self.results = OrderedDict()
        self.chat_cleanup = {}
        self.prepared_ttl = prepared_ttl
        self.idle_seconds = idle_seconds
        self.mode_path = Path(browser.profile) / ".on-demand"
        self.on_demand = idle_seconds is None and self.mode_path.exists()
        self.last_activity = time.monotonic()
        self.warm_stop = None
        self.warm_retry_at = 0
        self.browser_housekeeping = False
        self.shutting_down = False
        self.sweeper = threading.Thread(target=self._sweep, name="browser-lifecycle", daemon=True)
        self.sweeper.start()

    def set_warmup(self, enabled):
        # Only the finance control socket can change this policy. The sweeper
        # owns shutdown so a change never interrupts a login, turn or cleanup.
        with self.lock:
            if type(enabled) is not bool or self.idle_seconds is not None or self.shutting_down:
                return {"version":1,"status":"unavailable"}
            if enabled:
                self.mode_path.unlink(missing_ok=True)
                sync_directory(self.mode_path.parent)
                self.warm_retry_at = 0
            else:
                write_state(self.mode_path, "1")
            self.on_demand = not enabled
            self.lock.notify_all()
            return {"version":1,"status":"ready","warmup":enabled}

    def health(self):
        upstream_status = self.browser.ready() if getattr(self.browser, "is_api", False) else "ready"
        with self.lock:
            if self.shutting_down:
                status = "unavailable"
            elif self.gate:
                status = self.gate
            elif self.warm_stop is not None:
                status = "warming"
            elif self.active or self.browser_housekeeping:
                status = "busy"
            else:
                status = upstream_status
            response = {"version": 1, "status": status, "ready": status in {"ready", "busy"},
                        "supportsAttachments": getattr(self.browser, "supports_attachments", False),
                        "provider": "deepseek"}
            if self.idle_seconds is None:
                response["warmup"] = not self.on_demand
                response["browserRunning"] = self.browser.session is not None
                response["browserWarm"] = (status == "ready" and response["browserRunning"])
            if self.marker:
                response["accountMarker"] = str(self.marker)
            if self.diagnostic:
                response["diagnostic"] = self.diagnostic
            return response

    def _store(self, request, result):
        expiry = time.monotonic() + RESULT_TTL
        self.results[request.id] = (request.binding, request.prompt_digest, result, expiry)
        self.results.move_to_end(request.id)
        while len(self.results) > RESULT_LIMIT:
            self.results.popitem(last=False)

    def _cached(self, request):
        result = self.results.get(request.id)
        if result and result[3] > time.monotonic():
            if result[0] != request.binding or (result[1] and request.prompt_digest and result[1] != request.prompt_digest):
                return reply(request, "notAccepted")
            return result[2]
        return None

    def _close(self):
        try:
            self.browser.close()
        except Exception as error:
            LOG.error("browser shutdown failed (%s)", type(error).__name__)

    def _sweep(self):
        while True:
            with self.lock:
                if self.shutting_down:
                    return
                now = time.monotonic()
                for key in [key for key, item in self.results.items() if item[3] <= now]:
                    self.results.pop(key, None)
                if self.active and self.active.phase == "prepared" and self.active.deadline <= now:
                    self._release_prepared("cancelled")
                if self.active or self.browser_housekeeping or self.gate == "maintenance":
                    self.lock.wait(0.5)
                    continue
                chat = None
                if not self.gate and self.browser.session is not None:
                    chat = next((key for key, (_, due, _) in self.chat_cleanup.items() if due <= now), None)
                if chat is not None:
                    marker, _, retry = self.chat_cleanup.pop(chat)
                    warm_stop = None
                    self.browser_housekeeping = True
                elif self.on_demand and self.browser.session is not None and (self.gate or not self.chat_cleanup):
                    warm_stop = None
                    self.browser_housekeeping = True
                elif self.gate and (self.browser.session is not None or self.diagnostic=="captchaRequired"):
                    self.lock.wait(0.5)
                    continue
                elif (getattr(self.browser, "is_api", False)
                        and now >= self.browser.next_refresh and now >= self.warm_retry_at):
                    warm_stop = self.warm_stop = threading.Event()
                    self.browser.next_refresh = now + self.browser.refresh_seconds
                elif not self.on_demand and self.idle_seconds is None and self.browser.session is None and now >= self.warm_retry_at:
                    warm_stop = self.warm_stop = threading.Event()
                elif (self.idle_seconds is not None and self.browser.session is not None
                        and now - self.last_activity >= self.idle_seconds):
                    warm_stop = None
                    self.browser_housekeeping = True
                else:
                    self.lock.wait(0.5)
                    continue
            if warm_stop is not None:
                self._warm(warm_stop)
            else:
                try:
                    if chat is None:
                        self._close()
                    else:
                        self._delete_chat(chat, marker, retry)
                finally:
                    with self.lock:
                        self.browser_housekeeping = False
                        self.lock.notify_all()

    def _delete_chat(self, chat, marker, retry):
        with self.lock:
            if marker != self.marker or self.gate or self.shutting_down:
                return
        try:
            self.browser.delete_chat(chat)
            LOG.info("finance chat cleanup: deleted")
        except Exception as error:
            LOG.warning("finance chat cleanup failed (%s)", type(error).__name__)
            if retry:
                with self.lock:
                    self.chat_cleanup[chat] = (marker, time.monotonic() + 10, False)

    def _warm(self, stop):
        if self.heavy_gate:
            from heavy_resources import Deferred
            try:
                with self.heavy_gate.phase("MEM_BROWSER_START_MIB"):
                    self._warm_unlocked(stop)
            except (OSError, Deferred):
                with self.lock:
                    self.warm_stop = None
                    self.warm_retry_at = time.monotonic() + WARM_RETRY_SECONDS
                    self.lock.notify_all()
        else:
            self._warm_unlocked(stop)

    def _warm_unlocked(self, stop):
        started = time.monotonic()
        failure = reason = None
        try:
            self.browser.verify(stop)
        except BrowserFailure as error:
            failure, reason = error.status, error.reason
        except Exception:
            failure = "unavailable"
        if stop.is_set() or (failure and not (failure == "loginRequired" and self.idle_seconds is None)):
            self._close()
        with self.lock:
            self.diagnostic = reason or failure
            if failure == "loginRequired":
                self._pause_for_login(reason)
            self.warm_stop = None
            self.last_activity = time.monotonic()
            self.warm_retry_at = self.last_activity + WARM_RETRY_SECONDS
            self.lock.notify_all()
        if failure and not stop.is_set():
            LOG.warning("browser warmup failed (%s) %.2fs", failure, time.monotonic() - started)
        elif not stop.is_set():
            LOG.info("browser warmed %.2fs", time.monotonic() - started)

    def _pause_for_login(self, reason=None):
        if not self.gate:
            self.gate = "loginRequired"
            self.diagnostic = reason or self.gate
            try:
                write_state(self.gate_path, self.diagnostic)
            except OSError:
                LOG.error("could not persist browser authentication pause")

    @staticmethod
    def _release_heavy(operation):
        if operation.heavy is not None:
            phase, operation.heavy = operation.heavy, None
            phase.__exit__(None, None, None)

    def _release_prepared(self, status):
        operation = self.active
        operation.stop.set()
        self._store(operation.request, reply(operation.request, status))
        self._release_heavy(operation)
        self.active = None
        self.last_activity = time.monotonic()
        self.lock.notify_all()

    def _progress(self, operation, remote_id, accepted, partial_text, formatted_text):
        with self.lock:
            operation.candidate_id = remote_id or operation.candidate_id
            operation.accepted |= accepted
            operation.partial_text = partial_text if remote_id and accepted else None
            operation.partial_formatted_text = formatted_text if operation.partial_text else None

    def _in_progress(self, request, operation):
        phase = "prepared" if operation.phase == "prepared" else "inProgress"
        partial = operation.partial_text if operation.phase == "sending" and not operation.stop.is_set() else None
        return reply(request, phase, operation.accepted, remoteChatID=operation.candidate_id,
                     partialText=partial, partialFormattedText=operation.partial_formatted_text if partial else None,
                     mayHaveSent=operation.phase in {"sending", "reconciling"})

    def perform(self, request, action):
        oversized = request.prompt and len(request.prompt.encode()) > MAX_PROMPT_BYTES
        with self.lock:
            if request.account_marker != self.marker:
                return reply(request, "notAccepted")
            if request.source == "stateless" and action == "prepare" and (
                self.idle_seconds is not None or (self.browser.session is None and not self.on_demand) or self.warm_stop is not None
            ):
                return reply(request, "busy")
            if self.warm_stop is not None and action in {"prepare", "reconcile"}:
                ready = self.lock.wait_for(
                    lambda: self.warm_stop is None or self.gate or self.shutting_down, timeout=WARM_WAIT_SECONDS,
                )
                if not ready:
                    return reply(request, "unavailable")
                if request.account_marker != self.marker:
                    return reply(request, "notAccepted")
            cached = self._cached(request)
            current = self.active
            if current and current.request.id == request.id and current.request.binding != request.binding:
                return reply(request, "notAccepted")
            own = current is not None and current.request.id == request.id
            if (own and current.request.prompt_digest and request.prompt_digest
                    and current.request.prompt_digest != request.prompt_digest):
                return reply(request, "notAccepted")

            known_id = current.candidate_id if own else (cached or {}).get("remoteChatID")
            if request.candidate_id and known_id and request.candidate_id != known_id:
                return reply(request, "uncertain", mayHaveSent=True)

            if action == "status":
                if own:
                    return self._in_progress(request, current)
                return cached or reply(request, "uncertain")

            if action == "cancel":
                if own:
                    if current.phase == "prepared":
                        self._release_prepared("cancelled")
                        return reply(request, "cancelled")
                    current.stop.set()
                    return self._in_progress(request, current)
                if cached:
                    return cached
                result = reply(request, "cancelled")
                self._store(request, result)
                return result

            if self.shutting_down or self.gate:
                return reply(request, self.gate or "unavailable", diagnostic=self.diagnostic)
            if request.attachment_names and not getattr(self.browser, "supports_attachments", False):
                return reply(request, "attachmentsUnavailable")
            if oversized:
                if own and current.phase == "prepared":
                    self._release_prepared("inputTooLong")
                return reply(request, "inputTooLong")
            if self.browser_housekeeping:
                return reply(request, "busy")

            if action == "send":
                if not own or current.phase != "prepared":
                    if own:
                        return self._in_progress(request, current)
                    return cached or reply(request, "notAccepted")
                if current.deadline <= time.monotonic() or current.stop.is_set():
                    self._release_prepared("cancelled")
                    return reply(request, "cancelled")
                operation = current
                operation.request = request
                operation.phase = "sending"
            elif action == "prepare":
                if own:
                    return self._in_progress(request, current)
                if cached:
                    return cached
                if current:
                    return reply(request, "busy")
                operation = Operation(request, "preparing", candidate_id=request.remote_id)
                self.active = operation
            else:
                if own:
                    return self._in_progress(request, current)
                if cached and (cached["status"] == "completed" or not cached.get("mayHaveSent")):
                    return cached
                if current:
                    return reply(request, "busy")
                candidate = request.remote_id or known_id or request.candidate_id
                if not candidate:
                    return reply(request, "uncertain")
                operation = Operation(request, "reconciling", candidate_id=candidate)
                self.active = operation

        return self._run(operation)

    def _run(self, operation):
        request = operation.request
        start = time.monotonic()
        result = reply(request, "unavailable")

        def update(remote_id, accepted, partial_text=None, formatted_text=None):
            self._progress(operation, remote_id, accepted, partial_text, formatted_text)

        try:
            if self.heavy_gate and operation.heavy is None:
                from heavy_resources import Deferred
                need = ("MEM_BROWSER_START_MIB" if self.browser.session is None else
                        "MEM_WARM_VISION_MIB" if request.attachment_names else "MEM_WARM_TEXT_MIB")
                phase = self.heavy_gate.phase(need, wait=3 if request.source == "stateless" else 15)
                try:
                    phase.__enter__()
                except (Deferred, OSError):
                    raise BrowserFailure("busy") from None
                operation.heavy = phase
            if operation.phase == "preparing":
                prepared = self.browser.prepare(request, operation.stop)
                with self.lock:
                    if not operation.stop.is_set() and not self.gate and not self.shutting_down:
                        operation.prepared = prepared
                        # API transport preallocates an opaque chat ID so Swift can
                        # persist a candidate before an uncertain HTTP send.
                        operation.candidate_id = getattr(prepared, "remote_id", None) or operation.candidate_id
                        operation.phase = "prepared"
                        operation.deadline = time.monotonic() + self.prepared_ttl
                        LOG.info("operation %s preparing prepared %.2fs", request.id, time.monotonic() - start)
                        return self._in_progress(request, operation)
                raise BrowserFailure("cancelled")

            if operation.phase == "sending":
                answer = self.browser.send(request, operation.prepared, operation.stop, update)
            else:
                answer = self.browser.reconcile(replace(request, remote_id=operation.candidate_id), operation.stop, update)
            if request.source == "stateless":
                # Preserve the driver and validate a blank conversation before
                # making the Worker available to either client again.
                self.browser.verify(threading.Event())
            result = reply(request, "completed", True, remoteChatID=answer.remote_id,
                           remoteTail=answer.tail, text=answer.text, formattedText=answer.formatted_text, mayHaveSent=True)
        except BrowserFailure as error:
            # Selenium messages may include URLs or page content.
            cause = error.__cause__ or error.__context__
            LOG.warning("browser %s status=%s accepted=%s cause=%s", operation.phase, error.status,
                        error.accepted or operation.accepted, type(cause).__name__ if cause else "-")
            result = reply(request, error.status, error.accepted or operation.accepted,
                           remoteChatID=error.remote_id or operation.candidate_id,
                           retryAfterSeconds=error.retry_after, diagnostic=error.reason,
                           mayHaveSent=error.may_have_sent or operation.accepted or operation.phase == "reconciling")
        except Exception as error:
            LOG.warning("operation %s failed (%s)", request.id, type(error).__name__)
            maybe_sent = operation.phase != "preparing"
            result = reply(request, "uncertain" if maybe_sent else "unavailable", operation.accepted,
                           remoteChatID=operation.candidate_id, mayHaveSent=maybe_sent)

        rejected_before_send = (not result.get("mayHaveSent")
                                and result["status"] in {"chatUnavailable", "quota", "busy", "inputTooLong", "moderated"})
        awaiting_login = (result["status"] == "loginRequired" and self.idle_seconds is None
                          and not self.shutting_down and not operation.stop.is_set())
        if not awaiting_login and (operation.stop.is_set() or (result["status"] != "completed" and not rejected_before_send)):
            if (request.source=="stateless" and self.idle_seconds is None and self.browser.session is not None
                    and not self.shutting_down and not self.gate and result["status"]!="loginRequired"):
                try:
                    self.browser.verify(threading.Event())
                except Exception:
                    self._close()
            else:
                self._close()

        self._release_heavy(operation)
        with self.lock:
            self.diagnostic = (None if result["status"] == "completed" else
                               result.get("diagnostic", result["status"]))
            if result["status"] == "loginRequired":
                self._pause_for_login(result.get("diagnostic"))
            self._store(request, result)
            self.last_activity = time.monotonic()
            chat = result.get("remoteChatID")
            if (request.delete_chat and request.source == "stateless" and request.remote_id is None
                    and result.get("mayHaveSent") and chat and CHAT_ID.fullmatch(chat)):
                self.chat_cleanup[chat] = (request.account_marker, self.last_activity + random.uniform(0, 60), True)
            if self.browser.session is None:
                self.warm_retry_at = self.last_activity + WARM_RETRY_SECONDS
            self.active = None
            self.lock.notify_all()

        LOG.info("operation %s %s %s %.2fs", request.id, operation.phase, result["status"], time.monotonic() - start)
        return result

    def begin_maintenance(self):
        with self.lock:
            self.gate = "maintenance"
            self.diagnostic = None
            self.gate_revision += 1
            write_state(self.gate_path, self.gate)
            if self.active:
                if self.active.phase == "prepared":
                    self._release_prepared("cancelled")
                else:
                    self.active.stop.set()
                    return self._maintenance_reply("busy")
            if self.warm_stop is not None:
                self.warm_stop.set()
                self.lock.notify_all()
                return self._maintenance_reply("busy")
            if self.browser_housekeeping:
                return self._maintenance_reply("busy")
            self.browser_housekeeping = True
        self._close()
        with self.lock:
            self.browser_housekeeping = False
            self.lock.notify_all()
            return self._maintenance_reply("maintenance")

    def _maintenance_reply(self, status):
        response = {"version": 1, "status": status, "ready": status == "ready"}
        if self.marker:
            response["accountMarker"] = str(self.marker)
        return response

    def end_maintenance(self, *, verify, account_changed, abort):
        with self.lock:
            if not self.gate or self.shutting_down:
                return self._maintenance_reply("unavailable")
            if self.active or self.browser_housekeeping or self.warm_stop is not None:
                return self._maintenance_reply("busy")
            if abort:
                return self._maintenance_reply("maintenance")
            self.browser_housekeeping = True
            revision = self.gate_revision
        status = "ready"
        try:
            if not verify:
                raise BrowserFailure("maintenance")
            if self.heavy_gate:
                from heavy_resources import Deferred
                try:
                    with self.heavy_gate.phase("MEM_BROWSER_START_MIB"):
                        self.browser.verify(threading.Event())
                except (OSError, Deferred):
                    raise BrowserFailure("busy") from None
            else:
                self.browser.verify(threading.Event())
            with self.lock:
                if self.shutting_down or self.gate_revision != revision:
                    raise BrowserFailure("maintenance")
                if account_changed:
                    marker = uuid4()
                    write_state(self.marker_path, str(marker))
                    self.marker = marker
                    self.results.clear()
                self.gate_path.unlink(missing_ok=True)
                sync_directory(self.gate_path.parent)
                self.gate = None
                self.diagnostic = None
        except BrowserFailure as error:
            status = error.status
            with self.lock:
                self.diagnostic = error.reason or status
                if status == "loginRequired" and self.idle_seconds is None and revision == self.gate_revision:
                    try:
                        write_state(self.gate_path, self.diagnostic)
                        self.gate = "loginRequired"
                    except OSError:
                        LOG.error("could not persist browser authentication pause")
                        status = "maintenance"
        except BlockingIOError:
            status = "busy"
        except Exception as error:
            LOG.warning("browser authorization verification failed (%s)", type(error).__name__)
            status = "unavailable"
        finally:
            if status not in {"ready","loginRequired"} or self.idle_seconds is not None or self.on_demand:
                self._close()
            with self.lock:
                self.browser_housekeeping = False
                self.last_activity = time.monotonic()
                self.lock.notify_all()
        with self.lock:
            return self._maintenance_reply(status)

    def shutdown(self):
        with self.lock:
            self.shutting_down = True
            if self.active:
                if self.active.phase == "prepared":
                    self._release_prepared("cancelled")
                else:
                    self.active.stop.set()
            if self.warm_stop is not None:
                self.warm_stop.set()
            self.lock.notify_all()
            idle = self.lock.wait_for(
                lambda: self.active is None and self.warm_stop is None and not self.browser_housekeeping, timeout=28,
            )
        if idle:
            self._close()


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port, token, worker):
        if not AUTH_TOKEN.fullmatch(token):
            raise ValueError("invalid DEEPSEEK_WEB_WORKER_TOKEN")
        self.authorization = f"Bearer {token}".encode()
        self.worker = worker
        self.handlers = threading.BoundedSemaphore(16)
        super().__init__(("127.0.0.1", port), Handler)

    def process_request(self, request, client_address):
        if not self.handlers.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.handlers.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.handlers.release()

    def handle_error(self, request, client_address):
        LOG.warning("worker HTTP handler failed")


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(BODY_TIMEOUT)
        super().setup()

    def log_message(self, format, *args):
        pass

    def _respond(self, status, payload):
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, socket.timeout):
            pass

    def _authorized(self):
        tokens = self.headers.get_all("Authorization", [])
        if len(tokens) != 1 or not hmac.compare_digest(tokens[0].encode("utf-8"), self.server.authorization):
            self._respond(401, {"version": 1, "error": "unauthorized"})
            return False
        return True

    def do_GET(self):
        if not self._authorized():
            return
        if self.path == "/v1/health":
            payload = self.server.worker.health()
            if self.server.worker.integration:
                payload["turnVersion"] = 1
            self._respond(200, payload)
        else:
            self._respond(404, {"version": 1, "error": "not_found"})

    def _read_json(self):
        lengths = self.headers.get_all("Content-Length", [])
        if (self.headers.get_content_type() != "application/json" or len(lengths) != 1
                or self.headers.get("Transfer-Encoding") is not None or not lengths[0].isascii()
                or not lengths[0].isdecimal()):
            raise ValueError
        length = int(lengths[0])
        if not 0 < length <= MAX_HTTP_BYTES:
            raise ValueError
        data = self.rfile.read(length)
        if len(data) != length:
            raise ValueError
        return json.loads(data.decode("utf-8"), object_pairs_hook=unique_object)

    def do_POST(self):
        if not self._authorized():
            return
        worker = self.server.worker
        try:
            if self.path.startswith("/internal/turn/") and worker.integration:
                result = worker.integration.route(self.path.removeprefix("/internal/turn/"), self._read_json())
            elif self.path == "/v1/maintenance/start":
                payload = self._read_json()
                check_version(payload)
                if set(payload) != {"version"}:
                    raise ValueError
                result = worker.begin_maintenance()
            elif self.path in {"/v1/maintenance/finish", "/v1/maintenance/end"}:
                payload = self._read_json()
                check_version(payload)
                confirm = {key: payload.get(key, default) for key, default in
                           {"verify": True, "accountChanged": False, "abort": False}.items()}
                if set(payload) - confirm.keys() - {"version"} or any(type(value) is not bool for value in confirm.values()):
                    raise ValueError
                result = worker.end_maintenance(verify=confirm["verify"], account_changed=confirm["accountChanged"],
                                                abort=confirm["abort"])
            else:
                action = self.path.removeprefix("/v1/")
                if action not in {"prepare", "send", "status", "reconcile", "cancel"} or self.path != f"/v1/{action}":
                    self._respond(404, {"version": 1, "error": "not_found"})
                    return
                request = parse_request(self._read_json(), action)
                if worker.integration and not worker.integration.allows(request, action, self.headers.get("X-DeepSeek-Turn")):
                    result = reply(request, "notAccepted")
                else:
                    result = worker.perform(request, action)
            self._respond(200, result)
        except (ValueError, KeyError, AttributeError, TypeError, TimeoutError, RecursionError):
            self._respond(400, {"version": 1, "error": "invalid_request"})
        except OSError:
            self._respond(503, {"version": 1, "status": "unavailable", "ready": False})


def integer_env(name, default, lower, upper):
    value = int(os.getenv(name, str(default)))
    if not lower <= value <= upper:
        raise ValueError(f"invalid {name}")
    return value


def configure_finance(worker):
    if (os.getenv("FINBRIDGE_TURNS") == "true" or os.getenv("FINBRIDGE_ENABLED") == "true"
            or os.getenv("AI_WEB_CLIENTS")):
        from fin_worker import Integration
        try:
            worker.integration = Integration(worker, parse_request)
        except (OSError, ValueError, KeyError, TypeError) as error:
            LOG.warning("finance bridge unavailable at startup (%s)", type(error).__name__)


def main():
    logging.basicConfig(level=logging.INFO, format="%(name)s %(levelname)s %(message)s")
    profile = Path(os.environ["DEEPSEEK_WEB_PROFILE_DIR"])
    private_directory(profile)
    firefox = os.getenv("DEEPSEEK_WEB_FIREFOX_BINARY", "/usr/bin/firefox-esr")
    geckodriver = os.getenv("DEEPSEEK_WEB_GECKODRIVER_BINARY", "/usr/local/bin/geckodriver")
    backend = os.getenv("DEEPSEEK_WEB_BACKEND", "browser")
    if backend == "api":
        from api_backend import APIBackend
        browser = APIBackend(
            profile, firefox=firefox, geckodriver=geckodriver,
            key=os.environ["DEEPSEEK_WEB_WORKER_TOKEN"],
            auth_path=os.environ["DEEPSEEK_WEB_AUTH_PATH"],
            port=integer_env("DEEPSEEK_WEB_API_PORT", 9655, 1, 65535),
            deepthink=os.getenv("DEEPSEEK_WEB_DEEPTHINK") == "1",
            refresh_seconds=integer_env("DEEPSEEK_WEB_AUTH_REFRESH_SECONDS", 21600, 0, 86400),
            generation_seconds=integer_env("DEEPSEEK_WEB_GENERATION_SECONDS", 480, 1, 540),
        )
    elif backend == "browser":
        browser = Browser(
            profile, firefox=firefox, geckodriver=geckodriver,
            deepthink=os.getenv("DEEPSEEK_WEB_DEEPTHINK") == "1",
            generation_seconds=integer_env("DEEPSEEK_WEB_GENERATION_SECONDS", 240, 1, 480),
        )
    else:
        raise SystemExit("Invalid DEEPSEEK_WEB_BACKEND (expected browser or api)")
    if any(not os.access(binary, os.X_OK) for binary in (browser.firefox, browser.geckodriver)):
        raise SystemExit("Firefox ESR or geckodriver is missing for interactive re-login")
    port = integer_env("DEEPSEEK_WEB_WORKER_PORT", 8765, 1, 65535)
    idle_seconds = (None if os.getenv("DEEPSEEK_WEB_IDLE_SECONDS") == "never" and backend == "browser"
                    else integer_env("DEEPSEEK_WEB_IDLE_SECONDS", 60, 0, 3600)
                    if os.getenv("DEEPSEEK_WEB_IDLE_SECONDS") != "never" else 60)
    heavy_gate = None
    if os.getenv("HEAVY_LOCK") and backend == "browser":
        from heavy_resources import Gate, Memory
        heavy_gate = Gate(os.environ["HEAVY_LOCK"], Memory())
        browser.heavy_gate = heavy_gate
    worker = Worker(browser, idle_seconds=idle_seconds, heavy_gate=heavy_gate)
    configure_finance(worker)
    server = Server(port, os.environ["DEEPSEEK_WEB_WORKER_TOKEN"], worker)

    def terminate(signum, frame):
        threading.Thread(target=server.shutdown, name="http-shutdown", daemon=True).start()

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, terminate)
    try:
        server.serve_forever(0.2)
    finally:
        server.server_close()
        if worker.integration:
            worker.integration.close()
        worker.shutdown()
        if heavy_gate:
            heavy_gate.memory.stop.set()


if __name__ == "__main__":
    main()
