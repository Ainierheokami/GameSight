import pytest

from gamesight.windowing import outer_size_for_client, parse_aspect, parse_size


def test_parse_size_and_aspect() -> None:
    assert parse_size("1920x1080") == (1920, 1080)
    assert parse_aspect("16:9") == (16, 9)


@pytest.mark.parametrize("value", ["1920", "0x1080", "1920x20000"])
def test_parse_size_rejects_invalid_values(value: str) -> None:
    with pytest.raises(ValueError):
        parse_size(value)


def test_outer_size_accounts_for_nonclient_frame() -> None:
    assert outer_size_for_client((816, 639), (800, 600), (1280, 720)) == (1296, 759)
