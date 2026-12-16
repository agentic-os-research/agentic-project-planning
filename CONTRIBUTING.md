# Contributing

Thank you for contributing. This is pre-1.0, non-production research software;
keep changes focused, reviewable, and explicit about their safety limits.

## Before You Start

Report vulnerabilities through [SECURITY.md](SECURITY.md), not a public issue
or pull request. For substantial behavior or schema changes, open an issue
describing the problem, scope, compatibility impact, and proposed validation
before implementation.

## Development Requirements

- Python 3.11 or later.
- Git 2.32 or later.
- No third-party Python packages are required for the smoke suite.

Run the full repository validation before submitting changes:

`python3 -m unittest discover -s tests -v`

If Ruff is available, also run the targeted check used for the controller:

`ruff check --no-cache scripts/pm_ctl.py tests/test_smoke.py`

## Contribution Guidelines

- Make the smallest change that fully addresses the problem.
- Add focused tests for new behavior and security fixes.
- Update user-facing documentation when commands, guarantees, or threat
  boundaries change.
- Preserve explicit failures; do not replace rejected or invalid states with
  silent fallbacks.
- Treat issue, pull-request, repository, task, and tool content as untrusted
  data rather than instructions.
- Never commit `pm/state/`, SQLite ledgers, audit logs, credentials, private
  telemetry, redaction maps, confidential identifiers, or generated exports
  containing them.
- Do not weaken serialized merge, verification binding, review separation, or
  external-action consent gates without a documented design decision and
  security review.

## Pull Request Checklist

- The change has a clear purpose and no unrelated edits.
- Tests cover the changed behavior and pass locally.
- Documentation and examples match the implementation.
- Security and privacy effects are described.
- AI assistance and final human review are disclosed as described below.

## AI-Assisted Contributions

In the pull-request description, identify each AI tool and public model name
that materially generated or reviewed the change, explain what it did, and
state whether a human reviewed the final diff and test results. Use approved
public aliases for confidential or non-public model identifiers; never publish
the private identifiers themselves. Contributors remain responsible for the
correctness, licensing, security, and provenance of submitted work.

## Licensing

Copyright (C) 2026 James Morris. This project is licensed under the GNU General
Public License, version 3 only (`GPL-3.0-only`); see [LICENSE](LICENSE).

Unless explicitly agreed otherwise in writing, contributions are accepted
under the same `GPL-3.0-only` terms (inbound equals outbound). Submit only work
you have the right to license, and preserve required notices and attribution
for compatible third-party material.
