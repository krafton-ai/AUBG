"""Generic hygiene checks over the whole client tree.

These patterns are deliberately generic (private address ranges, home paths,
common secret formats, imports, symlinks) so this file can ship in a public
repository.
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

CLIENT_ROOT = Path(__file__).resolve().parents[2]
SKIP_DIRS = {
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    "build",
    "dist",
    "aubg-runs",
    "node_modules",
}
TEXT_SUFFIXES = {
    ".py",
    ".md",
    ".toml",
    ".json",
    ".txt",
    ".yml",
    ".yaml",
    ".cfg",
    ".ini",
}

# Built from parts so the patterns do not match their own source text.
_OCTET = r"\d{1,3}"
PATTERNS: dict[str, re.Pattern[str]] = {
    "private IPv4 10/8": re.compile(r"\b10\." + rf"{_OCTET}\.{_OCTET}\.{_OCTET}\b"),
    "private IPv4 172.16/12": re.compile(
        r"\b172\." + r"(1[6-9]|2\d|3[01])" + rf"\.{_OCTET}\.{_OCTET}\b"
    ),
    "private IPv4 192.168/16": re.compile(r"\b192\." + rf"168\.{_OCTET}\.{_OCTET}\b"),
    "CGNAT IPv4 100.64/10": re.compile(
        r"\b100\." + r"(6[4-9]|[7-9]\d|1[01]\d|12[0-7])" + rf"\.{_OCTET}\.{_OCTET}\b"
    ),
    "home path": re.compile(
        r"(/" + r"home/[a-z_][\w.-]*|/" + r"Users/[A-Za-z][\w.-]*)"
    ),
    "windows user path": re.compile(r"[A-Za-z]:\\\\?" + r"Users\\\\?[A-Za-z]"),
    "secret sk-": re.compile(r"\bsk-" + r"[A-Za-z0-9_-]{20,}"),
    "AWS key id": re.compile(r"\b(AKIA|ASIA)" + r"[0-9A-Z]{16}\b"),
    "private key": re.compile(r"-----BEGIN" + r" [A-Z ]*" + r"PRIVATE KEY-----"),
}

DECLARED_IMPORTS = {
    "aubg",
    "httpx",
    "pydantic",
    "pydantic_core",
    "pytest",
    # optional extras
    "PIL",
    "mcp",
    "openai",
    "anthropic",
    "google",
    "websockets",
    "cryptography",
    "h11",
}


def _files():
    for p in sorted(CLIENT_ROOT.rglob("*")):
        rel = p.relative_to(CLIENT_ROOT)
        if any(part in SKIP_DIRS or part.endswith(".egg-info") for part in rel.parts):
            continue
        yield p


def test_tree_is_found():
    assert (CLIENT_ROOT / "run" / "src" / "aubg" / "__init__.py").exists()


def test_no_private_addresses_paths_or_secrets():
    hits = []
    for p in _files():
        rel = str(p.relative_to(CLIENT_ROOT))
        for name, pat in PATTERNS.items():
            if pat.search(rel):
                hits.append(f"{rel} (path): {name}")
        if not p.is_file() or p.is_symlink() or p.suffix not in TEXT_SUFFIXES:
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        for name, pat in PATTERNS.items():
            for m in pat.finditer(text):
                line = text.count("\n", 0, m.start()) + 1
                hits.append(f"{rel}:{line}: {name}")
    assert not hits, "\n".join(hits)


def test_imports_are_stdlib_or_declared():
    stdlib = set(sys.stdlib_module_names)
    bad = []
    for p in _files():
        if p.suffix != ".py" or not p.is_file():
            continue
        allowed = DECLARED_IMPORTS
        tree = ast.parse(p.read_text(encoding="utf-8"), filename=str(p))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    continue  # relative import inside the package
                names = [node.module or ""]
            for n in names:
                top = n.split(".")[0]
                if top in stdlib or top in allowed or top == "__future__":
                    continue
                bad.append(f"{p.relative_to(CLIENT_ROOT)}: import {n}")
    assert not bad, "\n".join(bad)


def test_no_symlink_leaves_the_tree():
    root = CLIENT_ROOT.resolve()
    bad = []
    for p in _files():
        if p.is_symlink():
            target = p.resolve()
            if root != target and root not in target.parents:
                bad.append(str(p.relative_to(CLIENT_ROOT)))
    assert not bad, bad


def test_nothing_installs_the_client_by_its_name():
    """The client is on no package index yet, and a package named ``aubg`` there is
    not this client: no install line or message may name ``aubg`` with extras, which
    pip would fetch from the index. Extras are named on ``run``."""
    pat = re.compile(r"\baubg" + r"\[")
    bad = []
    for p in _files():
        if p.is_file() and p.suffix in TEXT_SUFFIXES and p.name != "test_hygiene.py":
            text = p.read_text(encoding="utf-8", errors="replace")
            for m in pat.finditer(text):
                line = text.count("\n", 0, m.start()) + 1
                bad.append(f"{p.relative_to(CLIENT_ROOT)}:{line}")
    assert not bad, "\n".join(bad)


def test_an_install_hint_names_the_extra_beside_the_readme():
    from aubg.extra import install_hint

    hint = install_hint("realtime")
    assert "pip install -e 'run[realtime]'" in hint
    assert "aubg" + "[" not in hint


def test_no_relative_paths_out_of_the_tree():
    pat = re.compile(r"\.\./\.\./")
    bad = []
    for p in _files():
        if p.is_file() and p.suffix in TEXT_SUFFIXES and p.name != "test_hygiene.py":
            if pat.search(p.read_text(encoding="utf-8", errors="replace")):
                bad.append(str(p.relative_to(CLIENT_ROOT)))
    assert not bad, bad
