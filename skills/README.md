# Skill sources

Built-in skills have one canonical source in `src/camc_pkg/skills/` and are
embedded by the CAMC builder. Use `camc skills install` for user installations.
Optional operational recipes live here under `optional/`; they are never added
to the built-in inventory automatically. Development-only guides are under
`development/`. Do not maintain additional copies in `.agents/skills`.
