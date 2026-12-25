"""Upload a game's model view to the board host (``aubg model-view``).

Uploads are closed on the public site: upload and delete answer 404 there.

A game page can show a **Model view** tab: what your agent's model was shown and what
it answered, decision by decision. After a game ends you may upload that view for
your own game as one bundle:

    <folder>/trajectory.json    schema "aubg-trajectory/0.1"
    <folder>/img/<name>.jpg     every image the document's user messages name (or .png)

``aubg model-view upload <folder or .tar/.tar.gz>`` sends it to the board host
(``--board-url`` or ``AUBG_BOARD_URL``) at ``PUT /v0/model-view/<session_id>``. Your
key is never sent: the request carries a proof made from it for this one game
(:func:`proof_for`). A game's record reaches the board host a few minutes after the
game ends, so the command retries while the host answers ``not_ready``
(``--wait-s``, default 600). ``aubg model-view delete`` removes your upload.

The format of ``trajectory.json`` and the limits are in ``client/docs/api.md``.
"""

from __future__ import annotations

import hashlib
import io
import tarfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from aubg import __version__
from aubg.api import new_http

PROOF_CONTEXT = "aubg-model-view/1"
PROOF_HEADER = "X-AUBG-Proof"
DOC_FILE = "trajectory.json"
IMG_DIR = "img"
MAX_BYTES = 64 * 1024 * 1024


def proof_for(key: str, session_id: str) -> str:
    """``sha256("aubg-model-view/1\\n" + session_id + "\\n" + sha256(key))``."""
    key_sha = hashlib.sha256(key.encode("utf-8")).hexdigest()
    text = f"{PROOF_CONTEXT}\n{session_id}\n{key_sha}"
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


#: A 404 without one of the board host's own codes: the site has no such route.
CLOSED = (
    "model view uploads are closed: this site takes and shows none (or the board "
    "address is wrong)"
)


class ModelViewError(Exception):
    def __init__(self, code: str, detail: str, status: int | None = None) -> None:
        super().__init__(detail)
        self.code, self.detail, self.status = code, detail, status

    def public(self) -> dict[str, Any]:
        return {
            "ok": False,
            "code": self.code,
            "status": self.status,
            "detail": self.detail,
        }


def bundle_bytes(path: Path) -> tuple[bytes, str]:
    """The request body and its content type: a tar file as it is, or a folder
    packed as ``.tar.gz`` (``trajectory.json`` and ``img/`` only)."""
    if path.is_dir():
        if not (path / DOC_FILE).is_file():
            raise ModelViewError("bad_bundle", f"no {DOC_FILE} in {path}")
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            tar.add(path / DOC_FILE, arcname=DOC_FILE)
            img = path / IMG_DIR
            if img.is_dir():
                for image in sorted(img.iterdir()):
                    if image.is_file() and not image.is_symlink():
                        tar.add(image, arcname=f"{IMG_DIR}/{image.name}")
        data, kind = buf.getvalue(), "application/gzip"
    elif path.is_file():
        data = path.read_bytes()
        kind = "application/gzip" if data[:2] == b"\x1f\x8b" else "application/x-tar"
    else:
        raise ModelViewError("bad_bundle", f"{path} is neither a folder nor a tar file")
    if len(data) > MAX_BYTES:
        raise ModelViewError(
            "game_too_large", f"the bundle is {len(data)} bytes, over 64 MiB"
        )
    return data, kind


@dataclass
class BoardClient:
    board_url: str
    key: str
    http: httpx.Client | None = None
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic

    def __post_init__(self) -> None:
        if self.http is None:
            self.http = new_http(
                self.board_url,
                timeout=httpx.Timeout(300.0, connect=15.0),
                headers={"User-Agent": f"aubg-client/{__version__}"},
            )

    def _url(self, session_id: str) -> str:
        return f"{self.board_url.rstrip('/')}/v0/model-view/{session_id}"

    def _send(
        self,
        method: str,
        session_id: str,
        *,
        content: bytes | None = None,
        kind: str | None = None,
        wait_s: float = 0.0,
        every_s: float = 20.0,
    ) -> dict[str, Any]:
        assert self.http is not None
        headers = {PROOF_HEADER: proof_for(self.key, session_id)}
        if kind:
            headers["Content-Type"] = kind
        deadline = self.clock() + wait_s
        while True:
            try:
                res = self.http.request(
                    method, self._url(session_id), content=content, headers=headers
                )
            except httpx.HTTPError as exc:
                if self.clock() + every_s > deadline:
                    raise ModelViewError("unreachable", str(exc)) from exc
                self.sleep(every_s)
                continue
            body = _json(res)
            if res.status_code < 400:
                return body
            err = body.get("error") if isinstance(body.get("error"), dict) else {}
            code = str(err.get("code") or "http_error")
            # Only the answers that say "later": a 404 that is not the board host's
            # not_ready (a wrong address) is final.
            waitable = (res.status_code, code) in (
                (404, "not_ready"),
                (429, "busy"),
            ) or (res.status_code in (502, 503, 504) and code == "http_error")
            if waitable and self.clock() + every_s <= deadline:
                self.sleep(every_s)
                continue
            detail = str(err.get("message") or res.text[:300])
            if (res.status_code, code) == (404, "http_error"):
                detail = CLOSED
            raise ModelViewError(code, detail, res.status_code)

    def upload(
        self, session_id: str, path: Path, *, wait_s: float = 600.0
    ) -> dict[str, Any]:
        data, kind = bundle_bytes(path)
        return self._send("PUT", session_id, content=data, kind=kind, wait_s=wait_s)

    def delete(self, session_id: str) -> dict[str, Any]:
        return self._send("DELETE", session_id)

    def close(self) -> None:
        if self.http is not None:
            self.http.close()


def _json(res: httpx.Response) -> dict[str, Any]:
    try:
        body = res.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


__all__ = [
    "BoardClient",
    "ModelViewError",
    "PROOF_HEADER",
    "bundle_bytes",
    "proof_for",
]
