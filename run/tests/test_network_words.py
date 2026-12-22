"""What the client says behind a SOCKS proxy, a network that replaces certificates,
and a site that takes no model views."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from aubg import cli
from aubg.api import AubgClient, AubgError
from aubg.model_view import BoardClient, ModelViewError
from aubg.regions import measure

KEY = "aubg_live_fixture_key_0123456789"
BASE = "https://api.example/v0"
DOCS = Path(__file__).resolve().parents[2]


def _no_socks(*a, **kw):
    raise ImportError("Using SOCKS proxy, but the 'socksio' package is not installed.")


def test_a_socks_proxy_without_its_package_is_one_line(monkeypatch):
    monkeypatch.setattr(httpx, "Client", _no_socks)
    args = SimpleNamespace(base_url=BASE)
    monkeypatch.setenv("AUBG_API_KEY", KEY)
    with pytest.raises(SystemExit) as err:
        cli._default_client(args)
    assert 'pip install "httpx[socks]"' in str(err.value)
    assert KEY not in str(err.value)


def test_the_region_check_says_the_same(monkeypatch):
    monkeypatch.setattr(httpx, "Client", _no_socks)
    with pytest.raises(SystemExit) as err:
        cli.main(["regions", "--ping-url", "ap=https://ping.example/"])
    assert "httpx[socks]" in str(err.value)
    with pytest.raises(ValueError):
        measure({"ap": "https://ping.example/"})


def _failing(text: str) -> AubgClient:
    def handle(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(text, request=request)

    http = httpx.Client(transport=httpx.MockTransport(handle))
    return AubgClient(BASE, KEY, http=http, sleep=lambda s: None)


def test_a_replaced_certificate_names_the_setting():
    with pytest.raises(AubgError) as err:
        _failing("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed").me()
    out = err.value.public()
    assert out["code"] == "connection_error"
    assert "SSL_CERT_FILE" in out["hint"]
    # The file replaces the usual roots: with the company's alone, every host the
    # network passes through fails the same way.
    readme = " ".join((DOCS / "README.md").read_text("utf-8").split())
    for said in (out["hint"], readme):
        assert "public root certificates and your company's" in said
        assert "python -m certifi" in said


def test_another_connection_failure_gets_no_certificate_hint():
    with pytest.raises(AubgError) as err:
        _failing("connection refused").me()
    assert "hint" not in err.value.public()


def test_a_site_without_model_views_says_uploads_are_closed():
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"detail": "Not Found"})

    http = httpx.Client(transport=httpx.MockTransport(handle))
    with pytest.raises(ModelViewError) as err:
        BoardClient("https://board.example", KEY, http).delete("s-1")
    assert err.value.status == 404
    assert "closed" in err.value.detail
    assert json.dumps(err.value.public())


def test_the_readme_helps_behind_a_company_network():
    text = (DOCS / "README.md").read_text("utf-8")
    assert "SSL_CERT_FILE" in text and "httpx[socks]" in text


def test_the_exported_client_names_no_internal_issue():
    for path in DOCS.rglob("*"):
        if path.suffix in (".py", ".md", ".toml") and path != Path(__file__):
            assert "aubg #" not in path.read_text("utf-8"), path
