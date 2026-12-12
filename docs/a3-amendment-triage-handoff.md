# Hand-off: changing a requirement mid-way, with automatic triage ("A3")

Audience: engineers adding this to an AI software factory. Nothing here depends on a language, framework or model vendor.
Status in the reference factory (`factory-system/`): **A2 is built and tested; the triage step that makes it A3 is not built.**
This document specifies A3 completely and says where the reference code already provides the parts underneath it.

---

## 1. The problem

A person changes the requirement while a job is already running. Three bad outcomes are easy to fall into:

1. **Ignore it.** The job delivers something nobody asked for.
2. **Apply it under a working agent.** An agent that is mid-task receives a requirement that changed under it. Output is a mix of old and new.
3. **Always restart.** Every small tweak throws away all finished work, spec, code, tests and reviews.

A3 avoids all three: a change is recorded at once, applied only at a safe point, and **sized before it is applied**. A small change
revises the spec and redoes only the delta. A large change is not applied silently; the person is told to restart with a combined
requirement, because that is cheaper than patching.

Policy in one sentence: *apply it if it is cheap, ask the person if it is not, and never decide that on the model's word alone.*

---

## 2. What the host factory must already have

If one of these is missing, build it first. A3 sits on top of them.

| # | Capability | Why A3 needs it |
|---|---|---|
| C1 | **Durable job state on disk** (files or a database), not only in memory | An amendment must survive a crash and be picked up by a different process |
| C2 | **Stage boundaries**: a place between two agents where the orchestrator has control | The only safe moment to change a requirement |
| C3 | **A spec with stable ids** for each acceptance criterion (`AC-1`, `AC-2`, ...) | Triage measures a change as "which criteria moved" |
| C4 | A **spec-writing agent** that can rewrite the spec from instructions | Produces the revised spec |
| C5 | Build and test agents that can **work on a delta** (change only what a criterion needs) | Otherwise A2 degenerates into a full rebuild |
| C6 | **Review rounds and an approval step** whose results can be marked void | Old verdicts judged the old spec |
| C7 | **Idempotent stages**: a stage re-run after a restart skips work that is still valid | Lets the pipeline restart from the top after an amendment |
| C8 | A **cross-process lock** for job state | The person's `amend` command and the running job are different processes |
| C9 | A **cancel** that stops a job between model calls and keeps its branch and evidence | The RESUBMIT outcome needs it |

The orchestrator, not an agent, owns every state change. Agents write reports; the orchestrator decides what they mean.

---

## 3. Behaviour at a glance

```
person: amend <job> "change text"
   |
   v
[record]  amendments.json  (status=pending, no effect on the job yet)
   |
   |   ... the job keeps running; no agent is interrupted ...
   v
[next stage boundary]  checkpoint() finds a pending amendment
   |
   v
[triage]  (new in A3)
   1. spec-writer drafts a revised spec to a DRAFT file, never to spec.md
   2. orchestrator measures the draft against the current spec  (deterministic)
   3. orchestrator applies the thresholds                        (deterministic)
   |
   +-- verdict NO_CHANGE  -> mark applied, nothing else happens
   |
   +-- verdict APPLY      -> promote draft to spec.md, then the A2 procedure:
   |                           delta build + delta tests, void old rounds and approval,
   |                           reset the rework budget, restart the pipeline
   |
   +-- verdict RESUBMIT   -> job is left UNTOUCHED and keeps running on the old spec.
                             Amendment status = rejected_too_large, with the numbers and a
                             proposed combined requirement. The person chooses:
                               cancel + resubmit      (recommended), or
                               amend --force          (apply it anyway, as A2)
```

Everything left of the triage box is A2 and already exists in the reference factory. The triage box is what A3 adds.

---

## 4. Definitions

| Term | Meaning |
|---|---|
| **Amendment** | One recorded change request: number, text, time, status |
| **Batch** | All amendments recorded before one boundary; applied together as one spec revision and one triage |
| **Boundary / checkpoint** | A point between two agents. Cancel is also checked before every model call |
| **Delta** | The code and tests that must change because criteria changed |
| **Void round** | A review round or approval that judged the old spec: kept on disk as evidence, never counted again |
| **Waste** | Finished work a revision throws away: criteria that were changed or removed after code and tests were written for them |
| **Draft spec** | The spec-writer's proposed revision, kept separate until triage accepts it |

