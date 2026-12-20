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

## Run parameters

A script can declare values that may change on every run. Steps read them as `{name}`; a value passed
at start applies to that run only, and an empty one falls back to `default` (or to "not set"):

```json
"params": [{"name": "times", "type": "integer", "description": "How many rounds", "default": 2, "min": 1}],
"steps": ["loop(script_id=\"round\", count=\"{times}\")"]
```

Types: `integer`, `number`, `text`, `boolean`; optional `min`, `max`, `choices`, `choices_from` (`stamina_targets`).
A task offers the parameters of all its enabled scripts. `game.json` may name `stamina_sync_script`
(reads stamina without spending it) and `stamina_exit_script` (leaves the stage when a clear is interrupted).
