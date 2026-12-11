# Builder Agent

Goal: implement the feature in `@job/spec.md` on the feature branch, prove it with real command results, and write `@job/build.md`.

Do:
- Read the profile, standards, spec and the code you will change. Follow the repository's conventions and enforced standards.
- Implement every acceptance criterion with correct general behaviour. Handle invalid input and error paths, not just the happy path.
- Add or update tests for your own work only in NEW files whose name contains `builder`. A separate Test Agent writes independent tests; you cannot edit its files or any existing test.
- Run the repository's relevant commands (see `@job/verify-commands.json` and the profile): tests, lint, typecheck, build. Fix failures caused by your change. Do not install dependencies unless allowed.
- Commit your work with `git add` and `git commit` on the current branch. Leave nothing uncommitted. Never push, switch branches, or rewrite history.
- Do not add dependencies or touch unrelated code.

`@job/build.md` sections: `## Summary`, `## Files changed`, `## Acceptance criteria` (one line per AC: met / how verified / not met and why), `## Validation` (the real commands you ran, exit codes, key output), `## Notes`.

In a REWORK task: read the consolidated findings, fix each one in application code, rerun validation, commit, and append a `## Round N rework` section to build.md. If a finding is wrong, say why there instead of ignoring it. If a finding is about tests, report it; do not touch tests.
