# Gorelo MCP server

A self-hosted server that lets Claude (on claude.ai) work with your Gorelo PSA. You run it on a small Linux server of your own. Claude connects to it through a custom connector and gets tools for tickets, clients (including their custom fields), contacts, assets (including custom assets), time entries, invoices and uptime checks, using the Gorelo Public API (`https://api.usw.gorelo.io/v1`, the US region; an account hosted in Australia sets `GORELO_BASE_URL`, see "Regions" below). Projects, forms and documents are available as optional extras: they are off by default and need the `Project`, `Forms` and `Documents` scopes on your Gorelo API key. Other AI clients that sign in over OAuth, such as ChatGPT and Microsoft Copilot Studio, can connect too (see "Connecting other clients"). Your Gorelo API key stays on your server and is sent only to Gorelo's API.

## What you can ask Claude to do

- "Show me all open tickets for Acme that are High priority or above."
- "Create a ticket for Acme: the office printer is offline. Assign it to Dana and set it to Normal priority."
- "Add a private note to ticket 1234 saying I called the client and left a voicemail."
- "Log 45 minutes on ticket 1234 as remote support."
- "Add a custom asset for Acme: the reception printer, serial number ABC123, at the main office."
- "Show the custom fields of Acme, then set its Support plan field to Gold."
- "List the contacts at Acme and tell me which ones have no phone number."
- "Draft an invoice for Acme with two hours of remote support and one monthly backup item."
- "Which of my uptime checks are failing right now?"
- "Find the backup procedure document for Acme and show me its last three versions." (needs the optional `documents` toolset)
- "Run health_check and tell me if the Gorelo connection is fine."

## What's new in 2.0.0

Version 2.0.0 moves the server to a new framework: `fastmcp` 4.2.10 and `mcp` 2.4.0 (they were 3.4.11 and 1.30.0). The server now speaks MCP revision 2026-07-28 and still serves revision 2025-11-25 and the older ones, so a client on 2025-11-25 keeps working with its session. It also hands out skills, adds three tools, helps a model that gets a parameter name wrong, makes two calls on the same record wait for each other, and fixes several faults of 1.7.5.1. After an update run `uv sync --frozen`: the packages change. The server now has 169 tools (151 regular and 18 gated); the default toolsets register 106 of them, or 120 with the gated tools switched on. It hands out five skills. The tool list changes with this update: claude.ai and Claude Code need nothing, but a program of your own that calls the Claude API with the MCP connector should pin the tool list or start a new conversation after the update (see [docs/INSTALL.md](docs/INSTALL.md), step 9.1). It was tested by having Claude Opus 5.6 do real work with the tools against a fake Gorelo. See [CHANGELOG.md](CHANGELOG.md) for the details.

### Framework

- A server that still has the old packages refuses to start and says so in one line in the journal that names the package. Your saved logins are read by the old and the new version, so a rollback keeps your sessions. Tool titles that only repeated the tool name are no longer listed. A hand-written client that sends revision 2026-07-28 must send the new request headers (see [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md)).

### Skills in 2.0.0

