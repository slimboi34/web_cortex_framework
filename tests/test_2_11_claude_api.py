"""2.11: the Anthropic provider on the current Claude API.

Forced tool use on models that refuse it (Opus 5.5, Sonnet 5.5, Fable and
Mythos 5.1/5.2), refusals, the API version, beta headers and the sampling
check. Everything runs a real `webcortex run` against a local stand-in for
`/v1/messages` (the `Recorder` the 2.9 core tests use), which answers as the
API does: a forced `tool_choice` to one of those models is the documented 400.
No request leaves the machine.
"""

from __future__ import annotations

import json

import pytest

from test_2_9_core_data import Recorder, Server
from webcortex import WebCortex

FORCED_400 = 'tool_choice: type "tool" and "any" are not supported for this model.'
UNFORCEABLE = ("claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-2", "claude-fable-5-1",
               "claude-mythos-5-2", "claude-mythos-5-1", "claude-next-7")
CLOSED = {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"],
          "additionalProperties": False}


def _message(model: str, content: list, stop: str, **extra) -> dict:
    return {"id": "msg", "type": "message", "role": "assistant", "model": model, "content": content,
            "stop_reason": stop, "usage": {"input_tokens": 5, "output_tokens": 3}, **extra}


def _last_user_text(body: dict) -> str:
    content = body["messages"][-1]["content"]
    if isinstance(content, str):
        return content
    return " ".join(b.get("text", "") or json.dumps(b.get("content", "")) for b in content)


def _answer(path: str, headers: dict, body: dict):
    """The Messages API, as far as these tests need it."""
    model = body["model"]
    choice = (body.get("tool_choice") or {}).get("type")
    if model in UNFORCEABLE and choice in ("tool", "any"):
        return 400, {"type": "error", "error": {"type": "invalid_request_error", "message": FORCED_400}}
    if model == "claude-fable-5-2":
        return 200, _message(model, [], "refusal", stop_details={
            "type": "refusal", "category": "cyber", "explanation": "This request was declined."})
    tools = [t["name"] for t in body.get("tools", [])]
    # The instruction the provider adds where it cannot force the call.
    asked = choice == "auto" and any("Answer by calling the" in b["text"] for b in body.get("system", []))
    if model == "claude-sonnet-5-5":  # never calls the tool; asked, it even writes JSON in prose
        text = "It is seven, {\"n\": 7}" if asked else "It is seven."
        return 200, _message(model, [{"type": "text", "text": text}], "end_turn")
    for name in ("final_answer", "respond"):
        if name in tools and (choice == "tool" or asked):
            return 200, _message(model, [{"type": "tool_use", "id": "t1", "name": name, "input": {"n": 7}}], "tool_use")
    return 200, _message(model, [{"type": "text", "text": f"said: {_last_user_text(body)}"}], "end_turn")


APP = '''
from webcortex import WebCortex
app = WebCortex("claude", port={PORT})
app.provider("astub", base_url="{STUB}", kind="anthropic", api_key_env="STUB_KEY")
app.provider("anew", base_url="{STUB}", kind="anthropic", api_key_env="STUB_KEY", api_version="2026-10-21")
CLOSED = {CLOSED}
app.agent("typed", model="astub/claude-opus-5-5", output=CLOSED)
app.agent("stubborn", model="astub/claude-sonnet-5-5", output=CLOSED)
app.agent("refuser", model="astub/claude-fable-5-2", output=CLOSED)
app.agent("plain_refuser", model="astub/claude-fable-5-2")
app.agent("fallback", model="anew/claude-opus-5",
          betas=["server-side-fallback-2026-07-01"], options={"fallbacks": "default"})

@app.behaviour("ask_new", model="astub/claude-next-7")
def ask_new(ctx, input):
    try:
        return {"value": ctx.ask("give n", schema=CLOSED)}
    except RuntimeError as e:
        return {"error": str(e), "code": getattr(e, "code", None)}

@app.behaviour("ask_refused", model="astub/claude-fable-5-2")
def ask_refused(ctx, input):
    try:
        return {"value": ctx.ask("anything")}
    except RuntimeError as e:
        return {"error": str(e), "code": getattr(e, "code", None), "category": getattr(e, "category", None)}
'''


