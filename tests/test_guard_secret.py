"""Secrets: loaded by name, never printed, never pickled, registered with the redactor."""
from __future__ import annotations

import json
import os
import pickle

import pytest

from webcortex.guard import _core as core

VALUE = "sk-live-0123456789abcdefXYZ"


def test_loaded_from_the_environment_and_never_printed(monkeypatch):
    monkeypatch.setenv("GUARD_T1_TOKEN", VALUE)
    secret = core.Secret("GUARD_T1_TOKEN")
    assert secret.reveal() == VALUE and secret.source == "env" and secret.present
    for shown in (repr(secret), str(secret), f"{secret}", f"{secret!r}", "%s" % secret, format(secret, ">40")):
        assert VALUE not in shown and "GUARD_T1_TOKEN" in shown
    with pytest.raises(TypeError):
        pickle.dumps(secret)
    with pytest.raises(TypeError):
        json.dumps({"token": secret})
    assert VALUE not in core.redact(f"oops {VALUE}")
    assert "[secret:GUARD_T1_TOKEN]" in core.redact(f"oops {VALUE}")


def test_loaded_from_a_file(monkeypatch, tmp_path):
    path = tmp_path / "token"
    path.write_text(VALUE + "\n", encoding="utf-8")
    monkeypatch.delenv("GUARD_T2_TOKEN", raising=False)
    monkeypatch.setenv("GUARD_T2_TOKEN_FILE", str(path))
    secret = core.Secret("GUARD_T2_TOKEN")
    assert secret.reveal() == VALUE and secret.source == "file"


def test_unreadable_file_is_missing(monkeypatch, tmp_path):
    monkeypatch.delenv("GUARD_T3_TOKEN", raising=False)
    monkeypatch.setenv("GUARD_T3_TOKEN_FILE", str(tmp_path / "nope"))
    secret = core.Secret("GUARD_T3_TOKEN")
    assert secret.source == "file_unreadable" and secret.problem() == "missing"


@pytest.mark.parametrize("value, problem", [(None, "missing"), ("", "missing"), ("ab12z", "too_short"),
                                            ("changeme", "placeholder"), ("replace-me", "placeholder"),
                                            ("<your token here>", "placeholder"), ("xxxxxxxxxx", "placeholder"),
                                            ("your-api-key", "placeholder"), ("${API_TOKEN}", "placeholder")])
def test_unusable_values(monkeypatch, value, problem):
    monkeypatch.delenv("GUARD_T4_TOKEN_FILE", raising=False)
    if value is None:
        monkeypatch.delenv("GUARD_T4_TOKEN", raising=False)
    else:
        monkeypatch.setenv("GUARD_T4_TOKEN", value)
    secret = core.Secret("GUARD_T4_TOKEN")
    assert secret.problem() == problem
    if problem == "placeholder":
        assert value not in core.REDACTOR.names() and core.redact(f"x {value} y") == f"x {value} y"
    with pytest.raises(core.GuardError) as caught:
        secret.reveal()
    assert (caught.value.kind, caught.value.reason) == ("secret", problem)
    if value:
        assert value not in str(caught.value)


@pytest.mark.parametrize("name", ["lower", "1ABC", "A-B", "", "sk-live-abc"])
def test_names_are_upper_case_variables(name):
    with pytest.raises(core.GuardError) as caught:
        core.Secret(name)
    assert name not in str(caught.value) or len(name) <= 3


def test_reload_picks_up_a_new_value(monkeypatch):
    monkeypatch.setenv("GUARD_T5_TOKEN", "first-value-123456")
    secret = core.Secret("GUARD_T5_TOKEN")
    monkeypatch.setenv("GUARD_T5_TOKEN", "second-value-123456")
    secret.reload()
    assert secret.reveal() == "second-value-123456"
    assert "first-value-123456" not in core.redact("first-value-123456")


def test_guard_error_messages_and_details_are_scrubbed(monkeypatch):
    monkeypatch.setenv("GUARD_T6_TOKEN", VALUE)
    core.Secret("GUARD_T6_TOKEN")
    error = core.GuardError("net", "upstream_status", f"said {VALUE}", {"body": f"x {VALUE}", "list": [VALUE]})
    assert VALUE not in str(error) and VALUE not in json.dumps(error.detail)
