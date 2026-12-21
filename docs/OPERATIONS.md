# Operations guide

Day-to-day tasks for the person who runs the server. Run these as root on the server. It assumes you followed [INSTALL.md](INSTALL.md): the service is called `gorelo-mcp.service` and lives in `/opt/gorelo-mcp/app`.

## Check health

Quick checks, in order:

```bash
systemctl is-active gorelo-mcp.service cloudflared.service
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8765/mcp
curl -s -o /dev/null -w '%{http_code}\n' https://your-host/mcp
systemctl --failed --no-pager
```

You should see `active` twice, then `401` twice (healthy: the endpoint wants a sign-in), then `0 loaded units listed`. A `000` on the first `curl` means the service is down. A wrong answer on the second only means the tunnel is down.

Then, in a new Claude conversation, ask "Run health_check". `ok: true` means Claude reaches your server, and your server reaches Gorelo. Look at three more things in the answer: `version` is the server version (1.7.0 and later), `skills` is the number of skills the server hands out (2.0.0 and later), and `gated_tools` lists the gated tools that exist.

## Read the logs

```bash
journalctl -u gorelo-mcp.service --since today --no-pager     # everything today
journalctl -u gorelo-mcp.service -f                           # follow live (Ctrl+C to stop)
journalctl -u gorelo-changelog-watch.service --since today    # the API watcher
```

What normal looks like:

- At start: `gorelo-mcp settings: api_host=<host> extra_redirect_domains=<list or none>` (host names only: the Gorelo host this server calls, and the extra sign-in domains), `gorelo-mcp gated tools: none` (or the sorted names of the gated tools that exist), `oauth state loaded format=v2 (format=none before the first sign-in) clients=N access=N refresh=N pruned=N` and `gorelo-mcp ready: version=<version> toolsets=... skills=N destructive=False tools=N` (versions older than 2.0.0 print no `skills=`, and versions older than 1.7.0 no `version=`). `version` is the server version, and `health_check` returns the same text. `skills=N` is the number of skills the server hands out, and `health_check` returns it as `skills`; a skill that was left out has its own `gorelo-mcp skills: left out ...` line before the ready line ([TROUBLESHOOTING.md](TROUBLESHOOTING.md#skills-do-not-show-in-claude)). If `tools=N` is not what [tool-catalog.md](tool-catalog.md) lists for your toolsets, the environment is not what you think, and if the start line's `api_host` is not the host of your region, fix `GORELO_BASE_URL`.
- For every Gorelo request, one line: the tool, the operation (its method and path template), the path with the record ids in it, the status and the time taken, the attempts, and the names of the query parameters and body fields. That line holds no field or query value.
- A failed tool call whose error the tools translate into a ToolError (a Gorelo error, a spec violation or a bad value, which is nearly every failure) is logged by tool name only, as `Error calling tool '<name>'` at ERROR, with no traceback and no error text (FastMCP 4.2); any other exception is logged by FastMCP with its text and its traceback, except where the log filter below changes the record. A call whose arguments are rejected is a WARNING, `Invalid arguments for tool '<name>': ...`, whose detail the log filter cuts down. A call to a name the server does not have is answered without a log line. The error text the model gets can quote a value the call was given (for example a ticket reference, a status name, a date or a region code), list the valid choices (for example the ticket statuses) and pass on Gorelo's own message; the journal does not hold it for a ToolError. The log filter changes two kinds of record: a rejected call (FastMCP 3.4 logged the list of pydantic errors, each with the argument value under `input`; FastMCP 4.2 logs only the error types and how many there are) or a validation error is logged as a summary of its parameter names and error types, without the argument values and the traceback; an error that carries a summary (the custom field alarm of `update_client`, and the attachment refusals of `update_document`, `update_project_comment` and `update_task_comment`) is logged as that summary alone. Other errors are logged as they are, except that the filter redacts any `input_value=` text from a message.
- Sign-in lines such as `authorize outcome=approved`, `token outcome=issued` and `token outcome=refreshed`. In these lines a client id is cut to its first 8 characters. The `authorize` lines of the consent page and the `register` lines carry the visitor's IP address (`ip=`), and the lines for a valid request also name the client as it registered (`name=`). A request to `/authorize`, `/token`, `/register` or `/revoke` whose body is refused is logged as `body outcome=... path=... ip=...`, with the visitor's address. A registration refused for a redirect address and a blocked redirect are logged with the host of that address (`redirect=`). None of them carries a password or a token. The access token of a first sign-in lasts 30 days; after its first refresh, a session in use refreshes about once an hour. `access outcome=expired` followed by `refreshed` is normal.
- One access line from the web server for each HTTP request: the visitor's address, the method, the path and the query string in full, the HTTP version and the status. The query of a sign-in page carries the client id in full and the OAuth parameters; the password is typed into the form body, which is never logged.
- The API key and the password are never logged: no log line formats either of them, and the key is sent only in a request header.

What deserves attention:

- `wrong_password`, `rate_limited` or `register outcome=refused`: someone is guessing the password or probing registration. Look at the `ip=` value. If it is not you, use a longer password (below), and consider signing everyone out. One exception: `register outcome=refused reason=redirect_not_allowed redirect=<host>` can also be a client you meant to allow (ChatGPT or Microsoft Copilot Studio, for example). The host after `redirect=` is what `MCP_EXTRA_REDIRECT_DOMAINS` needs; see [TROUBLESHOOTING.md](TROUBLESHOOTING.md#copilot-studio-cannot-connect).
- `refusing to start`: the service is not running. See [TROUBLESHOOTING.md](TROUBLESHOOTING.md#service-will-not-start).
- A warning that the password is shorter than 16 characters: change it.
- `refresh_reuse_detected` (warning): an old refresh token was used again after its grace period. If you did not do anything unusual, sign everyone out and sign in again.

Logs older than the journal's size limit disappear on their own.

## Rotate the Gorelo API key

1. In Gorelo, create a new key with the same scopes. Leave the old key active for now.
2. Edit the key:

   ```bash
   nano /opt/gorelo-mcp/app/.env
   systemctl restart gorelo-mcp.service
   ```

3. Check the logs for the `ready:` line, then in a new Claude conversation run `health_check`: `ok: true` means Gorelo accepted the new key.
4. If you use the watcher, put the new key in its file too (it reads it on its next run):

   ```bash
   nano /etc/gorelo-mcp/watcher.env
   ```

5. Delete the old key in Gorelo.

## Change the password

1. Make a new one: `openssl rand -hex 24`. Keep it in your password manager.
2. Edit `MCP_AUTH_PASSWORD` in `/opt/gorelo-mcp/app/.env`, then `systemctl restart gorelo-mcp.service`.
3. Sessions that already exist keep working. The password is only asked when someone connects for the first time. To end them, sign everyone out (next section).

## Change which tools exist

Three lines of `/opt/gorelo-mcp/app/.env` decide what Claude can do, and each takes effect at the next start of the service:

- `GORELO_TOOLSETS` chooses the toolsets (blank is the default set; `documents`, `projects` and `forms` are off until you add them, and each needs its scope on the Gorelo key).
- `GORELO_ENABLE_DESTRUCTIVE` chooses the gated tools: blank or `0` is none, `1` is all of them, and a comma list of tool names is just those (`share_document` and `remove_document_related_item` need `documents` in `GORELO_TOOLSETS`).
- `MCP_EXTRA_REDIRECT_DOMAINS` chooses which other AI clients can finish a sign-in (see INSTALL step 6.1 and 6.2).

Edit the file, run `systemctl restart gorelo-mcp.service`, and read the start lines: `gorelo-mcp settings:`, `gorelo-mcp gated tools:` and `gorelo-mcp ready:`. A value the server cannot honor stops the start with an error that names it (`refusing to start`), and systemd then tries again every 10 seconds until you fix the file. Open a NEW conversation in Claude to see the new tool list.

## Sign out all Claude sessions

This is also how to cut off another client (ChatGPT, Copilot Studio) after you remove its domain from `MCP_EXTRA_REDIRECT_DOMAINS`, because removing the domain stops new sign-ins only.

Do this if you think someone else has the password or a token, or after you changed the password and want the old sessions gone. Every Claude connection must then sign in again.

The script `scripts/oauth_state.py` edits the sign-in data safely. It prints metadata only, never a token, a secret or a full client id: counts and dates (UTC), the type of a token (`pat_` or `prt_`, `other` for anything else), the first 8 characters of a client id or of a token family (the refresh tokens that one sign-in produced), the names clients registered with (cut to 40 characters) and the hosts of their redirect addresses, and, in `check`, the file's mode and owner, the path of the state directory and the state lock's status. To change anything it needs the lock that the running service holds, so it refuses (exit status 3, nothing changed) while the service runs. That is why you stop the service first.

```bash
cd /opt/gorelo-mcp/app
systemctl stop gorelo-mcp.service
runuser -u gorelo-mcp -- env PYTHONDONTWRITEBYTECODE=1 .venv/bin/python scripts/oauth_state.py revoke-all --apply
systemctl start gorelo-mcp.service
```

You should see the script print `verified=yes`, and then the service starts. Run it as `gorelo-mcp`, as shown, not as root: a root run leaves a file the service cannot write.

Do not delete the `.oauth-state` folder instead. It also holds the registrations of the Claude clients, and a missing file looks like a first start.

Other read-only commands that are safe while the service runs:

```bash
cd /opt/gorelo-mcp/app
runuser -u gorelo-mcp -- env PYTHONDONTWRITEBYTECODE=1 .venv/bin/python scripts/oauth_state.py check
runuser -u gorelo-mcp -- env PYTHONDONTWRITEBYTECODE=1 .venv/bin/python scripts/oauth_state.py inventory
runuser -u gorelo-mcp -- env PYTHONDONTWRITEBYTECODE=1 .venv/bin/python scripts/oauth_state.py purge --stale --plan
```

`check` should end with `result: ok`. `inventory` lists the clients and tokens. `purge --stale --plan` shows old entries that `purge --stale --apply` (service stopped) would remove.

## Backups

Everything except these four things comes back from git. Back these up:

| What | Where | If you lose it |
|---|---|---|
| Settings and secrets | `/opt/gorelo-mcp/app/.env` | Create a new Gorelo key and a new password. |
| Sign-in data | `/opt/gorelo-mcp/app/.oauth-state/` | Every Claude connection must sign in again. |
| Watcher settings | `/opt/gorelo-mcp/app/site.local.toml` (owner `root:gorelo-mcp`, mode 0640; the watcher needs only `[watcher] alert_client_id`) and `/etc/gorelo-mcp/watcher.env` (the key, and `GORELO_BASE_URL` for an account hosted in Australia) | Create them again from the examples. |
| Tunnel token | `/etc/cloudflared/tunnel.env` | Get a new token in the Cloudflare dashboard. |

A simple local backup (copy the archive to another machine afterwards, because a backup on the same disk does not survive the disk):

```bash
install -d -m 0700 /opt/gorelo-mcp-backups
( umask 077; tar -czf /opt/gorelo-mcp-backups/gorelo-mcp-$(date +%Y%m%d).tgz \
  /opt/gorelo-mcp/app/.env /opt/gorelo-mcp/app/.oauth-state \
  /opt/gorelo-mcp/app/site.local.toml /etc/gorelo-mcp/watcher.env /etc/cloudflared/tunnel.env )
ls -l /opt/gorelo-mcp-backups
```

The parentheses run `umask 077` in a subshell, so it applies to `tar` alone and is not left set in your shell (a bare `umask 077` would make later files you create, such as a `git checkout` of new code, unreadable to the service). (Leave out the files you do not have, such as the watcher files if you did not install the watcher; `tar` complains but still makes the archive of the others.) The archive holds secrets: keep it mode 600 in a mode 700 folder, and encrypt it if it leaves the server.

The sign-in data changes every time a session refreshes. A restored copy loses the sign-ins made after the backup was taken, and people just sign in again. To restore, stop the service, extract, fix the owners, and start it:

```bash
systemctl stop gorelo-mcp.service
tar -xzf /opt/gorelo-mcp-backups/FILE.tgz -C / opt/gorelo-mcp/app/.env opt/gorelo-mcp/app/.oauth-state
chown root:gorelo-mcp /opt/gorelo-mcp/app/.env && chmod 0640 /opt/gorelo-mcp/app/.env
chown -R gorelo-mcp:gorelo-mcp /opt/gorelo-mcp/app/.oauth-state
systemctl start gorelo-mcp.service
```

## When the watcher reports an API change

The watcher (if you installed it) checks Gorelo's changelog and the live API description every day. It posts one alert in Gorelo per new change (against the client set as `[watcher] alert_client_id` in `site.local.toml`, resource `gorelo-mcp`, severity 2), and the service run ends as failed so `systemctl --failed` shows it.

Exit codes of a run:

| Code | Meaning | Systemd treats it as |
|---|---|---|
| 0 | Nothing new. | success |
| 1 | An API change was found and an alert was posted (or could not be posted, and the journal says why). | failed |
| 2 | New changelog news that is not about the API. | success |
| 3 | A check itself failed (could not fetch, could not parse, or a config problem). | failed |

What to do after an exit 1:

1. Read the journal: `journalctl -u gorelo-changelog-watch.service --since today --no-pager`. It names a report file under `/opt/gorelo-mcp/app/.state/reports/`. Read that report: it says what changed. For a change of the API description the report also lists every description and summary text that changed (they state behavior, such as who is emailed, so read them as well as the shape diff) and the parts of the description that the index cannot record; if its "Description changes" section is a single line that starts with "Not compared", the raw copy `backups/swagger-latest.json` could not be used (it is missing, unreadable, not a raw spec, or not the file `spec/spec_index.json` was built from) and that line says why and how to compare by hand. To compare by hand, give `scripts/spec_diff.py` two raw spec files (the dated copy under `backups/` that the index was built from, and the saved live spec under `.state/spec/`): a raw file against a raw file shows every change, texts included, while the index keeps no texts, and an index written before version 1.7.5 keeps no header parameters either.
2. Run `health_check` in Claude and try the tools you use most. Most changes do not break the server: it refuses to guess, and shows `unexpected response shape; refusing to guess` for a response it does not understand, instead of returning wrong data.
3. Check the repository for a new release that supports the new API (see updating in [INSTALL.md](INSTALL.md#9-updating-to-a-new-version-and-rolling-back)). A new release updates the file the watcher compares with, which quiets the watcher.
4. The same change never alerts twice, and the failed mark does not last: the next daily run finds the change already reported, exits 0 and the unit is no longer failed, while the live contract can still differ from the one this server validates against (with `--quiet` that run prints nothing about it). The alert in Gorelo is the lasting signal, so deal with it, or update to a release that supports the new API, rather than wait for the unit to show it again. To clear the failed state at once: `systemctl reset-failed gorelo-changelog-watch.service`.
5. The watcher keeps its reports and saved API descriptions in `.state/`. Delete old ones by hand when they pile up.

For exit 3, read the `ERROR` line in the journal. An `ERROR site config ...` line means `site.local.toml` is missing, has no `alert_client_id` under `[watcher]`, still holds the example value, or is the example file itself: fix the file as in INSTALL step 7.2 and run the watcher again. Nothing is posted and nothing is remembered on that run. See also [TROUBLESHOOTING.md](TROUBLESHOOTING.md#the-watcher-failed).

To run the watcher by hand and see everything it does (this makes real requests, and posts an alert if something is new). Run it as `gorelo-mcp`, never as root, because a root run leaves root-owned files in `.state/` that the service cannot update:

```bash
(set -a; . /etc/gorelo-mcp/watcher.env; set +a; cd /opt/gorelo-mcp/app && runuser -u gorelo-mcp -- env PYTHONDONTWRITEBYTECODE=1 .venv/bin/python scripts/watch_gorelo_changelog.py; echo "exit status: $?")
```

## Check the security of the service

```bash
systemd-analyze security gorelo-mcp.service --no-pager | tail -n 3
```

The last line shows an overall exposure score. With the unit and the sandbox drop-in from this repository it is around 1.5 and says `OK`. A higher number or `MEDIUM`, `EXPOSED` or `UNSAFE` means a protection is missing: check that the drop-in is installed at `/etc/systemd/system/gorelo-mcp.service.d/10-sandbox.conf` and that you ran `systemctl daemon-reload` and restarted. The same command works for the watcher: `systemd-analyze security gorelo-changelog-watch.service --no-pager | tail -n 3`.

Also check the ownership once in a while:

```bash
stat -c '%U:%G %a %n' /opt/gorelo-mcp/app /opt/gorelo-mcp/app/.env /opt/gorelo-mcp/app/.oauth-state /opt/gorelo-mcp/app/.state
```

You should see `root:root` for the code folder, `root:gorelo-mcp 640` for `.env` and `gorelo-mcp:gorelo-mcp` for the other two.