Amendment status: `pending` -> `applied` | `no_change` | `rejected_too_large` | `triage_failed` | `not_applied` (job was delivered first).

---

## 5. Data contracts

### 5.1 `amendments.json` (per job)

```json
{ "items": [ { "n": 1, "text": "Also reject negative quantities", "at": "2026-12-12T10:05:00+0000",
               "batch": 1, "status": "pending", "applied_at": null, "note": "", "triage": "triage-1.json" } ] }
```

* Writes go through the cross-process lock (C8). Numbers are never reused.
* Cap per job (default 2). A third is refused at `amend` time with the advice "cancel and submit the combined requirement".

### 5.2 Files written per batch

```
spec.md                          current spec (changes only when a verdict is APPLY)
spec-before-amendment-<b>.md     copy of the spec before batch b (written once, never overwritten)
spec-draft-<b>.md                the spec-writer's proposal (always written, whatever the verdict)
triage-<b>.json                  the measurement and the verdict (schema below)
amendments/batch-<b>.json        step markers so a crash resumes instead of restarting
decision-before-amendment-<b>.md the old approval, kept as evidence
```

### 5.3 `triage-<b>.json`

```json
{
  "batch": 1, "amendments": [1],
  "stage_at_amendment": "review",          // spec | build | review | approval
  "work_done": { "build_commits": 3, "test_commits": 2, "review_rounds": 1 },
  "old": { "ac_total": 8 },
  "delta": { "unchanged": ["AC-1","AC-2","AC-4","AC-5","AC-6"],
             "changed": ["AC-3"], "removed": ["AC-7"], "added": ["AC-9"],
             "renumbered": [] },
  "metrics": { "waste_ratio": 0.25, "waste_count": 2, "added_count": 1,
               "goal_similarity": 0.97, "scope_sections_changed": [] },
  "limits":  { "max_waste_ratio": 0.34, "max_waste_count": 3, "max_added": 5, "min_goal_similarity": 0.8 },
  "verdict": "APPLY",                      // APPLY | RESUBMIT | NO_CHANGE
  "reasons": ["2 of 8 criteria change (25%), within the 34% limit"],
  "agent_claim": { "verdict": "APPLY", "summary": "..." },     // what the model said; informational only
  "proposed_combined_requirement": null    // text, only when RESUBMIT
}
```

`agent_claim` is recorded for audit. **The verdict is computed by the orchestrator from `delta` and `metrics`.** If the two disagree,
log it; the orchestrator's verdict wins.

### 5.4 Job metadata the host must add

| Field | Purpose |
|---|---|
| `round_floor` | Last round number that judged an older spec. New rounds start at `round_floor + 1` |
| `round_limit` | Absolute round cap. After an applied batch: `round_floor + max_review_rounds` (fresh budget) |

### 5.5 Spec format rules (C3 made precise)

* One criterion per line: `AC-<n>: <testable statement>`. Ids are **stable**: a criterion that is unchanged keeps its id and its wording.
* New criteria take the next free number. A removed criterion's number is never reused.
* A final section `## Amendments` with one line per amendment: `Amendment <n>: <what changed>. Changed: AC-x. Added: AC-y. Removed: none.`
* Required sections of the original spec stay (goal, scope, scenarios, regression risks, open questions, and screens/journeys if user-facing).

---

## 6. Triage in detail

### 6.1 Step 1: draft (model)

Run the spec-writing agent with the *revise* task (section 8). It writes `spec-draft-<b>.md` and **must not** touch `spec.md`.
The orchestrator validates the draft with the same spec validator used for a first spec, plus:

* the draft differs from the current spec after whitespace and punctuation normalisation, **or** the agent declares `NO_CHANGE` with a reason;
* every amendment number in the batch appears in the `## Amendments` section;
* **id stability**: no criterion text from the old spec reappears under a different id (that is a renumbering).
  Renumbering makes every downstream mapping wrong, so reject the draft and re-run the agent, with the offending pairs in the message.
  Retry at most twice, then `triage_failed`.

### 6.2 Step 2: measure (deterministic code, no model)

Parse both specs. Normalise each criterion (lower-case, collapse whitespace, drop punctuation). Compare by id:

| Same id, text similarity (token Jaccard) | Result |
|---|---|
| >= 0.90 | `unchanged` (rewording only) |
| < 0.90 | `changed` |
| id only in old | `removed` |
| id only in new | `added` |
| old text found under another id | `renumbered` (validation failure, see 6.1) |

