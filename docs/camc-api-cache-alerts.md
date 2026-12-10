# API cache accounting and low-hit notifications

CAMC 1.2.223. Scope: API requests using the CAMC native API proxy. Ordinary
login sessions remain outside this accounting. Statistics and notifications
belong to the `camc api` command, independently of agent lifecycle/status.
Each provider/API profile/tool/actual upstream model has one shared window
and notification cooldown, including requests from multiple agents/proxies.
Samples from different tools, profiles, models or providers are not mixed.

The owner requested two actions: retain a log/status warning and email the
user. Neither the agent nor API requests are stopped. No permission, history,
cache setting or model is changed automatically.

## Accounting

Use **input-token-weighted** cache hits, not the percentage of requests with
any hit and not the average of individual request percentages:

```text
window_hit_rate = sum(cached_input_tokens) / sum(total_input_tokens)
```

- Native Claude Messages: total input is `input_tokens` +
  `cache_read_input_tokens` + `cache_creation_input_tokens`. Cache reads are
  the numerator; writes are misses for this metric.
- Native OpenAI Responses/Chat: input already includes cache reads; use
  `input_tokens_details.cached_tokens` / `input_tokens`, or the corresponding
  `prompt_tokens_details` / `prompt_tokens` fields.
- Claude streaming input/cache counts from `message_start.message.usage`
  and cumulative output counts from `message_delta.usage` are merged by
  field. Repeated snapshots are not summed. Stream errors invalidate usage.
- Missing/invalid counters mean **unknown**, never a measured 0%. A window
  containing unknown cache samples cannot trigger a low-cache email.
- Only completely forwarded HTTP 200 inference POST responses enter the
  window. `/messages/count_tokens` (with or without `/v1`, query parameters
  or a trailing slash) is forwarded normally but never enters this window,
  even if its response happens to include usage fields. Requests with zero
  total input do not enter it. No extra inference requests run.

Version 1.2.223 fixes token-counting responses polluting the window with
unknown samples. Existing proxy processes need a new launch to adopt this
code. Historical unknown samples have no endpoint attribution, so they are
retained until normal inference traffic rolls them out; genuine missing
inference usage must not be silently discarded.

These semantics follow the native
[Claude usage contract](https://platform.claude.com/docs/en/build-with-claude/prompt-caching#tracking-cache-performance)
and [OpenAI usage contract](https://developers.openai.com/api/docs/guides/prompt-caching).
Accounting depends on the provider reporting those counters faithfully.
The hit rate is a utilization metric, not a verified invoice or cost saving.

## Threshold and notification

Initial defaults, configurable in `~/.cam/api-models.json`:

```json
{
  "cache_alert": {
    "enabled": true,
    "min_hit_rate": 0.20,
    "window_requests": 20,
    "min_input_tokens": 50000,
    "cooldown_seconds": 3600,
    "email_to": "YOUR_EMAIL",
    "smtp_host": "example.com",
    "smtp_port": 25
  }
}
```

There is no universal economically optimal cache ratio. Twenty percent is
an initial warning threshold chosen for this implementation, not a provider
requirement. Use the actual workload to adjust it.

1. Wait for a full 20-request window with at least 50,000 total input tokens.
2. If its hit rate is strictly below the threshold, mark status `low` and
   write an event. Require **three consecutive low evaluations** before mail;
   these are overlapping rolling windows, evaluated after API completions.
3. Send at most one email per provider/API/tool/model per hour. Further low
   traffic can trigger an hourly reminder; no traffic means no timer-driven
   email. Persist the attempt time before sending, so another agent/proxy or
   a restart does not immediately duplicate the email.
4. SMTP failures and unknown delivery outcomes are visible in status and
   obey the same cooldown. No immediate automatic resend. SMTP acceptance
   means the relay accepted the message, not proof of inbox delivery.

Status values: `warming_up`, `ok`, `low`, `unknown`, `invalid_policy`.
Agent status and conditional status hashes do not include these API metrics.
Recovery or unknown data resets the consecutive-low counter.

SMTP uses Python 3.6 standard library only, with a five-second socket timeout
in a background daemon thread. The built-in transport supports an authorized,
unauthenticated relay, following the internal send-email skill's transport.
Other Linux installations can configure their own suitable relay. No mail
is sent by default on a fresh installation; explicit `enabled` and a recipient
are required. Metrics/status remain available with debug logging disabled.

## Status, logs and compatibility

```sh
camc api status
camc api status kimi-k3
camc api status kimi-k3 --tool codex
camc api status kimi-k3 --json
```

The JSON array includes API/provider/tool/model, ratio, threshold, window
token/sample counts, unknown samples, update timestamp and email status.
Profile aliases are accepted. No samples returns an empty array (or an
explanation in human output), never a fabricated zero hit rate. The update
timestamp indicates when the last API completion was observed; status is a
snapshot, not a claim that a proxy is currently running. Reading API status
never discovers agents, changes configuration, sends mail or initializes
HTTP/SMTP. `camc status AGENT` retains its agent-only meaning.

Body-free private files:

- `~/.cam/logs/api-cache-HASH.json`: latest rolling window/statistics and
  mail status, atomically replaced with mode 0600. HASH identifies the
  provider/API/tool/model group, not an agent. Internal window counters are
  excluded from command output.
- `~/.cam/logs/api-cache-HASH.lock`: Linux file lock serializing updates
  across proxy processes sharing this configuration/Home. No SMTP operation
  holds this lock; filesystem/lock errors are logged without rejecting the
  already forwarded API response.
- `~/.cam/logs/api-cache-HASH.log`: state changes and notification results.

Logs/email contain only API/provider/tool/model, counters, threshold and outcome;
no prompts, completions, keys or environment values. Observation/mail failures
do not prevent the forwarded API response. New proxies collect the new
statistics. Existing proxies need an explicitly requested restart to adopt
the implementation; no production agent is automatically rebooted or mailed
based on historical logs.

The initial 1.2.219 implementation placed these statistics under agent
status. That interface is superseded in 1.2.220; legacy per-agent snapshot
files are ignored, not imported into API windows or used to send mail.
