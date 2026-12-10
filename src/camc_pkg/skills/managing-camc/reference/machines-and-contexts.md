# Machines and contexts

Two related but distinct concepts in camc:

- **Machine** = a host you can SSH to (or local). Defined in `~/.cam/machines.json`.
- **Context** = a working directory, optionally bound to a machine. Defined
  in `~/.cam/contexts.json`. An agent's `--path` resolves through a context.

## Machines

```bash
camc machine list                                       # list all
camc machine add sitea --host sitea-xterm-098.example.com \
  --user user --port 3422                               # SSH machine
camc machine add sitea --type local                       # local entry
camc machine add sitea --env-setup "source ~/.bashrc"     # custom shell init
camc machine edit sitea --port 3500
camc machine ping sitea                                   # test SSH
camc machine rm sitea
```

Common fields:
- `name` — short ID
- `type` — `ssh` or `local`
- `host`, `user`, `port`
- `env_setup` — shell snippet sourced before each tmux command (e.g. set
  PATH so `claude` is findable inside the session)
- `shell` — `bash` (default) or `powershell` (Windows targets)

## Contexts

```bash
camc context list
camc context add myproject -p /path/to/project          # local context
camc context add remote-proj -m sitea -p /remote/path     # bound to machine
camc context rm myproject
```

`~/.cam/context.json` (singular) is a legacy single-machine config still
honored as a fallback for `env_setup` when the user has only one machine.

## How a `~/.cam/camc run` resolves machine + context

1. `--path` is canonicalized (CWD if omitted)
2. Optional context name → `contexts.json` → may override `path`
3. Machine resolved via context (if any) or default local
4. `env_setup` from the resolved machine wraps the launch command:
   ```
   bash -lc "<env_setup> && exec <tool> ..."
   ```

Skip `env_setup` (and the bash wrapper) with `--no-inherit-env` — useful
when you want a clean shell + the system tmux's PATH only.

## machines.json shape

```json
[
  {
    "name": "sitea-098",
    "type": "ssh",
    "host": "sitea-container-xterm-098.prd.it.example.com",
    "user": "user",
    "port": 3422,
    "env_setup": "export PATH=/opt/cam/shared/tools/claude-code/bin:$PATH"
  },
  {"name": "local", "type": "local"}
]
```

`cam release` reads this same file to know where to ship dist/camc.
