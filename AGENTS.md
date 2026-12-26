# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this
repository.

> **Note**: CLAUDE.md sources this file (AGENTS.md) using `@AGENTS.md`. If you need to edit
> CLAUDE.md, you should edit AGENTS.md instead.
>
> **Architecture Documentation**: For a comprehensive visual overview of the system architecture,
> component interactions, and data flows, see
> [docs/architecture-diagram.md](docs/architecture-diagram.md).

<!-- BEGIN managed-by: werdnum/kube-config (pr-review-guidance) -->

## Pull Request Descriptions

For non-trivial pull requests (skip for mechanical dependency bumps or one-line fixes), structure
the PR description for a reviewer judging intent without reading the diff line-by-line:

- **Summary** (at the very top): in the first few lines, explain the change in plain English as if
  explaining to a product manager — no symbol dumping (avoid file paths, function/class names,
  flags, or internal identifiers). Explicitly state what changes from a user's perspective, or say
  that nothing user-facing changes.
- **Architecture**: explain in plain English what exists and how the pieces interact after the
  change. Avoid leading with a file-by-file changelog.
- **Decisions**: list every meaningful choice — new vs. existing resources/secrets/config, ordering
  or operational constraints, scope cuts, deliberate simplifications, and machinery added for review
  — tagged with its provenance:
  - **`[Requested]`**: directly asked for by the user, or an explicit human rejection of a more
    complex approach.
  - **`[Proactive]`**: chosen by the author/agent without being asked. When introducing an ordering
    rule, freeze, or operational constraint, state whether it is a hard technical constraint (and
    what breaks without it) or a preference.
  - **`[Review feedback]`**: added, changed, or dropped in response to a reviewer comment (name the
    reviewer/concern).
- **Keep it current**: whenever follow-up commits change user-facing behaviour, the architecture,
  add machinery for review feedback, or introduce new decisions, update the PR description before
  re-requesting review.

## Review Scope Discipline

- Require a concrete, reachable failure before expanding a change. If a proposed remedy adds
  persistent state, a schema or migration, retries or background work, validation or attestation, a
  new service, or another subsystem, present it as a scope decision instead of an automatic review
  fix.
- Do not invent guarantees, coverage claims, or attestations the user did not request. If review
  shows an unrequested promise cannot be justified, withdraw or narrow the promise before adding
  machinery to make it true; reviewers should question whether the promise belongs, not only whether
  it is proven.
- On rereview, distinguish defects in the original change from defects introduced by earlier review
  fixes. If another fix would add another layer, stop the loop and prefer deletion, narrowing, reuse
  of an existing chokepoint, or an explicitly accepted bounded residual unless the owner authorizes
  the expanded design.

## Code Review Rules (Intent & PR Description)

When reviewing a non-trivial pull request, check the PR description against the diff alongside the
code:

- **Flag material undocumented decisions**: call out new resources/secrets/config surfaces, fallback
  or compatibility paths, ordering or operational constraints not backed by a technical dependency,
  or non-trivial machinery added in response to review comments that are missing from `Decisions`.
  Do not nitpick wording, formatting, or mechanical PRs.
- **Flag summary or architecture drift**: if the `Summary` (including its user-impact claim) or
  `Architecture` section contradicts what the current diff actually does (especially after follow-up
  commits), flag the mismatch.
- **Respect provenance**: treat `[Requested]` simplifications and scope cuts as owner decisions —
  comment only if a stated factual assumption is wrong or causes a concrete bug. Scrutinize
  `[Proactive]` shortcuts and `[Review feedback]` machinery, and prefer recommending deletion,
  narrowing, or an accepted residual over another defensive layer.

<!-- END managed-by: werdnum/kube-config (pr-review-guidance) -->

## Context-Specific Guidance

Additional guidance is available in subdirectories:

- **[tests/CLAUDE.md](tests/CLAUDE.md)** - Testing patterns, fixtures, CI debugging
- **[tests/integration/CLAUDE.md](tests/integration/CLAUDE.md)** - Integration testing with VCR.py
- **[tests/functional/web/CLAUDE.md](tests/functional/web/CLAUDE.md)** - Playwright web UI testing
- **[tests/functional/telegram/CLAUDE.md](tests/functional/telegram/CLAUDE.md)** - Telegram bot
  testing
- **[src/family_assistant/tools/CLAUDE.md](src/family_assistant/tools/CLAUDE.md)** - Tool
  development
- **[src/family_assistant/web/CLAUDE.md](src/family_assistant/web/CLAUDE.md)** - Web API development
- **[frontend/CLAUDE.md](frontend/CLAUDE.md)** - Frontend development (React, Vite, testing)
- **[ios/CLAUDE.md](ios/CLAUDE.md)** - Native iOS app (SwiftUI, error reporting and telemetry lanes)
- **[scripts/CLAUDE.md](scripts/CLAUDE.md)** - Script development
- **[.github/workflows/CLAUDE.md](.github/workflows/CLAUDE.md)** - CI workflow development
- **[docs/development/ast-grep-recipes.md](docs/development/ast-grep-recipes.md)** - Code
  transformation recipes

## Style

- Place all imports at the top of the file, organized by the isort rules in `pyproject.toml`.
- Use type hints for all method parameters and return values.
- Module-level imports must not form a cycle; `tests/unit/test_import_cycles.py` enforces it. Keep
  package `__init__.py` files from re-exporting their submodules, and import a name from the module
  that defines it, so importing one leaf module does not drag in its whole package.
