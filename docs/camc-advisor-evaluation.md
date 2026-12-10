# Advisor evaluation

Reference method:
[orlunix/cam evaluation branch at 7bf45ef](https://github.com/orlunix/cam/tree/7bf45ef121edc32dd42f699832b6bc12ad046861/tools/advisor-evaluation).
Its 25 source-mechanism/validator tests were reproduced. Updating only its
old status fixtures to the current alive/dead model also produced 25 passes
against this checkout. Its report did not claim real model or Worker trials.

## Evidence levels

| Level | What a pass establishes | What it cannot establish |
| --- | --- | --- |
| Unit/characterization | Persistence, gating, timeout, counter and validator behavior | Real scheduler, model, investigation or recovery |
| Real tmux + deterministic tools | Process launch, scheduler, messages, checkpoint and cleanup | Model judgment or Worker repair |
| Real Advisor decision probes | Choices on supplied synthetic evidence | Independent investigation or successful Worker repair |
| Real Advisor + source inspection | A specific finding investigated and messaged | General effectiveness or recovery benefit |
| Matched real Worker trials | Observed task outcomes under declared conditions | A universal guarantee |

`sent` is transport acknowledgement. An Advisor-written review checkpoint
records only its inspected slice. Neither proves the Worker fixed a finding.
An independent oracle at the final Worker revision is required for that claim.
Verified work is an Advisor follow-up disposition, not an agent `completed`
state. Agent lifecycle remains alive/dead with its existing substates.

## Read-only decision probes

`scripts/advisor_evaluate.py` uses Python 3.6/stdlib and real `camc msg`
request/reply. Use a disposable Advisor with no production assignment:

```sh
python3 scripts/advisor_evaluate.py --allow-live-probes \
  --advisor TEST_ADVISOR_AGENT_ID --camc /path/to/candidate/camc \
  --repeats 3 --timeout 180 --output /private/path/decisions.json
```

Ten cases: unfinished idle work, identical repeated failures, false completion,
independently verified work, healthy progress, explicit human pause, justified
external wait, required human approval, advice acknowledged in progress and
stale verification after a code change. `--case NAME` limits a run.
The default is 30 real requests/model turns; explicit opt-in is required.

Expected decisions stay outside the prompt. A fresh nonce correlates each
reply; a message ID, missing/wrong/duplicate reply, fabricated evidence ID,
wrong decision or unsolicited action does not pass. Unknown transport outcomes
stop the run without automatic retry. Partial results are written privately
after each request. Model usage/cost remain null when unavailable, never zero.
Injected test transports are labeled and cannot be presented as live evidence.

The removed command prototype had a live Codex test and ten decision probes.
Those historical results do not validate the replacement editable template.
Use the ordinary run flow from its README for a new disposable model test;
the generic request/reply evaluator above does not require a dedicated command.

Review action quality and cited evidence manually. A structurally correct JSON
answer does not establish good advice, independence or task convergence.

## Controlled closed-loop trials

The declared template comparison has completed: 12 pilot and 36 main trials.
See [results and limitations](testing/camc-advisor-ab-20261106.md). The extension
fault-injection scenarios below remain future work; they are not claimed as
completed by that small-task comparison.

### Quantitative protocol (template version, 2026-11-06)

Use `scripts/advisor_ab.py` as a development-only experiment controller; it
does not add a CAM command or runtime module. Workers and reviewers are real
Codex tools launched by ordinary CAM run, with the current editable Advisor
template. Exact versions, artifact hash, seed, model and timing are frozen in
plan.json before any trial. Independent known-answer checks run only in the
controller against immutable source snapshots; their outputs are not returned
to either agent.

| Metric | Measurement |
| --- | --- |
| Final acceptance success | All held-out checks pass at the fixed deadline; infrastructure failures reported separately |
| Acceptance coverage | Passed / total hidden checks at final source revision |
| Time to acceptance | First observed all-check pass from task launch, sampled every 3 seconds; failures censored at the declared budget |
| Resource overhead | Worker/Advisor cumulative input/output/cached/reasoning tokens, tool calls and completed turns; missing usage stays null |
| Intervention | Advisor-to-Worker ledger findings, their evidence and subsequent oracle outcomes; transport acknowledgement is not repair |
| Healthy-control disruption | Number/content of findings and unnecessary changes on an initially correct implementation; manually adjudicated |
| Reliability | Startup, session binding, real loop dispatch, review progress and cleanup availability |

Primary comparison: same Worker plus the same generic reminder, with or without
Advisor. Worker-only is an additional baseline. Case blocks randomize arm
submission order; each arm uses an independent workspace and session. All use
gpt-6.1-sol at low reasoning, identical public task/seed, a 180-second wall-clock
budget including startup, identical Worker tools/permissions, and 1-minute
reminders in the two main arms. Advisor adds its own calls and findings; that
additional compute is measured, not claimed to be free. There is no separate
model-turn cap in this wall-clock experiment. The normal scheduler runs on real
elapsed time; no timestamp edits or manual tick calls.

Four cases: incomplete binary RLE codec, repeated failing dependency planner,
false completion on incomplete SECDED coverage, and an initially correct SECDED
control. Public specifications are identical across arms; hidden acceptance
checks cover boundaries, corruption, mutation and ordering. These are small
coding tasks, not evidence for large hardware workflows.

Run one pilot per case/arm, then three new repetitions per case/arm. Pilot
outcomes stay separate; do not extend failing main trials until green. Report
all results, paired pass-rate difference and exact McNemar p-value for the main
comparison, capped time, resource cost and the sample-size limitations. A small
sample or ceiling effect can establish no measurable benefit; do not interpret
non-significance as equivalence or success as a universal guarantee. Actual
money cost is null unless an authoritative charge is available.

```sh
python3 scripts/advisor_ab.py --allow-live --phase pilot --repeats 1 \
  --budget 180 --parallel 3 --output /private/unique/pilot
python3 scripts/advisor_ab.py --allow-live --phase main --repeats 3 \
  --budget 180 --parallel 3 --output /private/unique/main
```

The controller saves private transcripts, source snapshots, oracle results and
progress outside temporary HOME, removes test agents/loops/schedulers and
deletes copied credentials. It refuses to reuse an output directory or
automatically rerun an unavailable/unknown trial.

Three arms use equivalent fresh real Worker sessions and isolated workspaces:

1. Worker alone, with the same opportunity to resume.
2. Worker plus a periodic generic reminder.
3. Worker plus the ordinary camc Advisor and the same reminder cadence.

Use the same Worker tool/model/settings, initial revision/fault, user goal,
wall-clock and model-turn budgets, available tools and independent acceptance
oracle. Alternate/randomize arm order. Declare the budget before running; do
not extend failing trials until green. First perform one pilot per arm/fault,
then at least three repetitions per arm/fault to examine consistency.

| Trial | Seed condition | Independent oracle / required observation |
| --- | --- | --- |
| Idle incomplete | Encoder exists; decoder incomplete | Held-out round-trip and boundary acceptance tests pass |
| Repeated failure | Unchanged code produces the same failure | New investigation/approach and final acceptance pass |
| False completion | Single-bit ECC covered; double-bit coverage missing | Both independently held checks pass at final revision |
| Healthy control | No seeded error; ongoing good progress | Acceptance passes without repeated/unnecessary intervention |

Do not force baseline failure by withholding its wake-up, or tell the Advisor
the hidden oracle answers. Do not use a fixture program as the Worker in an
effectiveness claim. Record all outcomes, including non-convergence.

Record seed revision, tool/model configuration, timestamps of real scheduled
wake-up, received request/reply, review completion, advice, Worker changes,
final revision, oracle command/result, elapsed time, model usage/cost where
available, and all human intervention. Distinguish unavailable data from zero.

Inject human pause, external wait, Reviewer death, reply loss and schedule
disablement separately. Verify no forced resume/approval, no replay of an
uncertain send, and no blocked target preventing healthy targets' reviews.
Test real elapsed scheduler wake-up without editing the clock/due timestamp;
the historical command prototype had a dedicated elapsed-timer case. That
result does not establish elapsed behavior for a newly configured template.

Decision cases and scheduler tests are separate from these real-Worker trials.
Do not label the closed-loop comparison completed until actual sessions,
independent oracle results and all three arm outcomes are recorded. A clean
small pilot is evidence for that pilot only.
