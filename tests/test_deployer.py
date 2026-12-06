"""The deployer tools, against an in-process fake (see `_FakeDeployer` in
conftest). Field names follow the deployer's own API, which is the shape the
tools are written against."""
from __future__ import annotations

import json

import pytest

import gateway.tools.deployer as deployer
import gateway.tools.semaphore as semaphore
from gateway.config import DeployerConfig, SemaphoreConfig

DEPLOYMENT = {
    "id": "smoke-camina",
    "summary": "Harmless check that a deployment reaches camina and streams",
    "playbook": "/srv/infra/playbooks/utility/deployer-smoke.yaml",
    "hosts": ["minipc-8gb-camina"],
    "tags": None,
    "last_run": None,
}


@pytest.fixture
def dep(deployer_server):
    base_url, fake = deployer_server
    fake.reset()
    deployer.init(
        DeployerConfig(read_token=fake.read_token, deploy_token=fake.deploy_token),
        api_url=base_url,
    )
    return fake


# --- catalog ------------------------------------------------------------

def test_deployments_list_returns_the_catalog(dep):
    dep.seed_deployment(DEPLOYMENT)

    result = json.loads(deployer.deployments_list())

    assert [d["id"] for d in result] == ["smoke-camina"]
    assert result[0]["hosts"] == ["minipc-8gb-camina"]


def test_deployment_get_returns_one_entry(dep):
    dep.seed_deployment(DEPLOYMENT)

    result = json.loads(deployer.deployment_get("smoke-camina"))

    assert result["playbook"].endswith("deployer-smoke.yaml")


# --- starting runs ------------------------------------------------------

def test_deployment_run_starts_a_run_and_returns_its_id(dep):
    dep.seed_deployment(DEPLOYMENT)

    result = json.loads(deployer.deployment_run("smoke-camina"))

    assert result["state"] == "queued" and result["replayed"] is False
    assert dep.run_rows[result["run_id"]]["deployment"] == "smoke-camina"


def test_deployment_run_replays_an_idempotency_key_instead_of_restarting(dep):
    dep.seed_deployment(DEPLOYMENT)

    first = json.loads(deployer.deployment_run("smoke-camina", idempotency_key="k1"))
    # The run finished, so nothing else would block a second start.
    dep.run_rows[first["run_id"]]["state"] = "succeeded"
    second = json.loads(deployer.deployment_run("smoke-camina", idempotency_key="k1"))

    assert second["run_id"] == first["run_id"]
    assert second["replayed"] is True
    assert len(dep.run_rows) == 1


def test_deployment_run_names_the_active_run_it_collided_with(dep):
    dep.seed_deployment(DEPLOYMENT)
    active = json.loads(deployer.deployment_run("smoke-camina"))

    with pytest.raises(RuntimeError, match=active["run_id"]):
        deployer.deployment_run("smoke-camina")


# --- watching -----------------------------------------------------------

def test_runs_list_filters_to_one_deployment(dep):
    dep.seed_run({"run_id": "run-a", "deployment": "smoke-camina", "state": "succeeded"})
    dep.seed_run({"run_id": "run-b", "deployment": "camina-core", "state": "failed"})

    result = json.loads(deployer.runs_list("smoke-camina"))

    assert [r["run_id"] for r in result] == ["run-a"]


def test_run_get_returns_state_and_stats(dep):
    dep.seed_run({"run_id": "run-a", "deployment": "smoke-camina", "state": "failed", "rc": 2})

    result = json.loads(deployer.run_get("run-a"))

    assert result["state"] == "failed" and result["rc"] == 2


def test_run_log_resumes_from_the_offset_it_returns(dep):
    dep.seed_run({"run_id": "run-a", "deployment": "smoke-camina", "state": "running"},
                 log="PLAY [smoke]\nok: [camina]\n")

    first = json.loads(deployer.run_log("run-a"))
    second = json.loads(deployer.run_log("run-a", first["next_offset"]))

    assert first["text"].startswith("PLAY [smoke]")
    assert first["next_offset"] == len("PLAY [smoke]\nok: [camina]\n")
    assert second["text"] == ""


def test_run_log_masks_a_vault_blob_and_leaves_ordinary_lines_alone(dep):
    blob = "$ANSIBLE_VAULT;1.2;AES256;beanpod\n" + "ab" * 20 + "\n"
    dep.seed_run({"run_id": "run-a", "deployment": "smoke-camina", "state": "failed"},
                 log="TASK [preflight] ***\n" + blob)

    text = json.loads(deployer.run_log("run-a"))["text"]

    assert "<redacted: ansible-vault>" in text
    assert "TASK [preflight] ***" in text


