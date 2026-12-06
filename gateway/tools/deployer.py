"""Run and watch pre-declared Ansible deployments through the deployer.

The deployer (`awfulwoman/deployer`, deployed by `composition-deployer` in the
infra repo) is the privileged action surface for Ansible on this fleet:
deployments are declared in `deployments.yaml` beside the playbooks, and a
caller names an **ID**. There is no playbook, inventory, tags, extra vars or
command line to pass, which is why this replaced Semaphore's run and stop tools.

Two bearer tokens, both held by this process and never handed to a caller:
`read_token` watches (status, logs, events) and `deploy_token` starts and
cancels, and reads as well. Ansible output can contain a value a playbook
failed to mark `no_log`, so every piece of text returned here passes through
`redact`.

MCP is request/response, so the deployer's streams do not stream here: each
call returns one chunk together with the offset or sequence number to resume
from, and `run_wait` blocks for a bounded time and returns the run row. An
agent polls without holding a socket open.
"""
from __future__ import annotations

import json
import time

import httpx

from gateway.config import DeployerConfig
from gateway.tools import semaphore
from gateway.tools.redact import redact

READ = "read"
DEPLOY = "deploy"
ACTIVE = {"queued", "running"}

_config: DeployerConfig | None = None
_api: str = ""  # test override; production uses the config's base_url


def init(config: DeployerConfig, api_url: str = "") -> None:
    global _config, _api
    _config = config
    _api = api_url.rstrip("/") if api_url else ""


def _base_url() -> str:
    url = _api or (_config.base_url if _config else "")
    if not url:
        raise RuntimeError("Deployer not configured — set GATEWAY_DEPLOYER__BASE_URL")
    return url.rstrip("/")


def _token(kind: str) -> str:
    """The bearer token for this call, or a message naming the variable to set."""
    if not _config:
        raise RuntimeError("Deployer not configured — set GATEWAY_DEPLOYER__BASE_URL")
    name = "DEPLOY_TOKEN" if kind == DEPLOY else "READ_TOKEN"
    token = _config.deploy_token if kind == DEPLOY else _config.read_token
    if not token:
        raise RuntimeError(f"Deployer not configured — set GATEWAY_DEPLOYER__{name}")
    return token


def _client(kind: str) -> httpx.Client:
    return httpx.Client(
        base_url=_base_url(),
        headers={"Authorization": f"Bearer {_token(kind)}"},
        timeout=30,
    )


def _error_detail(r: httpx.Response) -> str:
    try:
        body = r.json()
    except ValueError:
        return r.text
    return body.get("error") or body.get("message") or json.dumps(body)


def _fail(r: httpx.Response, what: str) -> RuntimeError:
    """A 4xx/5xx as an exception whose text says what the caller can do."""
    if r.status_code == 409:
        active = r.json().get("active_run_id", "?")
        return RuntimeError(
            f"{what}: a run is already active ({active}). Deployments are "
            "serialised per host, not per id — watch it, or cancel it."
        )
    return RuntimeError(f"deployer API error {r.status_code}: {_error_detail(r)}")


def _get(path: str, kind: str = READ, params: dict | None = None) -> list | dict:
    with _client(kind) as c:
        r = c.get(path, params=params)
        if r.status_code >= 400:
            raise _fail(r, f"GET {path}")
        return r.json()


def deployments_list() -> str:
    """List the deployments this deployer may run, with the hosts each locks and
    its last run id. The catalog is the allowlist: a run names only an id from
    here, never a playbook or arguments."""
    return json.dumps(_get("/v1/deployments"))


def deployment_get(deployment_id: str) -> str:
    """Describe one deployment: summary, playbook, lock set, tags, extra vars
    and timeout. Read this before `deployment_run` if the id is not obvious."""
    return json.dumps(_get(f"/v1/deployments/{deployment_id}"))


def deployment_run(deployment_id: str, idempotency_key: str = "") -> str:
    """Start a deployment by id and return {"run_id", "state", "replayed"}.

    Pass an `idempotency_key` when the caller may retry: the same key against
    the same deployment returns the earlier run (200) instead of starting a
    second one, and it is scoped to the deployment and expires after 24 hours.
    A deployment already queued or running returns an error naming that run —
    the lock is per host, so a different deployment on the same host conflicts
    too.
    """
    headers = {"Idempotency-Key": idempotency_key} if idempotency_key else {}
    with _client(DEPLOY) as c:
        r = c.post(f"/v1/deployments/{deployment_id}/runs", headers=headers)
        if r.status_code >= 400:
            raise _fail(r, f"starting `{deployment_id}`")
        body = r.json()
    return json.dumps({
        "run_id": body.get("run_id"),
        "state": body.get("state"),
        # 200 means the idempotency key was seen before; 202 means a new run.
        "replayed": r.status_code == 200,
    })


def runs_list(deployment: str = "", limit: int = 20) -> str:
    """Recent runs, newest first, optionally filtered to one deployment. Each row
    carries state, rc, stats, git SHA, catalog hash, timings and who asked."""
    params: dict = {"limit": max(1, min(limit, 200))}
    if deployment:
        params["deployment"] = deployment
    return json.dumps(_get("/v1/runs", params=params))


