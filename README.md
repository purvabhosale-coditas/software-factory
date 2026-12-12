# AI Software Factory

A model-independent, repository-independent pipeline: inspect an unfamiliar git repository, write a spec, **build** the feature and **independently test** it in parallel, run reviews, rework (max 2 rounds), then approve and open a pull request (or merge locally), or escalate to a human. Plain Python 3.9+, standard library only. It does not use any AI vendor's SDK, CLI or agent framework: models are reached through `config/models.yaml`.

```
 feature request
      │
 REPOSITORY DISCOVERY ──► repository-profile.md   (facts gathered from real files + an agent's judgement)
      │
 SPEC WRITER ──► spec.md
      │
      ├────────────► BUILDER ──► code on factory/<id>, build.md        (parallel, separate git worktrees)
      └────────────► TEST AGENT ► tests on factory/<id>-tests, test-agent.md
                          │  tests merged into factory/<id>
                    TEST EXECUTION  (Test Agent runs its tests; Orchestrator runs the repo's commands; evidence logged)
                          │
                    BROWSER CHECK   (user-facing only: app started, real Chromium, phone + desktop; unavailable = needs-human)
                          │
          SECURITY ∥ QA ∥ CODE ∥ (UX ∥ UI DESIGN, only if user-facing)      WAIT FOR ALL
                          │ any CHANGES → consolidated findings → BUILDER REWORK → next round (max 2)
                       APPROVER ──► APPROVE → push factory/<id> + open a pull request (or merge --no-ff)
                                └─► ESCALATE / still CHANGES after round 2 → needs-human → `factory approve|rework`
```

## Components

| Component | File | Job |
|---|---|---|
| Orchestrator | `core/orchestrator.py` | Jobs, git branches/worktrees, spawning agents, WAIT FOR ALL, rework, approval, merge, recovery. The only writer of `factory/board.json`. |
| Model Adapter | `core/model_adapter.py` | One `chat(messages)` interface. Providers: `openai_compatible` (HTTP), `command` (any executable). Retries, backoff, `Retry-After`, timeouts, malformed/empty replies, `<think>` stripping, context budget. |
| Repository Discovery | `core/repository_discovery.py` + agent | Deterministic facts (languages, manifests, commands with source and `declared`/`inferred`, tests, CI, docs, standards signals) then the agent writes the profile. |
| Execution Environment | `core/execution.py` | Sandbox every agent goes through: path boundaries, per-role write permissions, protected test files, command policy, timeouts, output caps, secret redaction, evidence log. |
| Agent System | `core/agent_runner.py`, `agents/*.md` | A text-action protocol (JSON action per turn) that works with models that have no native tool calling. Output files are validated before an agent may finish. |
| Browser check | `core/browser_check.py`, `core/browser/runner.cjs` | For user-facing jobs: starts the app, runs the Test Agent's `browser-plan.json` in Chromium, and judges the measurements with fixed rules (no model involved). |

Agent instructions never name a model. Model names, endpoints and keys live only in `config/models.yaml` and `FACTORY_*` environment variables.

## What every test set must cover

The Test Agent's report (`test-agent.md`) is rejected by code, not by a reviewer's goodwill, unless:

* `## Coverage` maps **every `AC-n` in the spec to a named test** (an id with no test name, or only a prefix match such as `AC-10` for `AC-1`, is rejected);
* `## Scenario coverage` has one line for each of **positive, negative, boundary, invalid input, error handling, empty values, null values, duplicates, large inputs, unexpected values**: a named test, or `N/A:` plus a reason of at least three words.

This proves the report is complete and names tests. It does not prove the tests are good: the QA reviewer is told to challenge weak tests and unjustified N/As, and a model can still name a test that asserts little.

## Browser verification (user-facing features only)

A job is user-facing when the spec says `User-facing: yes` or the diff touches UI files. The spec must then list `## Screens` (`S-1: /route ...`) and `## User journeys` (`J-1 ...`). The Test Agent writes `browser-plan.json` (screens, journeys as declarative steps, optional services to start); the plan is rejected unless it covers every `S-n` and `J-n`, and every changed screen names an existing screen to compare with.