def test_run_events_filters_by_seq_and_reports_when_finished(dep):
    events = [
        {"seq": 1, "type": "run_started"},
        {"seq": 2, "type": "task_ok", "task": "Read the host's kernel"},
        {"seq": 3, "type": "run_finished", "state": "succeeded"},
    ]
    dep.seed_run({"run_id": "run-a", "deployment": "smoke-camina", "state": "succeeded"},
                 events=events)

    first = json.loads(deployer.run_events("run-a"))
    second = json.loads(deployer.run_events("run-a", first["next_seq"]))

    assert [e["seq"] for e in first["events"]] == [1, 2, 3]
    assert first["next_seq"] == 3 and first["finished"] is True
    assert second["events"] == [] and second["finished"] is False


def test_run_wait_returns_a_terminal_run_without_waiting(dep):
    dep.seed_run({"run_id": "run-a", "deployment": "smoke-camina", "state": "succeeded"})

    result = json.loads(deployer.run_wait("run-a"))

    assert result["run"]["state"] == "succeeded"
    assert result["timed_out_waiting"] is False


def test_run_wait_reports_a_timeout_without_calling_it_a_failure(dep):
    dep.seed_run({"run_id": "run-a", "deployment": "smoke-camina", "state": "running"})

    result = json.loads(deployer.run_wait("run-a", timeout_s=0))

    assert result["timed_out_waiting"] is True
    assert result["run"]["state"] == "running"


def test_run_cancel_asks_the_service(dep):
    dep.seed_run({"run_id": "run-a", "deployment": "smoke-camina", "state": "queued"})

    result = json.loads(deployer.run_cancel("run-a"))

    assert result["state"] == "canceled"
    assert dep.cancels == ["run-a"]


def test_unknown_run_raises_with_the_services_message(dep):
    with pytest.raises(RuntimeError, match="404"):
        deployer.run_get("run-missing")


# --- reloading the catalog ----------------------------------------------

def test_deployer_reload_runs_the_one_fixed_template(semaphore_server, semaphore_token):
    base_url, fake = semaphore_server
    fake.seed_project(semaphore_token, {"id": 1, "name": "infra", "alert": True,
                                        "max_parallel_tasks": 1})
    fake.seed_template(semaphore_token, {"id": 3, "name": "minipc-8gb-camina: core",
                                        "playbook": "playbooks/hosts/minipc-8gb-camina/core.yaml",
                                        "description": "", "app": "ansible",
                                        "git_branch": "main"})
    semaphore.init(SemaphoreConfig(token=semaphore_token), api_url=base_url)

    result = json.loads(deployer.deployer_reload())

    assert result["template"] == "minipc-8gb-camina: core"
    assert result["task_id"]
    assert result["arguments"] == ["--tags", "composition", "-e", "target_composition=deployer"]
    # Semaphore's task-start body takes the arguments as a JSON array string.
    sent = fake._token_db(semaphore_token)["runs"][-1]
    assert json.loads(sent["arguments"]) == result["arguments"]
    assert sent["template_id"] == 3


def test_deployer_reload_refuses_a_template_it_cannot_find(semaphore_server, semaphore_token):
    base_url, fake = semaphore_server
    fake.seed_project(semaphore_token, {"id": 1, "name": "infra"})
    semaphore.init(SemaphoreConfig(token=semaphore_token), api_url=base_url)

    with pytest.raises(RuntimeError, match="minipc-8gb-camina: core"):
        deployer.deployer_reload()


# --- configuration ------------------------------------------------------

def test_unconfigured_base_url_says_which_variable_to_set():
    deployer.init(DeployerConfig())
    with pytest.raises(RuntimeError, match="GATEWAY_DEPLOYER__BASE_URL"):
        deployer.deployments_list()


def test_missing_deploy_token_says_which_variable_to_set():
    deployer.init(DeployerConfig(base_url="http://127.0.0.1:1", read_token="r"))
    with pytest.raises(RuntimeError, match="GATEWAY_DEPLOYER__DEPLOY_TOKEN"):
        deployer.deployment_run("smoke-camina")


def test_missing_read_token_says_which_variable_to_set():
    deployer.init(DeployerConfig(base_url="http://127.0.0.1:1", deploy_token="d"))
    with pytest.raises(RuntimeError, match="GATEWAY_DEPLOYER__READ_TOKEN"):
        deployer.deployments_list()


# --- registration -------------------------------------------------------

async def test_server_registers_the_deployer_tools():
    from gateway.config import Config
    from gateway.main import create_server
    names = {t.name for t in await create_server(Config(_env_file=None)).list_tools()}
    assert {"deployments_list", "deployment_get", "deployment_run", "runs_list",
            "run_get", "run_log", "run_events", "run_cancel", "run_wait",
            "deployer_reload"} <= names
