# CAMC API connections

`camc run -t claude|codex|pi --api NAME` connects the tool directly to the
profile's provider by default. Add `--proxy` to use the existing per-agent
loopback proxy, bounded retries, effort remapping, model-alias rewriting and
CAMC cache statistics/alerts. Direct runs use the upstream model ID and the
tool's own retry behavior; they do not produce CAMC proxy usage statistics.
Neither mode converts protocols: Codex still requires Responses, Claude
Messages, and Pi a native endpoint supported by its adapter.

```bash
camc run -t pi --api kimi-build              # direct
camc run -t pi --api kimi-build --proxy      # existing proxy mode
camc reboot AGENT --no-proxy                 # switch a saved proxy run to direct
```

Reboot and `camc launcher` retain the saved connection choice unless explicitly
overridden with `--proxy` or `--no-proxy`. Older records with a proxy port or
target-proxy marker retain proxy behavior. Existing running processes are not
changed by this default. `--proxy` requires an explicit or default API profile.

## Profile shape

`~/.cam/api-models.json` contains providers, API profiles, and ordered
per-tool defaults:

```json
{
  "version": "1.0.5",
  "tool_supported_endpoints": {
    "claude": ["messages"],
    "codex": ["responses"],
    "pi": ["completions", "responses", "messages"]
  },
  "tool_base_url_suf": {"claude": "", "codex": "/v1", "pi": "/v1"},
  "tool_supported_apis": {
    "claude": ["haiku-dsv41f"],
    "codex": ["deepseek-v4.1-flash"],
    "pi": ["deepseek-v4.1-flash"]
  },
  "providers": {
    "inference-hub": {
      "display_name": "ACME Inference Hub",
      "base_url": "https://inference-api.example.com",
      "auth_key": "inference_hub",
      "env_names": ["INFERENCE_HUB_TOKEN"],
      "token_file": "~/.my_tokens.yaml",
      "catalog_path": "/v1/models"
    }
  },
  "apis": {
    "deepseek-v4.1-flash": {
      "provider": "inference-hub",
      "model": "deepseek-v4.1-flash",
      "client_models": {
        "claude": "haiku-dsv41f",
        "codex": "deepseek-v4.1-flash",
        "pi": "deepseek-v4.1-flash"
      },
      "available_endpoints": ["messages", "responses"],
      "enabled": true
    }
  },
  "defaults": {
    "claude": ["deepseek-v4.1-flash"],
    "codex": ["deepseek-v4.1-flash"],
    "pi": ["deepseek-v4.1-flash"]
  }
}
```

`auth_key` is the default key in `token_file`; add `token_key` only when the
file uses a different key. A provider has one upstream `base_url`.

Multiple providers can coexist. Each API profile explicitly selects its
provider; identical upstream model IDs on different providers remain separate
profiles. Keep profile names/aliases unique. For a public site-specific Pi profile,
merge these entries into the existing objects (do not replace other providers):

```json
"providers": {
  "build_gateway": {
    "base_url": "https://example.com/v1",
    "auth_key": "build_gateway",
    "env_names": ["GATEWAY_API_KEY"],
    "token_file": "~/.my_tokens.yaml",
    "catalog_path": ""
  }
},
"apis": {
  "build-kimi-k3.1-pro": {
    "provider": "build_gateway",
    "aliases": ["kimi-build"],
    "model": "moonshotai/kimi-k3.1-pro",
    "available_endpoints": ["completions"],
    "allow_run": true,
    "enabled": true,
    "metadata": {
      "context_window": "REPLACE_WITH_VERIFIED_POSITIVE_INTEGER",
      "max_output_tokens": "REPLACE_WITH_VERIFIED_POSITIVE_INTEGER"
    }
  }
}
```

The existing `build_gateway` entry in `~/.my_tokens.yaml` is read by the same
token resolver as every other provider. No key copy, separate dotenv file or
manual export is required. Keep the token file private; never put the key in
this JSON. Other token files remain supported through the same `token_file`
and optional `token_key` fields.
Replace the metadata placeholders with verified positive integer token limits
for your endpoint before launch. Add `build-kimi-k3.1-pro` to `tool_supported_apis.pi`.
`--api kimi-build` selects this provider independently of the Inference Hub
profiles. `camc api check --provider build_gateway` checks only that provider;
`catalog_path: ""` skips discovery and preserves explicitly configured model
availability. A skipped catalog is not a successful inference test. Model
pickers/Claude slots remain restricted to the selected provider to prevent
sending credentials to another endpoint.

Tool endpoint and URL-suffix rules are JSON-owned. The selected profile must
be allowed by `tool_supported_apis[tool]` and share an endpoint with
`tool_supported_endpoints[tool]`, otherwise launch fails before the tool starts.
`camc api list` shows the resulting `tools=` support set.

