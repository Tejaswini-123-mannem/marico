"""Check startup and inactivity timeouts for live calls."""

import asyncio
import json
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from google.genai import types

from callback_queue import IST, callback_history
from load_data import ROOT, build_database
from main import LiveBridge, call_socket, claim_browser_callback
from tools import CallSession, open_database


class RetailerInactivityTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.browser_frames = asyncio.Queue()
        self.browser_events = asyncio.Queue()
        self.model_messages = asyncio.Queue()
        browser = SimpleNamespace(receive=self.browser_frames.get, send_json=self.browser_events.put)
        self.live = SimpleNamespace(
            receive=self.receive_model_messages,
            send_realtime_input=AsyncMock(),
        )
        self.bridge = LiveBridge(browser, self.live, None)

    async def receive_model_messages(self):
        while True:
            yield await self.model_messages.get()

    def queue_transcript(self, *, retailer=None, agent=None):
        self.model_messages.put_nowait(types.LiveServerMessage(
            server_content={
                "input_transcription": {"text": retailer} if retailer is not None else None,
                "output_transcription": {"text": agent} if agent is not None else None,
            },
        ))

    def queue_browser_event(self, **event):
        self.browser_frames.put_nowait({"type": "websocket.receive", "text": json.dumps(event)})

    async def test_silent_microphone_and_agent_output_do_not_keep_call_open(self):
        self.browser_frames.put_nowait({"type": "websocket.receive", "bytes": b"\x00\x00"})
        self.queue_transcript(retailer=" ", agent="Hello, are you still there?")
        with patch("main.RETAILER_IDLE_SECONDS", 0.05), patch.object(
            self.bridge, "note_retailer_activity", wraps=self.bridge.note_retailer_activity
        ) as activity:
            self.assertEqual(await asyncio.wait_for(self.bridge.run(), 1), "inactive")
        activity.assert_not_called()
        self.assertTrue(any("audio" in call.kwargs for call in self.live.send_realtime_input.await_args_list))
        self.assertIsNone(self.bridge.retailer_idle_timeout)
        self.assertIsNone(self.bridge.retailer_answered_at)

    async def test_retailer_text_and_speech_move_the_deadline(self):
        with patch("main.RETAILER_IDLE_SECONDS", 10):
            call = asyncio.create_task(self.bridge.run())
            try:
                await asyncio.sleep(0)
                initial_deadline = self.bridge.retailer_idle_timeout.when()

                self.queue_browser_event(type="text", text="Could you check the stock?")
                text_event = await asyncio.wait_for(self.browser_events.get(), 1)
                self.assertEqual(text_event["source"], "text")
                after_text = self.bridge.retailer_idle_timeout.when()
                self.assertGreater(after_text, initial_deadline)
                first_answer = self.bridge.retailer_answered_at
                self.assertIsNotNone(first_answer)

                self.queue_transcript(retailer="One more case, please.")
                speech_event = await asyncio.wait_for(self.browser_events.get(), 1)
                self.assertEqual(speech_event["speaker"], "retailer")
                self.assertGreater(self.bridge.retailer_idle_timeout.when(), after_text)
                self.assertEqual(self.bridge.retailer_answered_at, first_answer)
                self.queue_browser_event(type="end", disposition="no_answer")
                self.assertEqual(await asyncio.wait_for(call, 1), "ended")
            finally:
                if not call.done():
                    call.cancel()
                    await asyncio.gather(call, return_exceptions=True)

    async def test_explicit_no_answer_ends_only_an_unanswered_call(self):
        self.queue_browser_event(type="end", disposition="no_answer")
        self.assertEqual(await asyncio.wait_for(self.bridge.run(), 1), "no_answer")
        self.assertIsNone(self.bridge.retailer_answered_at)


