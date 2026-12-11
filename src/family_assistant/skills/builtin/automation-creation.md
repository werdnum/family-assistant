---
name: Automation Creation
description: Procedure for building event-based and schedule-based automations that work on the first try — validate the trigger against real data, test the action, then create. Activates the automation management and testing tools.
activate_tools:
  - create_automation
  - update_automation
  - enable_automation
  - disable_automation
  - delete_automation
  - list_automations
  - get_automation
  - get_automation_stats
  - test_event_listener
  - list_mcp_events
  - query_recent_events
  - execute_script
  - test_script_with_simulated_tools
---

# Automation Creation

Load this skill whenever the user wants something to happen automatically — on a schedule, or when
an event occurs — and whenever they want to inspect, change, or remove an automation they already
have. Loading it activates the automation management tools plus the tools for testing a trigger or
action before you commit to it.

## What the woken turn will actually be able to do

Work this out before you choose the action type — the answer differs between schedule and event
automations, and getting it wrong produces an automation that fires on time and then can't do the
job.

**Create automations yourself.** Do not delegate automation creation to another profile. An
automation records the profile that created it, and for a scheduled `wake_llm` that stamp decides
what the woken turn can reach — an automation created inside a narrow specialist wakes with that
specialist's narrow tool set.

**Scheduled wakes run under the creating profile.** Created here, they wake as the main assistant,
with the full tool set and the ability to delegate. So a weekly check that involves browsing a
website works: say so in the wake context, and the woken turn delegates to the browser profile
itself. Whatever it will need, it needs at wake time, not now.

**Event wakes run under `event_handler` by default,** whoever created them — an untrusted triggering
event is read by the woken turn, so it is deliberately confined. It can read notes, search the
calendar and documents, query recent events, publish MQTT, and message the user. It cannot browse,
delegate, run scripts, or touch the calendar and automations. **Exception:** event sources or MCP
servers the operator has declared `trusted_events: true` (such as Home Assistant or Tuit when so
configured) wake under the creating profile instead, with its full tool set.

**An event script's `wake_llm()` follows the same rule.** The script itself runs under the creating
profile, which is safe on its own: a script is deterministic, so an attacker who controls the event
can influence the arguments but not which tools get called. When the script calls `wake_llm()`, an
untrusted event source wakes `event_handler` while a `trusted_events` source wakes the creating
profile.

So when an event response on an untrusted source needs more than `event_handler` can do, have the
script do the work deterministically and leave the outcome in data — a note the user (or a later
scheduled automation) picks up. If it genuinely needs judgement over untrusted event content, that
judgement belongs in `event_handler`, within the tools listed above.

One more thing worth knowing: an automation owned by a different profile cannot be updated from
here. `update_automation` fails with an ownership error naming the owning profile. Recreate it here
instead.

## Procedure

The goal is an automation that works without manual intervention. Validate assumptions with tools
rather than guessing; the cost of a wrong entity ID or a mistaken event shape is a silent weekly
failure that nobody notices for a month.

### 1. Understand the request, and look at what exists

Parse what should happen, and when. Then call `list_automations` to see whether something similar
already exists — an existing automation that already fires correctly is the best available template,
and `get_automation_stats` tells you whether it actually runs. Ask the user if the request is
ambiguous.

### 2. Work out the trigger

**Schedule automations** need an RRULE and a timezone. Times in an RRULE are interpreted in the
user's configured timezone, not UTC — `BYHOUR=9` means 9am local, and DST is handled for you. The
Scheduling skill covers RRULE patterns in detail.

**Event automations** need an event source and a filter. Never guess the shape of an event: call
`query_recent_events` and read a real one.

```
query_recent_events(source_id="home_assistant", hours=24, limit=10)
```

Simple equality conditions go in `match_conditions`, using exact field names with dot notation for
nested fields (`new_state.state`). Anything else — a genuine state transition, a numeric threshold,
a pattern across entities — needs a `condition_script`, a Python expression receiving `event` and
returning a boolean.

Then confirm the filter would actually have matched:

```
test_event_listener(
    source="home_assistant",
    match_conditions={"entity_id": "sensor.motion", "new_state.state": "on"},
    hours=24,
    limit=5,
)
```

A filter that matches nothing in recent history is the single most common way an automation ends up
silently dead. If it matches nothing, find out why before creating it.

For Home Assistant entity IDs and states, load the Home Assistant skill and check the entity
directly rather than trusting a name from the conversation.

**MCP server events** (event source `mcp`) come from connected MCP servers that announce changes,
such as the Tuit task tracker. Call `list_mcp_events` to see which servers offer which events, the
arguments each takes and the payload it delivers; only `pollable` events can be used. The
`event_filter` names what to watch, and creating the automation is what subscribes to it:

```
create_automation(
    name="Tuit handoffs",
    automation_type="event",
    trigger_config={
        "event_source": "mcp",
        "event_filter": {
            "server_id": "tuit",
            "event": "inbox.changed",
            "arguments.actor": "me",       # one arguments.<name> key per subscription argument
            "data.category": "handoff",    # any other key filters delivered events as usual
        },
    },
    action_type="wake_llm",
    action_config={"context": "Something was handed to the user in Tuit. Tell them what."},
)
```

The subscription runs with the user's own credential, starts from now (nothing that already happened
fires it), and stops when the automation is disabled or deleted. There is no history to test against
until the first events arrive; `query_recent_events(source_id="mcp")` shows them afterwards.

### 3. Choose the action type

Use `action_type="script"` when the response is fixed and deterministic — logging, a notification
with known content, data collection. Scripts run immediately, cost nothing per run, and behave
identically every time.

Use `action_type="wake_llm"` when the response needs judgement — when what to do depends on reading
the situation. For an event automation on an untrusted source, check the wake against what
`event_handler` can reach (see above) before choosing it; on a `trusted_events` source it wakes
under the creating profile.

A script can also call `wake_llm()` conditionally, which is often the best of both: cheap
deterministic filtering, waking only when something is actually worth the user's attention. In a
schedule automation or on a `trusted_events` event source the wake runs under the creating profile;
on an untrusted event source it runs under `event_handler` (see above).

Prefer a script where a script suffices.

A `wake_llm` wakes this conversation by default. When the user wants each run to stand on its own —
"start a new conversation every morning with the briefing" — set `conversation: "new"` in
`action_config` (or pass `new_conversation=True` to a script's `wake_llm()`), and each run opens a
fresh web conversation. Only do this when they ask for it: the reply then lands somewhere other than
where they are talking to you. It works only in the web app, not from Telegram, and the new
conversation has no history, so the context must be self-contained.

To keep each *thing* in its own thread instead of each *run* — "one thread per Tuit task" — add
`thread_key` with fields from the event, e.g. `"tuit:task:{data.task.id}"`; `thread_id` (e.g.
`"{data.task.external_keys.fa_thread_<user>}"`) continues a thread whose id was stored earlier, and
`thread_title` (e.g. `"{data.task.title}"`) names the thread. Scripts pass the same to
`wake_llm(..., new_conversation=True, thread_key=...)`. A wake landing in an existing thread sees
its history.

### 4. Test the action before you attach it

For scripts, test the code in isolation first: `test_script_with_simulated_tools` when you want tool
calls mocked, `execute_script` when running them for real is safe. Feed it the event structure you
confirmed in step 2, not an invented one. Check the edge cases that actually occur — a missing
field, a `None`, an `unavailable` state — and write defensively with `.get()` and explicit defaults.
The Scripting guide (`get_user_documentation_content` on `scripting.md`) has the full API.

For `wake_llm`, read your own context back as if you were the woken turn, which has none of this
conversation. Does it say what happened, and what to do about it? "Check the Bopple site for
Messina's dark chocolate cake and tell me if it's available" is actionable. "Check this" is not.

The woken turn can finish without messaging the user (`end_turn_quietly`) when nothing needs their
attention, so a `wake_llm` does not have to be filtered down to only the runs worth reporting. Say
in the context what the user wants to hear about — "tell me only if it's available" — and the woken
turn will stay quiet otherwise.

### 5. Create it, then tell the user how to see it

Call `create_automation` with the validated parameters. Then give the user the automation ID, a link
to it in the web interface (`/automations/event/<id>` or `/automations/schedule/<id>` under the
server URL in your context), what will trigger it, and how they'll know it worked.

## Managing existing automations

`list_automations` to find, `get_automation` for full configuration, `get_automation_stats` for run
history — the last-run timestamp is the fastest way to tell a broken automation from a quiet one.
`enable_automation` / `disable_automation` to pause without losing the definition, and
`delete_automation` to remove.

To stop a recurring automation, disable or delete the automation itself. Do not try to cancel its
individual queued instances.

## Common patterns

Zone entry — a real transition, not merely being home:

```python
old_state = event.get("old_state", {}).get("state", "")
new_state = event.get("new_state", {}).get("state", "")
return old_state != "home" and new_state == "home"
```

Threshold crossing — screen out non-numeric states first, then compare as a float so 25.9 counts:

```python
new = event.get("new_state", {}).get("state")
if new in (None, "unavailable", "unknown"):
    return False
return float(new) > 25
```

Pattern matching across entities:

```python
return event.get("entity_id", "").startswith("sensor.motion_") and (
    event.get("new_state", {}).get("state") == "on"
)
```

## Rate limits

Event automations have a daily execution limit (5 by default). Design conditions to filter noise at
the trigger rather than relying on the limit to do it.