@pytest.fixture(scope="module")
def claude():
    stub = Recorder(answer=_answer)
    source = (APP.replace("{STUB}", f"http://127.0.0.1:{stub.port}")
              .replace("{CLOSED}", repr(CLOSED)))
    server = Server(source, env={"STUB_KEY": "local-dummy"}, fake=False)
    yield server, stub
    server.stop()
    stub.server.shutdown()


def _sent(stub: Recorder) -> list[tuple[dict, dict]]:
    return [(h, json.loads(raw)) for path, h, raw in stub.requests if path.endswith("/v1/messages")]


def test_structured_output_on_a_model_that_refuses_forcing_is_asked_for_and_completes(claude):
    server, stub = claude
    stub.requests.clear()
    status, body, _ = server.ask("typed", "what is n?")
    assert status == 200 and body["status"] == "completed", body
    assert body["data"] == {"n": 7}
    sent = [b for _, b in _sent(stub)]
    assert len(sent) == 2, sent
    assert all((b.get("tool_choice") or {}).get("type") != "tool" for b in sent), "never forced: that is a 400"
    first, second = sent
    assert "tool_choice" not in first, "the first step offers the tool, as on every model"
    assert second["tool_choice"] == {"type": "auto"}
    final = next(t for t in second["tools"] if t["name"] == "final_answer")
    assert final["strict"] is True, "a closed schema is sent strict"
    assert "calling the final_answer tool" in second["system"][-1]["text"]
    assert "plain text" in _last_user_text(second), "the correction asks for the call"


def test_a_model_that_keeps_answering_in_text_fails_with_wc329_not_with_prose(claude):
    server, stub = claude
    stub.requests.clear()
    status, body, headers = server.ask("stubborn", "what is n?")
    assert status == 502, body
    assert body["status"] == "failed" and body["code"] == "WC329", body
    assert "data" not in body, "the JSON in its prose was not passed off as the answer"
    assert headers.get("x-webcortex-error") == "WC329"
    assert len(_sent(stub)) == 2, "asked once more, then failed"


def test_an_unlisted_model_that_refuses_forcing_is_retried_unforced_and_remembered(claude):
    server, stub = claude
    stub.requests.clear()
    status, out, _ = server.json("POST", "/behaviours/ask-new", {})
    assert status == 200 and out == {"value": {"n": 7}}, out
    sent = [b for _, b in _sent(stub)]
    assert [b["tool_choice"]["type"] for b in sent] == ["tool", "auto"], "the 400, then the same call unforced"
    assert sent[0]["messages"] == sent[1]["messages"]
    stub.requests.clear()
    status, out, _ = server.json("POST", "/behaviours/ask-new", {})
    assert out == {"value": {"n": 7}}, out
    assert [b["tool_choice"]["type"] for _, b in _sent(stub)] == ["auto"], "remembered: no second 400"


def test_a_refusal_is_a_coded_failure_carrying_its_category(claude):
    server, stub = claude
    for agent in ("refuser", "plain-refuser"):
        status, body, headers = server.ask(agent, "something")
        assert status == 502, body
        assert body["status"] == "failed" and body["code"] == "WC328", body
        assert "data" not in body and body["output"] == ""
        assert "category cyber" in body["steps"][-1]["error"]
        assert "fallback" in body["hint"]
        assert headers.get("x-webcortex-error") == "WC328"
    status, out, _ = server.json("POST", "/behaviours/ask-refused", {})
    assert status == 200, out
    assert out["code"] == "WC328" and out["category"] == "cyber" and out["error"].startswith("WC328:"), out


def test_betas_and_the_api_version_reach_the_wire(claude):
    server, stub = claude
    stub.requests.clear()
    status, body, _ = server.ask("fallback", "hello")
    assert status == 200 and body["status"] == "completed", body
    (headers, sent), = _sent(stub)
    assert headers["anthropic-beta"] == "server-side-fallback-2026-07-01"
    assert headers["anthropic-version"] == "2026-10-21"
    assert sent["fallbacks"] == "default"
    # Every other provider still sends 2023-06-01, and no beta header.
    stub.requests.clear()
    server.ask("typed", "again")
    headers, _ = _sent(stub)[0]
    assert headers["anthropic-version"] == "2023-06-01" and "anthropic-beta" not in headers
    # The control plane lists them.
    status, listed, _ = server.json("GET", "/_webcortex/agents")
    assert status == 200, listed
    by_name = {a["name"]: a for a in listed["agents"]}
    assert by_name["fallback"]["betas"] == ["server-side-fallback-2026-07-01"]
    assert by_name["typed"]["betas"] == []