def run_get(run_id: str) -> str:
    """One run: state (`queued`, `running`, `succeeded`, `failed`, `canceled`,
    `timed_out`, `errored`), return code, Ansible stats and timings. `errored`
    means the service could not start it or lost it to a restart."""
    return json.dumps(_get(f"/v1/runs/{run_id}"))


def run_log(run_id: str, offset: int = 0) -> str:
    """One chunk of the playbook's plain-text output, starting at byte `offset`.

    Returns {"run_id", "offset", "next_offset", "text"}: pass `next_offset`
    back to read the next chunk. `text` is masked; it is still secret-bearing,
    because a playbook can print a value it forgot to mark `no_log`.
    """
    with _client(READ) as c:
        r = c.get(f"/v1/runs/{run_id}/log", params={"offset": offset, "follow": 0})
        if r.status_code >= 400:
            raise _fail(r, f"reading the log of {run_id}")
        # The service counts bytes; redaction changes the text length, so the
        # next offset comes from the raw body, never from the masked string.
        next_offset = offset + len(r.content)
        text = r.text
    return json.dumps({
        "run_id": run_id,
        "offset": offset,
        "next_offset": next_offset,
        "text": redact(text),
    })


def run_events(run_id: str, after_seq: int = 0) -> str:
    """Newline-delimited run events with `seq` greater than `after_seq`.

    Returns {"run_id", "events", "next_seq", "finished"}. Pass `next_seq` back
    to continue; `finished` is true once the stream has delivered
    `run_finished`, after which nothing more will arrive. Each event names its
    type (`task_started`, `task_ok`, `task_failed`, …), host and task.
    """
    with _client(READ) as c:
        r = c.get(f"/v1/runs/{run_id}/events", params={"follow": 0})
        if r.status_code >= 400:
            raise _fail(r, f"reading the events of {run_id}")
        body = r.text
    events, next_seq, finished = [], after_seq, False
    for line in body.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue  # a partial line at the tail of a live stream
        if isinstance(event, dict) and event.get("seq", 0) > after_seq:
            events.append(event)
            next_seq = max(next_seq, int(event.get("seq", 0)))
            if event.get("type") == "run_finished":
                finished = True
    return json.dumps({
        "run_id": run_id,
        "events": events,
        "next_seq": next_seq,
        "finished": finished,
    })


def run_cancel(run_id: str) -> str:
    """Ask a queued or running deployment to stop. The runner is asked to cancel
    first and the process tree is killed after a grace period, so this returns
    without waiting: watch the run for its final state (`canceled`)."""
    with _client(DEPLOY) as c:
        r = c.post(f"/v1/runs/{run_id}/cancel")
        if r.status_code >= 400:
            raise _fail(r, f"cancelling {run_id}")
        return json.dumps(r.json())


def run_wait(run_id: str, timeout_s: int = 60) -> str:
    """Wait, up to `timeout_s` seconds, for a run to leave `queued`/`running`.

    Returns {"run", "waited_s", "timed_out_waiting"}. `timed_out_waiting` means
    the wait expired, not that the run timed out: call again with the same
    `run_id` to keep waiting.
    """
    timeout_s = max(0, min(int(timeout_s), 300))
    start = time.monotonic()
    deadline = start + timeout_s
    while True:
        run = _get(f"/v1/runs/{run_id}")
        waited = round(time.monotonic() - start, 1)
        if run.get("state") not in ACTIVE:
            return json.dumps({"run": run, "waited_s": waited,
                               "timed_out_waiting": False})
        if time.monotonic() >= deadline:
            return json.dumps({"run": run, "waited_s": waited,
                               "timed_out_waiting": True})
        time.sleep(min(2.0, max(0.1, deadline - time.monotonic())))


# The one Semaphore action that remains, and only because a catalog change is
# read when the service restarts. Constants, not parameters: a caller cannot
# choose a playbook, a template or an argument.
RELOAD_PROJECT = "infra"
RELOAD_TEMPLATE = "minipc-8gb-camina: core"
RELOAD_ARGUMENTS = ["--tags", "composition", "-e", "target_composition=deployer"]


def deployer_reload() -> str:
    """Reload the deployment catalog from reviewed main.

    A catalog change is read only when the service restarts, so this redeploys
    the deployer composition. There is nothing to pass: the template and its
    arguments are constants in this module, because starting an arbitrary
    Semaphore task is the capability these tools remove. An active deployment
    is drained before the container restarts, so this is safe while one runs.

    Returns the Semaphore task id. The redeploy takes a minute or two: poll
    `jobs_describe(project_id=1, job_id=<id>)` until its status leaves
    `running`, then `deployments_list` to see the new entry.
    """
    return semaphore.run_fixed_template(RELOAD_PROJECT, RELOAD_TEMPLATE, RELOAD_ARGUMENTS)


def register(mcp) -> None:
    for fn in [deployments_list, deployment_get, deployment_run, runs_list,
               run_get, run_log, run_events, run_cancel, run_wait, deployer_reload]:
        mcp.tool()(fn)
