# Gateway Server

> **Retired 2026-12-20.** Gateway's tools were split into dedicated MCP servers
> ([meta#72](https://github.com/awfulwoman/meta/issues/72)):
> [mcp-devops](https://github.com/awfulwoman/mcp-devops),
> [mcp-email](https://github.com/awfulwoman/mcp-email),
> [mcp-pim](https://github.com/awfulwoman/mcp-pim),
> [mcp-knowledge](https://github.com/awfulwoman/mcp-knowledge),
> [mcp-indieweb](https://github.com/awfulwoman/mcp-indieweb),
> [mcp-location](https://github.com/awfulwoman/mcp-location) and
> [mcp-ebay](https://github.com/awfulwoman/mcp-ebay). This repository is archived.

MCP server providing Claude Code access to personal services: OwnTracks location, eBay listings (read-only, via eBay's Browse API), micropub draft-post publishing ([micropub-server](https://github.com/awfulwoman/micropub-server)), and webmention review/reject/send ([webmention-server](https://github.com/awfulwoman/webmention-server)).

## Tools (13 total)

| Group | Tools |
|---|---|
| **OwnTracks** | `get_current_location`, `get_location_history`, `list_tracked_devices` |
| **Micropub** (draft posts on awfulwoman.com) | `create_post`, `update_post`, `get_post`, `list_posts`, `upload_media` |
| **Webmentions** (review/reject/send) | `list_webmentions`, `reject_webmention`, `send_webmentions` |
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

**HTTP mode** (stateless streamable HTTP server, default):
```bash
uv run gateway
# Serving /mcp at http://127.0.0.1:4000/mcp (POST, JSON responses; GET /mcp answers 405)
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

See
[`meta/specs/gateway/2026-07-19-docker-deployment-design.md`](https://github.com/awfulwoman/meta/blob/main/specs/gateway/2026-07-19-docker-deployment-design.md)
for the design and
[`docs/superpowers/plans/2026-07-19-docker-deployment.md`](docs/superpowers/plans/2026-07-19-docker-deployment.md)
for the implementation plan (container image, Ansible role, host migration).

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

## Configuration

All config via environment variables (or `.env` file):

| Variable | Description |
|---|---|
| `GATEWAY_MICROPUB__BASE_URL` | micropub-server URL (`https://indie.awfulwoman.com`), for the draft-post tools |
| `GATEWAY_MICROPUB__TOKEN` | micropub-server access token with scopes `draft update media` and no `delete` (make it with `micropub-server token --scope "draft update media"`), so agents can only create and edit drafts |
| `GATEWAY_WEBMENTIONS__BASE_URL` | webmention-server URL (`https://webmention.awfulwoman.com`), for the Webmention review tools |
| `GATEWAY_WEBMENTIONS__TOKEN` | webmention-server's admin API token (`ADMIN_API_TOKEN`). The tools only list, reject and send; approving stays with the owner at `/admin`, because a stranger's text reaches the agent. They never touch rules or delete records |
| `GATEWAY_SERVER__HOST` | HTTP server bind address (default 127.0.0.1) |
| `GATEWAY_SERVER__PORT` | HTTP server port (default 4000) |
| `GATEWAY_SERVER__AUTH_TOKENS` | Comma-separated bearer tokens required on `/mcp`. Each entry is `label:secret` (label names the caller in the usage log); a bare `secret` gets an auto label. Unset = auth disabled (startup warning). |
| `GATEWAY_USAGE_LOG__ENABLED` | Log one JSON line per `/mcp` request (default `true`). |
| `GATEWAY_USAGE_LOG__PATH` | Also append pure JSONL to this rotating file (unset = stdout only). |
| `GATEWAY_USAGE_LOG__MAX_BYTES` / `__BACKUPS` | Rotation size and kept-file count (defaults 10 MiB, 5). |

### Where Ansible runs

Through **playrunner** (`https://playrunner.<domain>`, REST only, no gateway
tools): a playbook is addressed by its path under `playbooks/` in reviewed
main, with tags, allowlisted extra vars, a limit and check mode validated at
submit; overlapping host sets are rejected with a 409 that names the blocker;
every caller is a per-agent token and every run records its actor. The
design is `meta/specs/playrunner/01-design.md`. The deployer that preceded it
— an ID-only catalog — is retired, and with it this repo's deployer tools.

## Usage logging

Every `/mcp` request emits one structured line via the `gateway.usage` logger —
to stdout prefixed `usage `, and to `GATEWAY_USAGE_LOG__PATH` as pure JSONL when
set.

```json
{"ts":"2026-09-10T19:33:54.796984Z","caller":"laptop","ip":"127.0.0.1",
 "ua":"claude-code/1.2","status":200,"duration_ms":9.4,
 "method":"tools/call","tool":"list_posts","args":{"limit":3},"rpc_id":1}
```

`caller` is the label of the matched `GATEWAY_SERVER__AUTH_TOKENS` entry, or
`null` for an unauthenticated / rejected request. `args` is the full tool
arguments object. A JSON-RPC batch logs one line per sub-call.