@pytest.mark.parametrize("version,expect", [("2026-10-21", 200), ("next-week", 502)])
def test_the_api_version_comes_from_the_environment_unless_a_provider_sets_one(version, expect):
    stub = Recorder(answer=_answer)
    source = f'''
from webcortex import WebCortex
app = WebCortex("env", port={{PORT}})
app.provider("gw", base_url="http://127.0.0.1:{stub.port}", kind="anthropic", api_key_env="ANTHROPIC_API_KEY")
app.provider("pinned", base_url="http://127.0.0.1:{stub.port}", kind="anthropic",
             api_key_env="ANTHROPIC_API_KEY", api_version="2023-06-01")
app.agent("desk", model="claude-opus-5")
app.agent("gw_desk", model="gw/claude-opus-5")
app.agent("pinned_desk", model="pinned/claude-opus-5")
'''
    server = Server(source, fake=False, env={
        "ANTHROPIC_API_KEY": "local-dummy", "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{stub.port}",
        "WEBCORTEX_ANTHROPIC_VERSION": version,
    })
    try:
        for agent in ("desk", "gw-desk"):
            stub.requests.clear()
            status, body, _ = server.ask(agent, "hi")
            assert status == expect, (agent, body)
            if expect == 200:
                (headers, _), = _sent(stub)
                assert headers["anthropic-version"] == "2026-10-21", agent
            else:
                assert body["code"] == "WC101", (agent, body)
                assert "WEBCORTEX_ANTHROPIC_VERSION" in body["steps"][-1]["error"], body
                assert not stub.requests, "nothing was sent"
        # A provider's own api_version wins over the environment.
        stub.requests.clear()
        status, body, _ = server.ask("pinned-desk", "hi")
        assert status == 200, body
        (headers, _), = _sent(stub)
        assert headers["anthropic-version"] == "2023-06-01"
    finally:
        server.stop()
        stub.server.shutdown()


# ---------------------------------------------------------------- declarations


def test_betas_and_api_versions_are_validated_at_declaration_and_boot():
    app = WebCortex("v")
    for bad in (["Server-Side"], ["a b"], ["x\r\nx-api-key: k"], [""], "server-side-fallback-2026-07-01"):
        with pytest.raises(ValueError, match="beta"):
            app.agent("a", model="claude-opus-5", betas=bad)
    with pytest.raises(ValueError, match="only kind='anthropic'"):
        app.provider("lab", base_url="http://lab.test/v1", api_version="2026-10-21")
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        app.provider("gw", base_url="https://gw.test", kind="anthropic", api_version="latest")
    # A beta for a model another provider serves is refused when the app is checked.
    app = WebCortex("v")
    app.models(local="ollama/qwen3.5:9b")
    app.agent("a", model="local", betas=["server-side-fallback-2026-07-01"])
    with pytest.raises(ValueError, match="betas, which are Anthropic request headers"):
        app.check()
    app = WebCortex("v")
    app.agent("a", model="claude-opus-5-5", betas=["server-side-fallback-2026-07-01"], options={"fallbacks": "default"})
    app.check()
    app.agent("b", model="claude-opus-5-5")
    agents = app.manifest()["agents"]
    assert agents[0]["betas"] == ["server-side-fallback-2026-07-01"]
    assert "betas" not in agents[1], "unset, the manifest is what 2.10 wrote"


def test_check_warns_about_a_temperature_the_model_refuses():
    app = WebCortex("t")
    app.agent("hot", model="claude-opus-5-5", temperature=0.2)
    app.agent("fine", model="claude-haiku-4-5", temperature=0.2)
    found = [p for p in app.check()["agent_surface"]["problems"] if p["id"] == "model.sampling_rejected"]
    assert [p["subject"] for p in found] == ["agent hot"], found
    assert found[0]["level"] == "warn"


def test_the_fake_provider_refuses_on_request(monkeypatch):
    monkeypatch.setenv("WEBCORTEX_FAKE_PROVIDER", "1")
    from webcortex.testing import MCPTestClient

    app = WebCortex("f")
    app.agent("typed", model="m", output=CLOSED)
    with MCPTestClient(app) as client:
        result = client.call("typed", input="refuse:bio")
        assert result.error_code == "WC328", result
