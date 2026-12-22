"""The plain-HTTP example sends the key only to the API's own origin."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import httpx
import pytest

EXAMPLE = Path(__file__).parents[1] / "examples" / "minimal_requests.py"


@pytest.fixture
def example(monkeypatch):
    monkeypatch.setenv("AUBG_BASE_URL", "https://aubg.example/api/bench/v0")
    monkeypatch.setenv("AUBG_API_KEY", "test-key")
    spec = importlib.util.spec_from_file_location("minimal_requests", EXAMPLE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    seen: list[tuple[str, dict]] = []

    def request(method, url, **kwargs):
        seen.append((str(url), kwargs))
        return httpx.Response(200, content=b"png-bytes")

    monkeypatch.setattr(mod.httpx, "request", request)
    return mod, seen


@pytest.mark.parametrize(
    "base",
    [
        "HTTPS://aubg.example:443/api/bench/v0",
        "https://AUBG.example:443/api/bench/v0",
        "https://aubg.example/api/bench/v0",
    ],
)
def test_example_accepts_a_base_spelled_with_the_default_port(monkeypatch, base):
    monkeypatch.setenv("AUBG_BASE_URL", base)
    monkeypatch.setenv("AUBG_API_KEY", "test-key")
    spec = importlib.util.spec_from_file_location("minimal_requests", EXAMPLE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    seen = []

    def request(method, url, **kwargs):
        seen.append(str(url))
        return httpx.Response(200, content=b"x")

    monkeypatch.setattr(mod.httpx, "request", request)
    mod.call("GET", "sessions")
    assert len(seen) == 1 and httpx.URL(seen[0]).host == "aubg.example"


@pytest.mark.parametrize(
    "base",
    [
        "aubg.example/v0",
        "https://aubg.example:0/v0",
        "http://[2001:db8::1%25eth0]/v0",
    ],
)
def test_example_refuses_a_bad_base(monkeypatch, base):
    monkeypatch.setenv("AUBG_BASE_URL", base)
    monkeypatch.setenv("AUBG_API_KEY", "test-key")
    spec = importlib.util.spec_from_file_location("minimal_requests", EXAMPLE)
    mod = importlib.util.module_from_spec(spec)
    with pytest.raises(SystemExit, match="AUBG_BASE_URL"):
        spec.loader.exec_module(mod)


@pytest.mark.parametrize(
    "ref",
    [
        "http://[2001:db8::1%25eth0]/sessions/s1/files/a.png",
        "https://media.other.example/sessions/s1/files/a.png",
        "//media.other.example/sessions/s1/files/a.png",
        "http://aubg.example/sessions/s1/files/a.png",
        "https://aubg.example:8443/sessions/s1/files/a.png",
    ],
)
def test_example_refuses_a_foreign_ref(example, ref):
    mod, seen = example
    with pytest.raises(RuntimeError, match="API's origin"):
        mod.call("GET", ref)
    assert seen == []


@pytest.mark.parametrize(
    "ref",
    [
        "sessions/s1/files/a.png",
        "/api/bench/v0/sessions/s1/files/a.png",
        "https://aubg.example/api/bench/v0/sessions/s1/files/a.png",
    ],
)
def test_example_fetches_same_origin_refs_with_the_key(example, ref):
    mod, seen = example
    assert mod.call("GET", ref).content == b"png-bytes"
    [(url, kwargs)] = seen
    assert url == "https://aubg.example/api/bench/v0/sessions/s1/files/a.png"
    assert kwargs["headers"]["Authorization"] == "Bearer test-key"
    assert kwargs["follow_redirects"] is False


def test_example_accepts_equivalent_ipv6_spelling(example):
    mod, seen = example
    mod.BASE = "https://[2001:db8::1]/v0"
    mod.call("GET", "https://[2001:0db8::1]/v0/a.png")
    assert len(seen) == 1
    assert seen[0][1]["headers"]["Authorization"] == "Bearer test-key"


@pytest.mark.parametrize(
    "ref",
    [
        "https://media.other.example/a.png?token=test-key",
        "https://[invalid-test-key]/a.png",
    ],
)
def test_example_refusal_does_not_quote_secret_reference(example, ref):
    mod, seen = example
    with pytest.raises(RuntimeError) as caught:
        mod.call("GET", ref)
    assert "test-key" not in str(caught.value)
    assert seen == []


def test_example_retry_exhaustion_does_not_quote_reference(example, monkeypatch):
    mod, _ = example
    monkeypatch.setattr(mod.time, "sleep", lambda _: None)
    monkeypatch.setattr(mod.httpx, "request", lambda *a, **kw: httpx.Response(503))
    with pytest.raises(RuntimeError) as caught:
        mod.call("GET", "a.png?token=test-key")
    assert "test-key" not in str(caught.value)


def test_example_reflected_act_detail_is_not_printed(example, monkeypatch, capsys):
    mod, _ = example
    replies = iter(
        [
            {"session_id": "s1"},
            {"rules": {}},
            {"obs_id": "o1", "image": "image.png"},
            {},
            {"detail": {"test-key": "Bearer test-key"}},
            {"done": True},
            {"result": "test-key"},
        ]
    )
    statuses = iter([200, 200, 200, 200, 400, 200, 200])
    monkeypatch.setattr(
        mod, "call", lambda *a, **kw: httpx.Response(next(statuses), json=next(replies))
    )
    mod.main()
    output = capsys.readouterr().out
    assert "refused: 400" in output
    assert "[key omitted]" in output
    assert "test-key" not in output


@pytest.mark.parametrize(
    "suffix", [" ", "\n", "\r", "\t", "\x00", "\x7f", "\u00e9", None]
)
def test_example_rejects_invalid_key_before_transport(monkeypatch, suffix):
    # An ordinary environment cannot hold NUL; a mapping exercises that input too.
    monkeypatch.setattr(
        "os.environ",
        {
            "AUBG_BASE_URL": "https://aubg.example/v0",
            "AUBG_API_KEY": "test-key" + suffix if suffix is not None else "",
        },
    )
    spec = importlib.util.spec_from_file_location("minimal_requests", EXAMPLE)
    mod = importlib.util.module_from_spec(spec)
    with pytest.raises(SystemExit) as caught:
        spec.loader.exec_module(mod)
    assert "test-key" not in str(caught.value)
