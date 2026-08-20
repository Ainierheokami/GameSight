from gamesight import __version__
from gamesight.games import available_games


def test_version_is_defined() -> None:
    assert __version__ == "0.1.0"


def test_new_project_has_no_game_adapters() -> None:
    assert available_games() == ()