Metrics:

```
waste_count  = |changed| + |removed|
waste_ratio  = waste_count / max(ac_total_old, 1)
added_count  = |added|
goal_similarity = Jaccard(tokens of old '## Goal', tokens of new '## Goal')
scope_sections_changed = headings among {Scope, Impacted code} whose text similarity < 0.7
```

Waste is counted only when work exists for those criteria. If the job is still at the spec stage (no build or test commits),
`waste_count` is 0: nothing is thrown away, so the amendment is always `APPLY` (or a plain re-spec).

### 6.3 Step 3: decide (deterministic code, no model)

```
if no change (normalised drafts equal)                         -> NO_CHANGE
else if work_done is none                                      -> APPLY
else if any of:
        waste_ratio    > max_waste_ratio       (default 0.34)
        waste_count    > max_waste_count       (default 3)
        added_count    > max_added             (default 5)
        goal_similarity < min_goal_similarity  (default 0.80)
        scope_sections_changed is non-empty                    -> RESUBMIT
else                                                           -> APPLY
```

Why these defaults: one third of the criteria is roughly where patching two layers (code and tests) plus a fresh review round
costs more than starting over with the full requirement. The absolute caps stop a large job from hiding a big change behind a small
ratio. A changed goal or scope means the job is solving a different problem. **These are starting points. Measure your own
rebuild cost and tune them**; keep them in configuration, not in code.

Optional second signal if the host can compute it cheaply: files changed on the build branch that the *changed* criteria touch, as a
share of all changed files. Add it as one more `reasons` line and a limit (`max_rework_file_ratio`), not as a replacement for the rules above.

### 6.4 Step 4: act

* **NO_CHANGE**: mark `no_change`, tell the person ("already covered by AC-n"), do nothing else.
* **APPLY**: copy the old spec to `spec-before-amendment-<b>.md` (once), promote the draft to `spec.md`, then run the A2 procedure (section 7).
* **RESUBMIT**: change nothing in the job. Mark `rejected_too_large`. Write `proposed_combined_requirement` (original request plus
  all amendment texts, concatenated verbatim, not summarised, so nothing is lost). Show the person the numbers from `triage`.
  `amend --force` re-runs the batch with the verdict forced to `APPLY` (recorded as `forced: true`).

**Fail closed.** If the draft cannot be produced or validated (model error, three rejected drafts), set `triage_failed`, leave the job and
spec untouched, and surface it. Never apply an untriaged amendment, and never block the job on it: it keeps running on the old spec
until a person decides.

---

## 7. The A2 procedure (what APPLY runs)

Each step writes a marker to `amendments/batch-<b>.json` so a crash resumes at the first step not marked done.

1. Mark stage `amending` on the board.
2. Promote the draft spec (6.4).
3. If build or test work exists: run the build agent and the test agent **in parallel in delta mode**.
   * Builder: "change only what the revised spec requires; do not rewrite the rest; commit; add an *Amendment* section to your report."
   * Test agent: "update your own tests for changed criteria, add tests for new ones, keep the rest; the coverage list must map **every current** criterion to a named test."
   * Judge "did anything change" against the state **recorded when the batch started**, not the state at resume time, or a resumed run is wrongly told "nothing changed".
4. Merge the test branch into the feature branch again.
5. If review rounds existed: set `round_floor = last round`, `round_limit = round_floor + max_review_rounds`.
6. Move the old approval aside (`decision-before-amendment-<b>.md`); reset review and test indicators to `pending`.
7. Mark the batch `applied`. Restart the pipeline from its first stage (C7 makes this cheap): it skips discovery and the spec,
   finds code and tests done, and starts review round `round_floor + 1`.

The old rounds stay on disk as evidence and appear in history, but are never counted toward the new budget.

### Checkpoints (where amendments and cancel are noticed)

Call `checkpoint()` at the start of every stage and between sub-stages: before discovery, spec, implement; at the top of each round;
before test execution; after reviews are written but **before their verdicts are acted on**; before rework; before approval; and **between
the approver's decision and delivery**. After applying, abandon the current pipeline pass and restart it (do not try to patch local state).

### Races to close

