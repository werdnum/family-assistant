---
name: Skill Creation
description: How to create reusable skills (procedural instructions) using notes with YAML frontmatter.
---

# Skill Creation

Skills are special notes containing procedural instructions that the assistant can load on demand.
Unlike regular notes (which store facts), skills teach the assistant *how* to do something.

## Creating a Skill

Use the `add_or_update_note` tool with YAML frontmatter at the top of the content:

```
---
name: My Skill Name
description: One-line description shown in the skill catalog.
---

What the skill is for, what done looks like, and what the assistant needs to know to get there...
```

**Required frontmatter fields:**

- `name` — Display name for the skill catalog
- `description` — One-line summary (this is all the assistant sees until it loads the full skill)

**Optional frontmatter fields:**

- `visibility_labels` — List of profile labels that can access this skill (omit for universal
  access)
- `activate_tools` — On-demand tools the skill needs, available once it is loaded, with the most
  used first
- `activate_mcp_servers` — Whole MCP servers the skill needs

Neither grants anything a profile's tool policy does not already allow.

## How Skills Work

1. The assistant sees a **catalog** of available skills (name + description) in every conversation
2. When a skill is relevant, it loads the full content on demand via `get_note`
3. This keeps conversations lightweight while making specialized knowledge available

## What Makes a Good Skill

- **Know-how, not facts** — A skill says how to do something; use regular notes for facts.
- **Goals and reasons, not scripts** — Say what the task is for, what a good result looks like, and
  why each rule exists ("we shop on Saturdays, so the list is due Friday night"). The assistant
  handles cases the skill didn't foresee better when it knows the reason than when it follows a
  fixed sequence of steps. Number steps only where the order genuinely matters.
- **Plain emphasis** — Write rules in an ordinary voice. Capitals and "IMPORTANT"/"MUST" make the
  assistant apply a rule too rigidly, including where it doesn't fit; a stated reason works better.
- **Self-contained** — Include all the context the assistant needs, such as household specifics it
  could not look up
- **Descriptive name and description** — The assistant selects skills based on the catalog entry
  alone, so the name and description must clearly convey when the skill applies
- **Tool references** — Mention specific tool names and parameters so the assistant knows exactly
  what to call

## Example

```
---
name: Weekly Meal Planning
description: Guide for creating a weekly meal plan based on family preferences and calendar.
---

# Weekly Meal Planning

The goal is a week of dinners the family will actually cook, and one shopping list for it.

- Fit meals to the week: the calendar shows which evenings are busy, and those need something
  quick (30 minutes or less). Free evenings can take a longer recipe, and cooking extra there
  covers a busy night's lunch.
- Food preferences, dietary restrictions and past meal plans are in notes. Vary the proteins
  across the week so it doesn't repeat.
- The plan is done when the user has confirmed or adjusted it and the ingredients are in a
  shopping list note. If they have a usual shopping day, offer a reminder for it.
```

## Visibility Labels

Restrict a skill to specific processing profiles:

```
---
name: Data Analysis Workflow
description: Step-by-step guide for analyzing datasets with charts.
visibility_labels:
  - research
---
```

This skill would only appear in the catalog for sessions using the `research` profile.

## Built-in vs User Skills

- **Built-in skills** ship with the assistant (browser automation, camera, image tools, scheduling)
- **User skills** (DB-based) are created via `add_or_update_note` with frontmatter
- A user skill overrides a built-in one when its frontmatter `name` matches the built-in's name
  exactly. The note's title does not count: an ordinary note titled like a built-in skill (a memory
  note, say) does not replace it, and loading the skill by name still returns the built-in.
- An override replaces the built-in completely, including its `activate_tools` and
  `activate_mcp_servers`. Copy those lists from the built-in into the override, or the tools it
  relied on are not made available when the override is loaded.
