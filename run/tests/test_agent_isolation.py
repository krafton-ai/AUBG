"""The isolation policy fails closed; tests use synthetic paths and no network."""

from __future__ import annotations

import io
import ipaddress
import queue
import socket
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from aubg.adapters import (
    agent_cli,
    codex,
    isolation,
    isolation_proxy,
    isolation_runtime,
)
from aubg.adapters.agent_cli import McpBridge, TraceLog
from aubg.adapters.base import AdapterError


def test_lean_grant_is_explicit_and_requires_the_same_box_model_and_url(monkeypatch):
    monkeypatch.setenv(isolation.SWITCH, "required")
    monkeypatch.setenv("CODEX_LEAN_API_KEY", "ambient-value")
    route = isolation.LeanRoute("example", 8000, "synthetic-key")
    assert route.key not in repr(route)
    for model, url, grant in (
        ("example", route.url, None),
        ("example", None, route),
        ("example", "http://127.0.0.1:8001/v1", route),
        ("different", route.url, route),
    ):
        with pytest.raises(AdapterError, match="isolated model route"):
            codex.CodexLeanAdapter(model, base_url=url, lean_route=grant)
    monkeypatch.delenv(isolation.SWITCH)
    with pytest.raises(AdapterError, match="isolated model route"):
        codex.CodexLeanAdapter(route.model, base_url=route.url, lean_route=route)


def test_lean_key_is_in_the_isolated_child_environment_only(monkeypatch, tmp_path):
    monkeypatch.setenv(isolation.SWITCH, "required")
    route = isolation.LeanRoute("example", 8000, "synthetic-key")
    env = {
        "CODEX_HOME": str(tmp_path / "home"),
        "CODEX_LEAN_API_KEY": "ambient-value",
        "AUBG_API_KEY": "game-value",
        "OPENAI_API_KEY": "provider-value",
    }
    seen = []
    monkeypatch.setattr(
        agent_cli.subprocess, "Popen", lambda argv, **kw: seen.append((argv, kw))
    )
    for grant in (route, None):
        agent_cli.popen(["bwrap"], cwd=tmp_path / "work", env=env, lean_route=grant)
    (argv, lean), (_, ordinary) = seen
    assert route.key not in argv and "lean_route" not in lean
    assert lean["env"].pop("CODEX_LEAN_API_KEY") == route.key
    assert not set(env.values()) - {env["CODEX_HOME"]} & set(lean["env"].values())
    assert "CODEX_LEAN_API_KEY" not in ordinary["env"]
    monkeypatch.delenv(isolation.SWITCH)
    with pytest.raises(AdapterError, match="requires agent isolation"):
        agent_cli.popen(["bwrap"], cwd=tmp_path / "work", env=env, lean_route=route)
    assert len(seen) == 2


@pytest.mark.parametrize("key", ["", " ", "bad\nline", "bad\x00key", "bad\tkey"])
def test_lean_key_requires_one_word(monkeypatch, key):
    monkeypatch.setenv(isolation.SWITCH, "required")
    with pytest.raises(ValueError, match="route or key"):
        isolation.LeanRoute("example", 8000, key)


@pytest.mark.parametrize("value", ["0", "false", "optional", "Required"])
def test_unknown_policy_never_silently_disables_isolation(monkeypatch, value):
    monkeypatch.setenv(isolation.SWITCH, value)
    with pytest.raises(AdapterError):
        isolation.required()


def test_missing_kernel_boundary_is_fatal(monkeypatch, tmp_path):
    monkeypatch.setenv(isolation.SWITCH, "required")
    monkeypatch.setattr(isolation.shutil, "which", lambda name: None)
    with pytest.raises(AdapterError, match="bubblewrap"):
        isolation.games_root(tmp_path)


def test_environment_is_allowlisted_not_credential_prefix_filtered(tmp_path):
    source = {
        "UNUSUAL_COMPANY_SECRET": "synthetic",
        "SSH_AUTH_SOCK": "/run/ssh",
        "LD_PRELOAD": "/tmp/inject.so",
        "PYTHONPATH": "/private/repo",
        "BASH_ENV": "/tmp/inject.sh",
        "NO_PROXY": "*",
        "CODEX_HOME": str(tmp_path),
        "CLAUDE_CONFIG_DIR": str(tmp_path),
        "AUBG_API_KEY": "synthetic-key",
        "HTTPS_PROXY": "http://wrong:42",
    }
    env = isolation.clean_env(source, tmp_path)
    assert env["HOME"] == str(tmp_path)
    assert env["CODEX_HOME"] == str(tmp_path)
    assert env["HTTPS_PROXY"] == "http://127.0.0.1:43117"
    assert (
        not (set(source) - {"CODEX_HOME", "CLAUDE_CONFIG_DIR", "HTTPS_PROXY"})
        & env.keys()
    )


