"""Диагностика работающего процесса. В журнал попадают только технические метки."""
from __future__ import annotations

import asyncio
import itertools
import logging
import os
import sys
import threading
import time
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from uuid import uuid4

log = logging.getLogger("shopbot.runtime")
_runtime = ContextVar("bot_runtime", default=None)
_current = ContextVar("bot_stage", default=None)
_spans = itertools.count(1)
SLOW_SECONDS = 15
STALL_SECONDS = 5
CHECK_INTERVAL = 1
HEARTBEAT_SECONDS = 60


@contextmanager
def stage(name, *, trace=None):
    """name задаётся кодом. Один trace объединяет параллельные этапы операции."""
    if _runtime.get() is None:
        yield
        return
    parent = _current.get()
    trace = trace or (parent[0] if parent else uuid4().hex[:12])
    span = next(_spans)
    token = _current.set((trace, span))
    fields = f"trace={trace} span={span} stage={name}"
    started = time.monotonic()
    log.info("event=start %s", fields)

    def slow():
        log.warning("event=slow %s elapsed_ms=%d", fields, (time.monotonic() - started) * 1000)

    timer = asyncio.get_running_loop().call_later(SLOW_SECONDS, slow)
    status, error_info = "ok", "-"
    try:
        yield
    except asyncio.CancelledError:
        status = "cancelled"
        raise
    except Exception as error:
        tb = error.__traceback__
        while tb.tb_next is not None:
            tb = tb.tb_next
        code = tb.tb_frame.f_code
        status = "error"
        error_info = f"{type(error).__name__} at={os.path.basename(code.co_filename)}:{tb.tb_lineno}:{code.co_name}"
        raise
    finally:
        timer.cancel()
        _current.reset(token)
        level = logging.WARNING if status == "error" else logging.INFO
        log.log(level, "event=end %s status=%s error=%s elapsed_ms=%d",
                fields, status, error_info, (time.monotonic() - started) * 1000)


@asynccontextmanager
async def fetch_slot(slots):
    with stage("import.wait_slot"):
        await slots.acquire()
    try:
        yield
    finally:
        slots.release()


async def trace_handler(handler, event, data):
    name = data["handler"].callback.__name__
    with stage(f"handler.{name}", trace=f"u{data['event_update'].update_id}"):
        return await handler(event, data)


def source_result(source, outcome, http, ms):
    current = _current.get()
    if current is not None:
        trace, span = current
        log.info("event=source trace=%s span=%s source=%s outcome=%s http=%s elapsed_ms=%s",
                 trace, span, source, outcome, http if http is not None else "-", ms if ms is not None else "-")


def publication_result(outcome):
    current = _current.get()
    if current is not None:
        log.info("event=delivery trace=%s span=%s outcome=%s", *current, outcome)


def proxy_failure(method, route, error):
    if _runtime.get() is not None:
        current = _current.get()
        cause = getattr(error, "original", None) or error.__cause__ or error.__context__
        log.warning("event=proxy_error trace=%s method=%s route=%d error=%s cause=%s",
                    current[0] if current else "-", method, route, type(error).__name__,
                    type(cause).__name__ if cause else "-")


def _stack_location(thread_id):
    # Только координаты кода. Строки исходников и значения переменных могут содержать секреты.
    frame = sys._current_frames().get(thread_id)
    parts = []
    while frame is not None and len(parts) < 12:
        code = frame.f_code
        parts.append(f"{os.path.basename(code.co_filename)}:{frame.f_lineno}:{code.co_name}")
        frame = frame.f_back
    return ">".join(reversed(parts)) or "-"


class RuntimeDiagnostics:
    def __init__(self):
        self.last_tick = time.monotonic()
        self.last_heartbeat = self.last_tick
        self.last_poll_ok = None
        self.poll_failures = 0
        self.stop = threading.Event()

    async def telegram_request(self, make_request, bot, method):
        name = method.__api_method__
        if name != "getUpdates":
            with stage(f"telegram.{name}"):
                return await make_request(bot, method)

        # Пустой ответ long polling тоже подтверждает связь, даже когда боту никто не пишет.
        try:
            result = await make_request(bot, method)
        except Exception as error:
            self.poll_failures += 1
            if self.poll_failures == 1:
                log.warning("event=poll_error error=%s", type(error).__name__)
            raise
        self.last_poll_ok = time.monotonic()
        if self.poll_failures:
            log.info("event=poll_recovered failures=%d", self.poll_failures)
            self.poll_failures = 0
        return result

    def _tick(self):
        now = time.monotonic()
        self.last_tick = now
        if now - self.last_heartbeat >= HEARTBEAT_SECONDS:
            age = int(now - self.last_poll_ok) if self.last_poll_ok is not None else None
            level = logging.WARNING if age is None or age >= HEARTBEAT_SECONDS else logging.INFO
            log.log(level, "event=heartbeat poll_age_s=%s poll_failures=%d",
                    age if age is not None else "never", self.poll_failures)
            self.last_heartbeat = now
        self.timer = self.loop.call_later(CHECK_INTERVAL, self._tick)

    def _watch_loop(self, thread_id):
        stalled_tick = None
        while not self.stop.wait(CHECK_INTERVAL):
            tick = self.last_tick
            if stalled_tick is not None and tick != stalled_tick:
                log.info("event=loop_recovered")
                stalled_tick = None
            lag = time.monotonic() - tick
            if lag >= STALL_SECONDS and stalled_tick is None:
                log.warning("event=loop_stalled elapsed_ms=%d stack=%s", lag * 1000, _stack_location(thread_id))
                stalled_tick = tick

    @contextmanager
    def running(self):
        self.loop = asyncio.get_running_loop()
        thread = threading.Thread(target=self._watch_loop, args=(threading.get_ident(),),
                                  name="bot-loop-watchdog", daemon=True)
        self._tick()
        thread.start()
        token = _runtime.set(self)
        log.info("event=runtime_started")
        try:
            yield self
        finally:
            _runtime.reset(token)
            self.timer.cancel()
            self.stop.set()
            thread.join()
            log.info("event=runtime_stopped")


def poll_summary():
    runtime = _runtime.get()
    if runtime is None:
        return ""
    age = ("пока нет ответа" if runtime.last_poll_ok is None
           else f"ответ {int(time.monotonic() - runtime.last_poll_ok)} с назад")
    return f"\nTelegram getUpdates · {age} · ошибок подряд {runtime.poll_failures}"
