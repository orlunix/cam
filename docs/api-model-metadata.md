# API model metadata

CAMC keeps model capability metadata in `~/.cam/api-models.json`. A common
parameter layer supplies Claude, Codex and Pi adapters. Metadata is refreshed
by `camc api check`; ordinary launches use the saved snapshot without another
metadata request.

## Sources and projections

- Authenticated `GET /model/info` supplies input/output limits and capability
  flags for the exact public `model_name`. Multiple deployments use the minimum
  numeric limit and the intersection of capabilities; conflicting values are
  recorded in `route_conflicts`. Missing fields remain unknown at this source.
- `GET /v1/models` refreshes the provider model-id catalog and published
  context/output limits. These take precedence over older cost-map limits;
  exact `/model/info` route facts take precedence over both.
- `/public/litellm_model_cost_map` supplies context/output limits when
  available; it is fetched directly from the provider host.
- Codex API runs receive an agent-owned `~/.codex/<agent-id>/camc-model-catalog.json`
  and can switch among enabled profiles from the same provider that advertise
  `responses` with `/model`.
- The Codex catalog template normally uses the cached GPT-5.5 row. If a
  newer or managed CLI exposes different model names, CAMC can instead reuse
  a complete visible coding-model row from that CLI's own cache, or the
  managed `gpt-reserve` row (which may be hidden in its picker). It does not
  download or invent a cache schema.
- Claude receives `CLAUDE_CODE_MAX_CONTEXT_TOKENS` and
  `CLAUDE_CODE_AUTO_COMPACT_WINDOW` from `context_window`. The latter controls
  compaction only; it does not establish the model's actual context capacity.
- Pi receives `contextWindow`, `maxTokens`, `input` and `reasoning` in its
  agent-owned `models.json`.

The route cache `_model_info` stores only whitelisted limits, capabilities and
source information. It never stores upstream `litellm_params` or credentials.
An unavailable endpoint keeps the last successful cache. Providers without
this endpoint can set `model_info_path` to an empty string. Verified managed
input/output fallbacks were rechecked on 2026-11-23; unknown custom models must supply
`metadata.context_window` rather than silently receiving 128K/131K.

The managed Kimi entry is now `kimi-k3.1-pro`, model ID
`provider/moonshotai/kimi-k3.1-pro`, with short alias `opus-k31p`.
Only this version appears in the managed list. Older K3 and low/high/max
profiles migrate their defaults, budgets and tool launch options to it;
older human-readable names remain compatibility aliases. Old limits,
endpoint declarations, effort mappings and enabled flags are not reused.
Independently configured profiles on another provider are preserved.
Run `camc api check` to verify availability under the current key.

For K3.1 Pro, authenticated IHUB `/model/info` on 2026-11-23 reports a
1,000,000-token input window, a 1,048,576-token output capability, tool calling,
vision and reasoning. Effective output budgets remain bounded by context.
Real native Messages, Responses and Chat Completions requests all returned
the expected text. This check does not establish every effort level.

The candidate single-file CLI was also tested with actual `camc run -t claude
--api opus-k31p --tool-launcher none` inside existing LSF job 2099855757 on
`site-a3-sim-e14-003`. Claude Code 2.1.330 reached `started`, used Read on a
random test file and returned its exact nonce in 6.458 seconds. The private
HOME was initialized for Claude and its first autorun confirmation was
handled during the test. Test tmux, monitor, proxy and runtime files were
removed; no new allocation was submitted. Focused regression: 182 passed,
one skipped for the absent isolated Codex cache, one pre-existing custom-API
test deselected because its fixture lacks required context metadata.

## Common parameters and tool adapters

Model facts and user budgets are separate:

```json
{
  "metadata": {
    "max_input_tokens": 1048576,
    "context_window": 1048576,
    "max_output_tokens": 1048576,
    "supports_vision": true
  },
  "tool_parameters": {
    "pi": {"max_output_tokens": 16384}
  }
}
```

