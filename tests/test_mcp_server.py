from gamesight.mcp_server import mcp


def test_mcp_server_has_expected_name() -> None:
    assert mcp.name == "GameSight"
