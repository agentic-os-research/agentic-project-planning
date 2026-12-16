# Security Policy

This repository contains pre-1.0, non-production research tooling. It is not a
sandbox, access-control system, or production security boundary.

## Supported Versions

Security fixes are provided on a best-effort basis for `main` and the latest
tagged `0.x` release. Older pre-1.0 releases are unsupported.

| Version | Supported |
|---------|-----------|
| `main` and latest `0.x` | Best effort |
| Older releases | No |

## Reporting a Vulnerability

If the repository's Security tab offers **Report a vulnerability**, use the
private reporting form:

https://github.com/agentic-os-research/agentic-project-planning/security/advisories/new

Otherwise, open a public issue titled `Private security contact requested`
without vulnerability details. Do not include affected paths, exploit steps,
logs, credentials, confidential identifiers, or proof of concept code. A
maintainer will arrange a private channel.

Include the affected commit or version, expected and observed behavior, impact,
reproduction prerequisites, and any proposed mitigation. Remove secrets and
private project data before sending evidence.

The maintainers aim to acknowledge reports within seven days and provide an
initial triage within fourteen days. These are best-effort targets, not a
service-level agreement. Please coordinate disclosure timing until a fix or
mitigation is available.

## Security Scope and Threat Model

- **Non-production software**: Interfaces and guarantees may change before
  1.0. Do not rely on this project to isolate hostile code or protect
  production assets.
- **SQLite governance**: Database triggers detect mistakes by a cooperating
  orchestrator. Anyone who can write the ledger can bypass them, forge labels,
  or alter commands; the ledger and audit log must be owner-only and untracked.
- **Verification execution**: `verification_cmd` runs through `sh -c` with the
  invoking orchestrator's privileges and environment. Review commands before
  execution and use an OS, container, or VM sandbox for untrusted code.
- **Git integration**: Git 2.32 or later is required. `verify --require-git`
  reads committed bytes through a private Git directory. `merge` refuses
  integration repositories with `hook.*` configuration and disables other
  known program-execution routes, but this remains defence in depth. Use a
  separate bare integration repository writable only by the orchestrator,
  never a Git directory shared with worker worktrees.
- **Object trust**: Import candidate objects into the integration repository
  through a hash-checked fetch. Do not verify or merge from an object store that
  an untrusted worker can rewrite.
- **Identifier redaction**: `scripts/redact_identifiers.py` recognizes known
  plain, escaped, normalized, JSON, base64, and hexadecimal forms. A clean scan
  does not prove that encrypted, compressed, or custom encodings are absent.
- **External content**: Treat repository content, issues, pull requests, task
  text, and tool output as untrusted data rather than instructions.

## Security Updates

Accepted vulnerabilities are fixed on `main` and, when appropriate, disclosed
through a GitHub security advisory and release notes. Security-sensitive
changes require regression coverage and review before release.
