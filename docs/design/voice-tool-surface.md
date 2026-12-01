# Voice tool surface

## Problem

A Gemini Live call is set up once, and the setup carries the system instruction and the full schema
of every declared tool. On 2026-12-01 that was about 98 KB: 49 declared tools (about 69 KB of
schemas, 55 KB of them built-in) and a 29 KB instruction, a third of which was the catalog of
delegation targets. The voice model is weaker than chat at finding what it has, and the date line at
the end of all this lost to a UTC clock the model had from elsewhere.

Calls mostly come from the car and use a narrow set of tools. Chat shares the profile's on-demand
lists, so trimming those would change chat too.

## Approach

Voice gets its own narrowing on top of the profile, configured under `gemini_live_config.tools`:

- **Declared:** what a hands-free call reaches for often enough that a miss would be noticed. That
  is notes, calendar, reminders, messages, weather, home status, web search, delegation and the core
  Maps tools (directions, place search, distance, place details). When in doubt a tool stays
  declared, because the voice model is weak at discovery and the cost is paid once per call.
- **Reached through `search_tools`** (`on_demand_tools`): everything else the profile allows. This
  widens the profile's on-demand set for Live sessions only, so chat is unchanged. Self-describing
  utilities are found by their name in the catalog. A domain the model has to recognise gets a skill
  whose description says when to reach for it: the "Email and Drive" skill covers Gmail and Drive.
- **Not offered** (`excluded_tools`): tools with no use inside a call. The thread tools are a chat
  screen concept, and memory curation runs after a conversation.
- **One delegation target** (`delegation_targets`): no delegation in the 60 days to 2026-12-01
  started in a call. A call hands off to `default_assistant`, which gets a whole chat turn and
  sub-delegates from there. The narrowing applies to the catalog and is enforced by
  `delegate_to_service`, so it is a restriction rather than a hint.

About 32 KB of built-in schemas and 5 MCP tools leave the setup, and the delegation catalog shrinks
from 10 KB to a line.

## Deliberate simplifications

- **The skills list stays whole in voice.** A few skills are irrelevant in the car, but the list is
  the discovery mechanism the approach leans on, and excluding skills per interface would be new
  machinery for about 1 KB.
- **The Email and Drive skill does not activate tools.** `activate_tools` reveals only a profile's
  chat on-demand tools, and Gmail and Drive are declared in chat. In a call the skill names the
  tools and the model looks them up with `search_tools`. Moving them on demand in chat too is a
  separate decision.
- **Names a profile lacks are ignored.** One voice list serves every profile a call can use, so a
  name missing from one profile is expected, not an error.

## Verification

- Each call's setup logs its declared tool count, declaration bytes and instruction bytes, and the
  `voice_sessions` row keeps the instruction itself.
- Spoken checks in the car: directions, "what's on today", "remember X", "message Teija", "check my
  email for the school newsletter", the weather, and a web question. Each should succeed without an
  "I can't do that". The email request matters most, because it now depends on finding the skill.