class OrderApprovalTest(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = Path(cls.enterClassContext(TemporaryDirectory()))
        cls.seed = cls.directory / "seed.db"
        build_database(ROOT / "Marico_Synthetic_Data.xlsx", cls.seed)

    def setUp(self):
        self.database = self.directory / f"{self._testMethodName}.db"
        self.database.write_bytes(self.seed.read_bytes())
        async def run_inline(operation, *args, **kwargs):
            return operation(*args, **kwargs)

        self.enterContext(patch("main.asyncio.to_thread", side_effect=run_inline))
        self.browser_frames = asyncio.Queue()
        self.browser = SimpleNamespace(send_json=AsyncMock(), receive=self.browser_frames.get)
        self.live = SimpleNamespace(send_tool_response=AsyncMock(), send_realtime_input=AsyncMock())
        self.bridge = LiveBridge(self.browser, self.live, CallSession("R002", self.database))

    async def tool(self, name, **arguments):
        call = types.FunctionCall(id=str(len(self.bridge.tool_results)), name=name, args=arguments)
        await self.bridge.handle_tool_calls([call])
        return self.bridge.tool_results[call.id].response

    async def model_content(self, **fields):
        messages = [types.LiveServerMessage(server_content=fields)]

        async def receive():
            while messages:
                yield messages.pop()

        self.live.receive = receive
        await self.bridge.receive_model()

    async def typed_reply(self, reply):
        self.browser_frames.put_nowait({
            "type": "websocket.receive", "text": json.dumps({"type": "text", "text": reply}),
        })
        self.browser_frames.put_nowait({"type": "websocket.disconnect"})
        await self.bridge.receive_browser()

    async def add_item(self, quantity=2):
        result = await self.tool("update_cart_item", sku_id="P001", quantity=quantity, unit_mentioned="pieces")
        self.assertEqual(result["status"], "OK")

    async def read_back(self, **completion):
        await self.tool("get_cart_summary")
        await self.model_content(
            output_transcription={"text": "Here is your order summary. Please confirm.", "finished": True},
            **(completion or {"turn_complete": True}),
        )

    async def assert_needs_approval(self):
        result = await self.tool("confirm_and_submit_order", retailer_confirmed=True)
        self.assertEqual(result["status"], "RETAILER_APPROVAL_REQUIRED")

    async def test_early_claim_and_unfinished_transcript_cannot_commit(self):
        await self.add_item()
        await self.typed_reply("Yes")
        await self.tool("get_cart_summary")
        await self.assert_needs_approval()
        await self.read_back(interaction_status=types.InteractionStatus.IDLE)
        await self.model_content(input_transcription={"text": "जी ", "finished": False})
        await self.assert_needs_approval()
        await self.model_content(input_transcription={"text": "हाँ।", "finished": True})
        result = await self.tool("confirm_and_submit_order", retailer_confirmed=True)
        self.assertEqual(result["status"], "CONFIRMED")
        await self.assert_needs_approval()
        with open_database(self.database) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM orders").fetchone()[0], 1)

    async def test_cart_revision_and_qualified_reply_require_new_approval(self):
        await self.add_item()
        await self.read_back()
        await self.typed_reply("Yes")
        await self.add_item(quantity=3)
        await self.assert_needs_approval()
        await self.read_back()
        await self.typed_reply("Yes, but change the quantity.")
        await self.assert_needs_approval()
        await self.read_back()
        await self.typed_reply("Confirm order.")
        result = await self.tool("confirm_and_submit_order", retailer_confirmed=True)
        self.assertEqual(result["status"], "CONFIRMED")
        self.assertEqual(result["items"][0]["quantity"], 3)

    async def test_interrupted_readback_and_retracted_approval_stay_unconfirmed(self):
        await self.add_item()
        await self.tool("get_cart_summary")
        await self.model_content(output_transcription={"text": "Here is your order summary"})
        await self.model_content(interrupted=True, turn_complete=True)
        await self.typed_reply("Yes")
        await self.assert_needs_approval()
        await self.read_back()
        await self.typed_reply("Yes")
        await self.typed_reply("Wait, no")
        await self.assert_needs_approval()
        with open_database(self.database) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM orders").fetchone()[0], 0)


class CallStartupTest(unittest.IsolatedAsyncioTestCase):
    async def test_provider_setup_timeout_releases_client_and_explains_failure(self):
        browser = SimpleNamespace(
            headers={},
            accept=AsyncMock(),
            receive=AsyncMock(return_value={
                "type": "websocket.receive", "text": '{"type":"start","retailer_id":"R002"}',
            }),
            send_json=AsyncMock(),
            close=AsyncMock(),
        )
        client_closed = asyncio.Event()

        @asynccontextmanager
        async def blocked_connection(**kwargs):
            await asyncio.Future()
            yield

        @asynccontextmanager
        async def provider_client():
            try:
                yield SimpleNamespace(live=SimpleNamespace(connect=blocked_connection))
            finally:
                client_closed.set()

        async def run_inline(operation, *args, **kwargs):
            return operation(*args, **kwargs)

        with (
            patch.dict(os.environ, {"GEMINI_API_KEY": "test-only"}),
            patch("main.GEMINI_CONNECT_SECONDS", 0.03),
            patch("main.asyncio.to_thread", side_effect=run_inline),
            patch("main.build_pre_call_brief", return_value={"blocked": False}),
            patch("main.CallSession"),
            patch("main.begin_browser_attempt", return_value=True),
            patch("main.finish_browser_attempt"),
            patch("main.genai.Client", return_value=SimpleNamespace(aio=provider_client())),
        ):
            await asyncio.wait_for(call_socket(browser), 2)

        events = [item.args[0] for item in browser.send_json.await_args_list]
        self.assertEqual([event["type"] for event in events], ["brief", "connecting", "error"])
        self.assertIn("Gemini took too long", events[-1]["message"])
        self.assertTrue(client_closed.is_set())
        browser.close.assert_awaited_once_with(code=1011)


class CallbackAdmissionTest(unittest.TestCase):
    def test_two_browser_claims_share_one_distributor_slot_without_stranding_the_loser(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        database = directory / "callbacks.db"
        build_database(ROOT / "Marico_Synthetic_Data.xlsx", database)
        now = datetime(2026, 12, 10, 17, 30, tzinfo=IST)
        clock = lambda: now.replace(hour=17, minute=0)
        sessions = [CallSession(retailer, database, clock=clock) for retailer in ("R002", "R005")]
        callback_ids = [
            session.schedule_callback("2026-12-10 17:15 IST", "Follow up")["callback_id"]
            for session in sessions
        ]
        with (
            patch("main.DATABASE_PATH", database),
            patch("main.datetime", SimpleNamespace(now=lambda tz: now.astimezone(tz))),
            patch.dict(os.environ, {"MARICO_MAX_CALLS_PER_DISTRIBUTOR": "1", "REDIS_URL": ""}),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            contenders = [executor.submit(claim_browser_callback, callback_id, session)
                          for callback_id, session in zip(callback_ids, sessions)]
            self.assertEqual(sum(job.result() is not None for job in contenders), 1)
            with open_database(database) as connection:
                callbacks = callback_history(connection, now)
                self.assertCountEqual([row["status"] for row in callbacks], ["in_progress", "scheduled"])
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM call_attempts").fetchone()[0], 1)
