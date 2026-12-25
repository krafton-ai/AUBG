"""Opt-in, fail-closed Linux isolation for locally operated model agents.

The harness remains outside. The agent gets system tools, its executable, its
own game workspace, and either a login copy and a restricted CONNECT proxy
or a single loginless model endpoint.
No host root, home, repository, process list or network namespace is mounted.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable
from urllib.parse import urlsplit

from aubg.adapters import isolation_child, mcp_relay
from aubg.adapters.base import AdapterError
from aubg.adapters.isolation_proxy import EgressProxy
from aubg.adapters.isolation_runtime import stage
from aubg.network import env_setting

SWITCH = "AUBG_AGENT_ISOLATION"
WRAPPER_SUFFIX = "-isolated1"
PROVIDERS = {
    "codex": frozenset({"chatgpt.com", "api.openai.com", "auth.openai.com"}),
    "claude-code": frozenset({"api.anthropic.com", "claude.ai", "platform.claude.com"}),
    "antigravity": frozenset(
        {
            "cloudcode-pa.googleapis.com",
            "daily-cloudcode-pa.googleapis.com",
            "antigravity-pa.googleapis.com",
            "oauth2.googleapis.com",
            "www.googleapis.com",
        }
    ),
}


@dataclass(frozen=True)
class LeanRoute:
    """An explicit, per-game grant from the trusted launcher, never from argv."""

    model: str
    port: int
    key: str = field(repr=False)

    def __post_init__(self) -> None:
        if (
            not required()
            or not self.model
            or type(self.port) is not int
            or not 1024 <= self.port <= 65535
            or not self.key
            or not self.key.isascii()
            or not self.key.isprintable()
            or any(c.isspace() for c in self.key)
        ):
            raise ValueError("invalid or missing isolated model route or key")

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"


def required() -> bool:
    value = env_setting(SWITCH)
    if value not in {"", "required"}:
        raise AdapterError(f"{SWITCH} must be 'required' or unset")
    return value == "required"


def games_root(original: Path) -> Path:
    if not required():
        return original
    if not sys.platform.startswith("linux") or not shutil.which("bwrap"):
        raise AdapterError("agent isolation requires Linux and bubblewrap")
    try:
        check = subprocess.run(
            [
                "bwrap",
                "--unshare-user",
                "--unshare-pid",
                "--unshare-net",
                "--ro-bind",
                "/usr",
                "/usr",
                "--symlink",
                "usr/lib",
                "/lib",
                "--symlink",
                "usr/lib64",
                "/lib64",
                "/usr/bin/true",
            ],
            capture_output=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AdapterError("agent isolation preflight failed") from exc
    if check.returncode:
        raise AdapterError("agent isolation namespaces are unavailable")
    # Anonymous paths prevent the model seeing the operator's home/repo names.
    root = Path("/var/tmp") / f"aubg-agents-{os.getuid()}"
    if root.is_symlink():
        raise AdapterError("agent root must not be a symlink")
    root.mkdir(mode=0o700, exist_ok=True)
    if root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077:
        raise AdapterError("agent root must be private and owned by this user")
    return root


def clean_env(
    source: dict[str, str], home: Path, *, lean_route: LeanRoute | None = None
) -> dict[str, str]:
    """Allow names, never inherit a denylist of arbitrary host variables."""
    env = {
        "PATH": "/opt/agent/bin:/usr/bin:/bin",
        "HOME": str(home),
        "LANG": "C.UTF-8",
        "TMPDIR": "/tmp",
        "USER": "agent",
        "HTTP_PROXY": "http://127.0.0.1:43117",
        "HTTPS_PROXY": "http://127.0.0.1:43117",
        "http_proxy": "http://127.0.0.1:43117",
        "https_proxy": "http://127.0.0.1:43117",
        "SSL_CERT_FILE": "/etc/ssl/certs/ca-certificates.crt",
        "NODE_EXTRA_CA_CERTS": "/etc/ssl/certs/ca-certificates.crt",
        "REQUESTS_CA_BUNDLE": "/etc/ssl/certs/ca-certificates.crt",
        "CURL_CA_BUNDLE": "/etc/ssl/certs/ca-certificates.crt",
    }
    for key in (
        "CODEX_HOME",
        "CLAUDE_CONFIG_DIR",
        "MCP_TOOL_TIMEOUT",
        "AGY_CLI_FORCE_FILE_TOKEN_STORAGE",
        "AGY_CLI_DISABLE_AUTO_UPDATE",
    ):
        if key in source:
            if key in {"CODEX_HOME", "CLAUDE_CONFIG_DIR"} and Path(source[key]) != home:
                continue
            env[key] = source[key]
    if lean_route is not None:
        if not required() or env.get("CODEX_HOME") != str(home):
            raise AdapterError("an isolated model key requires a private Codex home")
        # The in-box bridge itself is this game's model endpoint. No other
        # proxy, login or host environment variable belongs to this process.
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            del env[key]
        env.update(
            CODEX_LEAN_API_KEY=lean_route.key,
            NO_PROXY="127.0.0.1",
            no_proxy="127.0.0.1",
        )
    if "CLAUDE_CONFIG_DIR" in env:
        env.update(
            DISABLE_AUTOUPDATER="1",
            CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
            CLAUDE_CODE_DISABLE_OFFICIAL_MARKETPLACE_AUTOINSTALL="1",
            ENABLE_CLAUDEAI_MCP_SERVERS="false",
        )
    return env


class AgentBox:
    def __init__(
        self,
        provider: str,
        root: Path,
        home: Path,
        *,
        responses_port: int | None = None,
    ) -> None:
        if responses_port is not None and provider != "codex":
            raise AdapterError("the private model route requires Codex")
        self.provider, self.root, self.home = provider, root, home
        self.responses_port = responses_port
        self.proxy: EgressProxy | None = None

    def argv(
        self,
        command: list[str],
        *,
        writable: Iterable[Path],
        read_only: Iterable[Path],
        cwd: Path,
    ) -> list[str]:
        found = shutil.which(command[0])
        if not found:
            raise AdapterError("agent executable not found")
        executable = Path(found).resolve()
        # Only a self-contained interpreter distribution, not a site-packages
        # tree or an editable checkout, is made available to the MCP relay.
        python = Path(sys.executable).resolve()
        runtime = python.parent.parent
        stdlib = (
            runtime / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}"
        )
        if not stdlib.is_dir():
            raise AdapterError("a standalone Python runtime is required")
        cache_root = self.root.parent
        python_copy = stage(python, cache_root)
        executable_copy = stage(executable, cache_root)
        stdlib_copy = stage(stdlib, cache_root)
        if self.proxy is None and self.responses_port is not None:
            self.proxy = EgressProxy(
                self.root / "egress.sock",
                frozenset(),
                responses_port=self.responses_port,
            )
        elif self.proxy is None:
            allowed = PROVIDERS[self.provider]
            # The trusted launcher selects the API; its address is not part of
            # the exported participant client or the agent's environment.
            api = urlsplit(env_setting("AUBG_BASE_URL"))
            if api.scheme == "https" and api.hostname and api.port in {None, 443}:
                allowed |= {api.hostname}
            try:
                self.proxy = EgressProxy(
                    self.root / "egress.sock",
                    allowed,
                )
            except ValueError as err:
                # A malformed launcher HTTPS_PROXY; its value is never echoed.
                raise AdapterError(str(err)) from None
        box = [
            "bwrap",
            "--die-with-parent",
            "--new-session",
            "--unshare-user",
            "--unshare-pid",
            "--unshare-net",
            "--unshare-ipc",
            "--unshare-uts",
            "--hostname",
            "agent",
            "--cap-drop",
            "ALL",
            "--ro-bind",
            "/usr",
            "/usr",
            "--tmpfs",
            "/usr/local",
            "--symlink",
            "usr/bin",
            "/bin",
            "--symlink",
            "usr/bin",
            "/sbin",
            "--symlink",
            "usr/lib",
            "/lib",
            "--symlink",
            "usr/lib64",
            "/lib64",
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "--tmpfs",
            "/tmp",
            "--dir",
            "/run",
            "--dir",
            "/home",
            "--dir",
            "/etc",
            "--ro-bind",
            "/etc/ssl/certs",
            "/etc/ssl/certs",
            "--ro-bind",
            str(python_copy),
            "/opt/python/bin/" + python.name,
            "--ro-bind",
            str(stdlib_copy),
            "/opt/python/lib/" + stdlib.name,
            "--ro-bind",
            str(executable_copy),
            "/opt/agent/bin/" + executable.name,
            "--ro-bind",
            str(stage(Path(isolation_child.__file__), cache_root)),
            "/opt/bridge.py",
            "--ro-bind",
            str(stage(Path(mcp_relay.__file__), cache_root)),
            "/opt/mcp_relay.py",
            "--ro-bind",
            str(self.proxy.path),
            "/run/agent-egress.sock",
        ]
        if self.proxy.bundle is not None:
            box += [
                "--ro-bind",
                str(self.proxy.bundle),
                "/etc/ssl/certs/ca-certificates.crt",
            ]
        for library in (runtime / "lib").glob("libpython*.so*"):
            box += [
                "--ro-bind",
                str(stage(library, cache_root)),
                "/opt/python/lib/" + library.name,
            ]
        if self.provider == "codex":
            for name in ("codex-code-mode-host", "codex-exec-server"):
                sibling = executable.with_name(name)
                if sibling.is_file():
                    box += [
                        "--ro-bind",
                        str(stage(sibling, cache_root)),
                        "/opt/agent/bin/" + name,
                    ]
        for paths, flag in ((writable, "--bind"), (read_only, "--ro-bind")):
            for path in paths:
                resolved = path.resolve()
                if not resolved.is_relative_to(self.root.resolve()):
                    raise AdapterError("agent mount is outside its private game")
                box += [flag, str(resolved), str(path)]
        box += [
            "--chdir",
            str(cwd),
            "/opt/python/bin/" + python.name,
            "-I",
            "/opt/bridge.py",
            "/opt/agent/bin/" + executable.name,
        ]
        return box + command[1:]

    def close(self) -> None:
        if self.proxy is not None:
            self.proxy.close()
            self.proxy = None
