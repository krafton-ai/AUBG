from __future__ import annotations

import json
from pathlib import Path

from aubg.wire.models import ALL_MODELS
from aubg.wire.schema import json_schema, main, render

SCHEMA_FILE = (
    Path(__file__).resolve().parents[1] / "schema" / "aubg-wire-0.1.schema.json"
)


def test_committed_schema_is_current():
    assert SCHEMA_FILE.exists(), "generate it: python -m aubg.wire.schema --write ..."
    assert SCHEMA_FILE.read_text(encoding="utf-8") == render(), (
        "schema/aubg-wire-0.1.schema.json is stale; regenerate with "
        "python -m aubg.wire.schema --write schema/aubg-wire-0.1.schema.json"
    )


def test_schema_holds_every_model():
    defs = json_schema()["$defs"]
    for model in ALL_MODELS:
        assert model.__name__ in defs
    assert defs["ActRequest"]["additionalProperties"] is False
    assert defs["StepInput"]["additionalProperties"] is False
    assert "additionalProperties" not in defs["ActReply"]
    assert json.loads(render())["title"] == "aubg-wire/0.1"


def test_check_flag(tmp_path):
    good = tmp_path / "s.json"
    assert main(["--write", str(good)]) == 0
    assert main(["--check", str(good)]) == 0
    good.write_text("{}\n")
    assert main(["--check", str(good)]) == 1
