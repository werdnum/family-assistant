# CI Workflow Guide

This file provides guidance for working with GitHub Actions workflows.

## Workflow Files

- **`ci-with-devcontainer.yml`**: main CI. Builds the CI dev container image, then runs linting,
  frontend tests, and the backend suite against both SQLite and PostgreSQL, uploading test artifacts
  for each. Backend tests that use no database run once, in `test-backend-independent`, rather than
  once per backend. Triggers on push to `main` and on pull requests. Internal runs exchange the CI
  image through GHCR. Fork PRs export a Docker image archive as a one-day workflow artifact, which
  `.github/actions/load-ci-image` downloads and loads in each consuming job. Fork runs do not log in
  to GHCR or export registry caches; live Gemini tests are skipped because fork tokens cannot access
  the API secret. Keep this on `pull_request`, without granting fork code a privileged token. The
  `all-tests` check includes setup and image builds so failed prerequisites cannot hide behind
  skipped test jobs. On stacked pull requests (`base_ref != 'main'`), `detect-changes` pins
  `origin/main`'s SHA and `.github/actions/merge-main-for-stacked-pr` merges it into each build/test
  checkout (including `ios-tests.yml`) so CI tests the combined tree that will land on `main`
  instead of only the PR's merge with its stack parent.
- **`alembic-heads.yml`**: reports the required `alembic-heads` commit status, which says whether
  each open PR merged with `main` leaves exactly one alembic head
  (`scripts/check_alembic_heads.py`). It triggers on `pull_request_target` (covering same-repo,
  Dependabot, and fork PRs immediately under repository Actions event policy `20432`, which allows
  `pull_request_target`, `push`, and `workflow_dispatch` on this file), on every push to `main`
  (failing open migration PRs when a competing migration lands), and on manual dispatch (`--all`).
  Every run checks out `main` and never executes PR code: the script reads migrations as git objects
  and parses them with `ast`.
- **`build-containers.yml`**: builds and pushes the application and devcontainer images.
- **`ios-tests.yml`**: iOS app tests (`workflow_call` / `workflow_dispatch`).
- **`auto-request-review.yml`**: requests reviewers when a PR is opened or marked ready (skipping
  the automated `automation/provider-model-skills` mirror refresh branch).
- **`dependabot-automerge.yml`**: scheduled, review-gated merging of routine Dependabot PRs, driven
  by `scripts/dependabot_automerge.py` and `.github/dependabot-automerge-policy.json`. See
  [docs/design/dependabot-automerge.md](../../docs/design/dependabot-automerge.md).
- **`refresh-provider-model-skills.yml`**: scheduled weekly (and `workflow_dispatch` on `main`)
  refresh of `.agents/skills/*/references/current-models.md` via
  `scripts/refresh-provider-model-skills.py`. Mints an App token (`AUTOMERGE_REVIEW_APP_ID`) to push
  `automation/provider-model-skills` and open a PR so CI triggers, then runs a `merge` job in the
  `main`-only `dependabot-automerge` environment (`scripts/merge_provider_model_refresh.py`) that
  waits for required checks on that exact commit and merges it with `AUTOMERGE_MERGE_APP_ID`.

## When Working on CI Workflows

Run the underlying commands locally first, and make one change at a time. `build-containers.yml` and
`ios-tests.yml` expose `workflow_dispatch` triggers you can use to exercise a run without pushing
commits.

## Debugging CI Failures

When CI tests fail, see [tests/CLAUDE.md](../../tests/CLAUDE.md) for CI debugging guidance:
downloading run artifacts, the artifact and JSON report names for each job, and interpreting
Playwright failure traces.
