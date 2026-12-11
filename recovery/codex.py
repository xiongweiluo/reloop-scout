"""Subscription-authenticated local transport for isolated Recovery Desk model turns."""

import json
import os
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

MODEL = "Codex default"


class CodexTimeout(RuntimeError):
    """The CLI failed to return within its configured deadline."""


def session_error(detail):
    text = detail.lower()
    if any(term in text for term in ("quota", "usage limit", "rate limit", "usage_limit", "429")):
        return "Codex usage limit reached. Resume when subscription capacity is available."
    if any(term in text for term in ("401", "unauthorized", "authentication", "expired", "sign in", "login")):
        return "Codex authentication expired. Sign in with ChatGPT and retry."
    return "The local Codex request failed. Check the CLI connection before retrying."


def infer(prompt, photo, directory, *, output_schema=None, timeout=180):
    from recovery.llm import codex_mode, offline_mode
    if offline_mode():
        raise RuntimeError("Offline mode disables model execution.")
    if not codex_mode():
        raise RuntimeError("The Codex backend is disabled.")
    # Windows needs SystemRoot when the child inherits an explicit environment.
    env = {key: os.environ[key] for key in ("HOME", "PATH", "TMPDIR", "LANG", "SYSTEMROOT") if key in os.environ}
    def run_cli(args, **kwargs):
        try:
            return subprocess.run(args, env=env, cwd=directory, capture_output=True, text=True, **kwargs)
        except FileNotFoundError as exc:
            raise RuntimeError("Local Codex CLI was not found.") from exc
        except subprocess.TimeoutExpired as exc:
            raise CodexTimeout("Local Codex timed out. The request stopped.") from exc

    login = run_cli(["codex", "login", "status"], timeout=15)
    if login.returncode or "Logged in using ChatGPT" not in (login.stdout + login.stderr).splitlines():
        raise RuntimeError("Codex requires an active ChatGPT login. Run codex login and sign in with ChatGPT.")
    args = [
        "codex",
        "exec",
        "--ephemeral",
        "--ignore-user-config",
        "--skip-git-repo-check",
        "--sandbox",
        "read-only",
        "-c",
        'web_search="disabled"',
        "-c",
        "features.shell_tool=false",
        "-c",
        'model_reasoning_effort="low"',
        "-c",
        'forced_login_method="chatgpt"',
        "--json",
    ]
    if output_schema is not None:
        schema_path = Path(directory) / "response-schema.json"
        schema_path.write_text(json.dumps(output_schema))
        args.extend(["--output-schema", str(schema_path)])
    if photo:
        for path in photo if isinstance(photo, (list, tuple)) else [photo]:
            args.extend(["--image", str(path)])
    run = run_cli([*args, "-"], input=prompt, timeout=timeout)
    if run.returncode:
        raise RuntimeError(session_error(run.stderr + run.stdout))
    answer, usage = "", None
    for line in run.stdout.splitlines():
        event = json.loads(line)
        if event.get("type") in ("error", "turn.failed"):
            raise RuntimeError(session_error(json.dumps(event)))
        item = event.get("item", {})
        if item and item.get("type") not in ("agent_message", "reasoning"):
            raise RuntimeError(
                "Rejected a non-blind model action: " + str(item.get("type"))
            )
        if event["type"] == "item.completed" and item.get("type") == "agent_message":
            answer = item["text"]
        if event["type"] == "turn.completed":
            usage = event["usage"]
    if not answer.strip() or not usage:
        raise RuntimeError("Incomplete inference output or missing token usage.")
    return answer, usage


class CliResponses:
    """Use real model output with the desk's existing tool dispatcher via an SDK-shaped transport."""

    def __init__(self):
        self.responses = self
        self.calls = []
        self.usages = []

    def create(self, *, instructions, input, tools, **kwargs):
        conversation = [
            vars(msg) if isinstance(msg, SimpleNamespace) else msg for msg in input
        ]
        prompt = (
            "Act as the Recovery Desk assistant. Choose tools using this JSON protocol. "
            "Return only a JSON object with calls (array of objects with name and arguments) "
            "and text (string). Group independent lookups in a single response. "
            "After successful draft creation, return no more calls.\n"
            + instructions
            + "\nTools: "
            + json.dumps(tools)
            + "\nHistory: "
            + json.dumps(conversation)
        )
        with tempfile.TemporaryDirectory() as folder:
            reply, usage = infer(prompt, None, folder)
        self.usages.append(usage)
        payload = json.loads(
            reply.strip().removeprefix("```json").removesuffix("```").strip()
        )
        calls = []
        for call in payload["calls"]:
            if call["name"] not in {t["name"] for t in tools}:
                raise ValueError("Unknown model-selected tool")
            self.calls.append(call["name"])
            calls.append(
                SimpleNamespace(
                    type="function_call",
                    name=call["name"],
                    arguments=json.dumps(call["arguments"]),
                    call_id=str(uuid4()),
                )
            )
        return SimpleNamespace(output=calls, output_text=payload["text"])