@pytest.mark.parametrize(
    "authority",
    [
        "other.example:443",
        "model.example:80",
        "model.example:0443",
        "model.example.evil:443",
        "MODEL.EXAMPLE:443",
        "model.example.:443",
        "127.0.0.1:443",
        "[::1]:443",
        "model.example@evil:443",
        "model.example",
    ],
)
def test_proxy_denies_unlisted_authorities(authority):
    with pytest.raises(ValueError):
        isolation_proxy.destination(authority, frozenset({"model.example"}))


def test_proxy_accepts_only_exact_tls_destination():
    assert (
        isolation_proxy.destination("model.example:443", frozenset({"model.example"}))
        == "model.example"
    )


@pytest.mark.parametrize(
    "ip",
    [
        "127.0.0.1",
        str(ipaddress.ip_address((10 << 24) + 1)),
        "169.254.169.254",
        "::1",
        str(ipaddress.ip_address((0xFC << 120) + 1)),
    ],
)
def test_dns_answer_cannot_route_into_a_private_network(monkeypatch, ip):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443))],
    )
    monkeypatch.setattr(socket, "socket", lambda *a: pytest.fail("must not connect"))
    with pytest.raises(ValueError, match="non-public"):
        isolation_proxy.connect_public("model.example")


def test_mixed_public_private_dns_is_rejected(monkeypatch):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *a, **kw: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443))
            for ip in ("8.8.8.8", "127.0.0.1")
        ],
    )
    monkeypatch.setattr(socket, "socket", lambda *a: pytest.fail("must not connect"))
    with pytest.raises(ValueError):
        isolation_proxy.connect_public("model.example")


def test_provider_cannot_use_another_providers_network():
    for provider, hosts in isolation.PROVIDERS.items():
        for other, others in isolation.PROVIDERS.items():
            if provider != other:
                assert hosts.isdisjoint(others)


def test_tunnel_reset_does_not_inject_plaintext_into_tls(monkeypatch):
    class Connection:
        def settimeout(self, seconds):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def sendall(self, data):
            pass

    handler = object.__new__(isolation_proxy._Connect)
    handler.request = Connection()
    handler.rfile = io.BytesIO(b"CONNECT model.example:443 HTTP/1.1\r\n\r\n")
    handler.wfile = io.BytesIO()
    context = SimpleNamespace(wrap_socket=lambda *args, **kwargs: Connection())
    handler.server = SimpleNamespace(
        allowed=frozenset({"model.example"}),
        certificates=SimpleNamespace(context=lambda host: context),
    )
    monkeypatch.setattr(isolation_proxy, "connect_public", lambda host: Connection())

    def reset(*args):
        raise ConnectionResetError("synthetic upstream reset")

    monkeypatch.setattr(isolation_proxy, "forward", reset)
    handler.handle()
    assert handler.wfile.getvalue() == b"HTTP/1.1 200 Connection Established\r\n\r\n"


def _fake_upstream():
    """A local HTTP proxy that records one CONNECT head, says 200, and closes."""
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    heads: queue.Queue[bytes] = queue.Queue()

    def serve():
        conn, _ = server.accept()
        with conn:
            head = b""
            while not head.endswith(b"\r\n\r\n"):
                chunk = conn.recv(1)
                if not chunk:
                    break
                head += chunk
            heads.put(head)
            conn.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")

    threading.Thread(target=serve, daemon=True).start()
    return server, heads


def test_a_provider_host_goes_through_the_launchers_upstream_proxy(monkeypatch):
    # A launcher whose only egress is its HTTPS_PROXY: the gate must tunnel
    # through it, never resolve or connect on the host.
    class Connection:
        def settimeout(self, seconds):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    server, heads = _fake_upstream()
    resolved: list[str] = []
    real_resolve = socket.getaddrinfo

    def resolve(host, *args, **kwargs):
        if host == "127.0.0.1":  # the proxy's own address
            return real_resolve(host, *args, **kwargs)
        resolved.append(host)
        raise socket.gaierror("the host has no DNS")

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    handler = object.__new__(isolation_proxy._Connect)
    handler.request = Connection()
    handler.rfile = io.BytesIO(b"CONNECT api.anthropic.com:443 HTTP/1.1\r\n\r\n")
    handler.wfile = io.BytesIO()
    context = SimpleNamespace(wrap_socket=lambda *args, **kwargs: Connection())
    handler.server = SimpleNamespace(
        allowed=frozenset({"api.anthropic.com"}),
        certificates=SimpleNamespace(context=lambda host: context),
        upstream=server.getsockname(),
    )
    monkeypatch.setattr(
        isolation_proxy,
        "forward",
        lambda client, host, connect, relay: connect(host).close(),
    )
    with server:
        handler.handle()  # the fake upstream speaks no TLS: the tunnel then ends
        head = heads.get(timeout=5)
    assert head.startswith(b"CONNECT api.anthropic.com:443 HTTP/1.1\r\n")
    assert b"Host: api.anthropic.com:443\r\n" in head
    assert resolved == []