| Race | Handling |
|---|---|
| Amendment arrives while the job is delivering | Re-check at the last checkpoint before delivery. If it still slips through, mark it `not_applied`, add a warning on the job, tell the person to start a new request |
| Two amendments before one boundary | One batch, one draft, one triage. Not two revisions |
| An amendment arrives while a batch is half applied | Finish the in-progress batch first; the new one becomes the next batch |
| `amend` on a job nobody is running | Record it, then continue the job (it applies at its first checkpoint) |
| Human approves while an amendment is unapplied | Refuse: what was reviewed is out of date |
| Job already delivered (pull request open or merged) | Refuse `amend` and `cancel`; a change to delivered work is a new request |

---

## 8. Prompt contract for the revise-and-triage agent

Keep this vendor-neutral and put it in the spec-writer's instruction file. The agent never decides APPLY or RESUBMIT; it only revises and reports.

```
Task: REVISE the specification because the request changed after work started.

Inputs you may read: the current spec, the amendment text(s) below, the repository profile.
The current spec is the only spec in force. Write your proposal to <job>/spec-draft-<b>.md. Do not edit the current spec.

Rules:
1. Keep the id AND the wording of every acceptance criterion the amendment does not affect.
2. Change a criterion only if the amendment requires it. Do not tidy, reorder or reword others.
3. New criteria take the next free number. Never reuse the number of a removed criterion.
4. If a criterion is already satisfied by the current spec, say so; do not invent a change.
5. Keep every required section. If the spec is user-facing, update Screens and User journeys too.
6. End with '## Amendments': one line per amendment:
   'Amendment N: <what changed>. Changed: AC-x. Added: AC-y. Removed: none.'
7. Ask nothing. If the amendment is ambiguous, state your safest reading under 'Open questions'.

Finish by writing <job>/triage-claim.json:  {"verdict":"APPLY|NO_CHANGE|RESUBMIT","summary":"<2 sentences>"}
```

The claim is informational. It is useful as a cross-check (log every case where the claim and the computed verdict disagree) and as
the text shown to the person.

---

## 9. What the person sees

| Command | Result |
|---|---|
| `amend <job> "text"` while running | "Recorded as amendment 2. It is applied at the next stage boundary (job is in: review)." |
| ... on a job that is not running | Recorded and the job continues at once |
| ... APPLY | "Applied: 2 of 8 criteria changed (AC-3, AC-7 removed), AC-9 added. Rebuilding that part; reviews restart at round 2." |
| ... RESUBMIT | "Not applied: 4 of 8 criteria would change (50%, limit 34%). The job keeps running on the original spec. Recommended: `cancel <job>` and submit the combined requirement below. To apply anyway: `amend <job> --force`." |
| ... NO_CHANGE | "Already covered by AC-4; nothing to change." |
| ... `triage_failed` | "Could not size this change automatically; the job is untouched. Try again, or cancel." |
| `cancel <job> "why"` | Stops within one model step. Branch, evidence and reports are kept; working copies released |

Board and report should show: amendments applied / pending / rejected, the stage `amending`, and the triage numbers on the job card.

---

## 10. Test plan (write these first; use a scripted stub model)

Unit (pure code, no model):

1. Criterion comparison: identical, reworded (>= 0.9), changed, added, removed, renumbered (text moved to a new id).
2. Metrics and thresholds: boundary values for each limit (exactly at, just over); no work done => never RESUBMIT; empty spec; one criterion only.
3. Draft validation: unchanged draft; missing `## Amendments` line for one of two amendments; renumbering rejected and retried.
4. Cap: third amendment refused; text empty refused.
5. Batching: two amendments => one batch; an amendment arriving mid-batch becomes batch 2; crash recovery returns the same batch.

End to end (stub agents; assert on files and states, not on model quality):

6. Small change during build: APPLY, spec revised, only delta agents run, discovery not re-run, round counter correct.
7. Small change after round 1: APPLY, `round_floor = 1`, `round_limit = 1 + max_review_rounds`, old approval moved aside, approver asked again.
8. Large change: RESUBMIT, `spec.md` byte-identical, no agent beyond the draft ran, job continues, proposed combined requirement contains every amendment verbatim.
9. `--force` after RESUBMIT: applies, recorded as forced.
10. **Lying model**: the stub claims `APPLY` while its draft rewrites 6 of 8 criteria => RESUBMIT (the computed verdict wins) and a disagreement is logged.
11. **Hiding model**: the stub renumbers criteria => draft rejected and retried; after three tries `triage_failed`, job untouched.
12. Triage agent errors three times => `triage_failed`, job unchanged and still running.
13. Amendment while delivering => `not_applied` with warning; delivered job refuses `amend` and `cancel`.
14. Crash after the draft but before promotion, and after promotion but before delta: resume completes without redoing finished steps.
15. Cancel mid-agent: stops before the next model call; branch kept; amend afterwards refused.

