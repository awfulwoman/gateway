# Gateway Server + CLI tools

MCP server providing Claude Code access to personal services: email, Calendar (backed by real Apple Calendar via [apple-calendar-server](https://github.com/awfulwoman/apple-calendar-server)), Contacts (backed by real macOS Contacts via [apple-contacts-server](https://github.com/awfulwoman/apple-contacts-server)), Reminders (backed by real Apple Reminders via [apple-reminders-server](https://github.com/awfulwoman/apple-reminders-server)), an Obsidian vault, Karakeep bookmarks, OwnTracks location, issues (GitHub issues in the `awfulwoman/meta` repo), and eBay listings (read-only, via eBay's Browse API).

## Tools (76 total)

| Group | Tools |
|---|---|
| **Calendar** | `list_calendars`, `list_calendar_events`, `search_calendar_events`, `create_calendar_event`, `update_calendar_event`, `delete_calendar_event` |
| **Reminders** | `list_reminder_lists`, `list_reminders`, `create_reminder`, `complete_reminder`, `delete_reminder`, `search_reminders` |
| **Contacts** | `lookup_contact`, `search_contacts`, `list_contacts`, `create_contact`, `update_contact`, `delete_contact` |
| **Email** | `list_folders`, `list_emails`, `fetch_unread_emails`, `search_emails`, `fetch_email_body`, `mark_email_read` |
| **Obsidian** | `list_notes`, `read_note`, `search_notes`, `create_note`, `update_note`, `append_to_note`, `move_note`, `delete_note` |
| **Karakeep** | `search_bookmarks`, `get_bookmark`, `get_bookmark_content`, `create_bookmark`, `update_bookmark`, `attach_tags`, `detach_tags`, `list_tags`, `get_lists`, `create_list`, `add_to_list`, `remove_from_list` |
| **OwnTracks** | `get_current_location`, `get_location_history`, `list_tracked_devices` |
| **Deployer** (the ID-only Ansible path) | `deployments_list`, `deployment_get`, `deployment_run`, `runs_list`, `run_get`, `run_log`, `run_events`, `run_cancel`, `run_wait`, `deployer_reload` |
| **Semaphore** (Ansible Semaphore UI, read-only) | `projects_list`, `projects_search`, `workflows_search`, `pipelines_list`, `pipeline_jobs`, `jobs_describe`, `jobs_logs` |
| **Issues** (GitHub `awfulwoman/meta`; meta's hourly sweep adds them to the [Cross-Project Overview](https://github.com/users/awfulwoman/projects/4) board, which owns Status) | `list_issues`, `get_issue`, `create_issue`, `update_issue`, `delete_issue`, `add_issue_comment`, `add_checklist_item`, `toggle_checklist_item` |
| **eBay** (Browse API, read-only) | `get_ebay_listing`, `search_ebay` |

## Setup

```bash
# Install dependencies
uv sync

# Copy and fill in credentials
cp .env.example .env
$EDITOR .env
```

## Running

**SSE mode** (persistent HTTP server, default):
```bash
uv run gateway
# Listening at http://127.0.0.1:4000/sse
```

**stdio mode** (spawned on demand by Claude Code):
```bash
uv run gateway --transport stdio
```

## Running in Docker

```bash
docker build -t gateway .
docker run -d --name gateway -p 4000:4000 --env-file .env gateway
```

Contacts, Reminders, and Calendar are backed by apple-contacts-server /
apple-reminders-server / apple-calendar-server, reached over HTTP via
`GATEWAY_CONTACTS_SERVER__*` / `GATEWAY_REMINDERS_SERVER__*` /
`GATEWAY_CALENDAR_SERVER__*` — all three run natively on Malcolm (the always-on Mac,
for Contacts/EventKit access), not in this container. All three work the same in the
container as on macOS — no platform-specific dependency to exclude here. Mount
`GATEWAY_OBSIDIAN__VAULT_PATH` as a volume so notes persist across container restarts. See
[`meta/specs/gateway/2026-07-19-docker-deployment-design.md`](https://github.com/awfulwoman/meta/blob/main/specs/gateway/2026-07-19-docker-deployment-design.md)
for the design and
[`docs/superpowers/plans/2026-07-19-docker-deployment.md`](docs/superpowers/plans/2026-07-19-docker-deployment.md)
for the implementation plan (container image, Ansible role, host migration).

## apple-calendar-server setup (Calendar)

Calendar events are backed by real Apple Calendar (via `EventKit`), fronted by a
small authorised REST API — [apple-calendar-server](https://github.com/awfulwoman/apple-calendar-server) —
running natively on Malcolm, the always-on Mac (EventKit is macOS-only and needs a
logged-in GUI session for the Calendar permission grant, so it can't run in this
container). This replaced Google Calendar as the calendar backend, mirroring the
Reminders migration below: multiple calendars are first-class (see
`list_calendars`), and events created on any Apple device — not just through
Gateway — show up here too.

1. Deploy apple-calendar-server on Malcolm (see its own README, and the infra role
   `system-apple-calendar-server`).
2. Set `GATEWAY_CALENDAR_SERVER__BASE_URL` and `__BEARER_TOKEN` to match.

## apple-contacts-server setup (Contacts)

Contacts are backed by real macOS Contacts (via the `Contacts` framework), fronted by
a small authorised REST API — [apple-contacts-server](https://github.com/awfulwoman/apple-contacts-server) —
running natively on Malcolm, the always-on Mac (the Contacts framework is macOS-only
and needs a logged-in GUI session for the permission grant, so it can't run in this
container). This replaced Radicale as the contacts backend, mirroring the Reminders
migration below: contacts created via Siri, another device, or the Contacts app show
up here too, instead of only ever seeing writes that went through Gateway itself.

1. Deploy apple-contacts-server on Malcolm (see its own README, and the infra role
   `system-apple-contacts-server`).
2. Set `GATEWAY_CONTACTS_SERVER__BASE_URL` and `__BEARER_TOKEN` to match.

Unlike Reminders and Calendar, there's no offline-sync `/v1` API or LWW/tombstone
contract for Contacts — see
[`meta/specs/gateway/2026-07-19-radicale-contacts-reminders-design.md`](https://github.com/awfulwoman/meta/blob/main/specs/gateway/2026-07-19-radicale-contacts-reminders-design.md)
for the original Radicale-backed design this backend swap builds on.

## apple-reminders-server setup (Reminders)

Reminders are backed by real Apple Reminders (via `EventKit`), fronted by a small
authorised REST API — [apple-reminders-server](https://github.com/awfulwoman/apple-reminders-server) —
running natively on Malcolm, the always-on Mac (EventKit is macOS-only and needs a
logged-in GUI session for the Reminders permission grant, so it can't run in this
container). This replaced Radicale as the reminders backend so that reminders created
via Siri, the Reminders widget, or any Apple device show up through Gateway too,
instead of only ever seeing writes that went through Gateway itself.

1. Deploy apple-reminders-server on Malcolm (see its own README, and the infra role
   `system-apple-reminders-server`).
2. Set `GATEWAY_REMINDERS_SERVER__BASE_URL` and `__BEARER_TOKEN` to match.

The `/v1/reminders` JSON-HTTP sync API (`gateway/reminders/http.py`) and its own auth
(`GATEWAY_REMINDERS__API_TOKENS`) are unaffected by this — same offline-sync protocol
as before; only the storage backend behind `gateway/reminders/store.py` changed.

## Install as a launchd service (Mac)

```bash
./scripts/install_service.sh
```

This writes a launchd plist and starts the service. It will restart automatically on reboot.

To remove:
```bash
./scripts/uninstall_service.sh
```

## Claude Code integration

After running the service, register it at user scope (available across all projects). Use the CLI rather than editing config files directly — the `claude` CLI manages the internal storage format and may change it between versions.


```bash
claude mcp add --transport http gateway --scope user http://127.0.0.1:4000/mcp
```

Or for stdio mode (Claude Code spawns the process on demand):

```bash
claude mcp add --scope user gateway -- uv --project /path/to/gateway run gateway --transport stdio
```

## CLI (`gw`)

A command-line client for the same tools, useful for scripting or quick lookups
without going through Claude.

```bash
gw calendar list-events today
gw reminders list --list Shopping
gw bookmarks search "python"
```

Global options:

| Option | Env var | Default | Description |
|---|---|---|---|
| `--server` | `GATEWAY_URL` | `http://127.0.0.1:4000/mcp` | Gateway server URL |
| `--token` | `GATEWAY_TOKEN` | (none) | Bearer token, sent as `Authorization: Bearer <token>` — only needed if the server has auth enabled |

Command groups: `calendar`, `reminders`, `contacts`, `email`, `notes`, `bookmarks`,
`location`, `issues`. Run `gw --help` or `gw <group> --help` for the full list of
subcommands.

## Configuration

All config via environment variables (or `.env` file):

| Variable | Description |
|---|---|
| `GATEWAY_IMAP__HOST` | IMAP server hostname |
| `GATEWAY_IMAP__PORT` | IMAP port (default 993) |
| `GATEWAY_IMAP__USERNAME` | IMAP username |
| `GATEWAY_IMAP__PASSWORD` | IMAP password |
| `GATEWAY_OBSIDIAN__VAULT_PATH` | Absolute path to Obsidian vault |
| `GATEWAY_CALENDAR_SERVER__BASE_URL` | apple-calendar-server base URL (see apple-calendar-server setup above) |
| `GATEWAY_CALENDAR_SERVER__BEARER_TOKEN` | apple-calendar-server bearer token |
| `GATEWAY_KARAKEEP__BASE_URL` | Karakeep instance URL |
| `GATEWAY_KARAKEEP__API_KEY` | Karakeep API key |
| `GATEWAY_GITHUB__REPO` | Repo holding issues (default `awfulwoman/meta`), reached via the GitHub REST API. |
| `GATEWAY_GITHUB__TOKEN` | GitHub PAT with `Issues: Read and write` on that repo. |
| `GATEWAY_MICROPUB__BASE_URL` | micropub-server URL (`https://indie.awfulwoman.com`), for the draft-post tools |
| `GATEWAY_MICROPUB__TOKEN` | micropub-server access token with scopes `draft update media` and no `delete` (make it with `micropub-server token --scope "draft update media"`), so agents can only create and edit drafts |
| `GATEWAY_WEBMENTIONS__BASE_URL` | webmention-server URL (`https://webmention.awfulwoman.com`), for the Webmention review tools |
| `GATEWAY_WEBMENTIONS__TOKEN` | webmention-server's admin API token (`ADMIN_API_TOKEN`). The tools only list, reject and send; approving stays with the owner at `/admin`, because a stranger's text reaches the agent. They never touch rules or delete records |
| `GATEWAY_SEMAPHORE__BASE_URL` | Ansible Semaphore UI URL (`https://semaphore.<domain>`), for the read-only Semaphore tools (projects, templates, history, logs) |
| `GATEWAY_SEMAPHORE__TOKEN` | Semaphore API token (Bearer), minted under Admin → API Tokens in the Semaphore UI — not the admin password |
| `GATEWAY_DEPLOYER__BASE_URL` | deployer URL (`http://<camina tailnet address>:8096`), for running and watching deployments |
| `GATEWAY_DEPLOYER__READ_TOKEN` | deployer's read token: watch runs, logs and events |
| `GATEWAY_DEPLOYER__DEPLOY_TOKEN` | deployer's deploy token: start and cancel runs (and read) |

### Where Ansible runs

Only through the **deployer**. Its catalog (`deployments.yaml` in the infra
repo, beside the playbooks) is the allowlist, and every tool takes an ID: no
playbook, inventory, tags, extra vars or command line, and one run per host.
The Semaphore tools are read-only — they show the nightly runs, their history
and their logs — because a Semaphore task takes a template id plus arbitrary
arguments, which is exactly the capability the deployer removes. The Semaphore
UI keeps that ability for a human.

`deployer_reload` is the exception, and it has no parameters: the template and
its arguments are constants in `gateway/tools/deployer.py`. It exists because
the catalog is read once at start-up, so adding an entry means redeploying the
deployer, and without it an agent could run existing deployments but never add
one.

Every Ansible run has the vault unlocked, so a failing task can print a secret
into its log. `jobs_logs`, `jobs_describe`, `run_log` and `run_events` mask the
shapes that actually leak — dumped vault/PEM blobs — before returning them.
That is best-effort defence in depth, not a boundary: the boundary is the
catalog, and the fact that playbooks in this fleet never render a vaulted value
into a task result without `no_log: true` (`scripts/validate-secret-logging.py`
enforces it).
| `GATEWAY_SERVER__HOST` | SSE server bind address (default 127.0.0.1) |
| `GATEWAY_SERVER__PORT` | SSE server port (default 4000) |
| `GATEWAY_SERVER__AUTH_TOKENS` | Comma-separated bearer tokens required on `/mcp`. Each entry is `label:secret` (label names the caller in the usage log); a bare `secret` gets an auto label. Unset = auth disabled (startup warning). |
| `GATEWAY_USAGE_LOG__ENABLED` | Log one JSON line per `/mcp` request (default `true`). |
| `GATEWAY_USAGE_LOG__PATH` | Also append pure JSONL to this rotating file (unset = stdout only). |
| `GATEWAY_USAGE_LOG__MAX_BYTES` / `__BACKUPS` | Rotation size and kept-file count (defaults 10 MiB, 5). |

## Usage logging

Every `/mcp` request emits one structured line via the `gateway.usage` logger —
to stdout prefixed `usage `, and to `GATEWAY_USAGE_LOG__PATH` as pure JSONL when
set. `/v1/*` is not covered (it is slated for removal — see
[issue #1](https://github.com/awfulwoman/gateway/issues/1)).

```json
{"ts":"2026-09-10T19:33:54.796984Z","caller":"laptop","ip":"127.0.0.1",
 "ua":"claude-code/1.2","status":200,"duration_ms":9.4,
 "method":"tools/call","tool":"list_notes","args":{"limit":3},"rpc_id":1}
```

`caller` is the label of the matched `GATEWAY_SERVER__AUTH_TOKENS` entry, or
`null` for an unauthenticated / rejected request. `args` is the full tool
arguments object. A JSON-RPC batch logs one line per sub-call.