After the Test Agent's execute step the Orchestrator starts the app (the plan's `services`, else the repository's own dev/start script), runs `core/browser/runner.cjs`, stops the app, and writes `round-N/browser-check.json`, `browser-check.md` and screenshots in `round-N/browser/`:

| Check | How |
|---|---|
| Phone 390x844 and desktop 1440x900 screenshot of every plan screen | Playwright, full page |
| Layout | horizontal overflow (page wider than viewport) with the offending elements |
| Desktop vs existing screens | computed-style fingerprint (fonts, heading, button, link, input) compared with the `compare_with` screen. This is a measurement, not a pixel diff, and results are LOW |
| Real clicks | every journey step really clicked/typed/asserted, on both viewports; a failure screenshot is kept |
| Accessibility | axe-core if the repository has it installed, otherwise built-in checks (missing alt/labels/names, `lang`, colour contrast from computed styles) |
| Keyboard only | Tab through the page: unreachable controls, keyboard traps, missing focus indicator |
| Automatic detection | horizontal overflow, console errors, uncaught page errors, failed or 4xx/5xx requests |

Severities are fixed in code (`evaluate()`): any HIGH or MEDIUM fails the round and goes to the Builder (and to the Test Agent if the plan is wrong); LOW is a note. If the browser check **cannot run** (no Node, Playwright or Chromium, or the app will not start) the job goes to `needs-human`, never to a pass; `factory resume <id>` retries just that step. It is switched on by default; `browser.enabled: false` in `runtime.yaml` makes every user-facing job escalate, on purpose.

Requirements on the target repository: Node on PATH, `playwright` installed in the repository (or `NODE_PATH`), `npx playwright install chromium` done. The factory installs nothing.

## Organisation standards (Potato login, Sunset UI)

`config/standards.yaml` teaches the factory Coditas standards and how to detect them:

* **Potato (Login with Coditas)**: https://potato.coditas.org/docs/auth/overview
* **Sunset UI**: https://sunset-ui.therixai.com/docs/getting-started

Discovery looks for each standard's signals in the target repo (dependency names such as `@coditas-ai/sunset-ui`, keywords such as `POTATO_`). It writes `jobs/<id>/standards.md`, which every agent reads.
* Signals found → **ENFORCE**: the Spec Writer turns it into acceptance criteria, the Builder follows it, and the named reviewers check it (Security, QA and Code for Potato; UX, UI Design and Code for Sunset).
* Only the feature text matches (for example "add login") → **ADVISORY**: it is *not* introduced into a repo that doesn't use it; it becomes an open question for a human. Non-Coditas repositories are therefore never forced onto Potato or Sunset.

The rules were written from the internal Coditas app notes that cite these docs. The two doc sites render client-side and could not be fetched, so **please check `config/standards.yaml` against those pages**.

## Setup and use