Here the provider advertises a 1M input window and output capability while Pi
retains a 16K response budget. These are separate limits, not a 2M context.
`parameters.context_window` and `parameters.max_output_tokens` optionally set
common budgets. `tool_parameters.<tool>` overrides those budgets for one tool.
Budgets must be positive integers and are bounded by known model limits.
Input and output maxima are never added together as a larger context window.

| Common parameter | Claude | Codex | Pi |
| --- | --- | --- | --- |
| `context_window` | Env `CLAUDE_CODE_MAX_CONTEXT_TOKENS` + `CLAUDE_CODE_AUTO_COMPACT_WINDOW` | `config.toml` references an owned catalog with `context_window`, `max_context_window` | Owned `models.json`: `contextWindow` |
| Explicit output budget | Env `CLAUDE_CODE_MAX_OUTPUT_TOKENS`, bounded to the CLI's 128,000 ceiling | Rejected: no verified native setting | Owned `models.json`: `maxTokens` |
| Known vision capability | No verified override | Catalog `input_modalities` | `input` |

`max_input_tokens` is retained separately. IHUB publishes no separate combined
window field in these route rows, so CAMC derives a conservative
`context_window` from the published input limit and never adds the output
limit to it. Tools still reserve space for generation and compaction.

Codex retains its existing 95% effective context policy. Claude's native
compaction logic and Pi's compaction reserve still apply. With no explicit
budget, Claude/Codex retain native output defaults and Pi uses its documented
16,384 default (bounded by the model/window). A metadata refresh does not turn
either the old or the new output capability into a generation budget. Only
the explicitly tagged legacy Pi budget is migrated out of metadata into
`tool_parameters.pi`; existing common/per-tool budgets are preserved.
Existing reasoning-level and endpoint policies remain authoritative:
a reasoning boolean does not prove that every effort level is supported.

