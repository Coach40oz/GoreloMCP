# Troubleshooting

Find your symptom, check the likely cause, apply the fix. Commands run as root on the server. The service is `gorelo-mcp.service`; the first thing to look at is almost always its journal:

```bash
journalctl -u gorelo-mcp.service --since "30 minutes ago" --no-pager
```

## Quick table

| Symptom | Likely cause | Fix |
|---|---|---|
| `curl http://127.0.0.1:8765/mcp` prints `401` | Healthy. The endpoint wants a sign-in. | Nothing to fix. |
| The same `curl` prints `000` | The service is not running. | `systemctl status gorelo-mcp.service`, then read the journal. |
| Local `curl` prints `401` but the public address fails | The tunnel is down or points to the wrong place. | `systemctl status cloudflared.service`; check the hostname in the Cloudflare dashboard goes to `http://127.0.0.1:8765`. |
| Public address prints `530` or `502` (the page may mention Cloudflare error 1033) | Tunnel not connected, token wrong, or the service is down. | Same as above, and `journalctl -u cloudflared.service --no-pager | tail`. |
| The service restarts every 10 seconds and the journal says `refusing to start` | A setting in `.env` is missing or wrong, or the sign-in data cannot be used. | Read the message; it lists every problem. Fix `.env` and restart. |
| Status `226/NAMESPACE` | `.oauth-state` is missing in `/opt/gorelo-mcp/app` (the service writes only there; `.state` is the watcher's and its unit needs it). | Create both as in INSTALL step 2.3. |
| Status `203/EXEC` | The Python environment is missing or broken. | Rebuild it: INSTALL step 2.4. |
| claude.ai says it cannot connect to the server | Wrong URL, tunnel down, or the connector was added without `/mcp`. | See "Claude says it cannot connect" below. |
| claude.ai keeps asking you to sign in | The refresh did not work, or `PUBLIC_BASE_URL` does not match the address. | See "Sign-in loops" below. |
| The password page says too many attempts (HTTP 429) | Rate limit after wrong passwords. | Wait. See "Sign-in loops". |
| Tools are missing in Claude | Old conversation, toolset not enabled, or connector switched off for the chat. | See "Tools are missing" below. |
| The server registers a tool (the catalog and the `ready:` line say so) but the chat does not list it | The chat or the connector holds an older or smaller tool list than the server. | See "The chat does not show a tool that the server registers" below. |
| A program that calls the Claude API with the MCP connector gets HTTP 400 in a running conversation after a server update | The tool list changed inside the conversation (an update, a rollback, or a change of `GORELO_TOOLSETS` or `GORELO_ENABLE_DESTRUCTIVE`), and from Claude Opus 5.6 on the API refuses that. | Pin the tool list or start a new conversation: [INSTALL step 9.1](INSTALL.md#91-update). claude.ai and Claude Code need nothing. |
| The `ready:` line says `skills=5` (or more) but Claude lists no skills, or a new skill is missing | A client lists skills only on MCP revision 2026-07-28, and claude.ai can take up to a day to show a new skill and hours to show a change. | See "Skills do not show in Claude" below. |
| `curl` (or another hand-written client) to `/mcp` gets HTTP 400 when it sends `MCP-Protocol-Version: 2026-07-28` | Revision 2026-07-28 needs the `Mcp-Method` header (and `Mcp-Name` for `tools/call`) and a `_meta` envelope in the body. | See "A hand-written request gets 400" below. |
| The service restarts and the journal shows uvicorn's own error with exit status 3 and no `refusing to start` line | A port that cannot be bound (8765 already in use) is not a login gate refusal: uvicorn reports it itself and exits with status 3. A refusal of the gate (versions, limits) is one line ending `refusing to start` and exit status 1. | See "Port already in use" under "Service will not start". |
| Tool error `unknown parameter 'x'` or `missing required parameter 'x'` | The model used a name the tool does not have. The message names the nearest parameter and lists them all. | Nothing to fix: the model repeats the call. See "Parameter messages" below. |
| Tool error that reads `<tool>: read 'x' as 'y', but the call does not fit` | The model sent a name the tool does not have but can read as the real one, with a value of the wrong kind. The message says which value, never its content. | Nothing to fix: the model sends the real name with the right kind of value. See "Parameter messages" below. |
| Tool error `Another call on this record is still running. Nothing was written by this call. Try again later.` | A call waited 120 seconds for the record and the call before it was still running. | Nothing was written. Wait until the first call ends, then repeat once. See "A call waits for a record" below. |
| Tool error `An earlier call on this record was not confirmed by Gorelo, so it may still be applied. Nothing was written by this call.` | The call that held the record ended with a write Gorelo did not confirm, or was cancelled, while this call waited. | Read the record with a read tool, then do only what is still missing. See "A call waits for a record" below. |
| `close_out_ticket` says `billable_status_id: required here` | The call had no billable status. The tool never guesses it. | Ask the user for 1 Billable, 2 No charge or 3 Non-billable, then call again. Nothing was written. See "close_out_ticket messages" below. |
| `close_out_ticket` says the ticket `is already Closed` | Either this close-out was just done, or the ticket was closed earlier. | Check `list_time_entries` first. For a ticket that only needs time, follow the path in the message. See "close_out_ticket messages" below. |
| `close_out_ticket stopped at step 2 of 3 ...` (or step 1, or 3) | A step failed or Gorelo did not confirm it. The earlier steps stay written. | Do not call `close_out_ticket` again. Follow the `Next:` sentence of the message. See "close_out_ticket messages" below. |
| A list answer is cut in the chat, or Claude Code shows only its start and keeps the rest in a file | The answer is very long (about 50 KB or more) and the client keeps only the first part. | Read `count`, `has_more` (or `truncated`) and `next_cursor` at the start, then ask for fewer rows. See "A long list answer that a client cuts" below. |
| `list_alerts` answers with a `note` before the other keys | The call filtered by `client_ids`. Uptime and External alerts carry no client id, so the filter may leave them out. | Follow the note: list types 1 and 4 without `client_ids`, then match `UptimeId` with `list_uptime_checks`. |
| Tool error `HTTP 403 ... does not have the 'Project' scope` (or `Forms`, or `Documents`) | The Gorelo key lacks that scope. The error names the missing access (read, write or delete) when Gorelo gives it. | Grant the scope on the key in Gorelo, or remove that toolset. |
| Tool error `HTTP 403 ... does not have the 'Documents' scope with read access (Documents:read)` | The Gorelo key lacks the `Documents` scope. | Grant the scope on the key in Gorelo, or take `documents` out of `GORELO_TOOLSETS`. |
| `health_check` returns `ok: false` with status 401, or a tool error `HTTP 401` | Gorelo did not accept the API key. | Check `GORELO_API_KEY`, and set `GORELO_BASE_URL` to the host of your account's region. See "API key rejected (HTTP 401)" below. |
| The start line `gorelo-mcp settings: api_host=...` does not name the host of your account's region | `GORELO_BASE_URL` is blank (the US host) or names another host | Set `GORELO_BASE_URL` to the host of your region (INSTALL step 3.3) and restart. |
| Copilot Studio or ChatGPT cannot connect, claude.ai works | The host the client is sent back to is not in `MCP_EXTRA_REDIRECT_DOMAINS`. | See "Copilot Studio cannot connect" below. |
| Tool error `Gorelo is rate limiting requests (HTTP 429)` | Gorelo limits the whole API key to about 6 requests in a burst, then about 1 per second, shared by everything that uses it. | Wait a minute and repeat. See "Gorelo errors". |
| Tool error `unexpected response shape; refusing to guess` | Gorelo changed its API. | Run `health_check`; look for a new release (INSTALL step 9) and check the watcher. |
| Tool error `Gorelo's web firewall blocked this request (HTTP 403, HTML block page)`, or `create_document` or `update_document` refuses a title, alternate name or body that holds text the firewall blocks | A web firewall in front of Gorelo's API refused the request before Gorelo saw it, so nothing was saved. Since 2026-12-17 it blocks text shaped like an HTML event handler, `on<word>=` (for example `onboot=1`). | Reword it, for example `onboot: 1` or `Start at boot: Yes`, and call again. A document is sent whole on every update, so text already stored in it is reworded with one more `update_document` edit. |
| Tool error `Phone number is not valid for the specified country code` | Gorelo checks that a number is a real one for the region. A fictional number such as 5555550142 (area code 555) is refused for region `US`. | Use a real number with a real area code, for example 2025550142, and the two-letter region (`US`). |
| Tool error saying Gorelo did not confirm a write | A timeout or error after sending a change. It may or may not have been applied. | Check with a read (ask Claude to look the record up) before repeating it. |
| Tool error from `create_ticket` that says `The ticket may or may not have been created.` | The create got no answer (a timeout, a lost connection or a 5xx answer), and a create that got no answer can still have been applied. | Look for the ticket with `search_tickets` first. If it is not there, repeat with exactly the same arguments and the same `idempotency_key`. See "Ticket creates, comment edits and invoice numbers" below. |
| `Request cancelled` and no other text after a `create_ticket` call | The client cancelled the call before an answer came. A cancelled call shows no error of this server and no key, and the ticket may still have been created (one case, checked on 2026-12-15). | Look for the ticket with `search_tickets` first. Repeat only if the first call carried an `idempotency_key` that Claude chose, with exactly the same arguments and that key; without one, a repeat makes a second ticket if the first exists. See the same section. |
| Tool error from `create_ticket` that says `This key was already used for a create with other arguments` | The `idempotency_key` belongs to an earlier create with different arguments, and that create may have made its ticket. | Look for that ticket first; use another key (or none) only for a different ticket. See the same section. |
| Tool error from `create_ticket` with `HTTP 409, code 070205` | Gorelo is still working on the first call with that key; nothing new was created. | Repeat in a few seconds with exactly the same arguments and the same key. See the same section. |
| Tool error from `update_ticket_comment` that says `not a private note` | Only a private note can be edited; a public comment may already have been emailed (one posted with `send_email` false is refused as well). | Post a new comment, or ask the user. See the same section. |
| Tool error from an invoice tool that names `display_number` | The number is blank, has outer spaces, is too long, or another invoice already has it, or the invoice is no longer a Draft. | Choose another number, or leave `display_number` out. See the same section. |
| The journal shows `ip=127.0.0.1` on `authorize outcome=` lines | The server does not see the visitor's real address, so the password limits count everyone together. | See "The journal shows ip=127.0.0.1" below. |
| A delete, void, `create_approved_invoice`, `approve_invoice`, `create_contract`, `update_contract` or `share_document` tool does not exist | The destructive switch is off (the default), or it lists other names. | See INSTALL step 8.2 if you really need it. |
| A document tool is missing | The `documents` toolset is off (the default). | Add `documents` to `GORELO_TOOLSETS`. A non-blank GORELO_TOOLSETS replaces the default set: list every toolset you want, for example `core,tickets,time,billing,uptime,documents`; see "Document tools" below. |
| `systemctl --failed` lists `gorelo-changelog-watch.service` | The watcher exited with 1 or 3. | See "The watcher failed". |
| An invoice you voided is still open in your accounting system | Gorelo says a void is sent to the accounting system, but the copy was still open a few minutes after a void in one test. | Check the invoice in the accounting system, and void it there by hand if it is still open. |

## Claude says it cannot connect

Work from the inside out.

1. The service: `systemctl is-active gorelo-mcp.service` must print `active`. If not, see "Service will not start".
2. Local endpoint: `curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8765/mcp` must print `401`.
3. The tunnel: `systemctl is-active cloudflared.service` must print `active`, and the Cloudflare dashboard should show the tunnel as Healthy. If the tunnel service keeps stopping, read `journalctl -u cloudflared.service --no-pager | tail -n 20`. A token error means the token in `/etc/cloudflared/tunnel.env` is incomplete or from a deleted tunnel.
4. The hostname: in the dashboard, the public hostname must point to the service `http://127.0.0.1:8765` (type HTTP, not HTTPS).
5. The public address: `curl -s -o /dev/null -w '%{http_code}\n' https://your-host/mcp` must print `401`. Also try `curl -s https://your-host/.well-known/oauth-authorization-server`; it should print JSON mentioning your host. If the JSON shows a different host, `PUBLIC_BASE_URL` in `.env` is wrong: fix it and restart.
6. The connector: the URL in claude.ai must be exactly `https://your-host/mcp`, with `https` and with `/mcp`.
7. If a Cloudflare Access policy or a WAF rule sits in front of the hostname, it blocks claude.ai before it reaches the sign-in page. Remove it for this hostname; the server has its own sign-in.

## Copilot Studio cannot connect

The same steps apply to ChatGPT (the host to add is `chatgpt.com`) and to any other client that signs in over OAuth. The symptom: the client says it cannot connect or cannot register, and claude.ai still works. The server only sends a sign-in code to claude.ai, claude.com, localhost and the domains you list in `MCP_EXTRA_REDIRECT_DOMAINS`.

1. Read what the server saw:

   ```bash
   journalctl -u gorelo-mcp.service --since "30 minutes ago" --no-pager | grep -E "register outcome|redirect_not_allowed|blocked_redirect"
   ```

   A line `register outcome=refused reason=redirect_not_allowed redirect=<host> ip=...` means the client tried to register with a redirect on a host that is not allowed. The host after `redirect=` is the one to add. Use exactly that host, never a guess: Microsoft documents `https://global.consent.azure-apim.net/redirect/<connector>`, but the host can differ by Microsoft cloud. Other reasons on that line (`redirect_not_https`, `redirect_userinfo`, `redirect_fragment`, `redirect_scheme`) mean the address itself is not acceptable, and no setting changes that. A line `authorize outcome=blocked_redirect ... redirect=<host>` means a client that registered earlier was sent to a host that is no longer allowed.
2. Add the host to `/opt/gorelo-mcp/app/.env`, for example `MCP_EXTRA_REDIRECT_DOMAINS=global.consent.azure-apim.net` (a comma list for several), then `systemctl restart gorelo-mcp.service`. The start line must show it: `journalctl -u gorelo-mcp.service --since "1 minute ago" --no-pager | grep "gorelo-mcp settings"` prints `extra_redirect_domains=...` with your host. A change takes effect only at a restart.
3. Each entry also admits its subdomains and receives sign-in codes, so add the most specific host and nothing broader (see [SECURITY.md](../SECURITY.md)). An entry the server refuses (a scheme, a path, a port, a wildcard, an IP address or `localhost`) stops the service with `MCP_EXTRA_REDIRECT_DOMAINS entry '...'` in the journal: fix the entry.
4. If the journal shows no `register` line at all, the request did not reach the login code. Either it never arrived (a Cloudflare bot or WAF rule in front of the hostname can block the back end of a vendor: check the security events of that hostname), or the MCP framework refused it before this server saw it (a registration whose `grant_types` lack `authorization_code` is one; the server cannot log that). A registration whose `grant_types` lack `refresh_token` is refused by this server and does leave a line, `register outcome=refused reason=grant_types`.
5. A form in the client that insists on a manual client id and secret cannot be served: this server supports dynamic client registration only.
6. If you remove an entry later, the clients that registered on it stay stored but their next sign-in is refused (`authorize outcome=blocked_redirect`). `scripts/oauth_state.py purge --stale` removes idle ones ([OPERATIONS.md](OPERATIONS.md)). Removing a domain stops new sign-ins only; see [OPERATIONS.md](OPERATIONS.md#sign-out-all-claude-sessions), "Sign out all Claude sessions", to cut off a connected client.

## API key rejected (HTTP 401)

`health_check` returns `ok: false` with status 401 (its error ends with a hint that names the Gorelo host the server called, `GORELO_API_KEY` and `GORELO_BASE_URL`), or another tool fails with `HTTP 401`. Work through it in this order:

1. The key itself: it is complete (no `Bearer ` in front, no quotes or spaces, nothing cut off when it was pasted), it was not revoked or deleted in Gorelo, and it is in `GORELO_API_KEY` of `/opt/gorelo-mcp/app/.env`. A value that is not a key at all gets a 401 whose body is Gorelo's gateway JSON (`{"error": "Invalid or missing API key format", ...}`), not a normal Gorelo answer; the hint is added for that too.
2. The region: `GORELO_BASE_URL` must be the host of the region your Gorelo account is hosted in. The server calls `https://api.usw.gorelo.io/v1` when the variable is blank; an account hosted in Australia needs `GORELO_BASE_URL=https://api.aue.gorelo.io`. Edit `.env`, run `systemctl restart gorelo-mcp.service`, then check the start line (see "The API host is not the one of your region" below): `api_host` there must be the host of your region.
3. Open a NEW conversation and run `health_check` again. If it still answers 401, check steps 1 and 2 again.
4. The watcher is separate. It has its own key file, `/etc/gorelo-mcp/watcher.env`, which can carry the same `GORELO_BASE_URL` line. An alert refused with HTTP 401 names the host the watcher called.

## The API host is not the one of your region

The start line names the host the server calls. The server logs it before any API call, so read it in the journal:

```bash
journalctl -u gorelo-mcp.service --no-pager | grep "gorelo-mcp settings" | tail -n 1
```

If the start line's `api_host` is not the host of the region your Gorelo account is hosted in (US `api.usw.gorelo.io`, Australia `api.aue.gorelo.io`):

1. Set `GORELO_BASE_URL` in `.env` to the host of your region (INSTALL step 3.3). Blank is the US host.
2. Restart the service with `systemctl restart gorelo-mcp.service`, then read the start line again: it must now name the host of your region.

## Document tools

- A document tool answers `HTTP 403 ... does not have the 'Documents' scope with read access (Documents:read)` (Gorelo code `080203`): the key lacks the `Documents` scope. When Gorelo names the missing access (read, write or delete), the error names that access too. Grant it in Gorelo (no restart needed) or take `documents` out of `GORELO_TOOLSETS`.
- `update_document` is refused when the refusal says that an attachment "would be removed": the attachment list replaces the whole list in Gorelo, so a list that leaves out a current attachment is refused. Ask Claude to read the document with `get_document` first and send the complete list, name the attachment to remove in `remove_attachment_names`, or empty the list through `clear_fields`.
- A document write fails with "Gorelo did not confirm" or an answer that does not show the change: it may have been applied. Ask Claude to read the document with `get_document` before repeating it.
- A restored document is at the top level, not under its old parent. `archive_document` archives the document together with every document under it, at any depth, and `restore_document` brings back only the document itself: the documents that were under it stay archived, so restore each one you need. Note the parent first.
- `move_document` is refused, with nothing sent, when the move changes the client and the document or any document under it has a public link or is published to the client portal. Ask Claude to turn sharing off with `unshare_document` on each one, then move it again. A move within the same client is not checked.
- `share_document` does not exist: it needs `GORELO_ENABLE_DESTRUCTIVE` to switch it on (`1`, or a list that names `share_document`), the `documents` toolset, and `confirm=true` on every call.

## Sign-in loops

The access token of a first sign-in lasts 30 days; after its first refresh, claude.ai refreshes it by itself about once an hour, without asking you for the password. If it asks you to sign in again, the refresh did not work. Common causes:

- You ran `revoke-all`, or restored an older backup of `.oauth-state`. Signing in again once is the normal fix.
- `PUBLIC_BASE_URL` was changed. Everything signed in before must sign in again, and the new value must match the public address exactly.
- The state file was deleted. Sign in again.
- The password page loops back: the password is wrong, or it contains a stray space from copying. Paste it again without spaces.

To see what happened, look at the journal for `authorize outcome=`, `token outcome=` and `access outcome=` lines. If you see `wrong_password` or `rate_limited`:

- Five wrong passwords from one address in 15 minutes block that address for a while. Wait for the `retry_in=` seconds.
- Thirty wrong passwords from all addresses in an hour block every new sign-in, even with the right password, until the older ones age out (up to an hour). Existing sessions are not affected. Restarting the service clears the counters at once.

Then, in claude.ai: Settings, Connectors, open the connector, disconnect and connect again, and enter the password.

## The journal shows ip=127.0.0.1

The wrong-password limits count visitors by the address the server sees. The `authorize outcome=` lines of the consent page in `journalctl -u gorelo-mcp.service` carry that address as `ip=`. For a visit that came through the tunnel it should be a public address. If it is `127.0.0.1`, all visitors look like one, so five wrong passwords from anyone would lock out everyone, and the journal cannot tell you who tried.

1. Make sure you test through the public address: `curl -s -o /dev/null https://your-host/authorize`, then `journalctl -u gorelo-mcp.service --since "1 minute ago" --no-pager | grep "authorize outcome="`. A request sent to `http://127.0.0.1:8765` directly always shows `127.0.0.1`, which is correct.
2. Check that `cloudflared` runs on the same machine as the service and that the public hostname in the dashboard points to `http://127.0.0.1:8765` (INSTALL step 5.2). The server reads the address the tunnel forwards only from a connection that comes from the same machine; a different proxy or a tunnel on another host hides it.
3. If you put another proxy in front of the tunnel, remove it, or accept that the limits cannot tell visitors apart.

## Tools are missing

1. Open a NEW conversation. Tool lists are read when a conversation starts, so an old one does not see new tools.
2. Make sure the connector is switched on for that conversation.
3. Check the `ready:` line: `journalctl -u gorelo-mcp.service --no-pager | grep ready | tail -n 1`. The `toolsets=` part must contain the toolset you expect (`projects`, `forms` and `documents` are off by default; see INSTALL step 8). The `tools=` number must match [tool-catalog.md](tool-catalog.md).
4. Delete, void, approved-invoice, contract-write and sharing tools only exist when `GORELO_ENABLE_DESTRUCTIVE` switches them on: `1` for all of them, or a list that names the tool. The `gorelo-mcp gated tools:` line in the journal and the `gated_tools` field of `health_check` say which are on.
5. After you change `.env`, restart the service: `systemctl restart gorelo-mcp.service`.

## The chat does not show a tool that the server registers

The server and the chat can disagree. The server registers its tools when it starts. claude.ai keeps the tool list it read from the server, an open chat keeps the list it started with, and the connector can hide single tools. So a tool can exist on the server and still be missing in a chat.

How to tell. Ask Claude to run `health_check` and read `version`. Then read the `ready:` line of the journal: `journalctl -u gorelo-mcp.service --no-pager | grep "gorelo-mcp ready" | tail -n 1`. Its `version=` and `tools=` are what the server registers; compare `tools=` with [tool-catalog.md](tool-catalog.md) for your toolsets. If the chat lists fewer tools than `tools=` says, or lacks a tool that the catalog lists for your toolsets, the chat holds an older or smaller list. (Servers older than 1.7.0 print no `version=` and `health_check` has no `version`; use the `tools=` number alone.)

Do these in order and stop when the tool appears:

1. Confirm the server version. The `version` of `health_check` and the `version=` of the `ready:` line must both be the version you installed or updated to (INSTALL step 9). If they are older, the server has not been updated or was not restarted: finish the update first, then continue.
2. In claude.ai: Settings, Connectors, open the connector, disconnect it and connect it again, so claude.ai reads the tool list again. Enter the password if it asks.
3. Start a new chat. An open chat keeps the tool list it started with, so it never sees a tool added after that.
4. Check the per-tool switches of the connector in claude.ai (the connector's settings list its tools). A tool switched off there is hidden from the chat even though the server registers it. Switch it on.
5. For a gated tool (a delete, void, approved-invoice, contract-write or sharing tool), check `GORELO_ENABLE_DESTRUCTIVE` as [GATED-TOOLS.md](GATED-TOOLS.md) says. The `gorelo-mcp gated tools:` line of the journal and the `gated_tools` field of `health_check` name the gated tools that are on; a tool that is not named there is not registered, and `.env` needs its name (or `1`) and a restart.

## Skills do not show in Claude

From 2.0.0 the server hands out skills (see [INSTALL.md](INSTALL.md) step 8.4). Work through these in order and stop when they show:

1. Read the ready line: `journalctl -u gorelo-mcp.service --no-pager | grep "gorelo-mcp ready" | tail -n 1`. `skills=N` must count the skills you expect (5 are shipped, plus the ones of your own folder, minus any of yours that replace a shipped one by name). Ask Claude to run `health_check` and read `skills` as well. `skills=0` means that none could be built: look for `gorelo-mcp skills: no skills are served` in the journal.
2. Look for the warnings of a skill that was left out: `journalctl -u gorelo-mcp.service --no-pager | grep "gorelo-mcp skills"`. A line `left out <folder> in <path>: <reason>` names the skill folder and what is wrong (the folder name differs from the `name` in `SKILL.md`, no description, a file that is too large, a symbolic link at any depth, a hard link, a hidden file or folder whose name starts with a dot, more than 512 files). A line that says a skill is "below the top level" means a skill folder sits inside another one: move it up so it is directly in the skills folder. A line `site folder <path> is absent` is only information: your own folder does not exist, and the shipped skills are served. A bad skill never stops the server; fix it and restart.
3. A change in the folder needs `systemctl restart gorelo-mcp.service`, because the folders are read once, at start.
4. Check the folder's permissions: the service user must read it. Use `root:gorelo-mcp`, mode 0750 on folders and 0640 on files, and keep the folder out of `/home` (INSTALL step 8.4).
5. A client sees skills only when it speaks MCP revision 2026-07-28. A client on an older revision keeps working with every tool but lists no skills. Nothing on the server changes that.
6. Wait and start a new chat. claude.ai can take up to a day to show a new skill, and hours to show a changed one. Open a new chat after the wait, because an open chat keeps the list it started with.

## A hand-written request gets 400

A request that carries `MCP-Protocol-Version: 2026-07-28` is served without a handshake, and it must be complete in itself. The answer is HTTP 400 when it lacks any of these:

- in the body, `params._meta` holding `io.modelcontextprotocol/protocolVersion` and `io.modelcontextprotocol/clientCapabilities`. Without the envelope the answer is HTTP 400 with JSON-RPC code `-32602` and the message `params._meta must be an object carrying the required 'io.modelcontextprotocol/protocolVersion' and 'io.modelcontextprotocol/clientCapabilities' envelope keys`; with `_meta` but one key missing it is the same 400 and code, and the message `params._meta is missing the required envelope key(s): <the key>`;
- the header `Mcp-Method`, equal to the `method` of the body. A missing or different header is HTTP 400 with code `-32020` and the message `mcp-method header does not match the request body's method`; for `tools/call` also the header `Mcp-Name` with the tool name, else the same 400 and code with `mcp-name header does not match the request body's 'name' parameter`.

The envelope is checked first: a request that lacks both the envelope and the `Mcp-Method` header gets the `-32602` answer, and the `-32020` one only after the envelope is added. (A request with no valid token gets `401` before either check.)

Real clients (claude.ai, the MCP libraries) send all of this. A `curl` health check that sends no `MCP-Protocol-Version` header, or one of an older revision, is not affected, and a `curl` with no token still prints `401` first. If you only want to know that the server is up, `curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8765/mcp` printing `401` is enough. A client on revision 2025-11-25 or older still starts with `initialize`, gets an `Mcp-Session-Id` and sends it back.

## Parameter messages

From 2.0.0 a call with a wrong parameter name gets a plain message that names the tool and the nearest real parameter, for example `unknown parameter 'ticketid'. Did you mean 'ticket_id'?`, followed by the list of the parameters of the tool; a missing one reads `missing required parameter 'name'.` On a read tool an exact rename is accepted without a message: a single `x_id` where the tool takes `x_ids`, and the names listed in the CHANGELOG (`comment`, `body_html` or `text` for `body` on `create_ticket_comment`, and so on); the journal then has an INFO line `parameter renamed: tool=... alias=... real=...`. On a write tool a single `x_id` is refused, with the message that the tool takes `x_ids`, a list (the message says when that list replaces what is stored), because a single id might have meant "add" and the list would silently drop the others. The model reads the message and repeats the call, so there is nothing to fix on the server.

A single id under the wrong name also works from a Claude chat, which sends the value of a name the tool does not declare as text (`client_id=123` arrives as the text "123"). After the rename, and only then, text that is exactly one whole number in its plain form (no sign, space, leading zero, decimal point or separator) is read as that number. Any other text there ("123,456", "[123]", a name) gets one plain message that shows the list form, for example `list_documents: parameter 'client_id' takes one id, a whole number such as 123, and was given other text; for several ids use 'client_ids' with a list such as [123, 456].`

A value of the wrong type sent under a renamed name gets one plain message that names the name that was sent, the real name and the position and kind of each wrong value (never the value). It ends with what works. When the renamed parameter is the one that failed, it reads, for example, `Call again with 'related_items' and a JSON list.` When another parameter failed and the renamed one was fine, it reads, for example, `Fix 'user_ids' as named above, and send 'started_from' under its real name 'started_since'.` The advice to send a number without quotes is given only for a value that was sent as text. Two names that both mean one parameter are refused with the message that says to send only the real one.

The help "Did you mean" does not point to the opposite action or to the other end of a date range, and does not take the id of one kind of record for another. So it does not offer `contact_id` for `contract_id` (nor the reverse), `client_id` for `client_type_id`, `service_line_id` for `remove_service_line_ids`, `secondary_email` for `remove_secondary_email` or `tag_ids` for `add_tag_ids`, and the same holds for the words `exclude`, `except`, `detach`, `drop`, `unlink`, `unassign` and `unset`. A name that ends in `from`, `since`, `after` or `start` gets the parameter with the same stem that is the lower end, and one that ends in `to`, `before`, `until` or `end` the upper end, for example `Did you mean 'payment_date_since'?` for `payment_date_from`; when only the other end is close, no name is offered and the list of parameters follows. Two `remove_` names are compared by the record they name, so `remove_line_ids` is not offered for `remove_ticket_ids`. This holds whatever toolsets are on. Related names are still offered, for example `lead_assignee_id` for `assignee_id`, and a name that holds all the words of the other is matched even across records, so `project_task_id` is still offered `project_id`. On a write tool, a name that points to a list says whether that list replaces the stored one, for example `This tool takes 'tag_ids', a list that replaces the whole list.` When a list replaces, the model must send it complete: the stored entries and the new one. A list for what to remove, add, update or clear (`remove_line_ids`) never replaces the stored list. An edit in the form of Claude's own edit tool (`old_string`, `new_string`, `replace_all`) sent to `update_document` gets a plain message: each `find` must occur once in the document, there is no replace all, and several places need one edit each (or the whole new text in `body`). Again, the model repeats the call and there is nothing to fix on the server.

## A call waits for a record

Seventeen tools read a record and then write from what they read: `update_document`, `restore_document_version`, `update_contract`, `update_item`, `update_client`, `update_client_location`, `update_invoice`, `approve_invoice`, `delete_invoice`, `update_ticket_comment`, `update_project_comment`, `update_task_comment`, `update_ticket`, `close_out_ticket`, `update_uptime_check`, `update_contact` and `update_contact_tag`. Each of them holds one lock for the record it works on, from its first read to its read-back. A second call on the same record waits for the first, then runs on what the first one stored, or is refused by the tool's own check (for example for a list that would drop the first call's entry). Two different records never wait for each other, and `update_ticket` and `close_out_ticket` share the lock of a ticket. Waiting is not an error, and a waiting call has written nothing.

A wait can still end in one of two messages. In both, the waiting call wrote nothing.

- **`Another call on this record is still running. Nothing was written by this call. Try again later.`** The call waited 120 seconds (two minutes) and the call before it was still running, for example because Gorelo answered slowly or many calls queued on one record. Only the wait is limited, never the work of the call that holds the record. What to do: wait until the first call has ended (ask Claude to read the record with its `get_` tool), then repeat the call once. If it comes back every time, look in the journal for a request that hangs.
- **`An earlier call on this record was not confirmed by Gorelo, so it may still be applied. Nothing was written by this call. First check the record with a read tool, then do only what is still missing.`** The call that held the record ended with a write that Gorelo did not confirm (a timeout, a lost connection or an answer that could not be read), or it was cancelled, while this call was already waiting. Its write may still land a moment later, and what this call would have read could miss it, so this call did not run. What to do: read the record (for a ticket `get_ticket`, for a close-out also `list_time_entries`), see what is stored and do only what is missing. Do not repeat the call without looking. A call that starts after the first one has ended runs normally, and an ordinary error or refusal of the first call does not stop the ones that wait.

What the lock does not cover: it works inside this one server process, which serves every chat. It does not see a change made in the Gorelo app, by an automation rule or by another API client between the read and the write of a tool. A tool that sends one plain partial change takes no lock. A list that the model sends complete, such as `tag_ids`, `group_ids`, `watcher_ids` or `contact_ids`, is still replaced as sent, so two calls that each add one entry to it can still lose one: read the record, then send the whole list.

## close_out_ticket messages

`close_out_ticket` logs time, adds an optional private note and sets the status of one ticket, in that order. It checks everything before it writes anything. These are the messages you may meet.

- **`billable_status_id: required here, 1 Billable, 2 No charge or 3 Non-billable; ask the user which (a default set on the ticket, if any, is in get_ticket, BillingOverride). Nothing was written`** The call had no billable status. The tool never guesses it. Ask the user which of the three. The ticket's own default may be offered, but the user decides. Then call again. A repeat is safe: nothing was written.
- **`ticket_id: ticket <number> (status <name>) is already Closed. If this close-out was just done, nothing is left to do: check list_time_entries. ...`** If the close-out was just done, for example by a call that ran at the same moment, nothing is left to do: look at `list_time_entries`. If the ticket only needs time, do not call `close_out_ticket`: ask the user, then run three calls one after the other, never side by side. First `update_ticket` to an open status other than New with `send_email=false`. Then `create_time_entry` (Gorelo refuses time on a closed ticket). Then `update_ticket` back to the status id and the `closed_on` that the message names (the ticket's own `ClosedOn`). That keeps the closing date and emails nobody. Reopen the ticket and call `close_out_ticket` only when it should count as closed today, because the tool stamps today as the closing date.
- **`... is already Closed and has no client, and Gorelo refuses time on a ticket without a client ...`** No time can be logged on this ticket, open or closed. Do not reopen it for that. Ask the user.
- **`... already has time entry <id> on this ticket that starts at <time>, and a repeat of this tool would log the time twice. Nothing was written. ...`** The same user already has an entry with that start. If it is the same work, check `list_ticket_comments` and `get_ticket` first and do only what is missing: `create_ticket_comment` for the note and `update_ticket` for the status. The message names the `status_id` of the call, and its `send_email` when it was given. If it is other work, give a different `started_on`.
- **Other refusals before any write** (an unknown `status_id`, status New for a ticket that has left New, text the web firewall blocks in `note` or `time_comment`) say `Nothing was written` and name the parameter to change.
- **`close_out_ticket stopped at step 2 of 3 (private note): ...`** A step failed or Gorelo did not confirm it. The steps before it stay written, nothing is retried and nothing is undone. The message lists `Done:` (what was written, with ids), `Not done:` and `Next:`. When the time entry was logged, a `Time entry warning:` or `Time entry note:` sentence carries what Gorelo said about that entry (for example about the service line or billing): give it to the user. `Next:` names the steps that are still open, in order, with the values of the call for the status step, for example `set the status with update_ticket (status_id=4, send_email=false)`. A step that Gorelo did not confirm is checked first with the read tool the message names. `(fix what is named above)` appears only when there is something to fix; after a rate limit or a connection that was never made, the same values go in again. Never call `close_out_ticket` again after a stop: it would log the time a second time.

## A ticket is missing from search_tickets with exclude_closed

`exclude_closed` is for open tickets: it leaves out Closed tickets by status. A ticket that was closed once and is open again is kept, because Gorelo keeps the close time (`ClosedOn`) of a ticket after it is reopened, and the tool does not look at that time when the status settles the question. Versions before 2.0.0 left such a ticket out.

- With no `status`, or with a `status` given by name whose base status is not Closed, the search is settled by status and no close time is checked. A ticket in Solved, or in any other status that is not Closed, is listed too.
- With a status id, the base status is not read, so the tool still drops tickets that have a close time. It does the same with a Closed status, and when the search could not be narrowed by status. The `note` then says `exclude_closed left out N of the tickets read because they have a ClosedOn time; a ticket that was closed and reopened keeps that time, so repeat without exclude_closed if one is missing`. If a ticket you expect is not there, repeat the search without `exclude_closed`, or give the status by name.
- `exclude_closed` cannot be combined with `closed_since` or `closed_before`: they keep only tickets with a close time, so use one of them.

## A long list answer that a client cuts

Some clients keep only the start of a very long answer. Claude Code shows the first 2 KB of an answer of about 50 KB or more and puts the rest in a file. A paged list starts with `count`, `total_count`, `has_more` and `next_cursor`, and a scan (such as `search_tickets`) with `count`, `total_count` and `truncated`; the filters and the notes follow, and the rows come last. Three kinds of answer differ. An unpaged list is `items` and then `count`. `list_agent_apps` and `list_agent_patches` have no `count`, and show `has_more` and `next_cursor` before the rows only when the call gave `page_size` or `cursor`. `client_device_report` starts with `devices_total` and `scan_truncated`, but `healthy_count`, `unknown` and `note` come after the device lists: when that answer was cut, read the rest of it before you report.

What to do when an answer was cut:

1. Read `has_more` or `truncated` first. Do not report the rows you can see as the whole list.
2. When `has_more` is true, call the same tool again with `cursor` set to `next_cursor` and exactly the same filters. A scan whose `truncated` is true stopped at its limit: narrow the filters.
3. To get answers that are not cut, ask for a smaller `page_size`, a narrower filter, or `view` `summary` where the tool has it (`list_tickets`, `search_tickets`, `list_agents`, `search_agents` and `list_invoices`). The summary row of a ticket holds `CcContactIds`.

## Gorelo errors

Errors from Gorelo come back to Claude in plain words and name the parameter to fix. Four you will meet:

- **403 with a missing scope** (message `API key does not have '<Scope>' scope`): the key lacks a permission. Open the key in Gorelo and add the named scope, or remove the toolset that needs it from `GORELO_TOOLSETS`. After editing the key in Gorelo you do not need to restart the server. After editing `.env`, you do.
- **429 rate limit**: Gorelo limits the whole API key, not each endpoint: about 6 requests in a burst, then about 1 request per second, shared by everything that uses the key at the same time (a script or a second connector on the same key counts too). The server already spaces its requests to that limit, and when Gorelo answers 429 every request that is waiting backs off together, and the one that got the 429 waits and retries up to 5 times, with at most 30 s of Retry-After waits (time queued behind other requests is not counted). A read that Gorelo answers with a 502, 503 or 504, or that cannot connect, is tried once more after 2 seconds. A change, an upload or the invoice PDF export is never sent again on its own after anything but a 429 (Gorelo did not process a 429), so a change that may have been applied is never repeated. If a change cannot connect to Gorelo at all, the error is a connection error that says nothing was sent, so repeating it is safe. If the error still appears, wait a minute and repeat, and avoid asking Claude for many large bulk operations at once.
- **`delete_contact` refused (HTTP 409)**: Gorelo does not delete a contact that is the primary or a secondary contact of a ticket that is not closed (its message says how many tickets). Nothing was deleted. Reassign the contact on those tickets, or close them, then ask again. A "no contact has the id" error means the contact is already gone.
- **401 or "invalid API key"** from Gorelo: Gorelo did not accept the key. Work through "API key rejected (HTTP 401)" above: set `GORELO_BASE_URL` to the host of your region and check the key in `.env`. To use a new key, create it in Gorelo and follow "Rotate the Gorelo API key" in [OPERATIONS.md](OPERATIONS.md#rotate-the-gorelo-api-key).

Start every investigation by asking Claude to run `health_check`. It tells you whether Gorelo answers and whether the server understands the answer.

## Ticket creates, comment edits and invoice numbers

These errors come from version 1.7.5 and later. The quoted texts are what the tools say; `<key>` stands for the key of that call and `<number>` for a number.

- **A ticket create that was not confirmed or was cancelled.** `create_ticket` always sends an idempotency key (a new random one for every call, or the `idempotency_key` Claude passes). When the create gets no answer, the error ends: `The ticket may or may not have been created. Look for it first with search_tickets (this call's client_id, and its title or a distinctive part of it as query). If it is there, use it. If it is not there, or you cannot tell, call create_ticket again with exactly the same arguments plus idempotency_key="<key>" within 24 hours: if the first call did create it, Gorelo returns that ticket instead of a second one.` What it means: a timeout, a lost connection or a 5xx answer leaves the write unconfirmed. A call that the client cancels shows no such error: Claude sees only `Request cancelled`, never the text above or the key, and one create that the client cancelled was applied (a single case, checked on 2026-12-15). What to do: let Claude look for the ticket first. Repeat only with exactly the same arguments and the same key: Gorelo then returns the first ticket (the result carries a `note` that says so), whereas a new key makes a second ticket if the first one exists. After a cancelled call that is possible only when the first call carried an `idempotency_key` that Claude chose; without one, a repeat makes a second ticket if the first exists. The 24 hours are Gorelo's published text and were not tested here.
- **A key used with other arguments** (HTTP 400, code `070101`). The error is Gorelo's own text about `Idempotency-Key`, followed by: `This key was already used for a create with other arguments, and that call may have created its ticket: look for that ticket first with search_tickets. To repeat that call use exactly its arguments with this key; for a different ticket call create_ticket with another idempotency_key or none.` What it means: the key was already used for a create with a different body, and that create may have made its ticket. What to do: find that ticket first. Do not change the key just to get past the error.
- **409 while the first request still runs** (code `070205`): `Gorelo rejected create_ticket (HTTP 409, code 070205): it is still working on the first call with this idempotency_key, so nothing new was created. Call create_ticket again in a few seconds with exactly the same arguments plus idempotency_key="<key>": it then returns that ticket.` This follows Gorelo's published text and was not tested here. Nothing new was created; wait a few seconds and repeat with the same arguments and key.
- **A ticket number that is taken** (`create_ticket` with `number`, HTTP 409): the error ends `number: ticket number <number> is already used by another ticket, so nothing was created; get_ticket(ticket_id="<number>") finds that ticket. Choose a number no ticket has, or omit number for automatic numbering.` Nothing was created.
- **A comment that cannot be edited.** `update_ticket_comment` edits a private note only. For a public comment Gorelo answers HTTP 409 (code `070206`) and the error ends: `This comment is not a private note, so it cannot be edited (a public comment may already have been emailed). Post a new comment or ask the user. get_ticket_comment shows the comment's ConversationType. Nothing was changed.` For another 409 it ends: `Only a private note can be edited. Gorelo refuses a public comment (it may already have been emailed), a side-conversation comment and an approval comment, and, for a signed-in technician, a note written by someone else. It does not say which of these this was: get_ticket_comment shows the comment's ConversationType and Author. Nothing was changed.` What to do: post a new comment instead, or ask the user. Only the public case was tested; the other causes follow Gorelo's published text.
- **An invoice number that is taken, or refused.** `create_invoice`, `create_approved_invoice` and `update_invoice` take `display_number`, the invoice number exactly as it should read. The tool refuses these before any request: `display_number: must not be blank; omit it to take the next automatic invoice number`, `display_number: must not start or end with spaces (Gorelo trims them); give the number exactly as it should read` and `display_number: at most 100 characters (21 while QuickBooks is connected), got <length>`. `update_invoice` changes the number only while the invoice is a Draft: on another status the error says `Gorelo changes the invoice number only while the invoice is a Draft. Omit display_number to change the other fields. Nothing was changed.` If Gorelo itself refuses the number (an error that names `display_number`), the published causes are that another invoice of the account already has the number (Void and Deleted invoices count too, so a number that was used once stays taken for good) and, while QuickBooks is connected, a number longer than 21 characters, which the tool cannot check. Neither the status code nor the wording of such a refusal was tested here. Choose a number no invoice has had (at most 21 characters with QuickBooks), or leave `display_number` out to take the next automatic number. An invoice with a custom number has no bare `Number`, so `list_invoices` finds it with `query`, and `delete_invoice` needs its `invoice_id`.

## Service will not start

Read the journal first:

```bash
systemctl status gorelo-mcp.service --no-pager
journalctl -u gorelo-mcp.service --since "10 minutes ago" --no-pager | tail -n 30
```

Look for `refusing to start`. Then:

- **Settings errors.** One message lists every problem at once, for example `missing or blank required environment variable(s): PUBLIC_BASE_URL, MCP_AUTH_PASSWORD`, or an unknown toolset name (the message lists the valid names), or a bad value for `GORELO_ENABLE_DESTRUCTIVE` (use `1`, a comma list of gated tool names, or leave it blank; for a list the message names each bad name and lists the valid ones), or a bad `PUBLIC_BASE_URL` (it must be `https` and only the address of the server: no path or `/mcp`, no query, no user name or password), or a bad address in `GORELO_BASE_URL` (`GORELO_BASE_URL must start with https://`, or a host that is not under `gorelo.io`), or a bad entry in `MCP_EXTRA_REDIRECT_DOMAINS` (`MCP_EXTRA_REDIRECT_DOMAINS entry 'localhost' must not be localhost`). Edit `/opt/gorelo-mcp/app/.env`, fix every item, run `systemctl restart gorelo-mcp.service`.
- **Sign-in data problems** (the message mentions the OAuth state file, its folder or its lock). Another process may hold the lock (a second copy of the service, or the `oauth_state.py` script): look at `ps aux | grep -E "main.py|oauth_state"` and stop it. Or the file is damaged, or owned by root. Do NOT delete or edit it. Check it with:

  ```bash
  cd /opt/gorelo-mcp/app
  runuser -u gorelo-mcp -- env PYTHONDONTWRITEBYTECODE=1 .venv/bin/python scripts/oauth_state.py check
  ```

  If it says the file is owned by another user, fix the owner: `chown -R gorelo-mcp:gorelo-mcp /opt/gorelo-mcp/app/.oauth-state`. If the file is truly damaged, restore it from your last backup (OPERATIONS, Backups). As a last resort you can move the file away; everyone then signs in again.
- **Login gate message** (an unchecked `fastmcp` or `mcp` version): the Python packages do not match this version of the server, for example `mcp 1.30.0 is installed but the gate was checked only against 2.4.x; ...; refusing to build the consent gate on an unchecked framework; rebuild them from the lock file with `uv sync --frozen` in the app directory (docs/INSTALL.md step 2.4 or 9.1), then restart`, followed by `; refusing to start`. Rebuild them exactly as locked: INSTALL step 2.4 (`uv sync --frozen`), then restart. Version 2.0.0 prints this one line, and no `Traceback`, also when the new code finds the packages of 1.7.5.1 (a venv that was not rebuilt: `fastmcp 3.4.11 is installed but the gate was checked only against 4.2.x; ...`), because it checks the versions before it loads anything of the new framework. If the versions pass but a framework import still fails, the line reads `the installed packages do not match this version of the server (ModuleNotFoundError: ...); rebuild them from the lock file with ...; refusing to start`, and the fix is the same. Versions before 1.7.5 do not show this message after an update that skipped `uv sync --frozen` (INSTALL 9.1): they print a `Traceback` ending in `ImportError: cannot import name 'RequestBodyLimitMiddleware'` in a restart loop. The cause and the fix are the same: `uv sync --frozen`, then restart.
- **Status `226/NAMESPACE`:** create the missing folders: `install -d -m 0700 -o gorelo-mcp -g gorelo-mcp /opt/gorelo-mcp/app/.oauth-state` and `install -d -m 0755 -o gorelo-mcp -g gorelo-mcp /opt/gorelo-mcp/app/.state`.
- **Status `203/EXEC`:** `/opt/gorelo-mcp/app/.venv/bin/python` is missing. Run INSTALL step 2.4.
- **Status `218/CAPABILITIES`, `SECCOMP` or a crash right after start, in an LXC container:** a setting in the sandbox drop-in is not allowed in your container. Find it by renaming the drop-in away and starting again: `mv /etc/systemd/system/gorelo-mcp.service.d/10-sandbox.conf /root/` then `systemctl daemon-reload && systemctl restart gorelo-mcp.service`. If that works, put the file back and delete lines from it one at a time (each setting is on its own line with a comment) until the service starts. Keep as many as you can.
- **Port already in use** (`address already in use`, exit status 3, uvicorn's own line and no `refusing to start`): another program uses port 8765. `ss -ltnp | grep 8765` shows which one.

## Permission denied on a file under /opt/gorelo-mcp/app after an update

A command run as root with a restrictive umask (for example a bare `umask 077` left set in your shell) can leave new code or venv files unreadable to the service. Repair the code and the venv, and leave `.env`, `.oauth-state` and `.state` as they are:

```bash
cd /opt/gorelo-mcp/app
find . -path ./.env -prune -o -path ./.oauth-state -prune -o -path ./.state -prune -o -path ./site.local.toml -prune -o -exec chmod u=rwX,go=rX {} +
systemctl restart gorelo-mcp.service
```

Then run `ls -ld .env .oauth-state .state site.local.toml` and confirm they are unchanged (`.env` mode 0640 root:gorelo-mcp, `site.local.toml` mode 0640 root:gorelo-mcp, `.oauth-state` mode 0700 gorelo-mcp, `.state` mode 0755 gorelo-mcp). In new shells, run `umask` and expect `0022`.

## The watcher failed

`systemctl --failed` lists `gorelo-changelog-watch.service`. Read why:

```bash
journalctl -u gorelo-changelog-watch.service --since "1 day ago" --no-pager
systemctl status gorelo-changelog-watch.service --no-pager | grep -E "status=|Main PID"
```

| Exit code | What it means | What to do |
|---|---|---|
| 1 | Gorelo changed its API (a changelog entry or the live API description). An alert was posted in Gorelo, or the journal says it could not be. | Follow "When the watcher reports an API change" in [OPERATIONS.md](OPERATIONS.md#when-the-watcher-reports-an-api-change). |
| 2 | News that is not about the API. Not a failure: the unit is not marked failed. | Nothing to fix. |
| 3 | A check could not complete. | Find the `ERROR` line in the journal. It names the failing part. |

Common causes of exit 3 or a start failure:

- Exit 3 with `ERROR site config ... file not found`, `missing key [watcher] alert_client_id` or `still holds the placeholder`: `/opt/gorelo-mcp/app/site.local.toml` is missing, lacks `alert_client_id` under `[watcher]`, or still has the value from `site.example.toml`. Recreate it as in INSTALL step 7.2. The watcher needs only that one key. Check the owner and mode: `root:gorelo-mcp 0640`.
- Network: the server could not reach the changelog or the Gorelo API description. Try again later with `systemctl start gorelo-changelog-watch.service`.
- A file in `.state/` cannot be read, usually because someone ran the watcher as root: `chown -R gorelo-mcp:gorelo-mcp /opt/gorelo-mcp/app/.state`. If a state file is damaged, deleting it makes the watcher start from a fresh baseline.
- The unit fails at once with `Failed to load environment files` (`/etc/gorelo-mcp/watcher.env` is missing) or `226/NAMESPACE` (`/opt/gorelo-mcp/app/.state` is missing). Create the missing one as in INSTALL step 7.
- Exit 1 with a message that the alert could not be posted: the API key in `/etc/gorelo-mcp/watcher.env` is missing or wrong, or it lacks the scope to create alerts. The change is remembered as pending, and the next run tries again. If the message is an HTTP 401 and your account is not hosted in the US, the watcher called the US host (its default): put `GORELO_BASE_URL=https://api.aue.gorelo.io` (or the host of your region) in `/etc/gorelo-mcp/watcher.env` too. The message names the host it called.

After you fix it, clear the failed mark and run it once more:

```bash
systemctl reset-failed gorelo-changelog-watch.service
systemctl start gorelo-changelog-watch.service || true
systemctl show -p ExecMainStatus --value gorelo-changelog-watch.service
```

The last command prints the script's exit code: 0 nothing new, 1 an API change was found, 2 news that is not about the API, 3 the check failed.

## The live test harness will not start

This applies only to developers who run the scripts in `scripts/live/`. The harness reads `site.local.toml` and, before it writes anything (and in the smoke run), reads each configured client from Gorelo.

- `cannot start: client 1234 is named X, site config says Y` (exit 2): the id in `[clients]` belongs to a client with a different name than `test_client_name` or `second_client_name`. Fix the id or the name so they match exactly what Gorelo shows. Nothing was written.
- `cannot start: cannot check client 1234 ...`: Gorelo did not answer, or answered with an error such as 403 or 404. Check the API key, the id and the network.
- `cannot start: site config ...`: the file is missing, a key is missing (the harness needs every section except `[watcher]`; `[harness]` and the `[leftovers]` name rules are optional), a value is of the wrong type, the file is the example file itself, or a value is still a placeholder from `site.example.toml`.

## Still stuck

Collect the last 50 lines of the journal (`journalctl -u gorelo-mcp.service -n 50 --no-pager`). Remove anything that looks like a secret. Before you post the lines in a public issue, replace the record ids, the client ids and names, the IP addresses, the host names and the text of tool errors (a tool error can quote a name, a number or a date that the call was given, and Gorelo's own messages), or use private reporting (see [SECURITY.md](../SECURITY.md)). Then open an issue on the project's GitHub page with the lines, the Debian version and what you were doing.
