---
name: okeanos-gates
description: The content of the two Okeanos gates - the G1 pre-check before production code and the G2 summary with its stability checklist before publishing. Use right before presenting G1 or G2.
---

A gate is a hard stop: show the summary in the user's language, then wait for explicit approval ("ok", "go ahead" or equivalent). Silence or ambiguity is not approval.

## G1 · Alignment → Implementation

Before writing any production code. The G1 summary fits on one screen; the spec and tickets are an attachment, not required reading.

Open with the **pre-check**, at most 10 lines, each item ✅ or ❌:

- acceptance criteria in EARS, with at least one "If ..., then ..." per story;
- no open `[NEEDS CLARIFICATION]` (`[PRECISA ESCLARECER]`);
- out of scope filled in;
- threat model done, if the change touches a security trigger (use the `okeanos-threat-model` skill);
- public contract change: error format, additive compatibility, pagination and idempotency decided (the `okeanos-codebase-design` skill, API.md); a breaking change said out loud, with an additive or versioned path;
- (big feature) each ticket ~200 to 400 lines and fitting a fresh context, with the dependency waves listed.

A ❌ item is resolved before G1, not after. After the pre-check: what will be built, the test seams, and the tickets or steps. End with the approval question.

## G2 · Before publishing

Before `git push`, opening or updating a PR, merging into the default branch, or deploying. Show:

- diff size (changed lines);
- the `okeanos-code-review` result by severity: only **blocking** findings hold G2;
- tests and typecheck state;
- the link to the doc from `okeanos-as-built`, if the user asked for the docs.

Then the **stability checklist**, short, only the lines that apply:

- **Run evidence:** for a user-visible change (UI, API, CLI), the output of running the application: command and response, health check, or before/after screenshot for UI. When the project has `docs/agents/verificar.md`, the evidence comes from following that script (start, check, exercise the changed path, clean up).
- **Changelog:** an entry under `Unreleased` in `CHANGELOG.md`, if the repo has one.
- **Rollback (feature and up):** 3 lines: how to undo (revert, flag), whether data changes irreversibly and which expand/migrate/contract phase the migration is in, and which signal says it's time to roll back.
- **New feature flag:** a removal ticket created, with a date.
- **Observability (service):** new failures logged or counted, external calls with a timeout.
- **UI:** what the `okeanos-frontend-ui` skill checked (states, breakpoints, accessibility, clean console), with screenshots; and how much the bundle grew, if the project measures it (measured as in the `okeanos-performance` skill).
- **Docs:** what `okeanos-as-built` flagged as possibly stale docs; without `okeanos-as-built`, the existing docs the change made stale.
- **Test strength (big feature, epic, critical logic):** the `okeanos-mutation-check` result and, with domain logic, the `okeanos-property-tests` result.
- **Noticed, didn't touch:** what `okeanos-implement` noticed out of scope (bug, smell, missing test), one per line, for the user to decide what becomes a ticket. Only when the list isn't empty.

For the PR body, use the `okeanos-pr` skill.