def test_an_upstream_that_refuses_the_destination_is_no_tunnel(monkeypatch):
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(1)

    def refuse():
        conn, _ = server.accept()
        with conn:
            conn.recv(4096)
            conn.sendall(b"HTTP/1.1 403 Filtered\r\n\r\n")

    threading.Thread(target=refuse, daemon=True).start()
    with server, pytest.raises(OSError, match="refused the destination"):
        isolation_proxy.connect_via(server.getsockname(), "api.openai.com")


@pytest.mark.parametrize(
    ("env", "want"),
    [
        ({}, None),
        ({"HTTPS_PROXY": "http://127.0.0.1:8888"}, ("127.0.0.1", 8888)),
        ({"https_proxy": "http://127.0.0.1:8888/"}, ("127.0.0.1", 8888)),
    ],
)
def test_the_upstream_is_the_launchers_https_proxy(env, want):
    assert isolation_proxy.upstream_proxy(env) == want


@pytest.mark.parametrize(
    "value",
    [
        "https://127.0.0.1:8888",
        "http://user:secret@127.0.0.1:8888",
        "socks5://h:1",
        "http://127.0.0.1:secret",
        "http://127.0.0.1:0",
    ],
)
def test_an_unusable_upstream_is_refused_without_echoing_it(value):
    with pytest.raises(ValueError) as err:
        isolation_proxy.upstream_proxy({"HTTPS_PROXY": value})
    assert "secret" not in str(err.value)
    assert value not in str(err.value)