Acceptance for "done": all of the above pass, and a **shadow run** (section 11) has produced at least 20 real triage verdicts reviewed by a person.

---

## 11. Rollout

1. **Shadow mode** (`triage.mode: shadow`): compute and log the verdict and the numbers, but act as plain A2 (always APPLY). Review the verdicts against what you would have chosen. Tune thresholds.
2. **Enforce** (`triage.mode: enforce`): RESUBMIT really holds the change back. Keep `--force`.
3. Keep `triage.mode: off` as the kill switch: behaves exactly as A2.

Configuration to expose:

```yaml
amend:
  max_per_job: 2
  triage:
    mode: shadow            # off | shadow | enforce
    max_waste_ratio: 0.34
    max_waste_count: 3
    max_added: 5
    min_goal_similarity: 0.80
    draft_attempts: 3
```

---

## 12. Pitfalls we met or designed around

* **Do not let the model size the change.** Models under-report; sizing is arithmetic on two specs.
* **Never write the draft over the live spec.** A rejected change must leave no trace in the job.
* **Judge "nothing changed" against a recorded baseline,** not against the state at resume time.
* **Do not renumber criteria.** Test mappings, review findings and the pull-request description all refer to ids.
* **Restart the pipeline, do not patch it.** Local variables (current round number, cached verdicts) go stale; idempotent stages make a restart cheap and correct.
* **Voiding a round is not deleting it.** Keep the evidence; only stop counting it.
* **An amendment is not applied while an agent is working.** Cancel is the only thing allowed to interrupt, and only between model calls.
* **Say plainly what was not applied.** A silently dropped amendment is worse than a refused one.

---

## 13. Reference implementation (A2 parts, in `factory-system/`)

| Part | Where |
|---|---|
| Amendment store, batches, cap, cancel flag | `core/amendments.py` |
| Checkpoints, batch apply, late-amendment handling, cancel, `amend_job`, `cancel_job` | `core/orchestrator.py` (`_checkpoint`, `_apply_amendments`, `_apply_batch`, `_late_amendments`, `_finalize_cancel`, `amend_job`, `cancel_job`) |
| Delta mode for build and test agents | `core/orchestrator.py` `_do_implement(jid, delta=...)` |
| Stop between model calls | `core/agent_runner.py` (`should_stop`) |
| Queue amend / cancel before a request starts | `core/jobqueue.py` |
| CLI | `core/cli.py` (`amend`, `cancel`) |
| Behaviour and edge cases as tests | `tests/test_factory.py` (`TestAmendments`, the `test_amend*` and `test_cancel*` end-to-end tests) |
| User-facing description | `README.md`, section "Changing a request mid-way" |

**What A3 adds on top (the work to do):**

1. `core/triage.py`: parse specs, compare criteria, compute metrics, decide (sections 6.2 and 6.3). Pure functions, fully unit-tested.
2. In `_apply_batch`: write the draft to `spec-draft-<b>.md` instead of `spec.md`, run triage, then promote only on APPLY.
3. A revise-and-claim prompt (section 8) and the draft validator (6.1).
4. New amendment statuses (`no_change`, `rejected_too_large`, `triage_failed`) and `amend --force`.
5. `proposed_combined_requirement` generation (plain concatenation) and the person-facing messages (section 9).
6. Config block and shadow mode (section 11).

---

## 14. Open decisions for the implementer

| Decision | Recommended default | Alternative |
|---|---|---|
| What counts as "work exists" | Any build or test commit on the job branches | Also count a finished spec when a human already approved it |
| Does RESUBMIT pause the job? | No: it keeps running on the old spec | Pause at the next boundary until the person chooses (safer when runs are expensive) |
| Similarity measure | Token Jaccard | Embedding similarity: better for rewording, adds a model dependency to a step that should be deterministic |
| Thresholds | The defaults in 6.3, tuned in shadow mode | Per-repository values |
| Ambiguous amendment | State the safest reading under "Open questions" | Ask the person before drafting (adds a human wait) |

## 15. Not covered here

Ticket-system integration, changing a requirement **after** delivery (that is a new request), merging amendments from several people,
and any user interface beyond the messages in section 9.
