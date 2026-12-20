---
title: Source Health Nightly
type: job
sources: [.github/workflows/source-health-nightly.yml]
last-verified: 2026-09-10
---

## Purpose

A scheduled GitHub Actions workflow that checks every enabled regulator source is still reachable, independent of the collector's own daily run.

## How it works

Runs on `ubuntu-latest` at 03:00 UTC daily (`0 3 * * *`), three hours clear of the collector's own default 06:00 UTC run, plus `workflow_dispatch` for manual runs. It brings up a `flaresolverr` service container (`ghcr.io/flaresolverr/flaresolverr:latest`, port 8191), the same image `docker-compose.yml` uses, so `cloudflare_protected` sources are checked live rather than silently skipped. It checks out the repo, sets up Python 3.11, installs `collector/requirements.lock` (hash-checked), then runs `python -m scripts.source_health`.

## Inputs

`REGULATORS_PATH=config/regulators`, `FLARESOLVERR_URL=http://localhost:8191`, `GH_TOKEN` (the workflow's own `github.token`), and `SOURCE_HEALTH_ISSUE_SCOPE` from the repository variable of the same name.

## Outputs and side effects

Every run writes a compact report to the job summary: counts, then a table of failed, blocked and warned sources with the reason. By default no issues are filed. Set the repository variable `SOURCE_HEALTH_ISSUE_SCOPE` (Settings, Secrets and variables, Actions, Variables) to the regulators whose failures should open, update and close `source-health:` issues, in the module-list form: `gb`, `se` (a country brings the EU-wide bodies above it), `se-fi`, or `*` for everything. A source outside the scope is listed in the summary only.

The workflow keeps `issues: write` even when the scope is empty. GitHub Actions `permissions` takes fixed access levels (`read`, `write`, `none`) and has no expression syntax, so it cannot depend on a variable; with an empty scope the script makes no `gh` call and never uses the permission. See [Source Health](script-source-health.md) for the matching rules.

## How to run or invoke

Runs automatically on the cron schedule, or manually via `workflow_dispatch` in the GitHub Actions UI. Locally, the equivalent is `REGULATORS_PATH=config/regulators python -m scripts.source_health` with a FlareSolverr instance reachable at `FLARESOLVERR_URL`.

## How to test

Trigger the workflow manually with `workflow_dispatch` and confirm the `check-sources` job completes; or run `python -m scripts.source_health` locally against a running FlareSolverr container.

## Boundaries

Must not run against the same host/time window as a real collector run without separation, hence the 03:00 UTC schedule offset from the collector's 06:00 UTC default.

## Related pages

[Source Health](script-source-health.md)
