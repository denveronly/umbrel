import time

import pytest

from app import config, db, llm

SCHEMA = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}


async def test_call_shape_and_subscription_only_auth(fake_claude, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api-should-never-be-used")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "nope")
    fake_claude.reply({"ok": True})
    assert await llm.ask("hello", SCHEMA, system="sys") == {"ok": True}
    call = fake_claude.calls()[0]
    argv = call["argv"]
    assert argv[0] == "-p" and call["stdin"] == "hello"
    assert argv[argv.index("--output-format") + 1] == "json"
    assert argv[argv.index("--tools") + 1] == ""               # no tools at all
    assert argv[argv.index("--model") + 1] == "sonnet"
    assert argv[argv.index("--permission-prompts") + 1] == "none"
    assert "--restricted" in argv and "--strict-mcp-config" in argv and "--no-session-persistence" in argv
    assert "--bare" not in argv                                # bare mode ignores subscription login
    assert "--dangerously-skip-permissions" not in argv
    # the subscription token is passed; API-key variables are withheld so nothing bills the API
    assert call["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == "sk-ant-oat01-test-token-0000000000000000-1234"
    assert "ANTHROPIC_API_KEY" not in call["env"] and "ANTHROPIC_AUTH_TOKEN" not in call["env"]
    assert call["env"]["CLAUDE_CONFIG_DIR"].endswith("/claude")
    assert llm.calls_today() == 1 and llm.status()["state"] == "ok"


async def test_read_tool_only_when_a_folder_is_shared(fake_claude, tmp_path):
    fake_claude.reply({"ok": True})
    await llm.ask("read it", SCHEMA, system="sys", read_dir=str(tmp_path))
    call = fake_claude.calls()[0]
    assert call["argv"][call["argv"].index("--tools") + 1] == "Read" and call["cwd"] == str(tmp_path)


async def test_falls_back_to_result_text_when_structured_output_is_missing(fake_claude):
    fake_claude.reply(None, structured_output=None, result='```json\n{"ok": true}\n```')
    assert await llm.ask("x", SCHEMA, system="s") == {"ok": True}
    fake_claude.reply(None, structured_output=None, result="I cannot help with that.")
    with pytest.raises(llm.ClaudeError):
        await llm.ask("x", SCHEMA, system="s")


@pytest.mark.parametrize("over,expect", [
    ({"api_error_status": 401, "api_error_type": "authentication_error",
      "result": "Failed to authenticate. API Error: 401 OAuth access token is invalid."}, "sign-in failed"),
    ({"api_error_status": 429, "api_error_type": "rate_limit_error", "result": "You've hit your limit"}, "limit reached"),
    ({"api_error_status": 529, "result": "Overloaded"}, "busy"),
])
async def test_failures_pause_instead_of_hammering(fake_claude, over, expect):
    fake_claude.reply(None, is_error=True, **over)        # note: the real CLI exits 0 on these
    with pytest.raises(llm.ClaudeUnavailable):
        await llm.ask("x", SCHEMA, system="s")
    st = llm.status()
    assert st["state"] == "paused" and expect in st["detail"].lower()
    with pytest.raises(llm.ClaudeUnavailable):            # second call doesn't even start the program
        await llm.ask("x", SCHEMA, system="s")
    assert len(fake_claude.calls()) == 1
    llm.resume()
    assert llm.status()["state"] == "ok"


async def test_daily_cap_and_setup_states(fake_claude):
    fake_claude.reply({"ok": True})
    config.set_many({"claude_daily_cap": 2})
    await llm.ask("1", SCHEMA, system="s")
    await llm.ask("2", SCHEMA, system="s")
    assert llm.status()["state"] == "capped"
    with pytest.raises(llm.ClaudeUnavailable):
        await llm.ask("3", SCHEMA, system="s")
    config.set_many({"claude_daily_cap": 150, "ai_mode": "off"})
    assert llm.status()["state"] == "off"


def test_not_connected_without_token():
    assert llm.status()["state"] == "setup" and not llm.available()


async def test_missing_binary_is_reported_not_crashed(fake_claude, monkeypatch):
    monkeypatch.setattr(llm, "CLAUDE_BIN", "/nonexistent/claude")
    with pytest.raises(llm.ClaudeUnavailable):
        await llm.ask("x", SCHEMA, system="s")
    assert "missing" in llm.status()["detail"]


def test_network_failures_pause_briefly_instead_of_burning_calls():
    config.set_many({"claude_code_oauth_token": "sk-ant-oat01-test-token-0000000000000000-1234"})
    err = llm._classify_failure({"is_error": True, "result": "API Error: Unable to connect to API: "
                                 "Self-signed certificate detected (SELF_SIGNED_CERT_IN_CHAIN)."})
    assert isinstance(err, llm.ClaudeUnavailable)
    st = llm.status()
    assert st["state"] == "paused" and "Could not reach Anthropic" in st["detail"]
    assert st["paused_until"] - time.time() < 6 * 60
    llm.resume()


def test_sign_in_failures_explain_what_to_do():
    config.set_many({"claude_code_oauth_token": "sk-ant-oat01-test-token-0000000000000000-1234"})
    e = llm._classify_failure({"is_error": True, "api_error_status": 401, "result": "Not logged in · Please run /login"})
    assert isinstance(e, llm.ClaudeUnavailable) and "Paste the subscription token again" in str(e)
    llm.resume()
    e = llm._classify_failure({"is_error": True, "api_error_status": 401,
                               "result": "Failed to authenticate. API Error: 401 OAuth access token is invalid."})
    assert "rejected the token" in str(e) and "setup-token" in str(e)
    llm.resume()


def test_errors_reported_as_a_list_are_not_swallowed():
    e = llm._classify_failure({"is_error": True, "subtype": "error_during_execution",
                               "errors": ["Something specific went wrong."]})
    assert "Something specific went wrong." in str(e)


@pytest.mark.parametrize("typed,stored", [
    ("Fable 5.2", "claude-fable-5-2"), ("Claude Opus 5.5", "claude-opus-5-5"), ("sonnet 5", "claude-sonnet-5"),
    ("Sonnet", "sonnet"), ("  fable ", "fable"), ("claude-haiku-5-5", "claude-haiku-5-5"),
    ("claude-opus-4-8[1m]", "claude-opus-4-8[1m]"),
])
def test_model_names_typed_by_a_person_become_what_the_cli_accepts(typed, stored):
    config.set_many({"claude_model": typed})
    assert config.get("claude_model") == stored


def test_a_model_name_saved_by_an_older_version_is_repaired_and_nonsense_is_refused():
    import json
    db.run("INSERT INTO settings(key,value) VALUES('claude_model',?)", (json.dumps("Fable 5.2"),))
    assert config.get("claude_model") == "claude-fable-5-2"
    with pytest.raises(ValueError, match="no spaces"):
        config.set_many({"claude_model": "the best one please"})


def test_a_refused_model_pauses_claude_instead_of_failing_each_filing():
    config.set_many({"claude_code_oauth_token": "sk-ant-oat01-test-token-0000000000000000-1234", "claude_model": "nosuchmodel"})
    e = llm._classify_failure({"is_error": True, "api_error_status": 404, "result":
                               "There's an issue with the selected model (nosuchmodel). It may not exist or you may "
                               "not have access to it. Run --model to pick a different model."})
    assert isinstance(e, llm.ClaudeUnavailable) and '"nosuchmodel"' in str(e) and "set Model to" in str(e)
    st = llm.status()
    assert st["state"] == "paused" and "does not accept the model" in st["detail"]
    llm.resume()