- Comments are used to explain implementation when it's unclear. Do NOT add comments that are
  self-evident from the code, or that explain the code's history (that's what commit history is
  for). No comments like `# Removed db_context`.

## Development Setup

```bash
./scripts/setup-workspace.sh   # creates .venv, installs deps, hooks, frontend, browsers
source .venv/bin/activate
poe test                       # verify
```

The script installs Python deps with `uv sync --extra dev --extra pgserver` (dev tools plus the
PostgreSQL test server), installs pre-commit hooks, runs `npm ci --prefix frontend`, installs
Playwright browsers via `rebrowser_playwright`, and checks for GNU Parallel, which the default
adaptive `poe test` runner requires. The devcontainer includes Parallel; local hosts should install
the system package named `parallel`.

## Dependency Management

Dependencies are declared in `pyproject.toml` and locked in `uv.lock`, managed with
[uv](https://docs.astral.sh/uv/).

- **Never use `uv pip install`** - it bypasses uv's resolution and the lockfile. Use
  `uv add`/`uv remove` (including `uv add --dev` and `uv add --optional <extra>`), which update both
  `pyproject.toml` and `uv.lock`.
- Commit `uv.lock`.
- Run `uv sync --extra dev` after pulling changes.
- Optional extras: `pgserver` (PostgreSQL test server), `local-embeddings` (local sentence
  transformer models, ~450MB — only needed instead of cloud embedding APIs).

## Frontend Development

The frontend is a React + Vite app in `frontend/`. Use `poe dev` to run backend and frontend
together with HMR; `npm run build --prefix frontend` for a production build. See
[frontend/CLAUDE.md](frontend/CLAUDE.md) for testing patterns and MSW setup.

## Development Commands

### Linting and Type Checking

```bash
scripts/format-and-lint.sh                       # entire codebase
scripts/format-and-lint.sh path/to/file.py       # specific files
scripts/format-and-lint.sh $(git diff --name-only --cached | grep '\.py$')
```

This runs `ruff check --fix`, `ruff format`, `basedpyright`, `pylint`, code conformance checks
(ast-grep pattern rules, e.g. banning `asyncio.sleep()` in tests) and the lint suppression budget
check. Rules live in `.ast-grep/rules/`; see [.ast-grep/rules/README.md](.ast-grep/rules/README.md)
and [.ast-grep/EXEMPTIONS.md](.ast-grep/EXEMPTIONS.md) for exemption guidance.

#### Lint Suppression Budgets

`.lint-budget.toml` caps how many violations of a given ruff rule may go unreported.
`scripts/check_suppression_budget.py` fails if a count rises above its budget, and lowers the budget
by itself when a count falls, so the number only ever goes down. Lowering exits nonzero on purpose:
the rewritten file has to reach the commit, or the ceiling stays high and the headroom you just
freed is available to the next suppression.

The count comes from ruff, not from reading the config — it is the number of diagnostics that exist
but are not reported. Two things follow. Every way of spelling a suppression is covered at once (a
code, a prefix such as `PLW`, a bare directive, a file-wide `per-file-ignores` entry), and a
file-wide entry is not a blank cheque: **adding another violation to an already-ignored file still
costs budget.**

A budgeted rule describes a habit rather than a single bug, which makes it cheaper to silence than
to fix — `PLW0717` (`too-many-statements-in-try-clause`) is the current entry, with a budget of 0,
so any new suppression of it fails the check. **When this check fails, fix the code, do not raise
the budget.** For `PLW0717` that means narrowing the `try` to the statements that can actually raise
and moving the rest out of it; lifting pure computation into a helper called from inside the `try`
keeps the exception handling identical. Raising a budget, or removing a rule from the file, needs
the user to agree first.

`scripts/format-and-lint.sh` must pass before committing, and never use `git commit --no-verify` —
lint failures must be fixed or properly disabled.

### Using the `llm` CLI

The `llm` CLI is available for ad-hoc analysis, e.g.
`llm -f file1.py -f file2.py 'how do these interact?'` or
`git diff | llm -s 'Describe these changes'`.

### Testing

```bash
poe test                    # everything (needs a long timeout — ~15 minutes)
poe test-postgres           # PostgreSQL (production database), quick mode
poe test-postgres-verbose   # PostgreSQL, verbose
pytest tests/functional/test_specific.py -xq
```

`poe test` writes a summary to `.poe-test-summary.txt` (RESULT, duration, which checks passed) —
useful when the full output is truncated in LLM tool contexts.

See [tests/CLAUDE.md](tests/CLAUDE.md) for testing principles, fixtures, database backend selection,
and CI debugging.

### Running the Application

```bash
poe dev                  # hot-reloading dev mode; http://localhost:5173
                         # (http://devcontainer-backend-1:5173 in the dev container)
python -m family_assistant   # production entry point
poe serve                # backend API server only
```

### Database Migrations

```bash
alembic revision --autogenerate -m "Description"
alembic upgrade head
```

Use `DATABASE_URL="sqlite+aiosqlite:///family_assistant.db"` with alembic when making a new
revision. Migrations run on startup.

### Deployment Configuration

Environment variables and operator-facing configuration are documented in
[docs/operations/CONFIGURATION_REFERENCE.md](docs/operations/CONFIGURATION_REFERENCE.md) — including
push notifications (VAPID and iOS APNs), email intake, the Google (Gmail & Drive) integration and
the message-history taint epoch, the read-only diagnostics token, embedding providers, and the
global tool policy. Look there before adding or changing anything that reads configuration, and
update it when you add a new setting.

Config fields that hold credentials must be typed `SecretStr` (pydantic). That masks them in
`model_dump`, so they cannot reach a diagnostic dump, and the guarantee comes from the type rather
than from anything matching on field names — read the value with `.get_secret_value()` at the point
of use. `config_inspection.py` handles only what a type cannot express: a credential embedded inside
a larger value (the password in `database_url`, a `token=` parameter in an endpoint URL), and config
whose shape is not declared (`mcp_config.mcpServers` is `extra="allow"`, and its `env` blocks are
keyed by operator-chosen variable names). Add a case to `tests/unit/test_config_inspection.py` when
you add a credential field.

### Gemini Computer Use (visual browser profile)

The `browser_visual_profile` drives a browser via Gemini's native computer-use capability, enabled
per profile with `enable_computer_use: true` on `processing_config`. It is Google-provider only:
setting the flag with a non-Google provider, or combining it with `retry_config`, is a startup
error. Prompt-injection detection is always on, and the model's action space, backend degradation
rules and safety-confirmation flow are documented in
[docs/design/gemini-computer-use-native.md](docs/design/gemini-computer-use-native.md).

### Code Generation

`poe symbols` regenerates `SYMBOLS.md`.

### Type Inference with MonkeyType

MonkeyType traces test execution to infer types, useful for annotating **untyped** functions. Trace
with `poe trace tests/unit/test_my_module.py`, inspect with
`monkeytype stub family_assistant.my_module`, then apply with
`monkeytype apply family_assistant.my_module` (which only touches untyped code) and run `poe lint`
to fix imports.

Only use `--ignore-existing-annotations` to narrow overly broad `Any` types in code you've verified
is called with specific types. It overwrites existing annotations with whatever the tests happened
to exercise, which wrecks protocol types (`LLMInterface` → `MockLLMClient`), optional parameters
(`Clock | None` → `None`), and pulls test mocks into production imports.

The `monkeytype.sqlite3` trace database is gitignored; `rm monkeytype.sqlite3` to clear it between
runs.

### Finding Symbol Definitions and Signatures

Use [symbex](https://github.com/simonw/symbex) to find definitions and signatures, e.g.
`symbex MyClass`, `symbex -s`, `symbex '*Tool.*'`,
`symbex MyClass -f src/family_assistant/assistant.py`.

### Making Large-Scale Changes: Prefer `ast-grep`

`ast-grep` is the tool of choice for mechanical syntactic changes. Use `ast-grep scan` (not
`ast-grep run`) for rule-based transformations — `scan` supports YAML rule files and
`--inline-rules`. Simple replacements work directly:

```bash
ast-grep -U -p 'oldFunction($$$ARGS)' -r 'newFunction($$$ARGS)' .
```

See [docs/development/ast-grep-recipes.md](docs/development/ast-grep-recipes.md) for detailed
transformation recipes and patterns.

## Architecture Overview

Family Assistant is an LLM-powered application for family information management and task
automation. It provides multiple interfaces (Telegram, Web UI, Email webhooks) and uses a modular
architecture built with Python, FastAPI, and SQLAlchemy. See
[docs/architecture-diagram.md](docs/architecture-diagram.md) for the detailed component and
data-flow documentation.

### Key Design Patterns

- **No Mutable Global State**: Except in the very outer layer of the application.
- **Repository Pattern**: Data access logic encapsulated in repository classes, accessed through the
  `Database` handle (see **Database Access Pattern** under Important Notes).
- **Dependency Injection**: Non-trivial objects with external dependencies should be created using
  dependency injection. Core services should accept dependencies as constructor arguments rather
  than creating them internally.
- **Testing with Real/Fake Dependencies**: Prefer real or fake dependencies over mocks, especially
  in functional tests. Mocks are only for external services where fakes are impractical (e.g.
  Telegram).
- **Protocol-based Interfaces**: Python protocols for loose coupling (ChatInterface, LLMInterface,
  EmbeddingGenerator).

## Security Considerations

### Rule of Two for AI Agent Security

Family Assistant follows the **"Rule of Two"** principle from
[Meta's practical AI agent security framework](https://ai.meta.com/blog/practical-ai-agent-security/):
an agent should satisfy no more than two of the following three properties in any given session, so
that no complete exfiltration or unauthorized-action chain exists.

1. **[A]** Processing untrustworthy inputs
2. **[B]** Accessing sensitive systems or private data
3. **[C]** Changing state or communicating externally

#### Trust Boundaries in Family Assistant

- **Trusted inputs**: direct messages from authorized users via Telegram or Web UI; notes, tasks and
  calendar events created by the user; forwarded messages from known contacts (implicitly vetted).
- **Untrusted inputs**: emails received via webhooks (sender may be forged, content may contain
  injections); forwarded emails (original sender unknown, headers manipulable); web-scraped content
  or external API responses; anything from unauthenticated sources.

The architecture primarily operates in **[BC]** mode: the agent can access sensitive data (notes,
calendar, contacts) and take actions (creating tasks, sending notifications), so it depends on
strong authentication and authorization at the interface boundaries.

#### Processing Profiles

**Processing profiles** implement Rule of Two constraints by adjusting available tools and
supervision requirements based on input trust level:

1. **Trusted Profile [BC]**: full tool access for direct user interactions via Telegram or Web UI;
   relies on authentication at the interface boundary.
2. **Untrusted-Readonly Profile [AB]**: can read sensitive data but cannot change state or
   communicate externally (tools disabled or requiring human approval). Example: "Summarize this
   email" — reads context, cannot send results anywhere.
3. **Untrusted-Sandboxed Profile [AC]**: cannot access sensitive user data, but can take scoped/rate
   limited actions. Example: "What's the weather like?" — calls external APIs, cannot read the
   user's calendar.
4. **Engineer Profile [B]**: read-only diagnostic access (source code, database, error logs, notes)
   for debugging the application. Used via `/engineer` or by delegating to the `engineer` profile.
   It cannot change state or communicate externally on its own; side effects are gated — creating
   GitHub issues requires user confirmation, while aligned handoffs, worker launches, sandboxed code
   execution, self-scheduled check-back callbacks, and inbound delegations are judged by tool-call
   review. Example: "Why isn't my daily brief firing?" Code execution is granted by the tag pair
   `code_execution` + `worker`, which is what execution *outside* the application carries (a
   deployment's code-execution MCP server, `spawn_worker`); `code_execution` alone — the
   stored-script tools — stays denied, as does the shared workspace; `execute_script` comes from
   `global_tools_policy` and calls only tools the profile already holds. A sandbox run reproduces a
   failure or reads a repository without giving the profile anything that writes back, and the
   `sandbox_network` taint sink gates it whenever the turn carries untrusted content. It runs only
   on subscription-billed Claude Code tiers: `deep` by default, `frontier` when a person picks Max,
   with no Auto routing and no delegation presets.
5. **Complex Tasks Profile [BC]**: full tool access on the `deep` model tier, with a higher
   iteration limit (100) for deep multi-step reasoning. Used via `/complex` or delegation from the
   default assistant, which runs the `standard` tier with 50 iterations. Which models a tier names
   is configured in the top-level `model_tiers` map, not on the profile, and a tier is **selectable
   per request** — a `model_tier` on the chat API or on `delegate_to_service`, bounded by the
   profile's `allowed_model_tiers` (a user) or `auto_model_tiers` (a model), so the deep tier alone
   does not require this profile. When a request names no tier, `default_assistant` runs the Auto
   classifier in **shadow mode**: it records which tier it would have chosen while the turn still
   executes on `standard`, so Auto is evaluated against real outcomes before it decides anything.
   What this profile adds is the workflow: the long-investigation guidance and the iteration
   ceiling. See
   [docs/operations/CONFIGURATION_REFERENCE.md](docs/operations/CONFIGURATION_REFERENCE.md) and
   [docs/design/model-tiers.md](docs/design/model-tiers.md). **Not to be confused with
   `spawn_worker`**, which launches isolated coding agents (Claude Code / Gemini CLI) in sandboxed
   containers with NO access to Family Assistant tools or data. Use `complex_tasks` when the task
   needs FA context (notes, calendar, documents, Home Assistant, etc.); use `spawn_worker` for
   standalone coding or computing tasks.
6. **Media Analyst Profile [A]**: describes and transcribes audio, video, images and PDFs on Gemini,
   which is the only configured provider whose adapter represents audio and video at all. Delegated
   to with `attachment_ids` when a profile's own model cannot read an attachment. It reads untrusted
   media, so it holds neither [B] nor [C], and denying each takes more than an empty tool policy:
   context providers inject the user's notes and known users into every profile's system prompt by
   default, so they are turned off via `excluded_context_providers`; and `global_tools_policy` rules
   are injected at the `profile` layer, which outranks the `defaults` layer a profile's own
   `tools_policy` occupies, so a profile cannot refuse a global grant through its own policy at any
   priority — `excluded_global_tools` is the mechanism for that, denying in the same layer at a
   higher priority. Every globally granted tool is withheld here: `read_text_attachment` and
   `jq_query` resolve any attachment the acting user owns rather than only the current turn's
   artifacts, `report_technical_problem` persists model-supplied text, and `finish_thread` echoes a
   reply into the user's Home. The profile therefore reaches no tools at all. Deliberately has no
   `retry_config`: falling back to a provider that cannot read the media would return a confident
   description of nothing.
7. **Coder Profile [C]**: a coding agent — writes and runs code, works with files, reads the web —
   on Google's Antigravity managed agent (`antigravity-preview-09-2026`), in a Google-hosted
   throwaway sandbox. Its **model tier is the agent's reasoning model**: `gemini_3_8_flash` by
   default, `gemini_4_hydrogen` or `gemini_4_neon` when a person or a delegating model asks for one,
   and every tier it can reach must be exactly one Google model (see
   [docs/design/antigravity-model-tiers.md](docs/design/antigravity-model-tiers.md)). Used via
   `/coder` or delegation. It acts but reads nothing of the household's: no aggregated context, and
   the agent runs server-side with no FA tool surface, so it works only from the request text. As
   with `media_analyst`, a deny-by-default `tools_policy` does not achieve that alone -- the
   globally granted tools are withheld via `excluded_global_tools`, so the profile is not advertised
   as holding tools it says it has none of; and it has no `retry_config`, because a fallback chat
   model would answer from its own knowledge instead of running the task. **Three ways to reach a
   coding agent, and they are not interchangeable**: `coder` for self-contained code and
   computation, with the result returned into the conversation; `spawn_worker` when the agent must
   read or write the *shared workspace* in our own sandbox; `complex_tasks` when the task needs FA
   context (notes, calendar, documents). See
   [docs/design/gemini-antigravity-managed-agent.md](docs/design/gemini-antigravity-managed-agent.md).
   **[C] is the shipped configuration, not a fixed property.** `antigravity_config.environment` can
   attach a credential — a GitHub App token, say — to the sandbox's egress proxy, which adds [B] to
   a profile that already reads the open web. `defaults.yaml` ships no `environment` block precisely
   so that widening is a deployment's explicit choice; where a deployment makes it, the profile's
   `taint_sink_class: "sandbox_network"` under `taint_policy.mode: "enforce"` is what keeps
   untrusted content from directing an agent holding real credentials. See
   [docs/design/antigravity-environment-and-credentials.md](docs/design/antigravity-environment-and-credentials.md).
8. **Memory Curator Profile [BC]**: reviews a settled conversation and proposes edits to the
   household's memory notes. It reads sensitive data and writes state, so **both are confined to
   memory-labelled notes** and it reaches nothing else of the household's. Confinement is
   configuration, not code: a **read policy** (`required_note_read_labels: [memory]`) applied at
   every boundary that resolves notes or skills for a profile — grants alone do not confine, since
   an unlabelled note is a subset of any grant set — and the matching **write floor**
   (`required_note_visibility_labels: [memory]`), which makes the notes repository refuse a write to
   anything else. It holds `get_note` and `propose_memory_edits` and nothing more: no
   `search_documents` (the widest path from the indexed corpus into a turn with no human in it), no
   `delete_note` (deletion is not a write under the confinement policy, so it would remove any note
   the curator can see; removals are edits in the proposed list), no messaging, calendar,
   scheduling, egress or delegation, and the globally granted tools withheld through
   `excluded_global_tools` as `media_analyst` and `coder` do. The `known_users` context provider is
   excluded, because contacts do not come from the notes table and no note-read confinement touches
   them. **It is run by the memory review task, not delegated to**: the task hands it a rendered
   transcript bound to an evidence scope and a store revision, so an arbitrary inbound request would
   carry neither (`allowed_delegation_sources: []`, `delegation_security_level: blocked`,
   `allow_wake_llm: false`, no slash command). See
   [docs/design/conversation-memory.md](docs/design/conversation-memory.md).

**The Claude Code runtime is a tier property, not a profile.** A model tier with
`runtime: "claude_code"` (the shipped `deep`, `frontier` and Claude presets) runs a turn in a Claude
Agent SDK session billed to the Claude subscription (`CLAUDE_CODE_OAUTH_TOKEN`), on whichever
profile the turn is on, and leaves the profile's Rule of Two class unchanged: Claude Code runs the
loop, but **every tool it can call is one of ours**, offered over an in-process MCP server and
executed by `ToolExecutor`, so policy, confirmation, taint and tool-call review apply per call.
Claude Code gets none of its own built-ins except `ToolSearch` (which replaces on-demand
activation), no settings, hooks, skills or MCP servers from disk, and `verbatim_prompts` so rendered
history cannot make it read a local file — it runs in the application's container, so a built-in
would act with the application's privileges. A session that reports an API key in use is refused; a
session that fails before producing anything reruns on the tier's API chain. See
[docs/design/claude-agent-sdk-profile.md](docs/design/claude-agent-sdk-profile.md).

The Rule of Two addresses prompt injection specifically; it complements rather than replaces
least-privilege access, input validation, and defense in depth.

## Code Review Rules

Reviewing a pull request, diff or design document, or answering review feedback on your own change,
follows the `review-guidelines` skill
([.agents/skills/review-guidelines/SKILL.md](.agents/skills/review-guidelines/SKILL.md)). Codex
reviews through native Codex GitHub review (`@codex review`). The rules below are the short form of
that skill for a reviewer that reads only this file; the skill's reference file is the full standard
and the two must say the same thing (see
[docs/design/review-guidelines-precision-recall.md](docs/design/review-guidelines-precision-recall.md)
for why).

### What to post

- A finding names a concrete failure: the input or state that triggers it, who can trigger it, and
  what goes wrong. No hedged speculation, no "please verify", no questions you cannot answer.
- Say whether the defect is **introduced by this change or pre-existing**. A pre-existing defect in
  an uncommon path whose fix needs a migration, new persisted state or new config surface is
  follow-up work; say so and do not block on it.
- Before asserting how a library, SDK, runtime, API or tool configuration behaves, check the pinned
  source or its documentation and cite it. Before reporting a missing file or dangling link, check
  the base branch, not only the PR head: companion and stacked PRs merge separately.
- Read the PR description and the design doc first. A point recorded under "Deliberate
  simplifications", "Not in this PR", a filed issue or a stated merge dependency is already decided;
  comment only if the recorded rationale is factually wrong.
- Report a pattern once. The Nth instance of a family (the Nth missed call site, the Nth free-text
  field, the Nth edge of the same state machine) is reported as the class with a proposed
  chokepoint, not as instance N+1. Do not re-post a finding on a later commit unless the new head
  changes it.

### Proportionality

- A scenario that needs **two independent failures, or two concurrent actions by the same user**, is
  a documented residual, not a finding, unless the outcome is data loss or a crossing of a trust
  boundary. State the scenario's likelihood and blast radius in the comment.
- When the code you are flagging was added to satisfy an earlier review comment, first ask whether
  the mechanism should exist. Prefer deletion, narrowing the stated guarantee, or reuse of an
  existing chokepoint over another guard, state or lifecycle. Each round that adds machinery for an
  edge case of the previous round's machinery is a design signal, not progress.
- **Fail fast has a scope.** Strict rejection applies where a malformed input would advance durable
  state or be acted on. Tolerant parsing of read-only discovery from a pinned in-house service, and
  visible failure on operator-authored configuration, are acceptable; do not demand validation of
  values our own services return without a reachable failure.
- Eval harnesses, dev CLIs and one-time scripts are reviewed for wrong results and defects in
  committed data. They are not hardened against their own maintainer, and a one-time script needs no
  concurrency hardening.
- Client-side state on a trusted, server-enforced client (a lingering rejected token, a stale badge)
  is UX debt, not a security finding. See the threat model in the skill.

### Severity

- **P1 / blocking** requires a failure reachable in the shipped configuration that loses or
  duplicates data, runs a side effect twice, crosses a trust boundary, or breaks startup.
- Findings reachable only in a mode or configuration the PR does not ship are P3 or omitted.
- Lint and type-checker suppressions, test hygiene, documentation placement and cosmetic status
  codes are never above P3, whatever rule they violate.

### Design documents

- Review a design document per revision, not per commit: check its internal consistency once when
  the author marks the revision complete.
- A contradiction that a previous fix introduced is answered by restating the rule at higher
  altitude, not by adding a case. Do not request wire formats, field names, verification-criteria
  tuning or statistical bands; the implementing PR carries those.

### Recall

- When a change adds an external call, a task-worker handler or a loop over remote data, check what
  is *absent*: a timeout, a bound or page size, a `LIMIT` placed after the aggregate, and whether a
  retried task re-runs a side effect.
- A test whose only evidence for an external contract is the author's own mock proves nothing about
  the provider. Ask for a recorded cassette, a real call, or a stated reason none is possible.
- When a change alters how messages, tools or request parameters reach a provider, check the prompt
  cache prefix survives: history rendered identically on every request, the tool list fixed (an
  activation appends), no parameter change mid-conversation, no cache write from a one-shot request,
  and a longer cache lifetime only where a read will repay it. The per-provider prefix-stability
  property tests are the chokepoint. A broken prefix costs money, not data: never blocking, and
  posted with an estimated cost.

### Answering review on your own change

- Every review thread gets a disposition before merge: fixed (with the commit), declined (with the
  reason, recorded in the PR description or design doc when it is an accepted residual), or filed.
  An unanswered thread is how real findings get lost.
- Before pushing a fix for a review comment, check the neighbouring failure mode the fix creates
  (the `finally` that references a name the early path never bound, the count carried through a
  second merge, the state held open until an age cap). Review-induced defects are the commonest
  shape of regression in this repository.

## Development Guidelines

- Make a plan before any nontrivial change. Ask for plan approval when there are significant
  decisions, tradeoffs, or ambiguity requiring user input (major rearchitecture, reimplementation,
  judgement calls). If the plan just restates a clear user request with no meaningful choices, skip
  approval and proceed.
- Significant changes should have the plan written to docs/design for approval and future
  documentation.
- When completing a user-visible feature, update the user documentation: the assistant answers "how
  do I…" questions by reading `docs/user/` with `get_user_documentation_content`, so that is how it
  learns what the apps can do. Change a tool's behaviour notes in its description, and the system
  prompt in prompts.yaml only for behaviour the assistant needs on every turn. Do not add notes
  about the web or iOS interface to the prompt: every line there is paid for on every turn. See
  **[Writing User Documentation](#writing-user-documentation)** below for where the change belongs.
- When solving a problem, consider whether there's a better long term fix and ask the user whether
  they prefer the tactical pragmatic fix or the "proper" one. Look out for design or code smells.
  Refactoring is relatively cheap in this project - cheaper than leaving something broken.
- **Behaviour-altitude principle:** Common/reasonable scenarios should get ideal behaviour;
  uncommon/unusual scenarios should get reasonable (correct, non-broken) behaviour, not necessarily
  ideal behaviour. Do not build elaborate machinery to give rare scenarios ideal behaviour when
  reasonable behaviour suffices; that trades disproportionate complexity for negligible benefit and
  tends to spawn the machinery-edge-case spiral (see the cost/benefit gate in the review
  guidelines).
- **Withdraw unrequested promises before defending them.** Do not invent guarantees, coverage
  claims, or attestations the user did not request and then add machinery to make them true. If
  review shows such a promise cannot be justified, narrow or remove the promise first; reviewers
  must question whether the promise belongs, not only whether it is proven.
- **Design docs are approach-level documents.** When review surfaces an edge case in a design doc,
  respond by increasing altitude — restate the rule so the general case covers it — rather than
  appending a paragraph for that case. Defer construction detail (field names, wire formats,
  plumbing) to the implementing PRs, where the type checker, tests and conformance rules verify it
  instead of prose; a design doc's work plan should name each milestone's outcome and how it will be
  verified, and leave the construction to the PR. See "Reviewing Design Documents" in the review
  guidelines for the reviewer-side counterpart.
- **Prefer enforcement chokepoints over enumeration.** A design that depends on finding every
  instance of something (every call site, every tool that writes, every path that renders untrusted
  text) will decay as the code evolves. Route all instances through one place — a shared serializer,
  a required registry, a type, a conformance rule — so a missed instance fails loudly instead of
  slipping through. Arrange mechanisms so neglect degrades availability (visible failure, gets
  fixed) rather than safety (silent widening, gets exploited), and check that every gate leaves a
  satisfiable path for ordinary use: a gate that blocks normal workflows gets turned off and then
  protects nothing. A chokepoint is for a class with real exposure; it does not license hardening
  every instance of a pattern in code only the maintainer runs, or a new mechanism for a scenario
  the behaviour-altitude principle says gets reasonable behaviour.
- **Record accepted trade-offs where reviewers will find them.** When you and the user deliberately
  accept a residual risk or simplification, write it down in the change or its design doc (e.g. a
  "Deliberate simplifications" section) with the rationale. A documented, reasoned acceptance closes
  the thread; an undocumented one gets re-litigated every review round.
- **Do not leave failures caused by the change broken.** Investigate failures in or near the code
  you changed and fix those caused by or plausibly coupled to it. Report unrelated, pre-existing, or
  environmental failures as blockers or follow-up work rather than automatically expanding the PR.
  For unrelated flakiness, see "Debugging and Change Verification" below.
- **Hook bypassing**: never bypass pre-commit hooks, PreToolUse hooks, or other verification hooks
  (e.g. `--no-verify`, `--no-gpg-sign`) without explicit permission from the user.

### Refactoring and Error Handling

See **[docs/development/error-handling.md](docs/development/error-handling.md)** for comprehensive
error handling guidelines. Key principles:

- **Prevention First**: Detect errors at development time with type checking and tests rather than
  handling them at runtime.
- **No Silent Failures**: Never silently drop errors or user input. A silent failure at one layer
  often causes a confusing error at another layer (e.g., user sends video → video silently stripped
  → empty input error shown to user). This is about errors and input that are acted on or persisted;
  it does not require rejecting every unexpected field in a read-only response from a service we
  pin, and it does not make a rare, self-correcting transient a defect.
- **Fail Fast**: Do not implement "graceful fallbacks" that mask bugs (e.g., returning `None` or
  empty lists when an unexpected error occurs). Errors should look like errors. Let exceptions
  propagate so they can be caught by tests and debugging tools.
- **Handle at the Right Layer**: Only catch errors at layers that have enough context to handle them
  correctly. When in doubt, let errors propagate.
- **Correct vs. Possible**: Don't ask "can we continue?" but "is it correct to continue?" Prefer
  enforcing invariants over "graceful degradation" that produces confusing results.
- **No Backwards Compatibility for Internal Code**: When migrating from implementation X to Y,
  delete X immediately. Do not keep backwards compatibility layers. Rely on the type checker and
  tests to identify all places that need to be updated.

### Debugging and Change Verification

Once you've implemented a change:

1. Run scripts/format-and-lint.sh to check for linter errors.
2. Make sure that you have tests covering the new functionality, and that they pass.
3. Run all tests plausibly impacted by your change.
4. Run `poe test` after major changes for final verification - this is what runs in CI and it runs
   all tests and linters. It doesn't need to be run every single time you push a small fix; CI runs
   the full suite on every push regardless, so skipping a local `poe test` defers verification to
   CI, it does not skip it.

While long-running verification commands such as `poe test` are active, do not provide play-by-play
progress updates. Report only when action is needed or when it finishes.

Flakiness anywhere near the modified code should be addressed even if it expands the scope of the PR
somewhat. Flakiness in areas completely unrelated to the modified code can be ignored if the test
passes on rerun — if it's persistent, mark the test `@flaky` and/or file a GitHub issue.

Never push changes or open a PR with failing tests or linter errors caused by your change.

### Planning Guidelines

- Break plans into meaningful milestones that deliver incremental value, or that can at least be
  tested independently. This is key to maintaining momentum.
- Do not give timelines in weeks or other units of time. Development on this project does not
  proceed in this manner as a hobby project predominantly developed using LLM assistance tools.

### Writing User Documentation

User documentation lives in `docs/user/`, **split by topic, one file per topic**. This matters
because the assistant reads these files at runtime with `get_user_documentation_content`: it can
only fetch a whole file, so a sprawling file wastes context and a well-named small one doesn't.

- **Put the change in the topic file that already covers it.** `docs/user/USER_GUIDE.md` is a short
  index, not a place to document features. If you add an entry there, it's a one-line row pointing
  at a topic guide.
- **Add a new file when a topic genuinely doesn't exist yet**, and add it to the index. Name it for
  what a reader would search for (`smart-home.md`, not `integrations2.md`) — the assistant sees only
  the filenames when choosing what to read. Start it with an H1 and a one-line **What's here:**
  summary.
- **A file that grows past a few hundred lines is a signal to split it**, not to keep appending.
- **Write for the person using the assistant.** Say what the feature does and how to ask for it.
  Skip implementation detail, internal identifiers, and rationale that only matters to whoever built
  it.
- **Do not document the change history.** No "NEW:", no "this now works", no "previously this was
  broken". Describe the current behaviour as though it had always been that way; the commit history
  is the record of what changed.
- **Operator-facing material goes to `docs/operations/`**, primarily
  [CONFIGURATION_REFERENCE.md](docs/operations/CONFIGURATION_REFERENCE.md). Environment variables,
  keys, OAuth client setup, and policy tuning do not belong in a user guide — link to them instead.
- **Design rationale goes to `docs/design/`.** A user guide may link to a design doc; it should not
  reproduce it.

### Adding New Tools

Tools must be registered in TWO places: in the code (`src/family_assistant/tools/catalog.py`) and in
the configuration (`defaults.yaml` / `config.yaml`). See
[src/family_assistant/tools/CLAUDE.md](src/family_assistant/tools/CLAUDE.md) for complete tool
development guidance.

Note that a top-level `global_tools_policy` is injected into every profile's tool policy, so a newly
added tool may already be reachable without a per-profile rule — see
[docs/operations/CONFIGURATION_REFERENCE.md](docs/operations/CONFIGURATION_REFERENCE.md) for the
semantics.

### Adding New UI Endpoints

UI pages are handled entirely by the React frontend — add new views as React components in
`frontend/`, not as server-side endpoints. For API endpoints, see
[src/family_assistant/web/CLAUDE.md](src/family_assistant/web/CLAUDE.md), which covers router
placement, auth, and the error-vs-telemetry reporting lanes.

## Important Notes

- Always make sure you start with a clean working directory. Commit any uncommitted changes.

- Before starting any new work, switch to `main`, pull the latest changes, and create a fresh branch
  from updated `main`. Do not reuse whatever branch happened to be active from previous work.

- Never revert existing changes without the user's explicit permission.

- Always check that linters and tests are happy when you're finished.

- Commit after each major step. Prefer many small self contained commits as long as each commit
  passes lint checks.

- Making a non-draft pull request is a required part of implementation once changes are complete and
  verified, unless the user explicitly asks not to open a PR.

- When adding new imports, add the code that uses the import first, then add the import. Otherwise a
  linter running in another tab might remove the import as unused before you add the code.

- Always use symbolic SQLAlchemy queries, avoid literal SQL text as much as possible. Literal SQL
  text may break across engines.

- **Database Access Pattern**: use the repository pattern via a `Database` handle. It is **not** a
  context manager: every operation on it opens its own transaction and commits before returning, so
  the write is durable when the call returns and the handle can be passed freely across turns,
  tasks, and tool calls.

  ```python
  from family_assistant.storage.database import Database

  db = Database(engine)
  await db.notes.add_or_update(title, content)  # committed
  tasks = await db.tasks.get_pending_tasks()
  ```

  Reach for `DatabaseTransaction` only where rollback is load-bearing — a sequence that must not be
  half-applied:

  ```python
  async with db.transaction() as txn:
      run_id = await txn.delegation_runs.create_run(...)
      await txn.tasks.enqueue(DELEGATED_PROFILE_RUN_TASK_TYPE, ...)
  ```

  Three rules follow, all enforced at runtime rather than by review:

  - **Nothing inside a transaction may reach the handle.** Use `txn.<repository>`, hoist handle work
    to before the block, or — for genuinely detached work — `spawn_detached()`. A handle operation
    under an open transaction raises `AmbientTransactionError` in production on both backends,
    because the alternatives are a deadlock on SQLite and a silent escape from rollback on
    PostgreSQL.
  - **Converting a site to a transaction includes auditing its call tree.** Everything reached from
    inside must take the `DatabaseTransaction` or touch no database at all — including chat
    interfaces, which resolve targets and fetch attachments from their own handle while sending.
  - **No transaction may span an LLM call, a tool dispatch, or a network round trip.** Split the
    work; do not widen the block.

  Writes to the tables clients mirror (message history, threads, read markers, confirmations,
  delegation runs, turn feedback) are stamped with a commit-ordered `sync_cursor` by the transaction
  itself, so client sync sees them without the writer doing anything; a raw SQL write would not be
  seen. See `storage/sync_tracking.py`.

  For multi-statement repository methods, use the closure form `await db.atomic(body)` rather than
  the block: it can be replayed after a rollback, which is what makes serialization failures and
  deadlocks retryable. See [docs/design/db-commit-as-you-go.md](docs/design/db-commit-as-you-go.md).

- **SQLAlchemy Count Queries**: give `func.count()` an alias with `.label("count")` — this avoids a
  KeyError when accessing the result:

  ```python
  query = select(func.count(table.c.id).label("count"))
  row = await db_context.fetch_one(query)
  return row["count"] if row else 0
  ```

- **SQLAlchemy func imports**: import `from sqlalchemy.sql import functions as func` rather than
  `from sqlalchemy import func`, which avoids pylint "E1102: func.X is not callable" errors for
  `func.count()` and `func.now()`.

## File Management Guidance

- Put temporary files in the repo somewhere. scratch/ is available for truly temporary files but
  files of historical interest can go elsewhere

## DevContainer

The development environment runs using Docker Compose with persistent volumes for `/workspace` (the
project code), `/home/claude` (Claude's settings and cache), and PostgreSQL data. The compose stack
runs **postgres** (with pgvector), **backend** (backend server plus frontend dev server via
`poe dev`), and **claude** (an agent shell with MCP servers configured; it runs `sleep infinity` and
exposes no port — the claude-code-webui setup lives in the separate k8s pod definition).

`.devcontainer/CLAUDE.devcontainer.md` documents that environment from the inside — logs, access
points, volume mounts. `setup-workspace.sh` installs it as `/home/claude/.claude/CLAUDE.md` so it
loads as user-level memory for agents running in the container, and skips the install when that path
is mounted read-only. Edit it there, not in this file.

### Building and Deploying

`.devcontainer/build-and-push.sh [tag]` builds the container with podman and pushes it to the
registry. Without an argument the tag defaults to a `YYYYMMDD_HHMMSS` timestamp.

### Automatic Git Synchronization

The dev container runs `git fetch` and `git pull --rebase` when Claude is invoked, stashing and
restoring local uncommitted changes. If conflicts occur it reverts to the original state rather than
breaking the workspace.