Input/output capability facts and optional per-tool generation budgets are
separate. Claude uses environment variables, Codex an owned model catalog
referenced by `config.toml`, and Pi an owned `models.json`. See the exact
[parameter mapping and limits](api-model-metadata.md#common-parameters-and-tool-adapters).
These adapters apply identically to local and launcher-backed API runs.

## Pi Messages compatibility

For Pi's `anthropic-messages` adapter, CAMC sets
`compat.allowEmptySignature: true` on each non-Claude model in the generated
`models.json`. This keeps unsigned thinking blocks as thinking when Pi replays
them on later turns. Claude model IDs and the native `api.anthropic.com`
endpoint retain Pi's default signature handling. Other protocols do not gain
this setting automatically.

Every generated model enables `sendSessionAffinityHeaders` by default.
OpenRouter routes also default to `sessionAffinityFormat: "openrouter"`, using
the original upstream URL even behind a CAMC proxy.

Provider and API-profile objects in `api-models.json` may contain a native Pi
`compat` object; profile values override provider values, and explicit values
override these defaults. For example, to opt a particular profile out:

```json
"compat": {"allowEmptySignature": false}
```

The recognized signature/affinity booleans and affinity format are validated
before launch. Other native Pi compatibility keys pass through. These settings
apply only to Pi and survive remote launch preparation. Existing Pi processes
must be restarted with regenerated configuration to pick them up.

## Per-tool launch defaults

Each profile may contain `tool_overrides`, keyed by `claude`, `codex`, `pi`
or `cursor` (Cursor still has no API launch support). The first version accepts
only `tool_env`, `tool_args`, `tool_dir`, and `tool_launcher`. For example,
the managed Inference Hub Argon profile includes:

```json
"tool_overrides": {
  "claude": {
    "tool_env": {"DISABLE_PROMPT_CACHING": "1"}
  }
}
```

This disables Claude's unsupported explicit-cache requests for that profile;
it does not configure other tools or models. Explicit user values survive
profile refresh; setting this variable to `"0"` opts out of the default.

`tool_env` is an object of valid environment names and string values. It
merges by name, followed by explicit `--tool-env` (including the existing
`$NAME` expansion). `tool_dir` must be absolute; it and `tool_launcher` supply
defaults only when the caller did not specify those options. Launcher syntax
and directory existence use the normal launch validation.

`tool_args` is a literal argv array, e.g. `["--flag", "two words"]`, appended
before caller `--tool-args`. The long form is
`{"mode": "append", "value": ["--flag"]}`. With `mode: "replace"`, an explicit
caller `--tool-args` list replaces the profile's extra arguments entirely;
`--tool-args=''` explicitly clears them. Neither mode removes the adapter's
base command, API routing, session identity or managed flags. No shell is
evaluated by the merge.

Unknown options, wrong types and NULs are rejected during launch preparation.
Run, reboot and pane-0 recovery share that preparation. Records retain only
caller overrides, so each preparation re-reads the profile once and does not
accumulate previously appended defaults. Existing profiles without this field
retain their launch behavior. These settings do not rewrite proxy requests.

## Commands

```text
camc api list [--all]
camc api check
camc api default set NAME --tool claude|codex|pi
camc api default clear --tool claude|codex|pi
camc api default show [--json]
camc run -t claude --api NAME "prompt"
camc run -t codex --api NAME "prompt"
camc run -t pi --api deepseek-v4.1-flash -n pi-review "prompt"
camc reboot AGENT --tool-launcher none --api opus55
camc reboot AGENT --tool-launcher none --no-default-api
```

Reboot accepts `--api NAME` to switch the existing agent from login or another
API profile. `--no-default-api` switches it back to login, ignoring per-tool
defaults. Omit both to retain the saved API/login choice. An explicit API
profile is validated before the old tmux is destroyed. Reboot keeps the agent
ID and workspace and starts a fresh conversation; it does not resume history.

`--api` supports Claude, Codex and Pi. API runs use the provider token from
the environment, an optional provider token file, or the normal CAMC token
fallbacks. Codex login and API runs use the same thin adapter-declared home at
`~/.codex/<agent-id>`; auth, skills, MCP state, sessions, history, hooks, and
permission profiles link to the untouched `~/.codex` donor. Each agent owns a
private config snapshot, and only API runs add provider/catalog settings to it.

Pi API runs automatically use an owned `~/.pi/agent/<agent-id>` home, even
though ordinary Pi runs default to the shared home. Explicitly disabling
isolation for an API run is rejected. User auth/customizations remain linked;
`settings.json` and `models.json` are private files and never overwrite the
user's provider settings. The managed provider selects one model and the first
JSON-declared native endpoint that the selected profile supports: completions,
Responses or Messages. There is no protocol translation. Credentials resolve
through `$CAMC_PI_API_KEY` in the child environment and are absent from the
generated models file, command and registry.
Pi API launches keep transcripts in the donor's `sessions` directory (or
`PI_CODING_AGENT_SESSION_DIR` / an explicit `--session-dir`), so cleanup of
the private configuration home does not delete conversation history.

Pi Responses models explicitly set `headers.x-session-affinity` in the
agent-owned `models.json`: Pi's Responses adapter does not read the existing
`sendSessionAffinityHeaders` switch. The opaque key is stable for one private
agent home and differs across homes; native session headers and
`prompt_cache_key` remain unchanged. CAMC's proxy forwards the header on the
initial request and retries. This guarantees transmission, not that an upstream
provider honors affinity or retains its cache. Completions/Messages keep their
native affinity policy. Existing Pi processes need a configuration reload or
restart to load a newly generated model configuration.

Direct local/current-allocation runs do not start a proxy or API wrapper.
Remote direct runs load credentials through the same private 0600 launch file
as proxy runs, then start the tool against the upstream URL without opening a
proxy socket. The launch file is removed after tool startup. With `--proxy`,
local runs start a loopback proxy; battach, SSH, qsub and the auto chain's final
local fallback start a proxy beside the tool. Transient 429s then use CAMC's
bounded retry policy, and cache usage is available with
`camc api status NAME --tool pi`. Persistent limits are returned as errors.
`reboot`/`launcher` retain the API profile and re-resolve its credentials.
