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
| `core` | yes | clients and their locations and custom fields, contacts, contact tags, agent assets (also `search_agents`, `list_agent_apps` and `list_agent_patches`) and custom assets (get, list, create, update, move), the feed of deleted records, groups and users, alerts, `health_check` |
| `tickets` | yes | tickets, SLA policies, comments (`update_ticket_comment` edits a private note), side conversations, approvals, attachments (`upload_attachment`) |
| `time` | yes | time entries, billing roles, work types |
| `billing` | yes | invoices (Drafts), items, categories, taxes, contracts |
| `uptime` | yes | uptime checks and maintenance windows |
| `projects` | no | projects, sections, tasks, comments and approvals; needs the `Project` scope |
| `forms` | no | forms, responses, submission links; needs the `Forms` scope |
| `documents` | no | documents: list, read, create, update, move, archive, restore, duplicate, versions, related items and a PDF export; needs the `Documents` scope. `share_document` and `remove_document_related_item` are gated |

The registry holds 166 tools: 148 regular tools (read and write) and 18 gated tools. With the default toolsets a server registers 103 tools, or 117 with the flag; with `all` it registers 148, or 166 with the flag. [docs/tool-catalog.md](docs/tool-catalog.md) lists every tool. The delete and void tools, `create_approved_invoice`, `approve_invoice`, `create_contract`, `update_contract`, `share_document` and `remove_document_related_item` are the gated tools: they do not exist unless `GORELO_ENABLE_DESTRUCTIVE` switches them on (`1` for all of them, or a comma list of tool names for just those, such as `delete_time_entry,delete_item`), and every call still needs `confirm=true`. They are off by default; [docs/GATED-TOOLS.md](docs/GATED-TOOLS.md) lists all 18 with what each one does and shows how to turn them on and back off ([docs/INSTALL.md](docs/INSTALL.md), step 8.2, too).

## Settings you may need

The full table is in [docs/INSTALL.md](docs/INSTALL.md), step 3. Besides the API key, the public address and the password:

| Variable | What it does |
|---|---|
| `GORELO_TOOLSETS` | Which toolsets exist. Blank is the default set above. A non-blank GORELO_TOOLSETS replaces the default set: list every toolset you want, for example `core,tickets,time,billing,uptime,documents`. Add `projects`, `forms` or `documents` only when your key has that scope. |
| `GORELO_ENABLE_DESTRUCTIVE` | Blank is off. `1`, or a comma list of gated tool names, switches the gated tools on. |
| `GORELO_BASE_URL` | The Gorelo API address. Blank is the US host (`https://api.usw.gorelo.io/v1`). For an account hosted in Australia use `https://api.aue.gorelo.io`. |
| `MCP_EXTRA_REDIRECT_DOMAINS` | Extra domains an AI client may be sent back to after it signs in. Blank is `claude.ai`, `claude.com` and `localhost` only. See below. |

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