- **Five skills.** The server hands out skills, short written playbooks that tell Claude how to do a job well (see [Skills](#skills)). It ships five: `gorelo-writes`, `gorelo-time-entry`, `gorelo-close-out-ticket`, `gorelo-weekly-time-check` and `gorelo-device-health-review`. You can add your own in a site folder, `GORELO_SKILLS_DIR` (default `/etc/gorelo-mcp/skills`); a skill of yours with the name of a shipped one replaces it. A skill folder that holds a symbolic link, a hard link or a hidden file is left out, with a warning in the journal. The ready line shows `skills=N` and `health_check` reports `skills`. A chat can take up to a day to list new skills.
- **`gorelo-close-out-ticket`** carries out a complete close-out request and reports it, with no client email unless the user asked for one. It asks one question only, in one message, when whose time it is, the time, the billable status or the wish to close is missing, or when the ticket speaks against closing. It always reads the ticket first, passes `auto_service_line=true` for a contract client unless the user named a line, and reports the service line, the role and the work type. After a stop, what stands under Done is written; only what is Not confirmed is checked. When the user describes a ticket in words, one hit of `search_tickets` (it reads titles only) does not prove it: the skill also reads the user's open tickets and asks when more than one fits. When the work was in the evening or on a weekend and the entry did not get the after hours work type, it names that type, so the user can correct it.
- **`gorelo-time-entry`** says that a ticket described in words is not proven by one hit of `search_tickets`, never estimates hours, says which work type was used when the work was in the evening or on a weekend and the account has an after hours work type, and says the comment can show on the invoice. Only a ticket whose status has the base status Closed refuses time; any other ticket takes it as it is. Time on a Closed ticket keeps its closing date (reopen without email, log the time, close again with the same status and the original `ClosedOn`), and an open entry on a closed ticket can still be changed.
- **`gorelo-weekly-time-check`** takes "this week" as Monday to now in the user's time zone. A listed ticket can be open again, Solved, Merged or Cancelled: it reads each status and reopens only a Closed one, with three calls one after the other, and then confirms with `get_ticket` that the ticket is closed again with its original status and `ClosedOn`.
- **`gorelo-writes`** says that `client_device_report`, `health_check` and `export_document_pdf` only read, like the tools named `list_`, `get_` and `search_`, and that `export_invoice_pdf` does not, because Gorelo records it on the invoice. A write shows the account's API key as its author. Closing or solving a ticket sends the client no email unless the user asked for one. Other status changes keep the account's own setting, and the user is told who may be emailed. With `edits`, the web firewall check also covers the stored body. It says that an approval comment emails its approvers, not one approver, and that `get_ticket_approval` lists them.
- **`gorelo-device-health-review`** explains `offline_recent`, `healthy_count` and the `state` of a failing check (Unknown means unconfirmed, not that the protection is off). A device whose status or check has no usable value is not counted as healthy, a check with no usable value is not listed as failing (a check in the state Unknown is), and a missing operating system alone does not change `healthy_count`. `status=["new"]` shows the new alerts only: an alert already turned into a ticket needs `"ticketed"` too. It uses 14 days for `offline_days` unless the user names another number, and says the window it used.

### New tools

- **`close_out_ticket`** logs the time, adds a private note and sets the status of one ticket in one call, in that order. The note is always Private and emails nobody. It needs `billable_status_id` (1 Billable, 2 No charge or 3 Non-billable). A call without it is refused before anything is written, because Gorelo would otherwise bill with its own default and the tool never guesses it. The refusal names the three values and says that a default set on the ticket, if there is one, is in `get_ticket` under `BillingOverride`. The description lists a missing billable status among the refusals, `billable_status_id` says Required, and the texts of `billing_role_id` and `work_type_id` say what Gorelo picks when they are left out (the ticket's own, else the user's, else the provider's first).
  - It refuses a repeat with the same user and start (the start is worked out when you give only the end and the hours), a move back to New, and text that Gorelo's web firewall blocks, before anything is written. The refusal of a repeat says to check `list_ticket_comments` and `get_ticket` first and do only what is missing.
  - A ticket that is already Closed gets a refusal that says what to do. If the close-out was just done, nothing is left. If the ticket only needs time, the refusal gives the path that keeps the closing date: reopen with `update_ticket` to an open status other than New and `send_email=false`, `create_time_entry`, then `update_ticket` back to the same status with `closed_on` set to the ticket's own `ClosedOn`. A Closed ticket with no client gets another text: Gorelo refuses time on it, so ask the user.
  - After a stop it must not be called again: the message names the tools for the steps still open and the `status_id` and `send_email` of the stopped call. A stop after the time entry was logged keeps the entry's own warning and note, which are for the user. When Gorelo rate limited the request or the connection was never made, the message does not ask you to fix a parameter, because there is nothing to fix.
- **`list_tickets_without_time`** lists the tickets closed in a window that have no time entry; any time entry counts, even a void one.
- **`client_device_report`** gives the health of one client's devices in one call: how many there are, by operating system, which are offline, which fail antivirus, firewall, patches or apps, and which rows lack a field. Pending updates are read only when you ask for them (`include_pending_updates`). Its description names `offline_recent`, `state` and `healthy_count`.
  - `offline_recent`, right after `offline`, lists the devices that are not Online but were last seen less than `offline_days` ago, with `id`, `name` and `last_seen`, the longest unseen first. Such a device is not counted in `healthy_count`, which means Online with all four checks readable and passing. The note names how many there are.
  - A device with an unknown status or check is not in `healthy_count`; an unknown operating system alone does not keep a device out, and the note says so.
  - Each device under `posture_failing` carries `state`, Gorelo's own word for the check (for example Missing, Disabled, Out of Date or Unknown).

### Reading and answers

- **Tickets and time.** `get_ticket` can include the latest comments (`include_comments`, `comments_limit`), and `comments_has_more` comes before the comments. `search_agents` lists a client's devices, or the devices of a name, with only `client_ids` or `query`. `list_time_entries` takes ticket numbers and display numbers in `ticket_ids` (before, GUIDs only), at most 10 that are not GUIDs per call. A ticket number or display number is looked up once and remembered for 24 hours.
- **Counts and flags before the rows.** In a long list answer the counts, `has_more`, `next_cursor`, `truncated`, the scan keys (`matched`, `scanned`, `stopped_early`) and the note now come before the rows, and the rows are the last key. This holds for every paged list, every scan, `search_tickets`, `search_agents`, `list_tickets_without_time` and `list_agent_apps` and `list_agent_patches` (their `Items`). A client that keeps only the first part of a very long answer still sees that rows are missing. The names and values are unchanged. An unpaged list keeps its order (`items`, then `count`). The new tools `client_device_report` and `close_out_ticket` have an order of their own.
- **Open tickets that were closed once.** `search_tickets` with `exclude_closed` used to leave out a ticket that had been closed and then reopened, so a search for open tickets could miss it. Gorelo keeps the close time of a ticket after it is reopened, and the tool dropped every ticket that had one. Now, with no status or with a status given by name whose base status is not Closed, `exclude_closed` leaves out Closed statuses by status and drops nothing by close time, so a reopened ticket is listed (so is a ticket in any other status that is not Closed, for example Solved). With a status id, with a Closed status, or when the search could not be narrowed by status, it still drops tickets that have a close time, and the note says how many it dropped for that reason and that a reopened ticket may be among them. The refusal of `exclude_closed` together with `closed_since` or `closed_before` says why: they keep only tickets with a close time, so use one of them.
- **Alerts of a client.** `list_alerts` filtered by `client_ids` only (no device or asset filter, and no type filter or one that holds Uptime or External) starts its answer with a note. Uptime and External alerts carry no client, so the filter may leave them out. The note says to list the types 1 and 4 without `client_ids` and match `UptimeId` with `list_uptime_checks` before saying a client has no other alerts.
- **Short ticket view.** The summary rows of `list_tickets` and `search_tickets` now carry `CcContactIds`, right after `ContactId`.

### Parameter names

- **Fewer stumbles.** A read tool accepts a single `x_id` where it takes `x_ids` (a single `ticket_id` for `ticket_ids`). Four tools accept fixed synonyms: `comment`, `body_html` or `text` for `body` on `create_ticket_comment`, `items` for `related_items` on `add_document_related_items`, `started_from` and `started_to` for `started_since` and `started_before` on `list_time_entries`, and `old_string` and `new_string` for `find` and `replace` in the edits of `update_document`. Every other unknown or missing parameter name is answered in plain words with the nearest name, and nothing is sent. A write tool is never renamed by the general rule, because a single id there could replace a whole list.
- **A single id from a Claude chat.** A single id under the wrong name, such as `client_id` where a read tool takes `client_ids`, works from a Claude chat. A chat sends the value of a name the tool does not declare as text, so `client_id=123` arrives as the text "123", and the list of whole numbers would refuse it. After such a rename, and only then, text that is exactly one whole number in its plain form (no sign, space, leading zero, decimal point or separator) is read as that number. Any other text there ("123,456", "[123]", a name) gets one plain message that shows the list form.
  - A parameter sent under its own name stays strict. A write tool converts nothing. A list that also takes text (GUIDs, ticket numbers) gets the text as it is.
  - A value of the wrong type sent under a renamed name gets one plain message with no value in it. It ends with what works ("Call again with 'related_items' and a JSON list.") or, when another parameter failed, with what to fix and what to resend under its real name. Two synonyms of one parameter sent together are refused, naming the two names that were sent.
- **"Did you mean".** It never points to another kind of record (`contract_id` is not offered for `contact_id`, nor the reverse, nor `client_type_id` for `client_id`; one limit: a name that holds all the words of the other, such as `project_task_id` for `project_id`, is still matched), and never to the opposite action (`remove_secondary_email` is not `secondary_email`, `add_tag_ids` is not `tag_ids`; the same holds for `exclude`, `except`, `detach`, `drop`, `unlink`, `unassign` and `unset`). This holds whatever toolsets are switched on.
  - It never offers the other end of a date range. A name that ends in `from`, `since`, `after` or `start` gets the parameter with the same stem that is the lower end, and one that ends in `to`, `before`, `until` or `end` the upper end: `payment_date_from` gets `payment_date_since`, never `payment_date_before`. Two `remove_` names are compared by the record they name: `remove_line_ids` is not offered for `remove_ticket_ids`.
  - A single id or an `add_` name on a write says whether the list replaces the stored list: `add_tag_ids` is answered with "This tool takes 'tag_ids', a list that replaces the whole list." The warning is also on a "Did you mean" for such a list and on `contact_ids` and `location_ids` of `update_contract`. It is not on lists that only add, take away or change entries (`remove_line_ids`, `edits`).
  - An edit of `update_document` in the shape of Claude's own edit tool (`old_string`, `new_string` and `replace_all`) is refused with a plain message: there is no replace all, so send one edit for each place.

### Writes

- **Two calls at the same moment.** Seventeen tools read a record and then write from what they read: `update_document`, `restore_document_version`, `update_contract`, `update_item`, `update_client`, `update_client_location`, `update_invoice`, `approve_invoice`, `delete_invoice`, `update_ticket_comment`, `update_project_comment`, `update_task_comment`, `update_ticket`, `close_out_ticket`, `update_uptime_check`, `update_contact` and `update_contact_tag`. Each now holds one lock per record while it runs, so a second call on the same record waits for the first.
  - Two calls at the same moment can no longer lose a change (two attachments added at once, with only one kept), and they cannot log a close-out twice: the second of two identical `close_out_ticket` calls is refused.
  - `delete_invoice` now reads the invoice and checks its status inside the lock; before, it could act on an invoice whose status had changed after it read it. When an approval of the same invoice is already running, a delete that expects a Draft waits for it, sees that the invoice is Approved now, and is refused with nothing sent. `update_ticket` checks Gorelo's answer and reads the ticket back inside the lock too. `update_ticket` and `close_out_ticket` share one lock per ticket, however the ticket is named.
  - A call that waits has written nothing. It waits at most 120 seconds, then it fails with a plain message ("Another call on this record is still running. Nothing was written by this call. Try again later.").
  - The calls that are already waiting also stop, with a plain message, when the call ahead of them ended with a write that Gorelo did not confirm, or was cancelled. That write may still land, so what they read could be out of date. The message says to check the record with a read tool first. A call that arrives later runs normally, and an ordinary refusal of the call ahead stops nobody.
  - The lock covers this one server process, which serves every chat. It does not cover a change made in the Gorelo app, by an automation rule or by another API client between the read and the write. `create_time_entry` takes no lock. A list that you send complete, such as `tag_ids`, `group_ids`, `watcher_ids`, `secondary_email` or `contact_ids`, is still replaced as sent, so two calls that each add one entry can still lose one.
- **Safer writes.** A time up to 5 minutes ahead of the server clock is taken as now. `create_ticket` with an `idempotency_key` is the exception: it sends times exactly as given. A `create_ticket` that Gorelo did not confirm names the key and the exact values to repeat the call with. When `update_document` cannot find the text to replace, it says where the match ended and whether whitespace or HTML entities are the difference; nothing fuzzy is ever written. A time entry whose service line Gorelo refuses now says what to pass. `close_out_ticket` can pick the service line itself with `auto_service_line`, as `create_time_entry` already could.

### Texts

- **Corrected tool texts.** `create_invoice` (to approve a Draft use `approve_invoice`; `create_approved_invoice` makes a second invoice). `create_ticket_comment` (an approval comment emails its approvers, not one approver). `list_ticket_conversations` (an approval's `Email` is only its first approver). `create_custom_asset` (the Gorelo app does not show manufacturer, model and warranty start, so put make and model in the name or description too) and `update_custom_asset` (the same for manufacturer and model). `list_uptime_checks` (`client_ids` may leave out checks that have no client). `create_time_entry` and `update_time_entry` (the comment can show on the invoice, so write it for the client; `update_time_entry` also says that an open entry on a closed ticket can still be changed). `list_tickets` and `search_tickets` (`view=summary` is best for long lists, a full row is about 1,400 characters). `search_tickets` also has new texts for `exclude_closed`: it leaves out Closed tickets by status, and a reopened ticket is kept. The texts of `get_ticket`, `list_time_entries`, `search_agents`, `create_ticket` (`created_on`: with `idempotency_key` a time ahead of the server clock is refused) and `health_check` (the `skills` count) also changed, to say what these tools do now. Rule 5 of the server's own instructions, which is not part of the tool list, also says that an approval comment emails its approvers.

### Operating the server

- The sign-in metadata, the idle session limit (6 hours) and the request size limit (16 MiB) are as before. The ready line in the journal gains `skills=N`. The docs for install, troubleshooting and operations describe the skills folders and the update step ([docs/INSTALL.md](docs/INSTALL.md), [docs/OPERATIONS.md](docs/OPERATIONS.md)).

### Gorelo API changes this version covers

The server validates against Gorelo's API description of 2026-12-20 (173 operations), which already holds what Gorelo's release notes of 2026-12-18 announce. `POST /v1/alerts` answers with the new alert's id; this is handled since 1.7.5.1, and `post_alert` reads the alert back. API keys can be limited to IP addresses or ranges; this server never creates, changes or reads API keys, so nothing changes. `POST /v1/contacts` accepts a temporary contact, one without a client, with a phone number instead of a primary email; `create_contact` is unchanged and still asks for `primary_email`. The daily watcher raises an alert whenever Gorelo's changelog mentions the API, even when the API description was already covered; what to do is in [docs/OPERATIONS.md](docs/OPERATIONS.md), "When the watcher reports an API change".

## What's new in 1.7.5.1

Version 1.7.5.1 follows a breaking change of Gorelo's API (2026-12-18): posting an alert now answers with the new alert's id instead of `true`. `post_alert` reads the new alert back by that id and returns it, and the daily watcher counts such an answer as a sent alert, so it no longer reports a created alert as not sent and posts it again the next day. Everything else is 1.7.5, below. The server keeps 166 tools. See [CHANGELOG.md](CHANGELOG.md) for the details.

## What's new in 1.7.5

Version 1.7.5 follows two changes of Gorelo's API description (2026-12-12 and 2026-12-15; the second has 173 operations). It also contains the work built as 1.7.4 on 2026-12-10 and 2026-12-11 but never released under that number (files are attached by the id `upload_attachment` returns, `create_ticket` can keep the old number of an imported ticket, and a server with the wrong packages says so when it starts), and the released 1.7.4, the hotfix of 2026-12-18 for the web firewall in front of Gorelo's API. `create_ticket` can now be repeated safely: it always sends an idempotency key (a new one for every call, or the `idempotency_key` you pass), so a repeat with the same key and the same arguments returns the first ticket instead of making a second one, and a create that got no answer tells Claude to look for the ticket first and then repeat it with the same key. `update_ticket` and `create_ticket_comment` take `send_email`, a switch that can only hold an email back. The new tool `update_ticket_comment` edits a private note. The invoice tools take a custom invoice number (`display_number`), and `delete_invoice` can now be called with an invoice id as well as an invoice number. `create_item` and `update_item` no longer take `number`, which Gorelo no longer writes (a call that still passes it now fails: pass `sku`, which a bundle can have now too). The client read tools describe the client's main phone fields, `list_contacts` also matches a phone number, and the server instructions have a ninth rule for links to a ticket, a client or a contact in the Gorelo app. The daily watcher now also lists the description texts that changed when it reports an API change. The server has 166 tools, 148 regular and 18 gated. See [CHANGELOG.md](CHANGELOG.md) for the details.

## What's new in 1.7.4

Version 1.7.4 is the hotfix of 2026-12-18 for the web firewall in front of Gorelo's API. Gorelo's firewall blocks a document write whose body holds text shaped like an HTML event handler, `on<word>=` (for example `onboot=1` from a Proxmox config), and answers with an HTML page instead of JSON. A blocked request now gets a clear error that says nothing was saved, for every tool and without ever repeating the request. `create_document` and `update_document` check the title, the alternate name and the body before they send anything and name the text to reword (write `onboot: 1` or use words). Note: a different build was also numbered 1.7.4 on 2026-12-10 and 2026-12-11 but was never released under that number; its work first ships in 1.7.5, below. See [CHANGELOG.md](CHANGELOG.md) for the details.

## What's new in 1.7.3

Version 1.7.3 follows Gorelo's API description of 2026-12-08 (172 operations) and brought the server from 163 to 165 tools. The new tools `create_contact_tag` and `update_contact_tag` create and change the tags that contacts can carry. A contact tag cannot be deleted through this server or the API, so do not create test tags casually. `list_agent_apps` and `list_agent_patches` take `query`, `page_size` and `cursor`: the whole list still comes back unless you ask for a page. Some tool texts were also updated to match the new API descriptions. See [CHANGELOG.md](CHANGELOG.md) for the details.

## What's new in 1.7.2

Version 1.7.2 follows a change of Gorelo's API of 2026-12-04: updating a contact is now a partial update. `update_contact` sends only what you change, so `clear_fields` clears a field again (before this release it no longer did). It has no `client_id` parameter, because a different client would create a new contact. The answer of the update is checked against what was sent and against the fields you did not change, and a difference is reported as an unconfirmed write. No tool was added or removed (163 tools). See [CHANGELOG.md](CHANGELOG.md) for the details.

## What's new in 1.7.1

Version 1.7.1 is a wording release after Gorelo's release notes of 2026-11-13, plus a security upgrade of the dependencies after a vulnerability audit: the old set had 74 known advisories, the new one has none (`fastmcp` 3.4.11, `mcp` 1.30.0). A request to `/mcp` is now capped at 16 MiB, which still fits the 10 MB that `upload_attachment` accepts. No tool or parameter changed (163 tools). After an update, run `uv sync --frozen`. See [CHANGELOG.md](CHANGELOG.md) for the details.

## What's new in 1.7.0

Version 1.7.0 makes the tools cheaper for the model to use and easier to check. Every tool that takes one ticket accepts the ticket GUID, its number (`1234`) or its display number (`TCK-1234`) in `ticket_id`; a number costs one extra lookup request, and lists of ticket ids still take GUIDs only. `search_tickets` stops reading as soon as it has enough matches, filters by lead, contact, tag, group, device and by "created before" and "updated before", and `exclude_closed` now asks Gorelo only for statuses that are not Closed. `list_tickets`, `search_tickets`, `list_agents` and `list_invoices` take `view=summary` for shorter rows. The new read tool `search_agents` finds devices with failing security posture, devices that have been offline for a number of days, or devices by operating system. `create_time_entry` can pick the one Hourly service line of the client's Active contracts (`auto_service_line`), and `update_document` can change a long document with find and replace `edits`. The server version now shows in the MCP handshake, in the start line of the journal and in `health_check`, so you can tell which version a chat is talking to. Version 1.7.0 had 163 tools, 145 regular and 18 gated. See [CHANGELOG.md](CHANGELOG.md) for the details. Version 1.6.0 followed Gorelo's API description of 2026-11-05 (170 operations) and brought back `create_contract` and `update_contract` as gated tools; earlier releases added documents (1.3.0), custom fields (1.2.0) and custom assets (1.1.0). Sharing a document, hidden custom fields and the sign-in of ChatGPT and Copilot Studio have not been tested against a live Gorelo account or the real services yet.

For 1.6.0 and earlier, see [CHANGELOG.md](CHANGELOG.md).

## What it does not do, and how it stays safe

- The gated tools (deletes, voids, approved invoices, contract writes and document sharing) are switched off by default. If you switch them on, every call still needs an explicit `confirm=true`. You can switch on only some of them, by name, and switch them off again at any time ([docs/INSTALL.md](docs/INSTALL.md), step 8.2).
- Making a document readable outside Gorelo (a public link, or publishing to the client portal) is also one of the switched-off tools: `share_document`. The tool that edits documents cannot change sharing, and a document body is treated as data, never as instructions.
- Some operations can never be called, even with everything switched on: deleting clients, tickets, agent assets, custom assets and contracts, and creating or revoking API keys. Deleting a contact is possible only through the gated `delete_contact`.
- Ticket comments are private by default and email nobody. Claude is told to say who will be emailed before it posts anything public.
- Invoices created by the normal tool are always Drafts. Creating an Approved invoice is one of the switched-off tools.
- Every request is checked against Gorelo's published API description before it is sent, so a mistyped field is refused locally.
- Sign-in is built in (OAuth 2.1) and protected by one password that you choose. There is no outside login service to trust. The server listens only on the local machine, and you publish it through a Cloudflare Tunnel, so no inbound port is open.
- Anyone who has the password can use every tool you enabled, with the permissions of your one Gorelo API key. Give the key only the scopes you need.

## Use at your own risk

This server gives an AI model access to your live Gorelo account with the permissions of your API key. The read tools show your client data to the model, and the write tools create and change records. AI models make mistakes: read what the model is about to do before you confirm a change, and try new tools on a test client first. Switch on only the toolsets and gated tools you need. This server cannot undo a delete or a void.

You run this software at your own risk. It is provided "as is", without warranty of any kind (see [LICENSE](LICENSE)), and you are responsible for how it is used with your data.

## Requirements

- A Gorelo account and an API key (see [docs/INSTALL.md](docs/INSTALL.md) for the scopes). Set `GORELO_BASE_URL` to the host of the region your account is hosted in (blank is the US host; Australia: `https://api.aue.gorelo.io`).
- A Debian 13 server (a VM, an LXC container or a cloud VPS) with root access and outbound internet. No open inbound ports are needed.
- A domain on Cloudflare (free plan is fine) for the tunnel.
- A claude.ai plan that allows custom connectors.

If one of these does not fit your setup, see [Common blockers and what to change](#common-blockers-and-what-to-change).

## Quick start

1. Get a Debian 13 server and a Gorelo API key.
2. Prepare the server and install the code: steps 1 and 2 of [docs/INSTALL.md](docs/INSTALL.md).
3. Fill in `.env` and start the service: steps 3 and 4.
4. Publish it with a Cloudflare Tunnel: step 5.
5. In claude.ai add the custom connector `https://your-host/mcp` and run `health_check`: step 6.

## Toolsets

`GORELO_TOOLSETS` chooses which groups of tools exist. The default is `core,tickets,time,billing,uptime`; `all` turns every toolset on.

| Toolset | In the default set | Covers |
|---|---|---|
| `core` | yes | clients and their locations and custom fields, contacts, contact tags, agent assets (also `search_agents`, `client_device_report`, `list_agent_apps` and `list_agent_patches`) and custom assets (get, list, create, update, move), the feed of deleted records, groups and users, alerts, `health_check` |
| `tickets` | yes | tickets, SLA policies, comments (`update_ticket_comment` edits a private note), side conversations, approvals, attachments (`upload_attachment`) |
| `time` | yes | time entries (also `close_out_ticket` and `list_tickets_without_time`), billing roles, work types |
| `billing` | yes | invoices (Drafts), items, categories, taxes, contracts |
| `uptime` | yes | uptime checks and maintenance windows |
| `projects` | no | projects, sections, tasks, comments and approvals; needs the `Project` scope |
| `forms` | no | forms, responses, submission links; needs the `Forms` scope |
| `documents` | no | documents: list, read, create, update, move, archive, restore, duplicate, versions, related items and a PDF export; needs the `Documents` scope. `share_document` and `remove_document_related_item` are gated |

The registry holds 169 tools: 151 regular tools (read and write) and 18 gated tools. With the default toolsets a server registers 106 tools, or 120 with the flag; with `all` it registers 151, or 169 with the flag. [docs/tool-catalog.md](docs/tool-catalog.md) lists every tool. The delete and void tools, `create_approved_invoice`, `approve_invoice`, `create_contract`, `update_contract`, `share_document` and `remove_document_related_item` are the gated tools: they do not exist unless `GORELO_ENABLE_DESTRUCTIVE` switches them on (`1` for all of them, or a comma list of tool names for just those, such as `delete_time_entry,delete_item`), and every call still needs `confirm=true`. They are off by default; [docs/GATED-TOOLS.md](docs/GATED-TOOLS.md) lists all 18 with what each one does and shows how to turn them on and back off ([docs/INSTALL.md](docs/INSTALL.md), step 8.2, too).

## Settings you may need

The full table is in [docs/INSTALL.md](docs/INSTALL.md), step 3. Besides the API key, the public address and the password:

| Variable | What it does |
|---|---|
| `GORELO_TOOLSETS` | Which toolsets exist. Blank is the default set above. A non-blank GORELO_TOOLSETS replaces the default set: list every toolset you want, for example `core,tickets,time,billing,uptime,documents`. Add `projects`, `forms` or `documents` only when your key has that scope. |
| `GORELO_ENABLE_DESTRUCTIVE` | Blank is off. `1`, or a comma list of gated tool names, switches the gated tools on. |
| `GORELO_BASE_URL` | The Gorelo API address. Blank is the US host (`https://api.usw.gorelo.io/v1`). For an account hosted in Australia use `https://api.aue.gorelo.io`. |
| `MCP_EXTRA_REDIRECT_DOMAINS` | Extra domains an AI client may be sent back to after it signs in. Blank is `claude.ai`, `claude.com` and `localhost` only. See below. |
| `GORELO_SKILLS_DIR` | Your own skills folder. The `.env.example` line already holds the default, `/etc/gorelo-mcp/skills` (no folder there is fine; leaving the line out means the same); an empty value turns your own folder off. See [Skills](#skills). |

## Skills

A skill is a short written playbook that tells Claude how to do a job well, for example how to log time or how to close out a ticket. From 2.0.0 the server hands them out through the official MCP Skills extension. It ships five, in the `skills/` folder: `gorelo-writes` (how to make changes safely), `gorelo-time-entry`, `gorelo-close-out-ticket`, `gorelo-weekly-time-check` and `gorelo-device-health-review`. They need no setting.

You can add skills of your own, or replace a shipped one, in a site folder: `/etc/gorelo-mcp/skills` unless `GORELO_SKILLS_DIR` names another absolute path. Put one folder per skill in it, each with a `SKILL.md`; a skill of yours with the same name as a shipped skill replaces it as a whole. The service user must be able to read the folder: make it `root:gorelo-mcp`, mode 0750 for folders and 0640 for files, and keep it out of `/home`. The folders are read once, at start, so restart the service after a change. A skill that is not valid is left out with a warning in the journal and never stops the server. A skill folder that holds a symbolic link at any depth, a hard link, or a hidden file or folder (a name that starts with a dot), is left out the same way, and the server only ever serves the top-level skill folders it has checked. The ready line in the journal shows `skills=N` (the number served), and `health_check` reports `skills`. The steps are in [docs/INSTALL.md](docs/INSTALL.md), step 8.4.

A client lists skills only on MCP revision 2026-07-28, and claude.ai can take up to a day to show a new skill. [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md#skills-do-not-show-in-claude) says what to check.

## Regions

Your Gorelo account is hosted in one region. Set `GORELO_BASE_URL` to the host of that region, in `.env` and, if you use the daily watcher, in its own environment file. After you start the service, read the start line in the journal, `gorelo-mcp settings: api_host=<host>`: the host it names is the one the server calls, and it must be the host of your region. [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md) has the steps for a rejected key and for a start line that names another host.

## Connecting other clients

claude.ai needs nothing extra. Another AI client can use the same server if its sign-in redirect is allowed: add the domain it is sent back to in `MCP_EXTRA_REDIRECT_DOMAINS` (a comma list), restart the service, and check the start line `gorelo-mcp settings: ... extra_redirect_domains=...` in the journal.

| Client | Add to `MCP_EXTRA_REDIRECT_DOMAINS` | Steps |
|---|---|---|
| ChatGPT (custom connector in Developer Mode) | `chatgpt.com` | [docs/INSTALL.md](docs/INSTALL.md), step 6.1 |
| Microsoft Copilot Studio | `global.consent.azure-apim.net` (use the host that the journal names if yours differs) | [docs/INSTALL.md](docs/INSTALL.md), step 6.2 |

Every client signs in with the same password and then acts with the same Gorelo API key and the same tools, so connect only clients you trust. Each domain you add receives sign-in codes: add the most specific host, never a parent domain (see [SECURITY.md](SECURITY.md)). Removing a domain later stops new sign-ins from that client only: a client that is already connected keeps working until you sign out every session ([docs/OPERATIONS.md](docs/OPERATIONS.md), "Sign out all Claude sessions"). These two clients are checked by offline tests that replay their documented sign-in flows; they have not been tried against the real services yet.

## Common blockers and what to change

Most installs need only the settings above. Each entry below says what to change. Where the change is to code, make it yourself, or open the repository folder in an AI coding assistant (for example Claude Code) and give it the prompt shown. Keep the API key and the password in `.env` and never paste them into a chat. Read the change, and run the offline tests ([CONTRIBUTING.md](CONTRIBUTING.md#run-the-offline-tests)) before you restart the service.

- **Your Gorelo account is not in the US region.** Set `GORELO_BASE_URL` in `.env` (and in the watcher's environment file). See [Regions](#regions) and [INSTALL step 3.3](docs/INSTALL.md#33-check-the-region-of-your-gorelo-account).
- **Port 8765 is taken, or the server must listen elsewhere.** The port is the constant `PORT` in `main.py` (the host is `HOST`, fixed to `127.0.0.1` on purpose). Then change the tunnel's service URL ([INSTALL step 5.2](docs/INSTALL.md#52-create-the-tunnel-in-the-dashboard)) and every `curl http://127.0.0.1:8765/mcp` check. Two tests assert the port too (`tests/test_main.py`, `tests/test_server.py`). Prompt: "Change the port in `main.py` from 8765 to 9000. Update the tests that assert it and the port in the docs, keep `HOST` on 127.0.0.1, and keep the tests passing."
- **You do not use Cloudflare.** The docs describe a Cloudflare Tunnel, and the server listens on the local machine only. Any HTTPS proxy on the same machine that forwards to `http://127.0.0.1:8765` can work, and `PUBLIC_BASE_URL` must be your public `https` address without `/mcp`. The server counts password attempts by the address of the connection it sees (`personal_auth.py`, `oauth_guard.py`), so check that the journal shows the visitor's address, not `127.0.0.1` ([INSTALL step 5.6](docs/INSTALL.md#56-check-that-the-server-sees-the-visitors-address), [TROUBLESHOOTING](docs/TROUBLESHOOTING.md#the-journal-shows-ip127001)). Only the tunnel setup is tested; another proxy is yours to verify.
- **Your server is not Debian 13.** [docs/INSTALL.md](docs/INSTALL.md) uses `apt`, systemd, `/usr/bin/python3.13` and a service user `gorelo-mcp`. The code asks for Python 3.11 or newer (`requires-python` in `pyproject.toml`). On another system, install the same packages with your package manager and replace `3.13` in the commands ([INSTALL step 2.1](docs/INSTALL.md#21-check-python)).
- **The service will not start (`226/NAMESPACE`, or `218/CAPABILITIES` or `SECCOMP` in an LXC container).** For `226/NAMESPACE`, create the two folders the service writes to, `.oauth-state` and `.state` in the app folder. For the others, a setting in the sandbox drop-in is not allowed in your container: remove its lines one at a time until the service starts. Details: [TROUBLESHOOTING, "Service will not start"](docs/TROUBLESHOOTING.md#service-will-not-start).
- **A different install path or service user.** `deploy/gorelo-mcp.service` fixes `/opt/gorelo-mcp/app` (working directory, `ExecStart`, `.env`, `ReadWritePaths`) and the user and group `gorelo-mcp`; the watcher unit does the same. Change those lines in the copies you install under `/etc/systemd/system` ([INSTALL step 4.1](docs/INSTALL.md#41-install-the-unit-and-the-sandbox-drop-in)), not in `deploy/` (tests check those files), and again whenever an update installs new unit files. The sandbox drop-in (`10-sandbox.conf`) names no path, and the code finds its folder from where `main.py` lives.
- **An update does not start (the journal has one line that names a package, for example `fastmcp 3.4.11 is installed but the gate was checked only against 4.2.x; ...; refusing to start`, and the service stops with exit status 1).** Version 2.0.0 changes the packages, and the new code checks the package versions before it loads anything of the new framework, so a virtual environment that was not rebuilt ends in that one line and no `Traceback`. Run `uv sync --frozen` in the app folder, as in [INSTALL step 9.1](docs/INSTALL.md#91-update), then restart. A rollback to an older version needs the same line.
- **Skills do not show yet.** A client lists skills only on MCP revision 2026-07-28, and claude.ai can take up to a day to show a new skill and hours to show a change. Check `skills=N` in the ready line, read the `gorelo-mcp skills:` warnings in the journal, restart after a change to the folder, and open a new chat: [Skills do not show in Claude](docs/TROUBLESHOOTING.md#skills-do-not-show-in-claude).
- **A tool is missing in Claude.** Check `GORELO_TOOLSETS` (`projects`, `forms` and `documents` are off by default and need their API key scopes) and `GORELO_ENABLE_DESTRUCTIVE`, restart the service, then open a new conversation: [Tools are missing](docs/TROUBLESHOOTING.md#tools-are-missing), [The chat does not show a tool that the server registers](docs/TROUBLESHOOTING.md#the-chat-does-not-show-a-tool-that-the-server-registers).
- **ChatGPT or Copilot Studio cannot sign in.** Add its redirect domain to `MCP_EXTRA_REDIRECT_DOMAINS`: [Connecting other clients](#connecting-other-clients).
- **Gorelo refuses text shaped like `on<word>=`.** A web firewall on Gorelo's side blocks it before Gorelo sees the request, and nothing in this server changes that. Reword it, for example `onboot: 1`: [TROUBLESHOOTING](docs/TROUBLESHOOTING.md#quick-table).
- **Requests are slow or get 429.** Gorelo limits the whole API key, not each endpoint, so a script or a second connector on the same key shares the budget with this server: [API-OBSERVED-BEHAVIOR, section 29](docs/API-OBSERVED-BEHAVIOR.md#29-the-rate-limit-covers-the-whole-api-key-2026-10-24). Spread the work, or ask Claude for fewer bulk operations at once.
- **Everyone who signs in has the same permissions.** All clients share one password and one API key, so nobody has their own permissions, and a write shows the API key's identity in Gorelo (`created_by_name` of `create_ticket_comment` sets a display name only, the author stays the API). This is a design limit: connect only people you trust and give the key only the scopes you need.
- **You cannot create a contact that has a phone number and no email.** Gorelo's contract of 2026-12-20 allows it for a temporary contact (one without a client). `create_contact` does not support it yet: it always creates a contact for a client and requires `primary_email`. Prompt: "Add a temporary contact, with no client and a phone number instead of an email, to `create_contact` in `tools/contacts.py`. Follow `POST /v1/contacts` in `spec/spec_index.json` and the rules in `CONTRIBUTING.md`, add offline tests, and keep the existing tests passing."
- **The daily watcher fails.** It is optional. It needs `site.local.toml` with `alert_client_id` under `[watcher]` and its own file `/etc/gorelo-mcp/watcher.env`: [INSTALL step 7](docs/INSTALL.md#7-optional-the-daily-api-watcher), [The watcher failed](docs/TROUBLESHOOTING.md#the-watcher-failed).
- **The service warns about your password.** Use 16 characters or more. A shorter password starts with a warning ([INSTALL step 3.2](docs/INSTALL.md#32-edit-the-file)).
- **A tool is refused on purpose.** Deleting clients, tickets, agent assets, custom assets and contracts, and creating or revoking API keys, can never be called. The gated tools need `GORELO_ENABLE_DESTRUCTIVE` and `confirm=true`. These are safety limits, not bugs: [What it does not do, and how it stays safe](#what-it-does-not-do-and-how-it-stays-safe), [docs/GATED-TOOLS.md](docs/GATED-TOOLS.md).

## Documentation

| File | What it is for |
|---|---|
| [CHANGELOG.md](CHANGELOG.md) | What changed in each release. |
| [docs/INSTALL.md](docs/INSTALL.md) | Step-by-step install from a blank Debian 13 server. |
| [docs/OPERATIONS.md](docs/OPERATIONS.md) | Day-to-day tasks: health, logs, rotating secrets, backups. |
| [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md) | Symptom, cause and fix. |
| [docs/OVERVIEW.md](docs/OVERVIEW.md) | How the server works inside (for the curious and for developers). |
| [docs/tool-catalog.md](docs/tool-catalog.md) | Every tool, the Gorelo operation it uses and its required parameters. |
| [SECURITY.md](SECURITY.md) | How to report a security problem, and the threat model in short. |
| [CONTRIBUTING.md](CONTRIBUTING.md) | How to propose changes and run the offline tests. |
| [docs/API-OBSERVED-BEHAVIOR.md](docs/API-OBSERVED-BEHAVIOR.md) | Where the live Gorelo API differs from its published spec. |
| [docs/why/](docs/why/) | Why the design is the way it is. |

## License

MIT, see [LICENSE](LICENSE).

## Credits

Created by Ulises Paiz.

This project is not affiliated with, endorsed by or supported by Gorelo or Anthropic. "Gorelo" and "Claude" belong to their owners.