```bash
cd factory-system
# 1. point the factory at your model(s). Any OpenAI-compatible server (vLLM, Ollama, llama.cpp, ...):
export FACTORY_MODEL_A_ENDPOINT=http://localhost:8000/v1   # PowerShell: $env:FACTORY_MODEL_A_ENDPOINT = "..."
export FACTORY_MODEL_A_ID=<model id served there>
export FACTORY_MODEL_A_KEY=<key, if the server needs one>
#    other aliases (model_b, model_c) fall back to model_a unless FACTORY_MODEL_B_* / _C_* are set.
#    Different interface? use `provider: command` in config/models.yaml (see the comments there).
python factory.py doctor                         # checks every agent's model is configured and reachable

# 2. run against any git repository
python factory.py /path/to/repo init             # inspect only: stack, commands, standards. No model calls
python factory.py /path/to/repo run "Add rate limiting to login API"
python factory.py /path/to/repo run "..." --verify "pytest -q"   # override discovered validation commands
python factory.py /path/to/repo run "..." --now  # run even if the factory is already at its concurrency limit
python factory.py /path/to/repo submit "..."     # add a request to the queue (never starts work itself)
python factory.py worker [--watch]               # run queued requests, oldest first (start several workers if the limit allows)
python factory.py next                           # first unchecked item of factory/backlog.md (repo = last job's, or --repo)
python factory.py status
python factory.py report                         # write + print the status report (factory/status.md and status.json)
python factory.py history [rows]                 # tokens, cost, tests, commits and station over time (factory/status-history.jsonl)
python factory.py amend <job-id|q-id> "change"   # change the requirement of a job that is not delivered yet (see below)
python factory.py cancel <job-id|q-id> ["why"]   # stop a job that is not delivered; its branch and evidence stay
python factory.py floor [status|preview|test|baseline]  # Factory Floor reporting: state / the messages it would send / send one now / start totals from now
python factory.py finish [--message "..."]       # report DONE to Factory Floor (compulsory at the end; your first done fixes your finish time)
python factory.py questions [job-id]             # what the factory is asking you: open spec questions and jobs that need a decision
python factory.py answer <job-id> Q-1 "text"     # answer a spec question (or --default to keep the spec's assumption)
python factory.py resume [job-id]                # continue interrupted jobs from their last valid stage
python factory.py approve <job-id>               # human approves a needs-human job → validated, then the pull request is opened (or merged); also retries a failed PR step
python factory.py rework <job-id> "note"         # human sends a needs-human job back to the Builder (+2 rounds, max 2 times)

# 3. dashboard
python factory.py dashboard                      # http://127.0.0.1:8080/ : board, report, trend AND the "New ticket" form (see below)
python factory.py dashboard --no-worker          # tickets are only queued; run them with `python factory.py worker`
cd factory && python -m http.server 8080         # read-only alternative: no ticket form, nothing can be started from the page
```

Tests: `python -m unittest discover -s tests -v`.

## Status report, cost, and new requests mid-run

**Status report.** While any job runs (and once more when it stops) the Orchestrator rewrites `factory/status.md` and `factory/status.json` every `status.interval_seconds` (default 60, minimum 5). It is written by the factory, never by an agent, in the same shape every time:

```
# status · team agent-grid · 14:45
task:      3 of 7 · cleaning costs
station:   test
tests:     14 of 16 passing
commits:   23 so far
cost:      $0.84 so far
stuck on:  nothing
```

Every value comes from the run itself: **tests** are parsed from the test runner's own output (unittest, pytest, jest, vitest, mocha, Maven; any other runner prints no counts, and the report then says "the test runner prints no counts" instead of guessing); **commits** are counted in git on each job's `factory/<id>` and `factory/<id>-tests` branches; **station** and **stuck on** come from the board and the job locks (a needs-human or failed job shows its reason; a running job with no update for `status.stall_minutes`, or with no live process, is flagged); **task x of y** is the job's position in `factory/backlog.md`, or its position among all jobs when it was not started from the backlog. The dashboard shows the report and turns red ("the factory has stopped reporting") when a running job's report goes stale.

**Cost.** Each model call appends to `jobs/<id>/usage.jsonl`. Tokens are the backend's own `usage` numbers when it returns them; otherwise they are estimated from text length and the report says how many calls were estimated. Cost = tokens × the price you set per model alias in `config/models.yaml` (`price_input_per_million`, `price_output_per_million`). **No price set means "unpriced (N tokens)", never $0.** Calls that fail and are retried are not counted (their tokens are unknown), so a flaky backend makes cost an underestimate.

**New requests while a job is running.** Several factory processes can safely work at once: `board.json`, job ids, `backlog.md` and the queue are guarded by a cross-process file lock (stale locks from a crashed process are taken over). `queue.max_concurrent` (default 1) caps how many jobs run at the same time across all processes. If you run `factory run` while the limit is reached, the request is queued instead (`--now` overrides); `factory submit` always queues; `factory worker` takes requests in order and never exceeds the limit (run `worker --watch` to keep it waiting for new ones; start several workers if the limit is above 1). A worker that crashes before its job started puts the request back in line; if the job had started, the request shows as `interrupted` and `factory resume <job>` continues it. `queue.max_queued` bounds the waiting list.

