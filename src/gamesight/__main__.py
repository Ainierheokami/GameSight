from gamesight import __version__
from gamesight.profiles import profile_registry
from gamesight.storage import app_paths


def main() -> None:
    games = ", ".join(game.id for game in profile_registry.games()) or "none"
    print(f"GameSight {__version__}")
    print(f"Workspace: {app_paths.workspace_dir}")
    print(f"Workspace games: {games}")
    print("Run `gamesight-web` to start the local web console.")


if __name__ == "__main__":
    main()
