import asyncio
import importlib.util
import logging
import threading
import unittest
from unittest.mock import AsyncMock, patch

from aiogram import Bot, Dispatcher, Router
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import GetUpdates, SendPhoto
from aiogram.types import Update

import runtime_diagnostics as runtime
from diagnostics import event
from telegram_proxy import ProxySession


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_two_updates_keep_their_trace_through_nested_routers_and_bot_api(self):
        bot = Bot("42:test")
        self.addAsyncCleanup(bot.session.close)
        dp, router = Dispatcher(), Router()
        dp.message.middleware(runtime.trace_handler)
        dp.include_router(router)

        @router.message()
        async def handle(message):
            await asyncio.sleep(0)
            with runtime.stage("import.wb.storefront"):
                event("wb.detail", "blocked", http=403, detail="private-source-detail")
            return await message.answer("private-reply")

        def update(i):
            return Update.model_validate({
                "update_id": i,
                "message": {"message_id": i, "date": 1, "chat": {"id": 12345678, "type": "private"},
                            "text": "private-input"},
            }, context={"bot": bot})

        with self.assertLogs(runtime.log, "INFO") as journal, runtime.RuntimeDiagnostics().running() as diag:
            bot.session.middleware(diag.telegram_request)
            with patch.object(bot.session, "make_request", AsyncMock(return_value=True)) as send:
                results = await asyncio.gather(*(dp.feed_update(bot, update(i)) for i in (11, 22)))
        self.assertEqual(results, [True, True])
        self.assertEqual(send.await_count, 2)
        for trace in ("u11", "u22"):
            lines = [line for line in journal.output if f"trace={trace} " in line]
            for name in ("handler.handle", "import.wb.storefront", "telegram.sendMessage"):
                self.assertEqual(sum(f"stage={name}" in line for line in lines), 2)
            self.assertTrue(any("source=wb.detail outcome=blocked http=403" in line for line in lines))
        output = "\n".join(journal.output)
        for private in ("42:test", "private-input", "private-reply", "private-source-detail", "12345678"):
            self.assertNotIn(private, output)

    async def test_slow_stage_reports_before_completion_and_releases_slot_on_cancel(self):
        started = asyncio.Event()
        slots = asyncio.Semaphore(1)

        async def work():
            async with runtime.fetch_slot(slots):
                with runtime.stage("photo.download"):
                    started.set()
                    await asyncio.Future()

        with self.assertLogs(runtime.log, "INFO") as journal, runtime.RuntimeDiagnostics().running(), \
                patch.object(runtime, "SLOW_SECONDS", 0):
            task = asyncio.create_task(work())
            await started.wait()
            await asyncio.sleep(0)
            self.assertTrue(any("event=slow" in line and "stage=photo.download" in line for line in journal.output))
            self.assertFalse(task.done())
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertFalse(slots.locked())
            with self.assertRaises(ValueError):
                with runtime.stage("import.wb.storefront"):
                    raise ValueError("private-error")
        self.assertTrue(any("status=cancelled" in line for line in journal.output))
        self.assertTrue(any("status=error error=ValueError at=test_runtime_diagnostics.py:" in line
                            for line in journal.output))
        self.assertNotIn("private-error", "\n".join(journal.output))

    async def test_poll_counts_empty_success_and_consecutive_failures(self):
        with self.assertLogs(runtime.log, "INFO") as journal, runtime.RuntimeDiagnostics().running() as diag:
            request = AsyncMock(side_effect=[TimeoutError("private"), TimeoutError("private"), []])
            for _ in range(2):
                with self.assertRaises(TimeoutError):
                    await diag.telegram_request(request, None, GetUpdates())
            self.assertIn("ошибок подряд 2", runtime.poll_summary())
            self.assertIsNone(diag.last_poll_ok)
            self.assertEqual(await diag.telegram_request(request, None, GetUpdates()), [])
            self.assertIsNotNone(diag.last_poll_ok)
            self.assertEqual(diag.poll_failures, 0)
        self.assertEqual(sum("event=poll_error" in line for line in journal.output), 1)
        self.assertTrue(any("event=poll_recovered failures=2" in line for line in journal.output))
        self.assertNotIn("private", "\n".join(journal.output))
        self.assertEqual(runtime.poll_summary(), "")

    @unittest.skipUnless(importlib.util.find_spec("aiohttp_socks"), "требуются зависимости прокси")
    async def test_proxy_logs_failed_route_and_preserves_send_semantics(self):
        primary, backup = AsyncMock(timeout=60), AsyncMock(timeout=60)
        session = ProxySession([primary, backup])
        self.addAsyncCleanup(session.close)
        poll = GetUpdates()
        primary.make_request.side_effect = TimeoutError("private-address")
        backup.make_request.return_value = []
        with self.assertLogs(runtime.log, "INFO") as journal, runtime.RuntimeDiagnostics().running():
            self.assertEqual(await session.make_request(None, poll), [])
            self.assertEqual(session.active_number, 2)
            send = SendPhoto(chat_id=12345678, photo="private-file")
            backup.make_request.side_effect = TelegramNetworkError(send, "private-description")
            with runtime.stage("manual.publish"), self.assertRaises(TelegramNetworkError):
                await session.make_request(None, send)
        self.assertEqual(primary.make_request.await_count, 1)
        self.assertEqual(backup.make_request.await_count, 2)
        output = "\n".join(journal.output)
        self.assertIn("method=getUpdates route=1 error=TimeoutError", output)
        self.assertIn("method=sendPhoto route=2 error=TelegramNetworkError", output)
        self.assertNotIn("private", output)

    async def test_heartbeat_distinguishes_idle_polling_from_no_response(self):
        with self.assertLogs(runtime.log, "INFO") as journal, patch.object(runtime, "CHECK_INTERVAL", 0.01), \
                patch.object(runtime, "HEARTBEAT_SECONDS", 0.01), runtime.RuntimeDiagnostics().running() as diag:
            await asyncio.sleep(0.04)
            await diag.telegram_request(AsyncMock(return_value=[]), None, GetUpdates())
            await asyncio.sleep(0.04)
        self.assertTrue(any("event=heartbeat poll_age_s=never" in line for line in journal.output))
        self.assertTrue(any("event=heartbeat poll_age_s=0" in line for line in journal.output))

    async def test_watchdog_logs_while_event_loop_is_blocked(self):
        reported = threading.Event()

        class SignalOnStall(logging.Handler):
            def emit(self, record):
                if "event=loop_stalled" in record.getMessage():
                    reported.set()

        with self.assertLogs(runtime.log, "INFO") as journal, patch.object(runtime, "CHECK_INTERVAL", 0.02), \
                patch.object(runtime, "STALL_SECONDS", 0.1), runtime.RuntimeDiagnostics().running():
            handler = SignalOnStall()
            runtime.log.addHandler(handler)
            try:
                # Блокируем именно поток цикла, ожидая записи из сторожевого потока.
                self.assertTrue(reported.wait(3))
            finally:
                runtime.log.removeHandler(handler)
            await asyncio.sleep(0.1)
        stalls = [line for line in journal.output if "event=loop_stalled" in line]
        self.assertEqual(len(stalls), 1)
        self.assertIn("test_runtime_diagnostics.py:", stalls[0])
        self.assertTrue(any("event=loop_recovered" in line for line in journal.output))
