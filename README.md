# AI Software Factory

A model-independent, repository-independent pipeline: inspect an unfamiliar git repository, write a spec, **build** the feature and **independently test** it in parallel, run reviews, rework (max 2 rounds), then approve and merge, or escalate to a human. Plain Python 3.9+, standard library only. It does not use any AI vendor's SDK, CLI or agent framework: models are reached through `config/models.yaml`.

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
          SECURITY ∥ QA ∥ CODE ∥ (UX ∥ UI DESIGN, only if user-facing)      WAIT FOR ALL
                          │ any CHANGES → consolidated findings → BUILDER REWORK → next round (max 2)
                       APPROVER ──► APPROVE → merge --no-ff into the base branch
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

Agent instructions never name a model. Model names, endpoints and keys live only in `config/models.yaml` and `FACTORY_*` environment variables.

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
python factory.py next                           # first unchecked item of factory/backlog.md (repo = last job's, or --repo)
python factory.py status
python factory.py resume [job-id]                # continue interrupted jobs from their last valid stage
python factory.py approve <job-id>               # human approves a needs-human job → validated and merged
python factory.py rework <job-id> "note"         # human sends a needs-human job back to the Builder (+2 rounds, max 2 times)

# 3. dashboard (read-only, polls board.json every 3 s)
cd factory && python -m http.server 8080         # open http://localhost:8080/dashboard.html
```

Tests: `python -m unittest discover -s tests -v`.

## Safety model (what it does and does not guarantee)

* **Git**: agents work in separate `git worktrees` outside the target repo, so uncommitted user changes are never touched. Branches `factory/<id>` and `factory/<id>-tests`. No push, ever; no force operations; agents may only run `git status/diff/log/show/add/commit/rev-parse/ls-files/blame/grep`. The one write to the user's checkout is the final `merge --no-ff`, and only when that checkout is on the base branch with a clean tree and the decision is APPROVE (or a human ran `approve`). If the base branch moved, it is merged into the feature branch and validation is re-run first.
* **Tests**: the Test Agent writes tests from the spec only, in a separate worktree, in parallel with the Builder. Existing tests are protected from writes; any modified/deleted pre-existing test fails the round and blocks the merge. Validation commands that already fail on the untouched base are labelled `preexisting_failure`, not blamed on the change.
* **Evidence**: every command any agent or the Orchestrator runs is appended to `jobs/<id>/evidence.jsonl` (command, cwd, exit code, duration, output tail, secrets redacted). A Test Agent report is rejected unless it actually ran a command.
* **Never-PASS-by-absence**: a missing, malformed or failed review is never a PASS; the round escalates.
* **Not an OS sandbox.** The command policy is a deny-list plus an allow-list for git, not isolation. For untrusted repositories run the whole factory in a container or VM. Resource limits are timeouts and output caps only (no memory/CPU cgroups). Dependency installs are blocked unless `allow_dependency_install: true`; already-installed, git-ignored `node_modules`/`.venv` are linked into worktrees.
* **Hidden tests**: the factory cannot see or run them and never claims they pass. The agent rules forbid hard-coded outputs and weakening tests, and reviewers check for it; that reduces the risk, it does not prove anything.

## Job files

```
factory/jobs/<id>/  job.json (orchestrator-owned)  facts.json  verify-commands.json  baseline.json  standards.md
                    repository-profile.md  spec.md  build.md  test-agent.md  decision.md  evidence.jsonl  logs/
                    round-N/  required.json  test-agent-run.json  test-execution.json
                              review-{security,qa,code,ux,ui}.md  consolidated-findings.md  rework-complete.json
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
| Git safety (worktrees, no push, clean-tree merge guard, base-moved re-validation) | Written, not yet run (merge path tested; base-moved path **untested**) |
| Dashboard rendering and polling | Written, not yet opened in a browser |
| Real command execution inside containers / resource limits | **Not implemented** |
| Parallel jobs on one repository | **Not implemented** (one job at a time per run) |
| Interface adapter for the competition's inference API | **Not implemented**: unknown. Use `openai_compatible` or `command` and edit `config/models.yaml`. |

## Known limitations

* Small models may struggle with the JSON action protocol; malformed replies are retried and fed back errors, but there is no per-model prompt tuning.
* Verification commands are inferred from manifests. Repos that need services, databases or installed dependencies may not validate until you pass `--verify` or install dependencies yourself (the factory won't, by default).
* `UX`/`UI Design` reviewers inspect code and diffs only; nothing renders the app or takes screenshots.
