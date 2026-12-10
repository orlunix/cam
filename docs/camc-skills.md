# Skill installation

Advisor has a separate skill/extension inventory under
`components/advisor/skills/`. Its single `/advisor` entry and independent Node CLI
provide status, report, check, prompt, config, start and stop operations.
They are not CAMC built-in skills and are not installed by ordinary agent
startup or `camc skills install`. Advisor does not inherit CAMC/tool HOME or
project skills/plugins; only its explicit configuration controls loading.

`camc skills list` lists bundled official skills. `camc skills install`
installs those skills into HOME for Claude, Codex, Cursor and Pi. Select one
with `--tool claude|codex|cursor|pi`; `--json` reports each skill's outcome.

| Tool | HOME location | Project fallback |
|---|---|---|
| Claude | `~/.claude/skills` | `.claude/skills` |
| Codex | `~/.codex/skills` | `.codex/skills` |
| Cursor | `~/.cursor/skills` | `.cursor/skills` |
| Pi | `~/.pi/agent/skills` | `.agents/skills` |

Before launching an agent, `run` checks each relevant HOME skill against its
bundled content. An intact managed copy from a newer camc is also accepted.
When HOME is current and no project override exists, nothing is written to
the project. A missing, outdated or edited HOME skill gets a project-local
fallback; the launch never updates HOME automatically.

Managed installs include a version and content hashes in `.camc-skill.json`.
Explicit HOME installation updates intact managed copies, preserves newer
copies, and leaves customized/untracked skills alone. `--force` explicitly
replaces existing official skill copies. Other skills, credentials, sessions
and instruction files are left alone. Existing project overrides remain in
place; intact managed project copies can be updated, while custom overrides
are preserved. Skill failures remain nonblocking for agent startup.

`managing-camc-connections` is excluded from this official inventory. It is a
one-time setup helper kept at a fixed global location, such as
`/opt/cam/shared/skills/managing-camc-connections/`, with its repository source
in `.agents/skills/managing-camc-connections/`. It is neither embedded nor
automatically installed by `run` or `skills install`. Existing external or
project copies are not deleted by this change.

`camc-lsf-pause` is also excluded from the official inventory. It is a temporary,
manually invoked helper at `/opt/cam/shared/skills/camc-lsf-pause/SKILL.md`,
with source in `contrib/skills/camc-lsf-pause/`. It is not embedded, listed,
or installed by `run` or `skills install`; provide its path when needed.
It applies the temporary FARM notice through 2027-01-04 inclusive.
It provides a Python 3.6 instruction-file updater with preview, private backups,
idempotent marked blocks and per-file reporting. The skill also explains how
an authorized rollout notifies each live agent once through CAM, reports
partial/unknown delivery, and avoids rebroadcast loops. Installing the skill
does not edit instruction files or send messages. After expiration it must not
inject/broadcast the old notice or restart LSF work automatically.
