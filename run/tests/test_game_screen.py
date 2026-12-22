"""``MediaRules.game_screen``: absent for a 1920x1080 game, so its rules JSON is unchanged."""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from aubg.wire.models import GAME_SCREEN_1080, MediaRules


def test_a_1080_game_sends_no_game_screen() -> None:
    media = MediaRules()
    assert "game_screen" not in json.loads(media.model_dump_json())
    assert "game_screen" not in media.model_dump()
    assert media.game_screen_size() == GAME_SCREEN_1080 == (1920, 1080)


def test_a_576_game_names_its_screen() -> None:
    media = MediaRules(game_screen=(1024, 576))
    data = json.loads(media.model_dump_json())
    assert data["game_screen"] == [1024, 576]
    assert MediaRules.model_validate(data) == media
    assert media.game_screen_size() == (1024, 576)


def test_an_old_server_without_the_field_reads_as_1080() -> None:
    data = json.loads(MediaRules().model_dump_json())
    assert MediaRules.model_validate(data).game_screen_size() == (1920, 1080)


def test_a_screen_is_two_integers() -> None:
    with pytest.raises(ValidationError):
        MediaRules.model_validate({"game_screen": [1024]})