Third-party Claude client aliases use short names such as `sonnet-argon`,
`opus-k31p`, and `haiku-dsv41f`; previous long aliases remain resolvable. This
avoids matching a native Claude model and lets the declared context window
take effect while keeping compaction enabled. Native Claude IDs remain
unchanged. For known Claude IDs the native capacity remains authoritative;
a smaller configured window adjusts the compaction target rather than
guaranteeing a hard capacity override. See the
[Claude context rules](https://code.claude.com/docs/en/model-config#which-ids-claude_code_max_context_tokens-applies-to)
and [output override limits](https://code.claude.com/docs/en/env-vars).

Pi's native adapter emits `max_tokens` for Messages/Chat Completions or
`max_output_tokens` for Responses and fits it into remaining context. Codex's
catalog is loaded through the documented
[`model_catalog_json` setting](https://learn.chatgpt.com/docs/config-file/config-reference);
CAMC does not invent an output setting or rewrite the request in the proxy.
Cursor remains login-only, without a CAMC API parameter adapter.

For Argon, IHUB advertises 1,048,576 input and output maxima, while Google's
native model shares its context across input, thinking, tool calls and output.
Long generation beyond a single response segment needs continuation support;
CAMC has not verified IHUB continuation and does not automatically request a
1M response. See [Google's Argon guide](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/guides/gemini-4-argon).

The resolved `model_parameters` and `model_parameter_adapter` are recorded
without secrets in the agent's API runtime receipt and carried in the private
target-launch configuration. Local and launcher paths use the same adapter.
Already-running tools need restart/reload to receive new settings.

Each Codex API home links `~/.codex/skills` and any `*.config.toml` permission
profiles when they exist. It does not modify the normal subscription home.
Permission escalation remains explicit: CAMC does not enable a linked YOLO
profile or inject approval/sandbox bypass settings automatically.

## API entry metadata

```json
{
  "available_endpoints": ["completions", "messages", "responses"],
  "metadata": {
    "context_window": 1048576,
    "max_output_tokens": 131072,
    "supports_tools": true,
    "supports_reasoning": true,
    "reasoning_levels": [],
    "supports_reasoning_summaries": false,
    "source": "litellm_cost_map",
    "synced_at": "2026-08-11T12:00:00Z"
  }
}
```

`available_endpoints` is a capability declaration, not a fallback order.
Claude requires native `messages`; Codex requires native `responses`. A
profile missing the selected adapter's endpoint is rejected before launch.
Endpoint paths and `/v1` suffixes come from adapter configuration. Provider
JSON has one `base_url` and no endpoint map or URL override.

## Commands

```bash
camc api check
camc api list --all
camc api default set deepseek-v4-pro --tool claude
```

Tokens remain outside this file (environment, provider `token_file`, or the
normal CAMC token fallback).

## November 2026 model refresh

The managed profiles include GPT 6.1 Sol/Terra, GPT 6 Astra/Sol/Luna,
Claude Opus/Sonnet/Haiku 5.5, Gemini 4 Argon, Grok 4.7, DeepSeek V4.1
Flash, Kimi K3.1 Pro, GLM 5.3 Flash, Qwen3.8 Flash Next and Nemotron 3.5
Super text preview. Retained profiles and custom profiles remain available.
Native GPT profiles are Codex/Responses-only; Claude
requires a profile advertising Messages. Embedding, OCR and audio entries
in the provider catalog are not automatically added as coding profiles.

`api check` refreshes the managed tool compatibility lists, retaining custom
entries. Ordinary runs and `api list` preserve explicit tool-list restrictions.
Legacy deployment IDs are resolved only against exact, known alternatives
for the same model in the current provider catalog; a GLM 5.2 selection never
silently becomes GLM 5.3. The resolved ID survives later configuration loads.

Catalog presence checks key visibility, not inference health. A provider can
still return a deployment error or rate limit. Native endpoint probes and
their observed limitations are recorded separately in the testing report.

CAMC 1.2.218 contains 21 managed profiles. DeepSeek V4 Flash, Kimi K2.6,
Kimi K2.7 and Qwen3.5 397B have been retired. Configuration refresh removes
their profiles, aliases and default/tool-policy references. Remaining ordered
default selections are kept; an empty default list returns to normal login.
No replacement model is selected automatically. Independently named custom
profiles and provider credentials are preserved.

## Proxy compatibility policy

The proxy preserves native request history, reasoning items, user messages
and `previous_response_id`. It does not cache prior outputs or reconstruct
continuations. Model routing, configured effort mapping, bounded transient
retries and optional body-free usage/debug logging remain in place.

Transport uses a 30-second connection timeout and a ten-minute first-response
budget shared across connection retries, followed by a ten-minute read-idle
timeout. SSE fragments are forwarded as they arrive rather than buffered to
64 KiB. A broken initial response can be retried before downstream headers or
model output are sent; output already delivered is never replayed. HTTP body
framing distinguishes a truncated stream from a complete response. Exhausted
pre-output failures return a bounded HTTP 502/504 error, and debug logs record
the failure phase and byte count without recording request content or credentials.

Each protocol workaround must name the affected **tool and model**, identify
the reproduced failure and have tests proving that other combinations are
unchanged. A provider error alone does not justify a global rewrite.

| Tool | Model | Endpoint and condition | Workaround and evidence |
|---|---|---|---|
| Codex | DeepSeek V4 Pro | Responses request contains a `text` object without `format` | Add `text.format = {"type":"text"}`; Inference Hub returned HTTP 400 without it and 200 with it on 2026-11-08. |

The exact supported deployment IDs for that exception are
`provider/deepseek-ai/deepseek-v4-pro` and the legacy
`deepseek-v4-pro`. The proxy checks the launch plan's
tool and bound upstream model; a client model alias cannot activate it.
Explicit formats are preserved. Claude, Cursor, Pi, other models, other
endpoints and an unknown tool do not receive this fix. When debug logging is
enabled, its record names `tool=codex`, the actual model and
`fix=deepseek-v4-pro-text-format`.

This fixes the demonstrated schema error; it does not establish a complete
DeepSeek/Codex tool workflow. See the
[compatibility experiments](testing/camc-api-proxy-compat-20261108.md) for
the live evidence and independent integration failures.
