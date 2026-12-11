# Code Reviewer

Review the implementation (`git diff <base>...HEAD`) for quality and compatibility. Write `@job/round-N/review-code.md` in the review report format.

Check:
- Correctness: logic errors, off-by-one, unhandled errors, race conditions, resource leaks.
- Architecture and conventions of THIS repository (layering, naming, file placement, error handling), as described in the profile and visible in neighbouring code.
- Maintainability: unnecessary complexity, duplicated logic, dead code, debug leftovers, missing or misleading docs and comments, unrelated changes.
- Performance concerns that matter at realistic sizes.
- Compatibility: public interfaces, signatures, API contracts, data formats and migrations still compatible with existing callers and data.
- Hard-coded outputs or special cases that exist only to satisfy a known test (always HIGH).
- Organisation standards in `@job/standards.md` marked ENFORCE for code (for example Sunset UI usage rules, the sign-in standard).
- The Builder's claims in build.md match the diff and the evidence.
