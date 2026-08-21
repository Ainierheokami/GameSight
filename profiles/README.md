# Legacy Profiles (V1)

This directory is retained only as a non-destructive migration source.

Suggested future files:

```text
starrail.1920x1080.example.toml
genshin.1920x1080.example.toml
local.toml
```

New writes use the portable V2 layout:

```text
config/local/  # machine-only settings and installation bindings
workspace/     # versionable games, assets, scripts, and tasks
var/           # logs, captures, cache, and migration backups
```
