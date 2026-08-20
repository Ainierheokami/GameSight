"""Game-specific automation adapters.

Each adapter owns its UI text, image assets, coordinates, and task flows.
"""


def available_games() -> tuple[str, ...]:
    """Return registered game adapter identifiers.

    The initial skeleton deliberately registers no games. Add registrations here
    only after an adapter has its own tests and profile documentation.
    """

    return ()
