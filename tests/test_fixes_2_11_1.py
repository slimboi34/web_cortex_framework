"""2.11.1: files written in the system code page, and folders under app.files on Windows."""

from __future__ import annotations

import ast
import os
import pathlib

import pytest

import webcortex
from webcortex import cli, starters
from webcortex.guard import _core as core

PACKAGE = pathlib.Path(webcortex.__file__).resolve().parent


@pytest.fixture
def cp1252(monkeypatch):
    """Path.write_text as Windows has it: cp1252 unless an encoding is named."""
    real = pathlib.Path.write_text

    def write_text(self, data, encoding=None, errors=None, newline=None):
        return real(self, data, encoding=encoding or "cp1252", errors=errors, newline=newline)

    monkeypatch.setattr(pathlib.Path, "write_text", write_text)


@pytest.mark.parametrize("template", sorted(starters.TEMPLATES))
def test_every_starter_is_written_as_utf8(cp1252, tmp_path, monkeypatch, template):
    monkeypatch.chdir(tmp_path)
    assert not cli.main(["new", "site", "-t", template])
    files = [p for p in (tmp_path / "site").rglob("*") if p.is_file() and p.suffix != ".pyc"]
    assert files
    for path in files:
        text = path.read_text(encoding="utf-8")
        if path.suffix == ".py":
            compile(text, str(path), "exec")


def test_every_text_file_is_read_and_written_with_an_encoding():
    missing = []
    for path in sorted(PACKAGE.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call) or any(k.arg == "encoding" for k in node.keywords):
                continue
            called = node.func.attr if isinstance(node.func, ast.Attribute) else ""
            if (called == "read_text" and not node.args) or (called == "write_text" and len(node.args) == 1):
                missing.append(f"{path.relative_to(PACKAGE)}:{node.lineno}")
    assert not missing, missing


def test_a_files_root_lists_directories_where_they_cant_be_opened(tmp_path, monkeypatch):
    """Windows can't os.open a directory (EACCES)."""
    real_open = os.open

    def windows_open(path, *args, **kwargs):
        if not isinstance(path, int) and os.path.isdir(path):
            raise PermissionError(13, "Permission denied")
        return real_open(path, *args, **kwargs)

    (tmp_path / "root" / "sub").mkdir(parents=True)
    (tmp_path / "root" / "sub" / "deep.txt").write_text("deep", encoding="utf-8")
    monkeypatch.setattr(core, "_POSIX_WALK", False)
    monkeypatch.setattr(core.os, "open", windows_open)
    data = core.Root("data", tmp_path / "root")
    assert data.list() == [{"name": "sub", "type": "dir", "size": None}]
    assert data.list("sub") == [{"name": "deep.txt", "type": "file", "size": 4}]
    assert data.exists("sub")
    with pytest.raises(core.GuardError) as caught:
        data.list("nope")
    assert caught.value.reason == "not_found"
