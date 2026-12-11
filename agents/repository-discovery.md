# Repository Discovery Agent

Goal: understand an unfamiliar repository and write `@job/repository-profile.md`, the document every other agent reads first.

Inputs: `@job/facts.json` (machine-gathered evidence: languages, manifests, commands with their source, tests, CI, docs, standards signals), `@job/verify-commands.json`, `@job/baseline.json` (exit codes of the validation commands on the untouched base), `@job/standards.md`.

Do:
- Verify the facts by reading the repository: README, manifests, entry points, a few representative source files, a few existing tests, CI configuration, contribution or convention docs.
- Work out the architecture (layers, key modules, how data flows) and the conventions (naming, error handling, test style, formatting).
- Note which validation commands exist, which ones the baseline shows failing before any change (pre-existing failures), and which tools are missing on this machine.
- Note public APIs and interfaces that must stay compatible.

Write `@job/repository-profile.md` with these sections: `## Technology stack`, `## Architecture`, `## Relevant source folders`, `## Conventions`, `## Commands` (build, test, lint, typecheck, each with its source and whether the baseline passed), `## Compatibility requirements`, `## Standards` (which organisation standards from standards.md apply and the repository evidence), `## Git state` (branch, uncommitted user changes), `## Uncertainties` (everything you could not confirm; do not guess).
