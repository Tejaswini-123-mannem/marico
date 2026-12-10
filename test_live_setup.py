"""Offline checks for the Gemini Live setup: model choice, config, text wire format, errors."""

import asyncio
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import main
from load_data import ROOT


class FakeModels:
    def __init__(self, models, error=None):
        self.models, self.error, self.calls = models, error, 0

    async def list(self, config=None):
        self.calls += 1
        if self.error:
            raise self.error

        async def pager():
            for name, actions in self.models:
                yield SimpleNamespace(name=name, supported_actions=actions)
        return pager()


class ModelResolutionTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        patcher = patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("GEMINI_LIVE_MODEL", None)
        main._resolved_model = None
        self.addCleanup(setattr, main, "_resolved_model", None)

    def test_prefers_the_newest_native_audio_model_that_supports_live(self):
        models = [
            ("models/gemini-2.0-flash", ["generateContent"]),
            ("models/gemini-live-2.5-flash-preview", ["bidiGenerateContent"]),
            ("models/gemini-2.5-flash-native-audio-preview-09-2025", ["bidiGenerateContent"]),
            ("models/gemini-2.5-flash-native-audio-preview-12-2025", ["bidiGenerateContent"]),
            ("models/gemini-2.5-flash-native-audio-dialog", ["generateContent"]),
        ]
        self.assertEqual(
            main.pick_live_model(models), "models/gemini-2.5-flash-native-audio-preview-12-2025"
        )

    def test_falls_back_to_a_live_name_and_then_to_the_default(self):
        self.assertEqual(
            main.pick_live_model([("models/gemini-live-2.5-flash", ["bidiGenerateContent"])]),
            "models/gemini-live-2.5-flash",
        )
        self.assertEqual(main.pick_live_model([("models/gemini-pro", ["generateContent"])]), main.DEFAULT_MODEL)
        self.assertEqual(main.pick_live_model([]), main.DEFAULT_MODEL)

    async def test_default_is_the_previous_model_without_calling_the_api(self):
        client = SimpleNamespace(models=FakeModels([("models/x-native-audio-1", ["bidiGenerateContent"])]))
        self.assertEqual(await main.resolve_live_model(client), "gemini-4-live")
        self.assertEqual(client.models.calls, 0)

    async def test_environment_variable_wins_without_calling_the_api(self):
        os.environ["GEMINI_LIVE_MODEL"] = "models/chosen"
        client = SimpleNamespace(models=FakeModels([]))
        self.assertEqual(await main.resolve_live_model(client), "models/chosen")
        self.assertEqual(client.models.calls, 0)

    async def test_a_key_pasted_into_the_model_variable_is_ignored_and_never_shown(self):
        os.environ["GEMINI_LIVE_MODEL"] = "AQ.NOT-A-REAL-KEY-JUST-TEST-DATA-0123456789"
        client = SimpleNamespace(models=FakeModels([("models/x-native-audio-1", ["bidiGenerateContent"])]))
        with self.assertLogs("main", "WARNING") as logs:
            model = await main.resolve_live_model(client)
        self.assertEqual(model, "gemini-4-live")
        self.assertNotIn("AQ.", "".join(logs.output))
        self.assertNotIn("AQ.", main.describe_live_failure(SimpleNamespace(code=1007), model))

    def test_model_name_shapes(self):
        for good in ("gemini-2.5-flash-native-audio-preview-12-2025", "models/gemini-live-2.5-flash"):
            self.assertTrue(main.MODEL_NAME.fullmatch(good), good)
        for bad in ("AQ.NOT-A-REAL-KEY", "has space", "x", "models/", "gemini_live"):
            self.assertFalse(main.MODEL_NAME.fullmatch(bad), bad)

    async def test_auto_looks_up_a_listed_model_once_and_caches_it(self):
        os.environ["GEMINI_LIVE_MODEL"] = "auto"
        client = SimpleNamespace(models=FakeModels([("models/x-native-audio-1", ["bidiGenerateContent"])]))
        self.assertEqual(await main.resolve_live_model(client), "models/x-native-audio-1")
        self.assertEqual(await main.resolve_live_model(client), "models/x-native-audio-1")
        self.assertEqual(client.models.calls, 1)

    async def test_a_failed_auto_listing_uses_the_default_and_backs_off_for_a_minute(self):
        os.environ["GEMINI_LIVE_MODEL"] = "auto"
        self.addCleanup(setattr, main, "_model_retry_at", 0.0)
        main._model_retry_at = 0.0
        client = SimpleNamespace(models=FakeModels([], error=RuntimeError("offline")))
        self.assertEqual(await main.resolve_live_model(client), main.DEFAULT_MODEL)
        self.assertEqual(await main.resolve_live_model(client), main.DEFAULT_MODEL)
        self.assertEqual(client.models.calls, 1)  # the second call did not wait on the API again
        self.assertIsNone(main._resolved_model)


class SessionConfigTest(unittest.TestCase):
    def setUp(self):
        self.config = main.session_config({"retailer_id": "R002", "replenishments": []})

    def test_native_audio_models_get_audio_only_with_both_transcriptions(self):
        self.assertEqual(self.config.response_modalities, ["AUDIO"])
        self.assertIsNotNone(self.config.input_audio_transcription)
        self.assertIsNotNone(self.config.output_audio_transcription)

    def test_every_tool_is_declared_with_valid_parameter_types(self):
        declarations = self.config.tools[0].function_declarations
        names = {declaration.name for declaration in declarations}
        self.assertEqual(names, set(main.TOOL_SPECS) | {"end_call"})
        for declaration in declarations:
            if declaration.parameters:
                for schema in declaration.parameters.properties.values():
                    self.assertIn(schema.type.value, {"STRING", "INTEGER", "BOOLEAN"})

    def test_brief_and_time_are_in_the_system_instruction(self):
        self.assertIn('"retailer_id":"R002"', self.config.system_instruction)
        self.assertIn("Current local time:", self.config.system_instruction)


