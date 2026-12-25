"""JSON Schema of the wire models.

``schema/aubg-wire-0.1.schema.json`` in the package source is the committed
output of :func:`json_schema`; a test regenerates it and compares.

    python -m aubg.wire.schema --write schema/aubg-wire-0.1.schema.json
    python -m aubg.wire.schema --check schema/aubg-wire-0.1.schema.json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from pydantic.json_schema import models_json_schema

from aubg.wire.models import ALL_MODELS
from aubg.wire.stream import STREAM_MODELS
from aubg.wire.version import ACTION_SPACE, WIRE_VERSION

SCHEMA_ID = "aubg-wire-0.1.schema.json"


def json_schema() -> dict[str, Any]:
    """One JSON Schema document whose ``$defs`` hold every wire model and enum,
    including the realtime stream messages (:mod:`aubg.wire.stream`)."""
    _, top = models_json_schema(
        [(m, "validation") for m in (*ALL_MODELS, *STREAM_MODELS)],
        ref_template="#/$defs/{model}",
    )
    defs = top.get("$defs", {})
    for model in STREAM_MODELS:
        # The models default ``type``; on the wire a message without it is not read.
        required = defs[model.__name__].setdefault("required", [])
        if "type" not in required:
            required.insert(0, "type")
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": SCHEMA_ID,
        "title": WIRE_VERSION,
        "description": f"AUBG participant wire schema {WIRE_VERSION}, action space "
        f"{ACTION_SPACE}. Response objects may carry extra fields; request objects "
        "may not.",
        "$defs": defs,
    }


def render() -> str:
    """The schema as committed: sorted keys, two-space indent, trailing newline."""
    return (
        json.dumps(json_schema(), indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    )


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m aubg.wire.schema")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--write", type=Path, help="write the schema to this file")
    g.add_argument("--check", type=Path, help="exit 1 if this file differs")
    args = p.parse_args(argv)
    text = render()
    if args.write:
        args.write.write_text(text, encoding="utf-8")
        return 0
    if args.check:
        current = args.check.read_text(encoding="utf-8") if args.check.exists() else ""
        if current != text:
            print(f"{args.check} is stale; regenerate with --write", file=sys.stderr)
            return 1
        return 0
    sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
