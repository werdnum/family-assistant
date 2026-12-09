# Troubleshooting

**What's here:** what to do when the assistant isn't doing what you expect, and how to report a
problem.

Topic-specific troubleshooting lives in each guide — [calendar.md](calendar.md),
[automations.md](automations.md), [smart-home.md](smart-home.md),
[research-and-browsing.md](research-and-browsing.md), [media.md](media.md),
[camera_integration.md](camera_integration.md), [data_visualization.md](data_visualization.md). This
page covers the general cases.

## The assistant isn't responding

1. Check your own connection.
2. Send a simple message ("hello") to test basic communication.
3. Give it a moment — complex requests, especially research and browsing, take time.
4. In Telegram, check notifications are enabled for the bot.
5. Try the other interface. If Telegram is quiet, the web interface may still work.

## The iOS app says "authentication wall detected"

This means the app reached a sign-in page or network access screen instead of the Family Assistant
API. Open your Family Assistant web address in Safari and complete any sign-in page, then return to
the app and tap the Chat connection indicator to reconnect. If the web address does not open either,
check your connection. If it opens but the message keeps returning, contact the person who manages
Family Assistant so they can check the server and access gateway.

## Voice won't connect on iPhone or Apple Watch

Tell the assistant roughly when you tried and on which device. The app sends connection-stage
reports automatically (never audio, transcripts or credentials), so the failure can be looked into
without plugging your device into a computer. A report that failed to upload is retried the next
time you open voice mode or relaunch the app, so a report may arrive late — and a missing one
doesn't mean that stage of the connection worked.

## It misunderstood you

- **Rephrase.** Slightly different wording often makes a large difference.
- **Be specific.** "Remind me to pick up dry cleaning at 5pm tomorrow" beats "remind me about dry
  cleaning".
- **Correct it directly.** "Actually, the appointment is at 3 PM" is enough; you don't need to start
  over.
- **Fix the underlying fact.** If it's working from a stale note, update the note — in conversation
  or on the **Notes** page.
- **Reply to the specific message** in Telegram when following up, so it knows what you're referring
  to. This also keeps the conversation in a specialised mode if you were using one.

## Starting fresh

In the web interface and the iOS app, start a new conversation — each one carries its own context.

Telegram works differently: a chat is one long-running conversation, and there's no command to reset
it. Older messages drop out on their own once they pass the deployment's history age limit. Until
then, the practical fix is to say what you actually want ("ignore the earlier list, start from this
one"), which works better than trying to clear the slate.

## It switched modes, or asked to

The assistant may move to a specialised mode for a request, or ask permission first ("is it okay to
use the web browser for this?"). This is normal — it's picking better tools for the job. See
[slash-commands.md](slash-commands.md).

## Something is waiting on you

Actions with consequences pause for approval and don't run until you respond. If a change you asked
for hasn't happened, check for a pending confirmation in Telegram, the web interface, or your iOS
notifications. See [confirmations-and-safety.md](confirmations-and-safety.md).

## A background task failed

Open the **Tasks** page in the web interface. It shows scheduled and background work with error
messages, and lets you retry a failed task manually.

## Unknown commands

If you type a slash command the assistant doesn't recognise, it replies telling you so. See
[slash-commands.md](slash-commands.md) for the list.

## Reporting a bug

If something seems broken — a tool errors out, data looks wrong, the assistant can't do something it
should — just say "report this as a bug". The assistant may also file one on its own when it notices
a problem. Say what you were trying to do and what happened instead.

This records the issue in the application's error log, where whoever manages the assistant can
review it on the web **Error Logs** page (`/errors`). Filing a report doesn't fix the problem by
itself.

The iOS app reports its own errors automatically, so an error you saw on your phone is already
visible to your administrator without you having to describe it. Crashes are reported through
Apple/TestFlight.

## Diagnosing the assistant itself (`/engineer`)

For "why did the assistant do that?" questions, `/engineer` switches to a read-only diagnostic mode.
It can read the application's source code, query its database, inspect error logs and configuration,
and explain which tools each mode may use — including why a particular tool call was allowed,
denied, or required confirmation.

It can also look up the project's history on GitHub: the commits behind a recent change, the pull
request that touched a component, and existing issues. That is how it answers "this worked last
week" — it compares the version you are running against what has changed since, which is usually a
faster explanation than the logs. It reads GitHub only; it cannot open, close or comment on
anything, and filing an issue is still a separate step that asks you first.

It deliberately cannot change data or send messages. It can run code in a throwaway sandbox to
reproduce a failure, read a repository, or crunch data it exported from a diagnostic read. That
sandbox cannot reach your information or change the running assistant: it holds only what the
assistant puts into the command, which for that last case is the data it exported. Aligned handoffs
to other modes, coding worker launches, scheduled check-backs and sandbox runs are judged
automatically by tool-call review without a prompt; filing a public GitHub issue and cancelling a
worker still ask for your approval first. If it tells you a tool isn't available to it, that's the
intended safety configuration, not a fault.

You can ask it to wait for something and then follow up — "once the fix for this is deployed, check
whether the error has stopped." It checks now, and if the change isn't live yet it tells you when it
will look again and checks back in the same conversation, even across the restart a deployment
causes.

It can also set up a recurring check of its own — "every morning, read the last day's errors and
start a coding worker for anything you can reproduce." That runs as `/engineer` on its schedule
while nobody is watching, so anything it would normally ask you about arrives as an approval request
instead, and nothing happens until you approve it. Filing a GitHub issue from such a check always
waits for your approval.

## Still stuck

Contact the person who set up and manages Family Assistant for your household. Configuration
problems, missing integrations, and anything requiring server access are theirs to fix; operator
documentation lives in
[docs/operations/CONFIGURATION_REFERENCE.md](../operations/CONFIGURATION_REFERENCE.md).
