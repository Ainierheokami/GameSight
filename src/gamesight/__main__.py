from gamesight import __version__
from gamesight.games import available_games


def main() -> None:
    games = ", ".join(available_games()) or "none"
    print(f"GameSight {__version__}")
    print(f"Registered games: {games}")
    print("Add a game adapter under src/gamesight/games/.")
    print("Run `gamesight-web` to start the local web console.")


if __name__ == "__main__":
    main()
