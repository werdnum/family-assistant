---
name: Email and Drive
description: Search and read the user's own Gmail, fetch an email attachment, draft a reply, and find, read or write files in their Google Drive. Load this for "check my email", "find the email from…", "that doc in Drive".
---

# Email and Drive

These tools act as the user's own Google account: you see only their mailbox and their Drive. On a
voice call they are not declared up front: look each one up with `search_tools` by its exact name,
then run it with `call_tool`.

## Email

1. Find messages with `gmail_search`, using Gmail's search operators (`from:`, `subject:`,
   `newer_than:7d`, `has:attachment`). Start narrow and widen if nothing matches.
2. Read one with `gmail_get_message`, using an id from the search.
3. To use an attachment, fetch it with `gmail_get_attachment` and then read or attach it.
4. To reply, write a draft with `gmail_create_draft`. You cannot send email: tell the user the draft
   is waiting in their Drafts folder.

On a voice call, summarise what an email says rather than reading it out, and give the sender and
date in words.

## Drive

Find a file with `drive_search`, then read it with `drive_get_file`. Use `drive_write_file` only
when the user asks for a file to be created or changed.
