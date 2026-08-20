# Profiles

Keep machine- or account-specific settings here. Commit only reusable examples;
use `local.*` names for private settings, which are ignored by Git.

Suggested future files:

```text
starrail.1920x1080.example.toml
genshin.1920x1080.example.toml
local.toml
```

WebUI currently maintains these ignored local files automatically:

```text
local.games.json  # game process, assets, and optional launch command
local.tasks.json  # task metadata and ordered automation steps
local.osd.json    # explicit OSD target whitelist
```
