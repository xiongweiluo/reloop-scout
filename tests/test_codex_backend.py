"""Credential isolation and failure behavior for the subscription transport."""
import json
import os
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from recovery.codex import MODEL, infer
from recovery.llm import AgentUnavailable, _client, api_key, ask_agent, model_name
from recovery.case_evaluation import agent_answer, load_cards


class CodexBackendTests(unittest.TestCase):
    def test_conflicting_key_never_reaches_sdk_or_cli(self):
        events = [dict(type="item.completed", item=dict(type="agent_message", text="Observed.")),
                  dict(type="turn.completed", usage={"input_tokens": 4, "output_tokens": 2})]
        login = subprocess.CompletedProcess([], 0, "", "Logged in using ChatGPT\n")
        reply = subprocess.CompletedProcess([], 0, "\n".join(map(json.dumps, events)), "")
        with patch.dict(os.environ, RECOVERY_MODEL_BACKEND="codex", OPENAI_API_KEY="test-only",
                        OPENAI_MODEL="wrong", CODEX_API_KEY="test-only", SYSTEMROOT="test-windows-root"), patch(
                "recovery.codex.subprocess.run", side_effect=[login, reply]) as run:
            self.assertIsNone(api_key())
            self.assertEqual(model_name(), MODEL)
            with self.assertRaises(AgentUnavailable):
                _client()
            metrics = {}
            self.assertEqual(agent_answer(load_cards("gallery")["G03"], metrics), ("Observed.", MODEL))
            self.assertEqual(len(metrics["photos"]), 3)
            for call in run.call_args_list:
                child_env = call.kwargs["env"]
                self.assertTrue(set(child_env) <= {"HOME", "PATH", "LANG", "TMPDIR", "SYSTEMROOT"})
                self.assertEqual(child_env["SYSTEMROOT"], "test-windows-root")

    def test_repeated_draft_call_returns_the_saved_id_once(self):
        snapshot = {"case_id": "sample"}
        call = SimpleNamespace(type="function_call", name="create_ticket", call_id="call-1",
                               arguments='{"route_id":"hold_for_inspection"}')
        reply = SimpleNamespace(output=[call], output_text="")
        client = Mock()
        client.responses.create.return_value = reply
        with patch("recovery.llm.codex_mode", return_value=False), patch("recovery.llm._client", return_value=client), \
             patch("recovery.llm._instructions", return_value=""), patch("recovery.llm._dispatch") as execute:
            execute.return_value = {"ok": True, "ticket_id": "RT-001"}
            answer, used = ask_agent([], snapshot, Mock(), Mock())
        self.assertIn("Draft RT-001 saved", answer)
        self.assertEqual(used, ["create_ticket"])
        self.assertEqual(client.responses.create.call_count, 2)
        execute.assert_called_once()

    def test_offline_login_and_quota_stop(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, RECOVERY_MODEL_BACKEND="codex"):
            with patch.dict(os.environ, RECOVERY_OFFLINE="1"), patch("recovery.codex.subprocess.run") as run:
                with self.assertRaisesRegex(RuntimeError, "Offline"):
                    infer("x", None, tmp)
                run.assert_not_called()
            with patch("recovery.codex.subprocess.run", return_value=subprocess.CompletedProcess([], 0, "API key", "")) as run:
                with self.assertRaisesRegex(RuntimeError, "ChatGPT login"):
                    infer("x", None, tmp)
                self.assertEqual(run.call_count, 1)
            with patch("recovery.codex.subprocess.run", side_effect=[
                    subprocess.CompletedProcess([], 0, "Logged in using ChatGPT", ""),
                    subprocess.CompletedProcess([], 1, "", "usage_limit_reached")]) as run:
                with self.assertRaisesRegex(RuntimeError, "usage limit"):
                    infer("x", None, tmp)
                self.assertEqual(run.call_count, 2)
