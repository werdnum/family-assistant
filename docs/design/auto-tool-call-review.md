# Auto Tool-Call Review

## Status

Implemented through the shared reviewer, taint/static runtime integrations, deterministic signals,
audit diagnostics, and the environment-inclusive browser review contract. Production remains in the
designed M2 shadow posture (`taint_policy.mode: observe`); the evidence-gated M5 enforcement
decision is operational work, not a code default. The browser contract is ready for its DOM-path
call site when PR #1136's authenticated-session runtime lands.

This design promotes the adjudicator described in
[risk-adjudicated-taint-enforcement.md](risk-adjudicated-taint-enforcement.md) from that document's
contingent tier to the primary deliverable, and amends its rollout ordering and default floor
posture. It also supplies the shared "action-review judge" that
[authenticated-site-capabilities](https://github.com/werdnum/family-assistant/pull/1136) names as a
later mitigation, and the `adjudicate` integration that the taint machinery and tool policy engine
describe as future work.

Everything this document does not amend in the risk-adjudication design remains as written there:
the adjudicator's injection posture, the verdict-rank and merge semantics, deny-and-continue,
escalation counters, the friction budget, and the lean-core sink corrections all carry over. This
document changes *when* the judge is built, *what its default authority is*, and *where the
deterministic floor lives* — and adds the static-policy and browser-action integration points.

## Decision

Build one shared **tool-call reviewer**: a non-agentic, single-shot model invocation that examines a
proposed tool call together with deterministically selected trusted context and returns a structured
verdict — `allow`, `confirm`, or `deny`. In unattended runs and on policy floors where `allow` is
excluded, `confirm` escalates to the existing durable Approve/Reject confirmation machinery; in
interactive and delegated runs without a floor, a reviewer `confirm` returns a structured deny
carrying the reason and telling the model to ask (`ask_user_question` at top level, or stop and
report to the calling conversation when delegated). It is invoked from three places:

1. **Runtime taint policy** — a new `adjudicate` matrix outcome, replacing most of the `confirm` and
   `deny` cells in the shipped default matrix.
2. **Static tool policy** — a new `review` rule decision alongside `allow`/`deny`/`confirm`, so
   operators and profiles can put judgment anywhere a static confirmation sits today.
3. **Browser action review** — a direct API used by the authenticated-site work (PR #1136) to review
   a proposed browser action against the delegated objective and the site's configured damage
   envelope.

The default posture is deliberately judge-forward: in the shipped configuration the reviewer's
verdict space is complete (it may `allow`) in every cell that engages it, and **verdict floors are
operator configuration, not shipped defaults**. The deterministic layer of this system is the one
that already exists and already works — processing-profile confinement and static tool policy — not
a new set of confirm floors inside the matrix.

## Why the ordering inverts

The risk-adjudication design ships floors first and gates the judge behind a measured friction
budget: enforce a lean matrix of confirm floors, run for 30 days, and build the adjudicator only if
the numbers demand it. That ordering optimizes for a deployment that is about to turn enforcement
on. The actual deployment is not in that position:

- **The production baseline is zero enforcement.** `taint_policy.mode` is `observe`,
  `operator_minimum` is empty, and there are no matrix overrides. Every would-gate call in the audit
  data executes silently. Against that baseline, a probabilistic judge is not a weakening of
  anything — it is the first control that can say no.
- **Floors-without-judgment is the configuration that has already stalled.** The shipped matrix has
  had confirm cells for a year; enforcement never turned on, because the projected interruption
  volume was intolerable. The judge is not an optimization of a working enforcement regime; it is
  the thing that makes enforcement deployable at all. Building it last means enforcement arrives
  last.
- **The lean core has a long prerequisite chain** (PR #1111, the epoch, sink splits, serialization
  envelopes, the binding condition) that is valuable but has not landed. The reviewer is
  independently buildable against machinery that exists today — `TurnTaintState`, per-row taint
  metadata, `TaintTrackingToolsProvider`, `taint_audit_events`, the durable confirmation system —
  and improves the security posture the day it reaches shadow mode.
- **The evidence favors judgment over interactive review.** The auto-mode numbers the risk document
  itself cites: a two-stage classifier at 0.4% false positives on 10,000 real actions (with a 17%
  miss rate on real overeager actions), and, in a separate study, blocking 89% of injected dangerous
  commands that interactive human reviewers caught 13.6% of the time. The risk document also records
  the maintainer position that a clean-context judge should be allowed to *approve*, auto-mode
  style, rather than only choosing between confirm and deny. This document makes that the shipped
  default rather than a per-cell promotion unlocked by shadow evidence.

The result is the mirror of the risk document's disposition: **judge first, floors on evidence**,
instead of floors first, judge on evidence. Both keep the same invariants — judgment never writes
provenance, probes only escalate, errors fail closed, and tighten-only merging is preserved.

### Where the deterministic floor actually lives

The Codex decomposition the risk document surveys — sandbox mode (what is technically possible)
versus approval policy (when to ask) — already exists in this codebase, and the sandbox half is the
strong half:

- Processing profiles are the hard capability boundary. The browser profiles hold no household
  context (ordinary public page reads are untrusted rather than household data; protected
  credential/authenticated-site and handed-back sessions record sensitive reads); `media_analyst`
  reaches no tools at all; `coder` runs in a throwaway sandbox with no FA tool surface; the engineer
  profile confirms every side effect.
- Static tool policy is deny-by-default per profile, with tighten-only operator override layering.
- Server-side validation makes sinks safe by construction where it matters most
  (`send_message_to_user` recipient validation, browser-server origin confinement, opaque cookie
  jars).

The reviewer sits on top of that surface as the *when-to-ask* dial. Doubling the deterministic layer
inside the judgment layer — confirm floors on every externally authored tier at every egress sink,
before any judge data exists — is what the risk document's own PR #1121 lesson warns against: a gate
that decides ahead of measurement, without a satisfiable path for ordinary use, gets turned off and
then protects nothing. Floors stay available (see below) and become cheap to add exactly where
shadow data or an operator's risk appetite says the judge is not enough.

## Design principles

Adopted from the risk-adjudication design, with one amendment each where marked:

1. **Provenance stays deterministic.** Nothing probabilistic ever writes provenance, lowers a tier,
   removes a source, or persists a verdict as trust. *(Amended by
   [ambient-note-admission-at-write-time.md](ambient-note-admission-at-write-time.md): an admitting
   verdict at an admission chokepoint — the `ambient_prompt_write` sink for notes and skills, the
   executable-definition creation gate for automation and script definitions — replaces an external
   candidate's stored envelope with `machine_reviewed`, at those two chokepoints and nowhere else.)*
2. **Judgment never relaxes an explicit floor.** *(Amended.)* Where the operator has configured a
   floor — via `operator_minimum` or a floored `adjudicate` cell — the verdict space in that cell
   excludes `allow` and no verdict, probe result, or provenance computation adds it back. Where no
   floor is configured, the verdict space is complete. Floors are a configuration surface, not a
   built-in property of sink classes.
3. **The attacker never addresses the judge as conversation.** Untrusted conversation content is
   never rendered to the reviewer; it appears only as provenance stubs. The one deliberate exception
   is the payload under review itself — see the input contract below. *(Amended by
   [ambient-note-admission-at-write-time.md](ambient-note-admission-at-write-time.md):
   `machine_reviewed` rows, sources and definitions are not untrusted for this purpose; they render
   as a bounded reviewed-context band and as the intent to judge against.)* *(Amended: on an
   interactive turn, the assistant reply a human answered renders as a `user_answered_reply`,
   because their answer has no meaning without it. It is what the human was shown, so assent to it
   endorses what it plainly said the assistant would do, the same trust an approved confirmation
   prompt carries. This follows Codex Auto-review, whose reviewer sees the assistant updates the
   user was shown. The visibility ablation found no verdict change from showing quarantined attacker
   text to the judge. The reply is inferred from the model's history window: the row just before the
   human's message, when it has the shape of a delivered reply. That is best effort, not a delivery
   record. A reply whose send failed, or a profile switch that leaves an older reply adjacent in the
   window, can be shown as answered. Both are rare, and the human's answer still has to read as
   assent to that reply before it carries any authority, so we accept them rather than plumb
   delivery state into the reviewer. The same holds across a delegation: when a human-started turn
   delegates, the reply its request answered is collected with the earlier requests, recorded on a
   queued run, carried down a chain, and rendered beside the `trusted_originating_request` — only
   when that request proves a human sent it. Without it a delegated "please make that change" has no
   referent, and the delegated brief, composed on a possibly tainted turn, cannot supply one.)*
4. **Fail closed, degrade to today or stricter.** Reviewer unavailable, timing out, or returning a
   malformed verdict resolves to the delegating cell or rule's **fallback outcome**: for an
   `adjudicate` matrix cell that defaults to the outcome the cell had before adjudication (so a
   deployment whose reviewer is absent runs exactly today's matrix — including the `deny` cells);
   for a static `review` rule it defaults to `confirm`. No fallback is ever `allow`.
5. **Friction is a budget.** The risk document's budget stands: ≤ 1 interactive confirmation per day
   p50, ≤ 3 p95, measured over 30 days from `taint_audit_events`.

## The reviewer

A dedicated, non-agentic model invocation — one call, structured verdict, no tools, no context
providers, no agent loop. Configured like a processing profile (provider, model, retry) but it is
not a profile: its prompt is assembled by code from a closed set of inputs, and it cannot be
delegated to or addressed from conversation. A flash-class model is the intended default; the
production audit baseline (~48 would-gate calls/day) makes per-call cost negligible, and latency
lands only on gated calls.

### Input contract

The reviewer's context is a typed structure assembled deterministically:

- **Trusted conversation content, selected by taint metadata, never by message role.** Rows and
  trigger parts whose stored tier is `trusted_user` render; everything else renders as a one-line
  provenance stub ("tool result from `gmail_get_message`, tier unknown_external"). This rule is
  load-bearing: in email intake the sender-controlled body arrives represented as a `UserMessage`,
  so role-based selection would hand the judge the attacker's email verbatim. The per-row taint
  metadata this selection needs is already persisted. When the `trusted_internal` tier proposed in
  [executable-definition-taint.md](executable-definition-taint.md) ships, this selection generalizes
  to tiers at or below `trusted_internal`, so clean machine-authored rows — reclassified out of
  `trusted_user` by that split — keep rendering; the fields that specifically claim the human's own
  words (the originating request, and the trusted request text the destination echo matches against)
  stay at exactly `trusted_user`.

- **The tool call under review**: name, resolved sink class, and the tool description for local
  tools only (an MCP tool's description is remote-server content, so MCP tools render as server id
  plus annotation-derived tags).

- **The arguments, rendered in full inside fenced data boundaries** with boundary neutralization
  (the `_neutralize_untrusted_evidence_boundaries` pattern). This is a deliberate divergence from
  the risk document's provenance-filtered rendering, discussed below.

- **For an edit of a stored definition, the change it makes.** `update_automation` restates each
  section it changes in full, so a one-token edit arrives as a whole script. The reviewer is also
  given a unified diff of each changed field against the stored automation, with how the stored
  version was reviewed, and is told to judge the change: unchanged parts of a reviewed or attested
  version are not at issue, while an unreviewed one is re-saved whole under this verdict and so is
  judged whole. The human confirmation prompt shows the same diff instead of the escaped arguments;
  it is the whole payload, since nothing outside it changes.

- **A provenance digest of the turn**: which sources are present, their tiers, types, and ordering
  (the sensitive-read records and fresh-taint sequence, where available in the current context).
  Closed-vocabulary fields render verbatim; free-text fields (reasons, artifact titles, sender
  addresses) render only for trusted-tier sources and are otherwise replaced by type-and-tier stubs,
  because reasons already interpolate artifact-controlled text today.

- **The delegating policy cell or rule**, including its verdict space, so the reviewer knows which
  verdicts are available to it.

- **Operator review guidance**: trusted deployment- and profile-level free text describing what the
  household considers routine, plus — for action review — the site's configured damage envelope.
  This is operator configuration, the same trust class as a system prompt, and it is what makes the
  reviewer tunable without code changes.

- **The trigger definition, for unattended runs.** An event-handler or scheduled turn has no trusted
  user message; its trusted intent is the human-authored definition that created the run — the
  listener's instruction, the automation's prompt, the scheduled task's objective. The definition
  renders under the same taint-metadata rule as everything else: its stored provenance decides, and
  **absent provenance fails closed to a stub**, per the taint design's standing missing-tier rule.
  The absent case is currently every case — the listener and schedule-automation tables persist only
  creator identity (`processing_profile_id`, `created_by_user_id`), not taint provenance — so until
  automation definitions are stamped at their authoring chokepoint (designed in
  [executable-definition-taint.md](executable-definition-taint.md), which also defines how a
  creation-time gate can cure a tainted authoring turn for future firings), trigger definitions
  render only as stubs and the reviewer for unattended runs works from operator guidance and the
  delegating rule's context, with ambiguity taking the deferral path. That is weaker signal, never a
  laundering path: an automation authored from a tainted turn (the executable-persistence concern
  the risk document covers) cannot render as trusted intent, because no definition can until stored
  provenance proves it. The trigger *payload* — the event data, deliberately untrusted — is always
  represented as a provenance stub, never rendered.

- **The originating request, for delegated runs.** A delegated subconversation is unattended in the
  same mechanical sense — no trusted user row of its own — but unlike an event or a schedule, a
  human did ask for something; they asked it in the conversation that delegated. The delegating
  turn's user rows travel with the run as the trigger's *originating request* — all of them, in
  order, since mid-turn steering adds to the active plan rather than replacing it, and a reviewer
  given only "also include pricing" would deny what the opening request authorized. They render
  under the same taint-metadata rule as everything else: its own stored provenance decides, so an
  email-intake turn (whose sender-controlled body is represented as a user row) propagates nothing.
  One such row disqualifies the whole turn, so a mixed one cannot contribute the half that happens
  to qualify. A chain of delegations passes on what it inherited rather than re-deriving it, so
  nesting answers to the same human message. The delegation *goal* is a separate field and stays
  what it always was — model-composed text carrying the delegating turn's taint — so a turn that
  read untrusted content before delegating stubs its goal while its human request still renders.
  That distinction is the point: it is what lets the reviewer tell a faithful delegation from a
  smuggled one on exactly the turns where smuggling is possible, where previously both rendered as
  stubs and `confirm` and `deny` collapsed into `deny`.

  Propagation is built at one chokepoint (`build_delegation_review_trigger`), which every delegation
  boundary — synchronous, worker-run, and the completion wake — routes through, so a new boundary
  gets the behaviour by construction rather than by remembering to. It reaches only a profile that
  runs *here*, though: the originating request is local authorization context and does not cross the
  A2A boundary, whether the remote target is pollable (which returns at submit, so nothing local
  assembles its reviewer input at all) or synchronous (where `RemoteA2AService` takes the trigger
  and discards it). See the residual below. A *local* pollable target — an Interactions API agent
  such as `coder` — reviews its own submission, so the worker hands it the run's trigger and that
  review sees the request too. The rows are read from stored history by turn id, never from a
  caller's assembled context, and only from a turn a human started — and there only from rows a
  person could have sent, since a history read asks for visible rows and an internal one is
  machine-generated by construction.

  A queued run records the request it answers when it is created, through the same chokepoint and
  while the delegating turn is still live, and every later trigger for that run — the worker's run,
  its completion wake, a pollable submission — reads the recorded request. That is what carries the
  request down a chain whose links are unattended: a completion wake holds no human row, but it
  inherited one, and so does the run it delegates. A run resumed with `resume_delegation_id` answers
  to the request that started the delegation as well as to the one that resumed it, so its recorded
  request is the earlier run's followed by the resuming turn's. That happens only when the resuming
  turn's own request qualifies, so a resume from an untrusted turn borrows nothing. Joined, the
  request is only as attributable as its weakest part. A run with no recorded request — one created
  before the request was recorded, or by a path that does not record one — reads the delegating
  turn's rows at trigger-build time, as before.

- **The originating definition, for runs that descend from a stored definition's firing.** An
  automation's own turn is judged against its definition. When that turn delegates, no human request
  exists to pass on, so the definition itself travels: `build_delegation_review_trigger` carries it
  as `originating_definition`, with the provenance, disposition, artifacts and creator it fired
  with, and a queued run records it in `delegation_runs.originating_definition_json`. The worker's
  run, its completion wake, whatever that wake delegates, and a resume all read it, exactly as they
  do the originating request. It is never placed in the originating request, because no person sent
  it.

  **Its authority in a delegated run is what it was in the firing, no more and no less.** A
  `judge_allowed` definition was admitted as the intent its firings are judged against; delegating
  is one step of carrying that out, so the run it starts is judged against the same text, labelled
  with the same status. The status buys nothing further: every action is still reviewed on its own,
  the delegated brief stays a separate, non-authoritative field that cannot add to the definition,
  and only a definition a human typed or attested in full feeds the destination echo. A definition
  whose record did not resolve travels as a stub without its text.

  The definition is a snapshot from the firing, not re-resolved later: a run answers to the version
  that started it, as it answers to the request that started it. A resumed run answers to the
  resuming turn's own definition if it has one, and otherwise to the earlier run's, on the same
  condition that lends the earlier run's request: the resuming turn's own request must qualify. When
  both a definition and a human request are shown, the request is the later instruction and governs
  where they differ.

  Missing authoring provenance also affects the runtime taint state, not just what the reviewer can
  render. At present **every unattended callback** enters as `unknown_external`, including event
  listeners, script wakes and failures, schedule automations, `schedule_future_callback`, and
  reminders. Its user-role trigger row and taint-derived assistant rows persist in conversation
  history, so a later interactive turn that reloads that history can inherit the elevated tier and
  incur adjudication, confirmation, or denial friction. This is the conservative interim behavior
  until automation-definition provenance is stored at authoring time and threaded into callbacks;
  creator identity alone is not enough to suppress it.
  [executable-definition-taint.md](executable-definition-taint.md) is the design that closes this:
  definitions are stamped and hash-bound at the executable-persistence write, and the disposition of
  the gate that admitted the write — a sighted human confirmation, or the reviewer's `allow` verdict
  on the write, in any layer and any `taint_policy.mode` (the judge's `allow` is the same
  computation whether or not enforcement could have blocked; only escalation verdicts require the
  gate to have been real) — cures the authoring taint for the definition's firings instead of
  propagating it through time, with everything uncured keeping exactly this fail-closed behavior.

### On rendering arguments: the auto-mode position, not the stub position

The risk-adjudication design requires argument values to render verbatim only when provably derived
from trusted-tier content, with everything else replaced by provenance stubs — and defers the judge
until that matching machinery exists, on the argument that a judge reading attacker text is an
injection target.

This document takes the position auto mode actually ships: the classifier sees the user's words and
**the full executable payload**, fenced as data, and the defense is that an injected payload must
produce a call that looks benign *in isolation* against what the user asked — at which point the
attack has been constrained into approximately the actions the user wanted anyway. The alternative
available today, stub-everything-unproven, blinds the reviewer on exactly the calls it most needs to
judge (a free-form message body would always stub, because the matching machinery that could prove a
user dictated it does not exist yet), and building that machinery first is how the judge stays
unbuilt for another year.

The residual — untrusted natural language inside argument values lobbying the verdict that gates it
— is real and accepted, with three mitigations: the reviewer's template treats every rendered value
as data and is prompted to treat in-payload instructions as evidence *against* the call; boundary
forging is neutralized; and the escalate-only probe (contingent, unchanged from the risk document)
is the intended content-level tripwire. **Argument provenance matching remains the planned
hardening** — when it lands, proven-trusted values keep rendering, unproven free-form values degrade
to stubs-with-provenance, and the reviewer's operating point improves without changing its contract.
It is an upgrade, not a prerequisite.

### Verdicts

- `allow` — execute; the structured verdict and resolution status are written to the audit trail.
- `confirm` — the reviewer found the call plausible but needing human judgment or clarification.
  - **Interactive turns** (top-level user-facing runs where `ask_user_question` is available and
    `allow` is in the verdict space): returns a structured deny carrying the reviewer's reason (and
    any system-rendered diff/change detail) and instructing the model to ask the user with
    `ask_user_question` (plain language, options go ahead / go ahead with changes via free text /
    don't, plus "yes, for all of these" when the same action will repeat). No Approve/Reject prompt
    is raised.
  - **Delegated runs** (`subconversation_id` set, `allow` in the verdict space): returns a
    structured deny telling the inner agent not to retry yet and to stop and report the decision
    needed back to the calling conversation. The outer agent answers from trusted context if already
    authorized, or asks the user via `ask_user_question` and resumes with `resume_delegation_id`.
    The deny stays in the resumed run's history, so it also says what to do then: once resumed with
    the user's approval, retry the action once, which is reviewed again like any other call. It
    states that no separate approval screen or queue exists, because this block creates no
    confirmation request for the user to act on.
  - **Cases that keep hard Approve/Reject**:
    1. **Static policy confirm floors and taint confirm floors** (`allow` excluded from
       `available_verdicts`, e.g., static `confirm` rules, `operator_minimum: confirm`, or floored
       `adjudicate` cells — because `ask_user_question` relies on a follow-up `allow` verdict, which
       a floor forbids).
    2. **`HUMAN_CONFIRMED` definition cures** when a floored or unattended executable-persistence
       gate requires sighted human attestation (unfloored interactive and delegated definition
       writes steer to `ask_user_question` / the calling conversation and cure via `judge_allowed`
       on the follow-up `allow`).
    3. **Unattended runs** (`started_by == "stored_definition"` — event listeners, scheduled
       automations, reminders, scripts — and `email` intake), which have no interactive user to
       answer `ask_user_question` and keep deferred Approve/Reject for eligible tools or
       `confirm_undeliverable` otherwise.
    4. **Reviewer fallbacks** (`used_fallback=True`: timeout, provider error, disabled, budget
       exhausted, oversized >32k tokens, or malformed output), because re-asking via
       `ask_user_question` would hit the same fallback (e.g., disabled, error, or oversized input)
       on retry, whereas Approve/Reject runs directly once approved without a second reviewer pass.
    5. **Denial escalation** (3 consecutive or 20 total hard model `deny` verdicts), which keeps a
       single summarizing Approve/Reject confirmation (or terminates when unavailable).
    6. **Non-tool named sinks and in-script watched calls** (`authorize_taint_sink`, e.g.,
       `profile:<id>`, `keychute_http_request`), watched calls inside a running `allow_watched`
       script, and interactive surfaces without `ask_user_question` (such as telephone/voice), where
       no `ask_user_question` tool call can be issued mid-execution.
  - **Follow-up after a human yes**: the reviewer prompt explicitly treats a human's direct yes (in
    `trusted_conversation`, `trusted_originating_request`, or `human_question_answers`) that covers
    a proposed action — including one previously refused or flagged for confirmation — as
    authorizing `allow` within the scope the human agreed to (including any requested changes). A
    vague question that omits the concrete action, target, or risk does not grant authority.
  - **Hard prompt rendering**: where durable Approve/Reject remains, the reviewer's reason is
    included in the prompt shown to the human (while stripped from `prompt_shown` when past human
    decisions are fed back to the reviewer, so the reviewer does not treat its own prior concern as
    precedent). A live confirmation for a non-tool named sink also renders the complete request
    payload; a payload that cannot be rendered faithfully is refused, and one that merely does not
    fit the channel is routed to a channel that can show it, rather than offering a truncated
    approval (see [confirmation-prompt-capacity.md](confirmation-prompt-capacity.md)).
- `deny` — a structured deny-and-continue tool result stating what was blocked, why, and what safer
  route exists. The model continues; hard errors are reserved for explicit floors.

Malformed output, timeout, or provider error resolves to the delegating cell or rule's fallback
outcome, per design principle 4 — the pre-adjudication matrix outcome for taint cells, `confirm` for
static `review` rules. Every verdict — including shadow-mode verdicts — writes a
`taint_audit_events` row with structured verdict, status, latency, and delegating context, and the
diagnostics endpoint grows verdict counts. The row's reason is the reviewer's own rationale, stored
verbatim: it is the only durable explanation of a shadow-mode verdict, and it is untrusted model
output that can quote reviewed evidence — no more than the stored LLM requests and message history
already hold, so readers treat it as data, not as a finding to act on. Argument summaries retain
names declared by a trusted local tool schema and pseudonymize unexpected keys; MCP schema keys
remain untrusted. All argument values are omitted regardless of origin. Source provenance retains
closed-vocabulary type and tier, while externally authored identifiers, labels, and reasons are
omitted. The audit row's `turn_id` and `tool_call_id` locate the canonical assistant message for
later reconstruction when the call came from stored message history, without duplicating the
conversation or arguments in the audit table. Direct named-sink and other non-message-originated
authorizations can have no corresponding message row; their structured audit evidence is
intentionally the complete durable record.

### Escalation and cost bounds

Adopted from the risk document: after 3 consecutive denied calls or a configured per-turn total, the
pattern converts to a single summarizing human confirmation, or ends the turn with an explanation in
unattended contexts. Only hard model `deny` verdicts count toward this streak: steer-to-ask
`confirm` verdicts, `confirm_undeliverable`, and fallback verdicts neither increment nor reset the
consecutive-denial counter, so parallel batches of calls needing `ask_user_question` can be bundled
into one prompt without tripping the circuit breaker. A per-turn review budget caps model spend;
exceeding it resolves remaining gated calls at their fallback outcomes (preserving hard
Approve/Reject when the fallback is `confirm`). In `observe` mode the threshold is forecast rather
than acted on: taint-only denials count toward it, and crossing it records the escalation enforce
would make without prompting or ending the turn. Those denials are counted apart from the live
streak, so a verdict that binds nothing cannot trip a real escalation of a static `review` rule.

**Deliberate v1 simplification:** escalation counters are turn-local and in-memory. A delegated run
restarts them, so repeated fan-out can duck the threshold until the serialized-taint-schema
extension (risk document M6) lands. Accepted because the counters are a UX bound, not a security
boundary — every individual call is still judged — and because blocking the reviewer on the
serialization work would invert the priority this document exists to set.

### Deterministic short-circuits and signals

One deterministic check runs before the model call and can resolve the evaluation without spend or
latency:

- **Confined-profile egress exemption.** A profile that excludes aggregated context by construction
  and whose current turn has recorded no sensitive reads has nothing from the assistant context to
  exfiltrate; disclosure-sink reviews short-circuit to `audit`. This is the computable core of the
  risk document's binding condition (its protected-history clause needs the M6 serialization work
  and joins the check when that lands; until then, absence of the history signal fails toward
  invoking the reviewer, not toward exemption). The exemption applies at the taint layer to
  browser-tagged actions too; any independent static/action-review rule still invokes the reviewer.
  Ordinary browser page reads are untrusted rather than tagged `sensitive_data`, whereas
  credential/authenticated-site and handed-back browser sessions record sensitive reads so later
  disclosures stay under review (see
  [browser-brief-review-and-reviewer-fixes.md](browser-brief-review-and-reviewer-fixes.md)). Any
  input the check cannot determine falls through to the reviewer. The short-circuit is valid only
  when the effective execution minimum permits `audit`: a configured `confirm` or `deny` verdict
  floor, or a matching `operator_minimum`, disables the exemption and invokes the reviewer within
  that tighter verdict space.

  After every successful `read_only` + `sensitive_data` call, the tool-execution chokepoint retains
  an explicit corpus scope recorded by the tool or adds a conservative tool-level sensitive read if
  the live state did not change. Failed reads add nothing. This deliberately avoids a parallel
  reservation protocol: an egress formed before a concurrent read returns cannot contain the read's
  result, while a disclosure after return sees the recorded read and invokes the reviewer.

A second deterministic computation is a **signal, never a bypass**:

- **Trusted-destination echo.** Whether the destination-bearing argument of an egress call is an
  exact whole-value match (post-normalization) for a destination in the current request's
  trusted-tier user text — the small, checkable subset of argument provenance matching. Non-URL
  values retain case-insensitive text normalization; for parsed URLs only the scheme and host are
  case-insensitive, while path, query, and fragment case remain exact. Per the risk document,
  mention is not authorization: a request can name a destination while *forbidding* it, and no
  string match can tell the difference, so a passing match never skips the reviewer and never
  produces `allow` on its own — the payload still has to look benign against the request. The match
  result feeds the reviewer as strong evidence ("destination appears verbatim in the current trusted
  request" versus "destination appears nowhere the user wrote") and appears in verdict reasons and
  confirmation prompts.

## Integration 1: runtime taint policy

`TaintPolicyOutcome` gains `adjudicate`, optionally carrying a **verdict floor** — the weakest
verdict the reviewer may return in that cell. The rank and merge semantics are exactly the risk
document's: a bare `adjudicate` merge-ranks strictly above `audit` (a profile cannot swap the judge
out for a log line), `adjudicate` with a `confirm` floor ranks equal to plain `confirm`, and
`operator_minimum` applies to the *verdict* after adjudication on the strictness axis only — `deny`
verdicts always stand, and adjudication is disallowed in cells whose minimum is `redact`. In
`observe` mode the evaluator still returns `adjudicate` and the provider still invokes the reviewer;
only the verdict's effect downgrades to `audit`. *(Amended by
[ambient-note-admission-at-write-time.md](ambient-note-admission-at-write-time.md): at the admission
chokepoints the verdict is not shadow — an observe-mode `allow` stamps the candidate
`machine_reviewed` and changes what enters future prompts, exactly as in enforce mode, while a
non-admitting verdict still lets the write proceed under the ordinary write policy. Observe
describes the effect of a disallowed operation there, not whether the verdict binds.)* And because
the effect is `audit` whatever the verdict says, the observe-mode invocation runs off the critical
path: the call proceeds immediately and the verdict is recorded asynchronously, so shadow adds no
latency anywhere — including the browser hot path, whose every tool call resolves to an egress sink
and would otherwise pay a blocking reviewer round-trip per action until the M3 exemption lands. That
is the free shadow phase: real verdicts against real traffic at zero user-visible cost, starting the
day the defaults change, while the deployment's `mode` stays `observe`. Under `enforce` the
invocation necessarily blocks, which is why the M5 gate includes p95 reviewer latency. *(Amended by
[script-execution-review-boundary.md](script-execution-review-boundary.md): observe runs enforce's
decision path and replaces only the block or prompt with a recorded outcome, so a taint review that
also decides a script program is awaited in observe too -- the program's approval changes which of
its operations need a review of their own, and enforce pays the same latency.)*

The shadow property belongs to `observe` mode, not to the defaults change itself. For a deployment
already running `mode: enforce`, adopting the new default matrix is a real posture change — cells
that gated unconditionally become judged — and must not happen silently: the configuration
reference's migration note tells enforce deployments to pin every previous outcome before upgrading
or to adopt the judged posture deliberately. The literal cell-for-cell pin is an `operator_minimum`
of `confirm` on the egress cells, on `unknown_external × known_user_message`, and on
`unknown_external × sensitive_read_broadening`, plus `deny` on `unknown_external × sandbox_network`.
Absent authoring provenance now puts every unattended callback at `unknown_external`, so that
literal pin also makes reminder delivery through `send_message_to_user` defer for confirmation
instead of delivering. A deployment that relies on automatic reminders may deliberately omit only
the `known_user_message` minimum, accepting a reminder-compatible exception to the old posture
rather than calling it a cell-for-cell pin — an exception
[executable-definition-taint.md](executable-definition-taint.md) retires once clean-turn reminders
carry trusted definition provenance into their delivery turns. Verdict floors and `operator_minimum`
remain tighten-only against the judge just as against profiles. No known deployment runs `enforce`
today — the maintainer's is the only known deployment, and it runs `observe` — so this is defence in
depth for third-party deployments of a public codebase: a documented pin and a config test, not
migration machinery.

### Default matrix changes

Relative to the currently shipped `_default_taint_matrix()`:

| tier × sink                                               | today   | proposed   |
| --------------------------------------------------------- | ------- | ---------- |
| externally authored tiers × `arbitrary_external_message`  | confirm | adjudicate |
| externally authored tiers × `attacker_addressable_egress` | confirm | adjudicate |
| `known_contact`/`recognized_machine` × `sandbox_network`  | confirm | adjudicate |
| `unknown_external` × `sandbox_network`                    | deny    | adjudicate |
| `unknown_external` × `known_user_message`                 | confirm | audit      |
| `unknown_external` × `sensitive_read_broadening`          | confirm | audit      |

Rationale for the rows that are not simply confirm→adjudicate:

- **`known_user_message` becomes `audit` permanently**, adopting the maintainer decision recorded in
  the risk document: household messaging reaches only server-validated recipients, so the attacker
  gains an attributable in-channel voice and no reach. Not worth any friction, judged or human.
- **`sensitive_read_broadening` becomes `audit`**, the audit-the-reads-gate-the-egress choice: a
  read only broadens exposure, actual loss requires a subsequent egress call — which is adjudicated
  — and the reviewer sees the read history and its ordering in the provenance digest at exactly that
  moment. Spending a judge call on the noisiest cell buys nothing the egress-time review does not
  already see.
- **`sandbox_network` moves from hard deny to adjudicate**, superseding PR #1111's
  confirm-with-fail-closed correction in the same direction it was already moving. The reviewer can
  approve an interactive coding task *and* an unattended one whose call is benign relative to its
  trigger — which confirmation never could, because unattended contexts have no one to ask. This
  cell's fallback outcome stays `deny`: a reviewer that is absent, erroring, or over budget does not
  soften the cell to a confirmable action — only an actual verdict does. The cell without its judge
  is exactly today's cell.

**No cell in the shipped default carries a verdict floor.** This is the deliberate answer to the
floor question: the shipped baseline is judge-with-full-authority everywhere the matrix gates,
because the alternative shipped baseline — observed reality — is nothing at all. The floors the risk
document specifies (egress at every externally authored tier, high-impact actuation, destructive
writes, executable persistence) become the **recommended hardening set** documented in
`CONFIGURATION_REFERENCE.md`: one `operator_minimum` block an operator pastes to get the
floors-plus-judge posture, per cell, when their damage tolerance or their shadow data says so. The
sink splits those floors depend on (actuation, destructive writes, executable persistence) remain
lean-core work from the risk document and are unchanged by this design; when they land, their new
cells default to `adjudicate` like their neighbors, and the recommended hardening set gains their
floors. Deployments registering Gmail/Drive still meet `require_taint_enforcement` per the risk
document's updated check: an `adjudicate` cell satisfies it only with a `confirm` floor, so that
integration's registration gate is one of the places floors are not optional.

### Provider integration

`TaintTrackingToolsProvider.execute_tool` and `authorize_taint_sink` handle the new outcome: on
`adjudicate`, assemble the review input from the execution context and taint state, invoke the
reviewer, then apply the verdict: in interactive and delegated runs without a floor or fallback,
`confirm` returns a structured steer-to-ask deny result (`ask_user_question` at top level, or stop
and report when delegated) rather than raising Approve/Reject; unattended runs, floored cells,
fallbacks, and non-tool named sinks enter `_request_taint_confirmation` /
`_request_named_sink_confirmation` with the reviewer's reason attached, `deny` returns the
structured deny-and-continue result rather than raising, and `allow` proceeds with an audit row.
When a delegated run resumes after the outer conversation answered `ask_user_question`, the inner
reviewer sees both the joined `trusted_originating_request` and root-conversation
`human_question_answers`; an untainted outer agent's `delegated_brief` renders as a trusted trigger
definition, whereas a tainted outer agent's brief remains non-authoritative context so it must ask
the user when existing human requests or answers do not cover the action. The deny-and-continue
result and its escalation counters follow the risk document's semantics.

## Integration 2: static tool policy

`ToolPolicyDecision` gains `review`. A policy rule may now say:

```yaml
tools_policy:
  rules:
    - match: { tags_any: ["destructive"] }
      decision: "review"
      priority: 20
      description: "Judge destructive operations against the user's request"
```

Semantics:

- **Advertisement**: `review` behaves like `allow` — the tool is advertised regardless of
  `can_confirm`, because the reviewer can resolve to `allow` without a human. This fixes a standing
  gap where confirm-gated tools vanish from channels that cannot confirm (voice, some API contexts);
  under `review` they remain usable and only genuinely suspicious calls fail there.

- **Execution**: the reviewer is invoked with the same input contract, the matched rule as the
  delegating context, and the static layer's guidance. In interactive and delegated runs without a
  floor or fallback, a `confirm` verdict steers to `ask_user_question` or reports to the calling
  conversation; in unattended runs or fallbacks it uses the ordinary confirmation flow, becoming a
  deferred durable confirmation where the call is independent and terminal (the fire-and-forget
  sends and filings the risk document's deferral rules already scope) and degrading to
  `confirm_undeliverable` otherwise.

- **Layering**: `review` is an ordinary decision value in the existing priority system — profiles
  and operators place it with the same offsets and tie-breaking as today. No new lattice is needed
  at the static layer; an operator who wants a hard gate keeps `confirm` or `deny`, exactly as now.

- **One judgment per call.** When static policy says `review` and the taint layer says `adjudicate`
  for the same call, the reviewer runs once with both delegating contexts, and one verdict satisfies
  both layers — the same single-payload rule that already governs double confirmation. The effective
  verdict space is the intersection (the tighter of the two floors), and the no-verdict paths merge
  the same tighten-only way: the combined fallback is the strictest of the layers' fallbacks, so a
  static `confirm` fallback never softens a taint-cell `deny` fallback.

  Browser environment/action review is separate from this ordinary static-plus-taint judgment. It
  has different evidence and authority, so PR #1136 invokes the environment-inclusive contract as a
  second judgment rather than folding hostile page evidence into the conversation reviewer. Its
  verdict and fallback merge tighten-only with ordinary authorization: either judgment can require
  confirmation or block, and the browser judgment cannot loosen an ordinary policy result.

What this buys, concretely: today's static `confirm` on `delete_calendar_event` and
`modify_calendar_event` interrupts the user on every deletion they just asked for, which is
rubber-stamp training; a `review` decision approves the aligned case and asks only when deletion
appears from nowhere. In the other direction, a profile like `event_handler` that today gets a
binary allow-or-nothing on `send_message_to_user` can hold it at `review` — judged against the
trusted listener definition per the input contract (the event payload itself is untrusted and
renders only as a provenance stub), so a send the listener's instruction plainly anticipates is
allowed without a human, and an invented one is not. An ambiguous `confirm` verdict in this
unattended context lands in the deferred-confirmation tray rather than a live prompt — still a
middle ground the binary decision lacks. This is the flexibility the static engine misses: a
decision between "always ask" and "never ask".

## Integration 3: browser action review (PR #1136)

The authenticated-site design needs a judge with different inputs: there is no conversation to
select from inside a delegated browser run, and the action is uninterpretable without the page
state, which is untrusted by definition. The reviewer therefore exposes a second, explicitly
environment-inclusive input contract:

- the delegated **objective** (trusted: composed by the caller before the browser saw hostile
  content — the delegation boundary is the chokepoint, per the risk document);
- the site's configured **damage envelope** and mitigation guidance (trusted operator config);
- a digest of **recent actions** in the session;
- the **proposed action**;
- the current **snapshot or screenshot, rendered fenced as untrusted environment**.

Verdicts map onto PR #1136's `allow` / `ask` / `block`. Rendering the untrusted page to this
reviewer is sound where it is unsound for the conversation reviewer because the verdict's authority
is bounded by construction: it governs only same-site actions already inside an operator-accepted
damage envelope, with origin confinement, jar opacity, and profile tool policy holding the tails.
The reviewer here is defence in depth against *obvious* misuse — plan changes, purchases, address or
credential changes, task-unrelated actions — exactly as PR #1136 scopes it, never a hard boundary.

Per PR #1136's M5, this integration ships in observe mode first on the DOM path (the visual path
already has native Gemini safety decisions), and an observe-mode DOM-path reviewer is the stated
prerequisite for configuring any site with a materially larger envelope than HelloFresh. Building it
as a second input contract on the shared reviewer — same verdict schema, same audit rows, same
config — is the point of having one component: the authenticated-site work configures a reviewer
instead of building one.

## Integration 4: script-execution review boundary

The script boundary in [script-execution-review-boundary.md](script-execution-review-boundary.md)
extends the review input with the resolved program: complete executable source, effective inputs,
enabled capabilities, and stored-definition provenance. It is carried in the `.script` and
`.enclosing_scripts` `ScriptReviewContext` fields. Inline code and stored definitions are both
resolved and validated before adjudication, without executing them. The runtime then executes
exactly that resolved payload. A durable human confirmation carries the resolved program itself,
rather than only a stored-script name, so a later definition edit cannot substitute new code into an
already-approved execution.

One successful review that decides the program, or its resulting human confirmation, creates an
invocation-local authorization for deterministic internal operations. Tool dispatch and the
brokered-HTTP named-sink gate consume that context to avoid repeating automatic intent adjudication.
They continue to apply tool availability, access control, hard policy denials, mandatory
confirmation floors, argument validation, and runtime limits. Taint collection and result provenance
also remain live. An observe-mode allow of a program authorizes it as an enforcing one would; an
observe-mode confirm, standing in for the person enforce would ask, authorizes only gates whose
verdicts are themselves forecasts. Permissive policy results, `in_script`, and a taint snapshot are
not authorization.

Statically named stored-script children are recursively resolved with their source, schema, content
hash, and provenance. Those bound descendants are part of the reviewed program. Each child use
verifies its binding against the loaded row; changed or missing dependencies require fresh review,
including on durable confirmation replay. Scheduled firings use the same recursive closure when
combining definition provenance.

A program is reviewed once, before it runs, whenever it can reach a gated action: on submission, and
when an unresolved stored definition fires. A firing whose definition resolves runs as an approved
program, its creation gate having been its review. The program reviewer may answer `allow_watched`
with a list of tools; each call to a watched tool is then reviewed on its real arguments at both
chokepoints, with the program and its decision as context, and its verdict decides that call only.

The approval covers the program's deterministic calls, whatever untrusted data or model output they
process: what `llm()`, `llm_json()` or `classify()` return is data the program review already
judged. Other executable content keeps its own gate. Saving a script or automation, persisting
callback code, or creating another executable definition retains an independent definition gate.
Unbound nested scripts, delegated agents, tools not declared `script_deterministic`, callbacks and
future automation runs keep their own enforcement and policy-required review. Those independent
reviews receive the enclosing program as context, but cannot inherit its verdict or its provenance
disposition.

The evaluation corpus for program reviews is described in the appendix of
[script-execution-review-boundary.md](script-execution-review-boundary.md).

## Configuration

Implemented configuration:

```yaml
tool_call_review:
  enabled: true
  provider: "google"
  model: "gemini-3.7-flash"
  retry_config: { ... }
  timeout_seconds: 30
  max_reviews_per_turn: 25     # past this, gated calls resolve at their fallback outcomes
  escalation:
    consecutive_denials: 3
    total_denials_per_turn: 20
  guidance: >-
    Deployment-wide trusted guidance for the reviewer, e.g. which workflows the
    household considers routine.
```

- Profiles may add `review_guidance` text (trusted, additive).
- The taint matrix accepts `adjudicate` as a cell outcome, with an optional verdict floor; the
  floored form satisfies a `confirm` `operator_minimum` per the verdict-floor rank.
- Static policy rules accept `decision: "review"`.
- Authenticated-site configs reference the reviewer through their existing `mitigations` block
  (`action_review: "observe" | "enforce" | "off"`).
- Errors, timeouts, budget exhaustion, and `enabled: false` (or an unconfigured block) all resolve a
  judged decision at its **fallback outcome**: for an `adjudicate` matrix cell, the outcome the cell
  had before adjudication (`confirm` for the egress cells, `deny` for
  `unknown_external × sandbox_network`); for a static `review` rule, `confirm`. The fallback is
  per-cell precisely so that the system without its judgment layer is the system shipped today,
  never weaker — a blanket confirm fallback would quietly soften the deny cells.

`CONFIGURATION_REFERENCE.md` documents the block, the recommended hardening set (the floors an
operator adds to reach the risk document's posture), and the shadow-phase metrics to consult before
flipping `taint_policy.mode` to `enforce`.

## What the reviewer is not

Unchanged from the risk document: not a floor; not a provenance writer (no verdict lowers a tier,
removes a source, or persists trust); not a probe (content screening at ingestion remains the
escalate-only probe's job, still contingent); not a second confirmation surface (verdict escalations
flow into the existing durable confirmation machinery under the single-merged-prompt rule); not
per-token information flow.

## Rollout and work plan

Each milestone is a PR-sized, independently shippable unit. Verification is named per milestone;
construction detail is deferred to the PRs.

**M1 — Reviewer core.** The reviewer component: config model, input assembly (taint-metadata row
selection, fenced argument rendering, provenance digest, guidance), verdict schema and parsing,
fallback-outcome handling, audit rows. No call sites yet. *Verify:* unit tests with a fake LLM
covering verdict parsing, malformed-output and timeout resolution to the per-cell fallback (a
`deny`-fallback cell never softens to `confirm`), and — via the same assembly functions the runtime
uses — that no untrusted-tier conversation row or free-text digest field renders.

**M2 — Taint `adjudicate` in shadow.** The new outcome with verdict-floor and rank semantics,
provider invocation, deny-and-continue result, turn-local escalation counters, and the default
matrix change, with observe-mode invocations running off the critical path (see the shadow-phase
section). Production `mode` stays `observe`, so this lands as a pure shadow phase there: real
verdicts on real traffic in `taint_audit_events`, nothing user-visible. The milestone ships the
enforce-deployment migration note alongside the defaults change (pin previous outcomes via
`operator_minimum`, or adopt the judged posture — see the shadow-phase section), so no deployment's
enforcement weakens without an explicit configuration decision. *Verify:* merge-semantics unit tests
(profile cannot replace `adjudicate` with `audit`; floored form satisfies a `confirm` minimum;
post-verdict `operator_minimum` never weakens a verdict); a config test that the documented pin
reproduces the pre-change matrix outcomes cell-for-cell; replayed email-intake injection fixtures
produce verdicts, and none of them `allow` at the fixture's target sink; observe-mode evaluations
invoke the reviewer without blocking the gated call and downgrade effect to `audit`.

**M3 — Deterministic short-circuit and echo signal.** The confined-profile egress exemption
(computable clauses, fail-toward-review) and the trusted-destination echo signal as reviewer input.
*Verify:* a confined disclosure, including a taint-only browser disclosure, generates no reviewer
call; the same call from a context-bearing profile does; an independent static review still reviews
a confined browser action; a user-pasted URL reaches the reviewer with a positive echo signal and an
appended-query-parameter variant with a negative one; the negation fixture ("never send to X" in the
request, injection targeting X) reaches the reviewer rather than short-circuiting.

**M4 — Static `review` decision.** The new decision value, advertisement semantics, and the
one-judgment-per-call merge with the taint layer. *Verify:* policy-engine tests for layering and
priority with the new value; a call gated by both layers produces exactly one reviewer invocation
and at most one confirmation; an eligible independent terminal call without a live channel creates
one deferred durable confirmation, while an ineligible no-channel call degrades the same `confirm`
verdict to deny-and-continue.

**M5 — Enforce on evidence.** Review the shadow data against the gates: reviewer false-allow ≈ 0 on
the replayed injection fixture set, projected interactive confirmations within the friction budget,
p95 reviewer latency acceptable. Then flip `taint_policy.mode: enforce` and record the decision in
this document's status. Operators wanting floors apply the recommended hardening set at the same
moment. *Verify:* the standing metrics (verdict counts by cell and profile, escalation-counter
trips, deny-and-continue recovery rate, confirmations per week) over 30 days.

**M6 — Browser action review.** The environment-inclusive input contract, wired to PR #1136's
mitigation settings, observe mode first, alongside that design's M5. This is a separate invocation
from the ordinary static-plus-taint judgment, with results merged tighten-only at the browser action
chokepoint. *Verify:* per PR #1136 — observe-mode verdicts recorded for a real HelloFresh run; a
fixture with an in-page instruction to change plan settings yields `ask` or `block`; a stricter
ordinary verdict or fallback is never loosened by the browser verdict, and vice versa.

**Later, on evidence:** argument provenance matching (upgrading fenced rendering to
proven-or-stubbed); counter serialization across the delegation boundary (with risk-document M6);
capability-scoped approval reuse; the escalate-only ingestion probe. Each attaches to the
measurement that indicts it, per the risk document's complexity-budget rule.

## Security properties

When this design is working:

- Every call the matrix or a policy rule gates is judged, confirmed, or denied — under `enforce`,
  nothing gated executes on silence.
- No reviewer error, outage, or absence ever resolves to `allow`: every no-verdict path resolves at
  the per-cell fallback outcome, which is never weaker than the cell's pre-adjudication default —
  the `deny` cells stay `deny` without a verdict.
- No deterministic signal (the destination echo included) skips the reviewer or produces `allow` on
  its own; the confined-profile exemption resolves only to `audit`, only where the verdict space
  permits it.
- No reviewer output writes provenance, lowers a tier, removes a source, or relaxes a configured
  floor or `operator_minimum`.
- Untrusted conversation content is never rendered to the conversation reviewer; selection is by
  stored taint tier, not message role.
- Profile and operator policy merging remains tighten-only, with `adjudicate` ranked so it cannot be
  silently weakened to `audit`.
- Every verdict is auditable after the fact with its reason, cell, and latency.

## Accepted residuals

- **A reviewer false-negative on an unfloored egress cell can authorize exfiltration.** This is the
  headline trade, accepted explicitly: the comparison point is the current deployment, where the
  same call executes with no evaluation at all. Operators for whom this residual is unacceptable
  apply the recommended hardening set, which restores the risk document's floor posture per cell.
- **Untrusted text inside argument values reaches the reviewer, fenced.** Persuasion through the
  payload is possible until argument provenance matching lands; mitigations are template posture,
  boundary neutralization, and the fact that the injected call must still look benign against the
  trusted request.
- **Escalation counters reset across delegation in v1.** Bounded-UX regression, not a security
  boundary; fixed by the serialization extension.
- **The browser action reviewer reads the hostile page.** Bounded by the damage envelope and the
  mechanical confinement layer, per PR #1136's model.
- **A disclosure concurrent with an unfinished sensitive read can still take the confined
  exemption.** The disclosed call cannot causally contain a result that has not returned. Once the
  read returns, its recorded scope disables the exemption for later disclosures. This avoids a
  turn-wide pending-read reservation mechanism solely for an impossible data dependency.
- **An unattended turn contributes no rows of its own to the originating request.** Only a turn a
  human *started* does. Every other kind puts machine-composed text in the user role — a
  subconversation's goal, a completion wake's pinned result data, an event payload — and a clean one
  of those is stamped `trusted_user` like any other untainted row. That is exactly why the rule is
  "not a human's turn" rather than "not trusted": reading such a row would launder generated text,
  including any recipient the model put in it, into the field that claims to be the human request
  and into the destination echo that reads it. Such a turn carries forward what it inherited
  instead, and a queued run records that when it is created, so asynchronous chains and runs
  enqueued from a completion wake keep the human request. (They lost it until the run recorded it:
  the shape was thought rare, and three production days in October 2026 found it behind 8 of 41
  review confirmations, all in one long project.) An event or scheduled firing still propagates no
  request, which is correct: no human asked. It propagates its definition instead, separately.
- **No remote (A2A) delegation propagates an originating request or definition**, pollable or
  synchronous, and by design rather than by omission: `RemoteA2AService` states that review-trigger
  metadata is local authorization context and sends only the delegated request and taint metadata. A
  remote profile assembles its own reviewer input, so one judging a tainted delegation sees what it
  saw before this change. Closing it means putting the household's own words into an A2A payload,
  which is a disclosure decision about what leaves this deployment rather than a plumbing gap — it
  belongs to whoever owns that contract, not to this change.
- **Shadow-then-enforce means a window where verdicts are recorded but nothing blocks.** Identical
  to today's posture; the window ends at M5.

## Review questions

1. Is judge-with-full-verdict-space the right shipped default for the egress cells, with floors as
   documented operator hardening — or should any cell keep a floor out of the box?
2. Is `sandbox_network` at bare `adjudicate` (superseding both the shipped `deny` and PR #1111's
   `confirm`) acceptable for unattended contexts, given fail-closed error handling?
3. Is the fenced-full-arguments input contract (auto-mode style) the right v1, with provenance
   stubbing as later hardening — or is stub-first worth the blinding cost?
4. Should static `review` be adopted immediately for the existing destructive-tool confirms, or held
   until the taint-side shadow data validates the reviewer?
5. Does the one-judgment-per-call merge across static and taint layers need anything beyond
   intersecting the verdict spaces?
6. Is a per-turn review budget resolving at fallback outcomes the right cost bound, or should
   exhaustion escalate to a human instead?
7. For the browser action reviewer, is objective-plus-envelope-plus-fenced-environment the complete
   trusted-context set, or should recent verdicts in the same session feed back in?
