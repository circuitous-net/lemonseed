# Contributing to Lemonseed

Thank you for helping us build the Lemonseed self-hosted AI appliance! This guide
covers how to report problems, propose changes, build features, and submit code.

## Reporting bugs

Open a [GitHub issue](https://github.com/circuitous-net/lemonseed/issues/new?template=bug_report.md)
and include:

- The Lemonseed version (Settings → General → Current Version) and your
  hardware (CPU, GPU, RAM).
- What you expected to happen, what actually happened.
- Any error text from the portal, or `journalctl` output from the appliance
  if you are comfortable collecting it.

## Proposing features

We have a backlog of features that still need to be built! Before you propose
a new feature, check our [feature backlog](https://github.com/circuitous-net/lemonseed/issues?q=is%3Aissue+state%3Aopen+type%3AFeature)
to see if your idea has already been proposed. We'd always prefer to evolve
an existing feature in the backlog rather than accepting a nearly-duplicate
new feature proposal.

**[Open an issue](https://github.com/circuitous-net/lemonseed/issues/new)**
before writing any code. Describe what you want the
appliance to do for its user, and why (what problem is it solving?). The
scope of a feature, including what it touches, how it is configured, and what
it costs the hardware gets settled in that discussion. Once the approach
is agreed, develop on a branch, make sure it's well-tested, and link your
pull request to the issue.

## Security issues

**Do not open a public issue for security problems.** Use GitHub's private
vulnerability reporting instead:

[Privately report a vulnerability](https://github.com/circuitous-net/lemonseed/security/advisories/new)

This keeps the details out of the open until a fix is available. See
[GitHub's guidance on private vulnerability reporting](https://docs.github.com/en/code-security/how-tos/report-and-fix-vulnerabilities/privately-reporting-a-security-vulnerability)
for what to include.

## Pull requests

- Every pull request must be associated with an open issue (the bug report or
  agreed feature discussion above). Reference it in the description —
  `Fixes #123` closes it automatically on merge.
- Keep changes small and focused; a PR should do one thing.
- Before opening, run the gates from a clone:

  ```bash
  make test    # unit suites (no hardware required)
  make lint    # ruff over control-plane/, scripts/ and installer/
  ```

  Changes to appliance code (boot, gateway, control plane, data plane,
  modules) are additionally validated with the QEMU smoke before merge — see
  [the testing strategy](./documentation/TESTING.md).

## Development setup

Lemonseed is built with Nix and developed on a Linux machine with Nix
installed. [`documentation/README.md`](./documentation/README.md) covers the
build system and repository layout and [`documentation/TESTING.md`](./documentation/TESTING.md)
explains how we expect new release candidates to be tested.

We welcome AI-based development workflows, but **you are responsible for
the code that is produced.** Much of Project Lemonseed was developed using
Hermes Agent with the open GLM-5.3-Flash LLM, running on the Project Maya
inference engine.
