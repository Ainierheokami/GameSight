# GameSight Automation Workspace

This directory contains portable automation content and is tracked by Git.

```text
games/<game-id>/game.json       Game definition without machine-specific paths
games/<game-id>/assets/         Versioned image assets and their index
games/<game-id>/scripts/        Reusable atomic action flows
games/<game-id>/tasks/          Ordered script pipelines
global/scripts/                 Cross-game scripts
global/tasks/                   Cross-game tasks
```

Machine-specific executable paths remain in `config/local/installations.json` and
runtime output remains in `var/`; neither belongs in this workspace.

The workspace can later be moved into a separate repository. Set
`workspace_path` in `config/local/app.json` or use `GAMESIGHT_WORKSPACE` to point
GameSight at the external checkout.