**History, minute by minute.** Every report is also appended as one line to `factory/status-history.jsonl`: time, station, tests, commits, tokens (prompt, completion, how many calls were estimated), cost and whether every model was priced, how many jobs are running and queued. `python factory.py history 30` prints the last 30 rows; the dashboard draws the token and cost trend from the same file. The file keeps the newest `status.history_rows` rows (default 1440, a day at one a minute). A row is written only while a job is running (and once when it stops), so a gap in the history means the factory was not running, or had stopped reporting. Cost in the history is cumulative over the last 50 jobs, like the report; it is "unpriced" until you set prices, and a "+" after the amount means some model had no price.

## Tickets from the dashboard

`python factory.py dashboard` serves the dashboard and adds a **+ New ticket** button. The form takes a **title**, a **description**, optional **acceptance notes** (one condition per line; the Spec Writer is told it must cover each), the **repository** (a drop-down of the repositories of earlier jobs, `--repo` values and `intake.repos` in `runtime.yaml`, or any git repository path you type) and an optional **verify command**. Submitting it queues a request exactly like `factory submit`: the text the agents receive is the title, then the description, then the acceptance notes. Unless you start with `--no-worker`, the same process runs the queue, so the ticket starts as soon as `queue.max_concurrent` allows; the dashboard shows it under "Queue" and then as a card. After that, `factory amend q-001 "..."` (or the job id) changes it and `factory cancel` stops it.

This is a ticket **form**, not a link to ProofHub, Jira or GitHub: nothing is fetched from those systems and nothing is written back to them (the pull request is the only record outside the factory).

What the server is and is not. It listens on `127.0.0.1` only, checks the `Host` header (DNS rebinding) and refuses a cross-site `Origin`; every write (tickets, answers, job actions) needs a random token that only the page it serves receives, and a JSON content type. It serves only what the dashboard reads (board, status, history, queue, backlog, job reports), never other files. Inputs are length-capped and the repository must be a real git repository. There are **no user accounts**: anyone who can reach `127.0.0.1:<port>` on your machine can submit tickets, and a ticket makes agents run commands against that repository, so do not expose the port (no `--host` option exists on purpose) and treat it as a single-user tool. Because tickets go through the normal queue, a request that fails validation (no model configured, bad `delivery.mode`) is refused at the form with the reason, not later.

## Reporting to Factory Floor (the buildathon's live screen)

The organisers' reporting guide asks every factory to send small JSON messages to `POST http://SERVER:8787/v1/events` with `Authorization: Bearer <team token>`. This factory does it on its own thread, outside every agent loop.

**Set up** (the address and token are given on the day). Put them in the environment, never in a file:

```
set FACTORY_REPORT_URL=http://SERVER:8787/v1/events
set FACTORY_REPORT_TOKEN=ft_...
python factory.py floor preview     # exactly what would be sent; nothing leaves the machine
python factory.py floor test        # send one heartbeat now and show the server's answer
python factory.py floor baseline    # start the totals NOW, so rehearsal runs are not counted
python factory.py dashboard         # or `worker --watch`: a long-lived process keeps the heartbeat going, even when idle
```

Reporting is `auto`: it turns on when both values are set. `report.dry_run: true` (or `FACTORY_REPORT_DRY_RUN=1`) writes the messages to `factory/floor-dryrun.jsonl` and sends nothing, so the whole flow, `finish` included, can be rehearsed. `python factory.py floor` shows the state; the dashboard shows a "Factory Floor: reporting OK, last accepted 12 s ago" line that turns red when nothing has been accepted for three heartbeats, which is when the screen would show you as STALLED.

**What is sent, against the guide:**

