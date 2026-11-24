"""The shared guard files are the same bytes in Jongo and WebCortex.

python/webcortex/guard/_core.py, _lint.py and _install.py are framework-neutral and copied byte for
byte from Jongo (jongo/guard/). tests/agent_security_vectors.json records their
sha256; both projects run this test, so neither can change a shared file alone. To change one:
change it in both projects, update the hash in the vectors file of both, and note it in each
CHANGELOG. (oss-dev skill: "guard/_core.py and the vectors change in both projects or neither".)
"""
from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
VECTORS = json.loads((ROOT / "tests" / "agent_security_vectors.json").read_text(encoding="utf-8"))
SHARED = {"core_sha256": "python/webcortex/guard/_core.py", "lint_sha256": "python/webcortex/guard/_lint.py",
          "install_sha256": "python/webcortex/guard/_install.py"}


@pytest.mark.parametrize("key, path", sorted(SHARED.items()))
def test_shared_file_matches_the_pinned_hash(key, path):
    if VECTORS.get(key) is None:
        pytest.skip(f"{path} isn't pinned yet")
    digest = hashlib.sha256((ROOT / path).read_bytes()).hexdigest()
    assert digest == VECTORS[key], (f"{path} changed (sha256 {digest}); it is shared with WebCortex byte for byte: "
                                    "change both projects and update the hash in both vectors files")


@pytest.mark.parametrize("path", sorted(SHARED.values()))
def test_shared_files_import_nothing_from_a_framework(path):
    file = ROOT / path
    if not file.exists():
        pytest.skip(f"{path} doesn't exist yet")
    tree = ast.parse(file.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.level == 0, f"{path}: relative import at line {node.lineno}"
            assert not (node.module or "").split(".")[0] in ("jongo", "webcortex"), f"{path}: imports {node.module}"
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in ("jongo", "webcortex"), f"{path}: imports {alias.name}"


def test_shared_files_use_only_the_standard_library():
    import sys

    stdlib = set(getattr(sys, "stdlib_module_names", ())) or None
    for path in SHARED.values():
        file = ROOT / path
        if not file.exists() or stdlib is None:
            continue
        for node in ast.walk(ast.parse(file.read_text(encoding="utf-8"))):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else (
                [node.module] if isinstance(node, ast.ImportFrom) and node.module else [])
            for name in names:
                assert name.split(".")[0] in stdlib | {"__future__", "tomllib"}, (  # tomllib: 3.11+, guarded
                    f"{path}: {name} isn't in the standard library")