def test_no_proxy_hosts_go_direct_like_the_launchers_own_clients(
    monkeypatch, socket_tmp_path
):
    pytest.importorskip("cryptography")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:8888")
    monkeypatch.setenv("NO_PROXY", ".aubg.example")
    for name in ("https_proxy", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    allowed = frozenset({"api.aubg.example", "api.openai.com"})
    proxy = isolation_proxy.EgressProxy(socket_tmp_path / "e.sock", allowed)
    try:
        assert proxy.server.direct == frozenset({"api.aubg.example"})
    finally:
        proxy.close()
    seen: list[str] = []

    class Connection:
        def settimeout(self, seconds):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def close(self):
            pass

    monkeypatch.setattr(
        isolation_proxy,
        "connect_public",
        lambda host: seen.append(host) or Connection(),
    )
    monkeypatch.setattr(
        isolation_proxy,
        "connect_via",
        lambda proxy, host: pytest.fail("a NO_PROXY host went through the proxy"),
    )
    monkeypatch.setattr(
        isolation_proxy.ssl,
        "create_default_context",
        lambda: SimpleNamespace(
            set_alpn_protocols=lambda protocols: None,
            wrap_socket=lambda raw, server_hostname: Connection(),
        ),
    )
    handler = object.__new__(isolation_proxy._Connect)
    handler.request = Connection()
    handler.rfile = io.BytesIO(b"CONNECT api.aubg.example:443 HTTP/1.1\r\n\r\n")
    handler.wfile = io.BytesIO()
    context = SimpleNamespace(wrap_socket=lambda *args, **kwargs: Connection())
    handler.server = SimpleNamespace(
        allowed=allowed,
        certificates=SimpleNamespace(context=lambda host: context),
        upstream=("127.0.0.1", 8888),
        direct=frozenset({"api.aubg.example"}),
    )
    monkeypatch.setattr(
        isolation_proxy,
        "forward",
        lambda client, host, connect, relay: connect(host).close(),
    )
    handler.handle()
    assert seen == ["api.aubg.example"]


def test_the_egress_proxy_takes_the_upstream_from_its_environment(
    monkeypatch, socket_tmp_path
):
    pytest.importorskip("cryptography")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:8888")
    monkeypatch.delenv("https_proxy", raising=False)
    proxy = isolation_proxy.EgressProxy(
        socket_tmp_path / "e.sock", frozenset({"a.example"})
    )
    try:
        assert proxy.server.upstream == ("127.0.0.1", 8888)
    finally:
        proxy.close()


def test_box_has_no_host_root_home_process_or_network_mount(monkeypatch, tmp_path):
    class Proxy:
        def __init__(self, path, allowed):
            self.path = path
            self.bundle = path.with_name("egress-trust.pem")
            self.bundle.touch()

    monkeypatch.setattr(isolation, "EgressProxy", Proxy)
    root = tmp_path / "game"
    root.mkdir()
    for name in ("home", "work", "ctl"):
        (root / name).mkdir()
    box = isolation.AgentBox("claude-code", root, root / "home")
    argv = box.argv(
        ["/bin/true"],
        writable=[root / "home", root / "work"],
        read_only=[root / "ctl"],
        cwd=root / "work",
    )
    assert all(
        flag in argv
        for flag in [
            "--unshare-user",
            "--unshare-pid",
            "--unshare-net",
            "--unshare-ipc",
            "--unshare-uts",
        ]
    )
    mounts = [
        (argv[i + 1], argv[i + 2])
        for i, arg in enumerate(argv)
        if arg in {"--bind", "--ro-bind"}
    ]
    assert ("/", "/") not in mounts
    assert not any(dst.startswith("/home") or dst == "/run" for _, dst in mounts)
    assert (str(root / "ctl"), str(root / "ctl")) in mounts
    assert all(
        src in {"/usr", "/etc/ssl/certs"}
        or isolation.Path(src).is_relative_to(root.parent)
        for src, _ in mounts
    ), "mountinfo must not expose the host executable or checkout paths"
    assert argv[argv.index("--cap-drop") + 1] == "ALL"
    with pytest.raises(AdapterError, match="outside"):
        box.argv(["/bin/true"], writable=[tmp_path], read_only=[], cwd=root / "work")
    # So the trace folder, where a kept game's message log waits, never enters
    # the box: the adapters count isolation as hiding it.
    traces = tmp_path / "cache" / "aubg" / "traces"
    traces.mkdir(parents=True)
    with pytest.raises(AdapterError, match="outside"):
        box.argv(["/bin/true"], writable=[], read_only=[traces], cwd=root / "work")


def test_mcp_bridge_uses_only_exposed_runtime(monkeypatch, tmp_path):

    monkeypatch.setenv(isolation.SWITCH, "required")
    bridge = McpBridge(tmp_path / "mcp.sock", queue.Queue(), TraceLog(None))
    command, args = bridge.command()
    assert command.startswith("/opt/python/bin/")
    assert args == ["-I", "/opt/mcp_relay.py", str(tmp_path / "mcp.sock")]


def test_runtime_copy_excludes_installed_packages_and_hides_source_names(tmp_path):
    source = tmp_path / "private-company-checkout"
    source.mkdir()
    (source / "stdlib.py").write_text("stdlib")
    for name in isolation_runtime.EXCLUDED:
        (source / name).mkdir()
        (source / name / "private.py").write_text("must not copy")
    root = tmp_path / "game-root"
    root.mkdir()
    staged = isolation_runtime.stage(source, root)
    assert staged.is_relative_to(root)
    assert source.name not in str(staged)
    assert [p.name for p in staged.iterdir()] == ["stdlib.py"]
    assert isolation_runtime.stage(source, root) == staged
    (source / "stdlib.py").write_text("updated")
    newer = isolation_runtime.stage(source, root)
    assert newer != staged
    assert (staged / "stdlib.py").read_text() == "stdlib"


def test_runtime_tree_cannot_smuggle_a_symlink_to_host_files(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    private = tmp_path / "private"
    private.write_text("synthetic")
    (source / "alias").symlink_to(private)
    with pytest.raises(AdapterError, match="regular files"):
        isolation_runtime.stage(source, tmp_path)


def test_concurrent_first_runtime_publish_reuses_winner_without_leaving_temp(
    tmp_path, monkeypatch
):
    source = tmp_path / "binary"
    source.write_bytes(b"same executable")
    rename = Path.rename
    winner = []

    def race(pending, destination):
        # A deterministic race: publish after the outer call copied its files,
        # but before it attempts the same directory rename.
        monkeypatch.setattr(Path, "rename", rename)
        winner.append(isolation_runtime.stage(source, tmp_path))
        return rename(pending, destination)  # real kernel ENOTEMPTY/EEXIST

    monkeypatch.setattr(Path, "rename", race)
    assert isolation_runtime.stage(source, tmp_path) == winner[0]
    assert not list((tmp_path / "runtime").glob("stage-*"))
