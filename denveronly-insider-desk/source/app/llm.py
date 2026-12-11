"""Claude, through the Claude Code CLI in headless mode, on the user's subscription.

Each call is `claude -p --output-format json --json-schema ...` with every built-in tool
removed (unless a caller asks for Read), so text from filings can't make it do anything:
the model can only return JSON matching the schema we gave it.

Auth is the subscription token from `claude setup-token` (CLAUDE_CODE_OAUTH_TOKEN) or a
login stored in CLAUDE_CONFIG_DIR. API-key variables are stripped from the child process
on purpose: the CLI prefers them over the subscription, and that would bill the API.
Do not add --bare: bare mode ignores subscription credentials.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import tempfile
import time
from typing import Any

from . import config, db

CLAUDE_BIN = os.environ.get("CLAUDE_BIN", "claude")
_STRIP = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK",
          "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY", "ANTHROPIC_PROFILE")

_lock = asyncio.Lock()  # one call at a time: gentle on subscription limits
_paused_until = 0.0
_pause_reason = ""


class ClaudeError(Exception):
    pass


class ClaudeUnavailable(ClaudeError):
    """Not usable right now (no login, limit reached, daily cap). Callers should retry later."""


def _pause(seconds: float, reason: str) -> None:
    global _paused_until, _pause_reason
    _paused_until, _pause_reason = time.time() + seconds, reason
    db.log("claude", f"paused {int(seconds // 60)} min: {reason}", "warn")


def resume() -> None:
    """Called when settings change, so a new token is tried immediately."""
    global _paused_until, _pause_reason
    _paused_until, _pause_reason = 0.0, ""


def calls_today() -> int:
    row = db.one("SELECT calls FROM ai_usage WHERE day=?", (db.today(),))
    return row["calls"] if row else 0


def status() -> dict[str, Any]:
    token = bool(config.get("claude_code_oauth_token")) or bool(os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"))
    stored = os.path.exists(os.path.join(_config_dir(), ".credentials.json"))
    cap = config.get("claude_daily_cap")
    used = calls_today()
    paused = _paused_until > time.time()
    if config.get("ai_mode") == "off":
        state, detail = "off", "Claude review is switched off; scoring is rule-based only."
    elif not (token or stored):
        state, detail = "setup", "No subscription token yet. Add one in Settings."
    elif paused:
        state, detail = "paused", _pause_reason
    elif used >= cap:
        state, detail = "capped", f"Daily cap of {cap} calls reached; resumes at midnight UTC."
    else:
        state, detail = "ok", ""
    return {
        "state": state, "detail": detail, "model": config.get("claude_model"),
        "calls_today": used, "daily_cap": cap,
        "paused_until": int(_paused_until) if paused else None,
        "last_ok_ts": db.kv_get("claude_last_ok_ts"),
    }


def available() -> bool:
    return status()["state"] == "ok"


def _config_dir() -> str:
    return os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(config.DATA_DIR, "claude")


def _env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _STRIP}
    token = config.get("claude_code_oauth_token")
    if token:
        env["CLAUDE_CODE_OAUTH_TOKEN"] = token
    elif not env.get("CLAUDE_CODE_OAUTH_TOKEN"):
        env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)  # empty value from compose: let stored login apply
    env["CLAUDE_CONFIG_DIR"] = _config_dir()
    env.setdefault("DISABLE_AUTOUPDATER", "1")
    env.setdefault("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "1")
    return env


def _parse_json_text(text: str) -> Any:
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start >= 0 and end > start:
            return json.loads(text[start:end + 1])
        raise


_NETWORK_WORDS = ("unable to connect", "econnre", "enotfound", "etimedout", "eai_again", "fetch failed",
                  "certificate", "socket hang up", "network")


def _classify_failure(res: dict[str, Any]) -> ClaudeError:
    errors = res.get("errors")
    msg = str(res.get("result") or ("; ".join(map(str, errors)) if isinstance(errors, list) else errors)
              or res.get("error") or res.get("subtype") or "unknown error")[:300]
    http = res.get("api_error_status")
    kind = str(res.get("api_error_type") or "")
    low = msg.lower()
    if http in (401, 403) or "authenticat" in low or "/login" in low or "not logged in" in low:
        if "not logged in" in low or "/login" in low:
            msg = ("Claude Code found no usable token. Paste the subscription token again in Settings "
                   f"(the whole string starting with sk-ant-oat01-). [{msg}]")
        elif "invalid" in low:
            msg = ("Anthropic rejected the token: it is incomplete, mistyped, expired or revoked. Run "
                   f"`claude setup-token` again and paste the whole token. [{msg}]")
        _pause(6 * 3600, f"Claude sign-in failed: {msg}")
        return ClaudeUnavailable(msg)
    if http == 404 or "selected model" in low or "model not found" in low:
        model = config.get("claude_model")
        msg = (f"Claude Code does not accept the model \"{model}\": it is misspelled or not included in your "
               f"subscription. In Settings set Model to haiku, sonnet, opus or fable. [{msg[:160]}]")
        _pause(6 * 3600, msg)
        return ClaudeUnavailable(msg)
    if http is None and any(w in low for w in _NETWORK_WORDS):
        _pause(5 * 60, f"Could not reach Anthropic from this container: {msg}")
        return ClaudeUnavailable(msg)
    if http == 429 or "rate_limit" in kind or "limit" in low:
        _pause(30 * 60, f"Subscription limit reached: {msg}")
        return ClaudeUnavailable(msg)
    if http == 529 or (isinstance(http, int) and http >= 500) or "overloaded" in low:
        _pause(5 * 60, f"Claude is busy: {msg}")
        return ClaudeUnavailable(msg)
    return ClaudeError(msg)


async def ask(prompt: str, schema: dict[str, Any], *, system: str, read_dir: str | None = None,
              timeout: int = 240, force: bool = False) -> dict[str, Any]:
    """Ask Claude for JSON matching `schema`. `read_dir` exposes one folder through the Read tool."""
    if not force and not available():
        raise ClaudeUnavailable(status()["detail"] or "Claude is not available")

    workdir = read_dir or os.path.join(tempfile.gettempdir(), "insider-desk-claude")
    os.makedirs(workdir, exist_ok=True)
    os.makedirs(_config_dir(), exist_ok=True)
    cmd = [
        CLAUDE_BIN, "-p",
        "--output-format", "json",
        "--json-schema", json.dumps(schema),
        "--model", str(config.get("claude_model")),
        "--system-prompt", system,
        "--tools", "Read" if read_dir else "",
        "--restricted",               # no code-running tools, file tools confined to the workdir
        "--strict-mcp-config",        # no MCP servers
        "--disable-slash-commands",
        "--no-session-persistence",
        "--permission-prompts", "none",  # nobody is here to approve anything: deny instead
    ]
    async with _lock:
        if not force and not available():
            raise ClaudeUnavailable(status()["detail"])
        db.run("INSERT INTO ai_usage(day,calls) VALUES(?,1) "
               "ON CONFLICT(day) DO UPDATE SET calls=calls+1", (db.today(),))
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, cwd=workdir, env=_env(),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE)
        except FileNotFoundError as e:
            _pause(3600, "the `claude` program is missing from the container")
            raise ClaudeUnavailable(str(e)) from e
        try:
            out, err = await asyncio.wait_for(proc.communicate(prompt.encode()), timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise ClaudeError(f"Claude did not answer within {timeout}s") from None

    text = out.decode(errors="replace").strip()
    try:
        # With --output-format json the last line is the result object.
        res = json.loads(text.splitlines()[-1]) if text else {}
    except json.JSONDecodeError:
        res = {}
    if not isinstance(res, dict) or res.get("type") != "result":
        detail = (err.decode(errors="replace").strip() or text)[:300]
        raise ClaudeError(f"unexpected output from claude (exit {proc.returncode}): {detail}")
    # A failed run still exits 0; the result object is the only reliable signal.
    if res.get("is_error"):
        raise _classify_failure(res)

    if cost := res.get("total_cost_usd"):
        db.run("UPDATE ai_usage SET cost_usd=cost_usd+? WHERE day=?", (float(cost), db.today()))
    data = res.get("structured_output")
    if data is None:
        try:
            data = _parse_json_text(str(res.get("result", "")))
        except (json.JSONDecodeError, ValueError):
            raise ClaudeError("Claude answered without valid JSON") from None
    if not isinstance(data, dict):
        raise ClaudeError("Claude answered with JSON that is not an object")
    db.kv_set("claude_last_ok_ts", db.now())
    return data


async def self_test() -> dict[str, Any]:
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}, "model": {"type": "string"}},
              "required": ["ok", "model"], "additionalProperties": False}
    resume()
    if status()["state"] == "setup":
        raise ClaudeError("No subscription token is saved yet. Paste the token from `claude setup-token` "
                          "(it starts with sk-ant-oat01-) and try again.")
    t = time.time()
    data = await ask("Reply with ok=true and the name of the model you are.", schema,
                     system="You are a connectivity check. Answer with the requested JSON only.",
                     timeout=90, force=True)
    return {"ok": bool(data.get("ok")), "model": data.get("model"), "seconds": round(time.time() - t, 1)}