class TextWireFormatTest(unittest.IsolatedAsyncioTestCase):
    async def test_dashboard_text_goes_out_as_realtime_input_text(self):
        frames = asyncio.Queue()
        browser = SimpleNamespace(receive=frames.get, send_json=AsyncMock())
        live = SimpleNamespace(
            receive=lambda: _never(), send_realtime_input=AsyncMock(), send_client_content=AsyncMock(),
        )
        bridge = main.LiveBridge(browser, live, None)
        frames.put_nowait({"type": "websocket.receive", "text": json.dumps({"type": "text", "text": " Hello "})})
        frames.put_nowait({"type": "websocket.receive", "text": json.dumps({"type": "end", "disposition": "no_answer"})})
        await asyncio.wait_for(bridge.run(), 1)
        live.send_realtime_input.assert_any_await(text="Hello")
        live.send_client_content.assert_not_awaited()

    def test_sdk_serialises_text_as_realtime_input(self):
        from google.genai import types
        message = types.LiveClientMessage(realtime_input=types.LiveClientRealtimeInput(text="hi"))
        self.assertEqual(message.model_dump(exclude_none=True), {"realtime_input": {"text": "hi"}})


async def _never():
    await asyncio.Event().wait()
    yield


class FailureMessageTest(unittest.TestCase):
    def test_codes_map_to_actionable_messages(self):
        model = "models/m"
        self.assertIn("1006", main.describe_live_failure(SimpleNamespace(code=1006), model))
        self.assertIn("GEMINI_LIVE_MODEL", main.describe_live_failure(SimpleNamespace(code=1006), model))
        self.assertIn("GEMINI_LIVE_MODEL", main.describe_live_failure(SimpleNamespace(code=404), model))
        self.assertIn("API key", main.describe_live_failure(SimpleNamespace(code=403), model))
        self.assertIn("quota", main.describe_live_failure(SimpleNamespace(code=429), model))
        self.assertIn("backend logs", main.describe_live_failure(RuntimeError("x"), model))


class EnvFileTest(unittest.TestCase):
    def test_env_file_fills_missing_variables_and_never_overrides(self):
        with TemporaryDirectory() as directory, patch.dict(os.environ, {"ALREADY_SET": "keep"}):
            path = Path(directory) / ".env"
            path.write_text(
                "# comment\nGEMINI_LIVE_MODEL_TEST='models/a'\nexport OTHER_TEST=\"two\"\nALREADY_SET=replace\nnonsense\n"
            )
            main.load_env_file(path)
            self.assertEqual(os.environ["GEMINI_LIVE_MODEL_TEST"], "models/a")
            self.assertEqual(os.environ["OTHER_TEST"], "two")
            self.assertEqual(os.environ["ALREADY_SET"], "keep")
            os.environ.pop("GEMINI_LIVE_MODEL_TEST"), os.environ.pop("OTHER_TEST")

    def test_missing_env_file_is_ignored(self):
        main.load_env_file(Path("/nonexistent/.env"))


class DashboardCachingTest(unittest.TestCase):
    def test_page_and_scripts_must_be_revalidated_on_every_load(self):
        from fastapi.testclient import TestClient
        client = TestClient(main.app)
        for path in ("/", "/static/app.js", "/static/styles.css"):
            with self.subTest(path=path):
                response = client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers["cache-control"], "no-cache")
        self.assertNotIn("cache-control", client.get("/api/retailers").headers)


class SmokeScriptTest(unittest.TestCase):
    def test_without_a_key_the_smoke_script_skips_with_exit_code_2(self):
        # Empty values stop a local .env file from supplying a real key during the test.
        env = {**os.environ, "GEMINI_API_KEY": "", "GOOGLE_API_KEY": ""}
        result = subprocess.run(
            [sys.executable, str(ROOT / "smoke_live.py")], capture_output=True, text=True, env=env, cwd=ROOT,
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("SKIPPED", result.stdout)


if __name__ == "__main__":
    unittest.main()


class SecondInstanceRefusedTest(unittest.TestCase):
    def test_a_second_call_to_a_retailer_already_on_a_call_is_refused_before_gemini(self):
        from datetime import datetime, timezone
        from fastapi.testclient import TestClient
        from call_planner import begin_attempt
        from load_data import build_database
        from tools import open_database
        with TemporaryDirectory() as directory:
            database = Path(directory) / "marico.db"
            build_database(ROOT / "Marico_Synthetic_Data.xlsx", database)
            with open_database(database) as connection:  # another instance already holds R002
                self.assertTrue(begin_attempt(
                    connection, "other-instance", "R002", datetime.now(timezone.utc), source="outbound",
                ))
            with patch.object(main, "DATABASE_PATH", database), patch.dict(os.environ, {"GEMINI_API_KEY": "test"}):
                with TestClient(main.app).websocket_connect("/ws/call") as socket:
                    socket.send_json({"type": "start", "retailer_id": "R002"})
                    events = [socket.receive_json(), socket.receive_json()]
        self.assertEqual(events[0]["type"], "brief")
        self.assertEqual(events[1]["type"], "error")
        self.assertIn("already on a call", events[1]["message"])