| Guide | What this factory sends |
|---|---|
| `pipeline` at the start | Eight stages, in order: `discovery, spec, build, test, browser, review, approval, deliver` (rename them under `report.stage_names`). Sent first, and again after a failed send. Rework counts as build, an amendment as spec, waiting for an answer as spec. |
| `heartbeat` every 60 s | `stage`, `status`, `now` (one line, at most 200 characters), `progress`, `tests`, `agents_active`, `human_interventions`, `links.repo`, `usage`. Sent every `report.interval_seconds` (10 to 60) for as long as the process lives, **even when idle**. |
| Extra message when stage or status changes | `stage_change`, queued at the moment the board changes, so quick transitions are not missed. |
| `status` | `working` while a job runs; `waiting_on_human` when a job needs a person (a decision or an answer) **and when the factory is idle waiting for a ticket**; `blocked` for a failed, interrupted or orphaned job; `done` only after `finish`. |
| `progress` | Done and total from the backlog if there is one, else delivered jobs and all jobs (plus queued requests), since the baseline. |
| `tests` | Passed and failed from the test runner's own output. **Omitted** when the runner prints no counts; never guessed. |
| `human_interventions` | A running total of what a person did after the first request: approve, send back, amend, an answer that is not "keep the default", resume, cancel. Submitting the ticket and "keep the default" do not count. It is a plain log you can check: `factory/interventions.jsonl`. Each action also sends a `human_intervention` message. |
| `links` | `repo` (the remote of the newest job's repository, as a browsable address with any credentials removed). There is no `deploy` link: this factory opens pull requests, it does not deploy. A pull request or merge sends an `artifact` message with its address. |
| `usage` | Running totals per **model id** (not our alias): `input_tokens`, `output_tokens`, `cache_read_tokens` when the backend reports them, `cost_usd` only when every call of that model has a price in `config/models.yaml` (otherwise the server prices it). Tokens are the backend's own figures; **estimates from text length are used only for a model whose backend reported nothing at all**, and the screen cannot tell them from measured ones. Totals cover every job since the baseline. |
| `done` | **Only** when a person runs `factory finish` (or presses **Finish run** on the dashboard). Your first `done` fixes your finish time, so it is never automatic. It is refused while a job or queued request is open or nothing has been delivered (`--force` overrides); if the server does not accept it, nothing is marked finished and you can retry. After `finish`, heartbeats say `done`; if work starts again the screen goes back to working, as the guide says. |

**Rules the code keeps.** Reporting can never hurt the run: every error is caught, requests time out after 5 s, sending is on its own thread, and a refused or lost message is dropped (only `pipeline`, `human_intervention` and `done` are treated as must-send, and only `done` is retried). At most `report.max_per_minute` messages go out a minute (default 20, the server allows 30); the rest are dropped, since the next heartbeat carries the state anyway. A 429 backs off for 30 s; a 401 says the token was rejected; a 400 keeps the server's `problems` list in `factory/floor-status.json` and the log. The token is read from the environment only: it is never in a config file, a log, `floor-status.json` (which names only the host), the dashboard or any message.

**Not verified:** nothing has been sent to the real Factory Floor server, because its address and token are not known yet. It is tested over real HTTP against a stand-in server that checks the headers, the stage names against the pipeline, the limits and the replies. Run `floor test` once with the real address and token before the event.

## Questions the factory asks

Whenever the factory needs a person, it says so in one place: the dashboard's **Needs you** panel (and `python factory.py questions`). There are two kinds.

**Spec questions.** The Spec Writer is told to put anything unclear under `## Open questions`, one bullet each, ending with the assumption it built on (`- Should dates be shown in UTC or local time? Default: UTC.`). After the spec is written the Orchestrator reads that section (plain text parsing, no model) and records every real question in `jobs/<id>/questions.json`; "None" asks nothing, and a question already recorded is never asked twice. What happens next depends on `questions.mode` in `config/runtime.yaml`:

| Mode | Behaviour |
|---|---|
| `assume` (default) | The job carries on with the stated assumption. The question waits on the dashboard. If you answer differently, the answer becomes an amendment: applied at the next stage boundary, the spec is revised and only the delta is redone. "Keep the default" changes nothing. |
| `ask` | The job stops after the spec, at stage `needs-answer`, and builds nothing until every question is answered. When the **last** one is answered the job continues, and all the answers are applied in one spec revision. |

An answer is not a change of mind, so it does **not** use up `amend.max_per_job`. Each answer is shown to every later agent as "Amendment N: Answer to open question Q-n (...): ...", and the Spec Writer is told to take the settled question out of `## Open questions`. Answer on the dashboard, or `factory answer <job> Q-1 "text"` / `factory answer <job> Q-1 --default`. Once a job is delivered or cancelled its questions can no longer change anything and are refused.

**Decisions.** A job that stopped and needs a person (a review round still failing after the limit, an approver that escalated, a pull request that could not be opened, a browser check that could not run, a crash) is not a stored question: its reason is the question. The panel shows the reason with the actions that make sense for it: **Approve and deliver** (asks you to confirm; the same as `factory approve`), **Send back with note** (`factory rework`, shown only once the job has been through review), **Resume**, **Amend with note**, **Cancel job** (asks you to confirm). Each button does exactly what the CLI command of the same name does and nothing the CLI cannot. An action that continues a job (approve, resume, the last answer) runs in the background in the dashboard's process; a refusal ("already delivered", "the note is needed") comes back at once and is shown on the card.

The panel exists only when the page is served by `python factory.py dashboard` (it needs the token that server hands to its own page); the plain static server stays read-only. A card keeps what you have typed in it while the panel refreshes. The browser tab title shows how many items wait for you.

## Changing a request mid-way

Use `factory amend <job-id> "the change"` for a job that is not delivered yet (running, needs-human, interrupted or failed). It is not applied under a working agent: the change is recorded in `jobs/<id>/amendments.json` and the job applies it at its **next stage boundary** (between two agents). Several amendments recorded before that boundary are applied together as one batch. What happens then:

1. Every later agent task starts with the list of amendments ("where they conflict with the request, the amendment wins").
2. If a spec exists, the Spec Writer **revises** it: the old one is kept as `spec-before-amendment-N.md`, criteria the amendment does not touch keep their ids and wording, new criteria get the next free `AC-n`, and a `## Amendments` section names what changed. The revision is rejected unless the spec really changed and mentions each amendment.
3. If code or tests already exist, the Builder and the Test Agent run again in **delta** mode (in parallel, as before): change only what the amendment requires, update the coverage list so every current criterion maps to a test. Discovery and unaffected work are not redone.
4. Review rounds and the approval already done judged the old spec, so they are **void**: they stay on disk as evidence (`round-N/`, `decision-before-amendment-N.md`), the next round is numbered after them, and the rework budget starts again (`max_review_rounds` fresh rounds). The approver is asked again.
5. At most `amend.max_per_job` amendments (default 2) per job. A third is refused with advice to cancel the job and submit the combined requirement: a change that large is cheaper as a new request.

If the job is not running (needs-human, interrupted, failed), `amend` records the change and continues the job at once, like `resume`; a running job just records it and says which stage it is in. `factory approve` is refused while an amendment is unapplied, because what was reviewed is out of date. A request still waiting in the queue is amended by editing its text (`factory amend q-003 "..."`).

`factory cancel <job-id> ["reason"]` stops a job that is not delivered. A running job stops within **one model step** (it checks before every call), not after finishing its stage; the work already done stays on the branch `factory/<id>`, the working copies are released, the backlog item (if any) is freed to be run again, and the job ends as `cancelled`. A queued request is simply removed. A cancelled job cannot be amended or resumed: submit a new request.

**Once a pull request is open the job is delivered:** `amend` and `cancel` refuse it, with the pull request's address. A change to delivered work is a new request, made after the pull request is merged or closed (an amendment that slips in while the job is being delivered is marked `not_applied` and reported as a warning on the job, never silently dropped).

## Safety model (what it does and does not guarantee)

* **Git**: agents work in separate `git worktrees` outside the target repo, so uncommitted user changes are never touched. Branches `factory/<id>` and `factory/<id>-tests`. Agents can never push or force anything: they may only run `git status/diff/log/show/add/commit/rev-parse/ls-files/blame/grep`. Only the Orchestrator delivers, and only after APPROVE (or a human ran `approve`), in one of two modes set by `delivery.mode` in `config/runtime.yaml`: **`pull_request`** (the shipped default) pushes exactly one branch, `factory/<id>`, to the configured remote (never forced, never a base branch; the code refuses anything else) and opens a pull request into the base branch with the GitHub CLI using the person's own `gh auth` login, leaving your checkout untouched; **`merge`** does a local `merge --no-ff` into the base branch, only when that checkout is on it with a clean tree, and never pushes. Either way, if the base branch moved it is merged into the feature branch and validation is re-run first. The factory never merges the pull request: that is a person's decision.
* **Tests**: the Test Agent writes tests from the spec only, in a separate worktree, in parallel with the Builder. Existing tests are protected from writes; any modified/deleted pre-existing test fails the round and blocks the merge. Validation commands that already fail on the untouched base are labelled `preexisting_failure`, not blamed on the change.
* **Evidence**: every command any agent or the Orchestrator runs is appended to `jobs/<id>/evidence.jsonl` (command, cwd, exit code, duration, output tail, secrets redacted). A Test Agent report is rejected unless it actually ran a command.
* **Never-PASS-by-absence**: a missing, malformed or failed review is never a PASS; the round escalates.
* **Not an OS sandbox.** The command policy is a deny-list plus an allow-list for git, not isolation. For untrusted repositories run the whole factory in a container or VM. Resource limits are timeouts and output caps only (no memory/CPU cgroups). Dependency installs are blocked unless `allow_dependency_install: true`; already-installed, git-ignored `node_modules`/`.venv` are linked into worktrees.
* **Hidden tests**: the factory cannot see or run them and never claims they pass. The agent rules forbid hard-coded outputs and weakening tests, and reviewers check for it; that reduces the risk, it does not prove anything.

## Job files

```
factory/jobs/<id>/  job.json (orchestrator-owned)  facts.json  verify-commands.json  baseline.json  standards.md
                    repository-profile.md  spec.md  build.md  test-agent.md  decision.md  evidence.jsonl  logs/
                    browser-plan.json (user-facing only, written by the Test Agent)
                    usage.jsonl (one line per model call: tokens, estimated or reported)
                    pr-body.md (pull_request delivery)
                    questions.json (open questions from the spec, and their answers)
                    amendments.json  spec-before-amendment-N.md  decision-before-amendment-N.md  amendments/batch-N.json (amend only)
                    cancel.json (cancel only)
                    round-N/  required.json  test-agent-run.json  test-execution.json
                              browser-check.json  browser-check.md  browser/ (screenshots, runner output, service logs)
                              review-{security,qa,code,ux,ui}.md  consolidated-findings.md  rework-complete.json
factory/            board.json  status.md  status.json  status-history.jsonl  queue.json  backlog.md  jobs/
                    Factory Floor: interventions.jsonl  floor-status.json  floor-baseline.json  finished.json  floor-dryrun.jsonl (dry run only)
                    (each shared file has a `.lock` beside it only while a process is updating it)
```

## Status of each capability

Legend: **Verified** = run and passed. **Written, not yet run** = code exists but has not been executed. **Not implemented**. **Needs infrastructure** = depends on something this repo doesn't have.

The author's machine had no Python at the time of writing, so nothing below is in the **Verified** column yet. Run the test suite and update this table.

| Capability | Status |
|---|---|
| Config parsing (`models.yaml`, `runtime.yaml`, `standards.yaml`) | Written, not yet run (unit tests exist) |
| Model Adapter: retries, 429/5xx, malformed reply, timeouts, `command` provider | Written, not yet run (tested against local stub servers only) |
| Model Adapter against a **real** open-source model | **Needs infrastructure** (competition-provided endpoint). Not tested. |
| Per-role model assignment | Written, not yet run |
| Repository Discovery (facts) on an unfamiliar repo | Written, not yet run (unit tests on small sample repos) |
| Discovery agent, spec writer, builder, test agent, reviewers, approver with a **real** model | **Needs infrastructure**. Prompts are untested against any real model. |
| Orchestration end-to-end (parallel builder/test agent, WAIT FOR ALL, rework, 2-round limit, escalation, approve, merge) | Written, not yet run (end-to-end tests use a scripted stub model, so they test plumbing only) |
| Sandbox: path limits, write permissions, protected tests, command policy, timeouts, evidence | Written, not yet run (unit tests) |
| Failure recovery (`recover`, `resume`) | Written, not yet run (one test) |
| Git safety (worktrees, clean-tree merge guard, base-moved re-validation) | Written, not yet run (merge path tested; base-moved path **untested**) |
| Status report, token/cost accounting, test-count parsing | Tested with the stub model and parsers on sample output; **not seen against a real model backend or the real runners' output** (token usage fields vary by backend; unrecognised output yields "no counts") |
| Cross-process locking and the request queue | Tested with real concurrent processes (lost-update stress on a counter and on `board.json`) and with simulated dead workers; never run with two real workers on a real repository |
| Reporting to Factory Floor (pipeline, 60 s heartbeat even when idle, stage changes, interventions, artifacts, usage per model, `finish`) | Tested over real HTTP against a **stand-in server** (headers, stage names, limits, 401/400/429/unreachable, rate budget, dry run, `done` rules). **Never run against the real Factory Floor**: its address and token are given on the day. Whether the real server accepts our extra `artifact` and `human_intervention` messages and the `links` shape is taken from the guide, not observed |
| Questions the factory asks (spec open questions in `assume` / `ask` mode, decisions for stopped jobs), answered from the CLI or the dashboard's "Needs you" panel | Parsing and the store unit-tested; both modes, the answer-as-amendment path and the dashboard endpoints (token, Host, Origin, approve, cancel, answer) tested end to end with the scripted stub model. **Whether a real Spec Writer writes useful, parseable open questions is untested**; the panel's look is checked in a real browser only on sample data |
| Ticket intake from the dashboard (`factory dashboard`: form, token/Host/Origin checks, queue, in-process worker) | Server logic tested over real HTTP (validation, refusals, serving limits, a ticket run to delivery with the stub model); the form itself **has not been opened in a browser** |
| Status history (a row per report) and the dashboard trend | History rows tested with the stub model; the dashboard trend has **not been opened in a browser**. Cost is "unpriced" until prices are set |
| Amending and cancelling a job mid-way (stage-boundary apply, spec revision, delta rebuild, void rounds, cap, cancel within a step) | Tested end to end with the scripted stub model (amend during build, after a review round, on a needs-human job; cancel while an agent works). **Whether a real model revises a spec and changes only the delta well is untested** |
| Pull-request delivery (push `factory/<id>` only, `gh pr create`, retry via `approve`, reuse of an existing PR) | Tested against a local bare remote and a **fake `gh`**; never run against real GitHub or the real `gh` CLI |
| Test-report rules: AC to test mapping, ten-class scenario checklist, user-facing spec sections | Written, not yet run (unit tests exist) |
| Browser plan validation, result judging (`evaluate`), app start/stop, escalation when unavailable | Written, not yet run (unit and end-to-end tests with a fake runner) |
| `core/browser/runner.cjs` against real Chromium (screenshots, overflow, axe/built-in a11y, keyboard walk, journeys) | **Verified on one planted-problem page** (Chromium via Playwright, Windows): screenshots, phone overflow, missing viewport tag, built-in a11y (missing alt), console error, unreachable `role=button`, a passing journey. **Not yet verified**: axe-core path, built-in contrast check, style fingerprint comparison, keyboard trap and focus-indicator detection, `screen.steps`, real apps. The opt-in test (`FACTORY_TEST_PLAYWRIGHT_DIR`) is skipped unless that variable is set |
| Dashboard rendering and polling | Written, not yet opened in a browser |
| Real command execution inside containers / resource limits | **Not implemented** |
| Parallel jobs on one repository | **Not implemented** (one job at a time per run) |
| Interface adapter for the competition's inference API | **Not implemented**: unknown. Use `openai_compatible` or `command` and edit `config/models.yaml`. |

## Known limitations

* Small models may struggle with the JSON action protocol; malformed replies are retried and fed back errors, but there is no per-model prompt tuning.
* Verification commands are inferred from manifests. Repos that need services, databases or installed dependencies may not validate until you pass `--verify` or install dependencies yourself (the factory won't, by default).
* `UX`/`UI Design` reviewers are text-only models: they read the code and the browser check's measurements, and cannot look at the screenshots. Screenshots are kept for humans.
* The browser check cannot sign in: apps that need a login (for example Potato) or seed data are only covered where journeys work without secrets, since credentials are never passed to it. Such features will usually need a human to run the journeys, or a test-only sign-in bypass in the repository.
* Contrast is computed from styles; text over background images or gradients is not evaluated. The style comparison with existing screens is a fingerprint of a few properties, not a visual diff.
* Chromium only; one app instance per job.
