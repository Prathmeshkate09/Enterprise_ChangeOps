"""Verify delivery across downstream outages and gateway restarts on local Compose."""

from __future__ import annotations

import shutil
import subprocess
import time
from uuid import uuid4

from phase6_scenario import (
    CONTROL_API_URL,
    TOOL_GATEWAY_URL,
    WORKFLOW_URL,
    approve,
    assert_configuration,
    auditor_token,
    build_event,
    publish,
    request_json,
    wait_for_health,
    wait_for_workflow,
)


def compose(*args: str) -> None:
    docker = shutil.which("docker")
    if docker is None:
        raise RuntimeError("Docker is required for the delivery acceptance gate.")
    subprocess.run([docker, "compose", *args], check=True)  # noqa: S603


def main() -> None:
    run_id = uuid4().hex[:12]
    tenant = f"tenant_delivery_{run_id}"
    event = build_event(
        tenant_id=tenant, event_id=f"evt_delivery_{run_id}", event_type="api.contract.changed"
    )

    # Pause preserves the emulator topic and subscription while the publisher is offline.
    compose("pause", "pubsub-emulator")
    try:
        accepted = publish(event)
        assert accepted["status"] == "PUBLISH_FAILED"
        change_id = str(accepted["change_id"])
        compose("restart", "event-gateway")
    finally:
        compose("unpause", "pubsub-emulator")

    waiting = wait_for_workflow(event, change_id, {"WAITING_APPROVAL"})
    print("Pub/Sub publication recovered after Event Gateway restart with one HTTP request.")
    duplicate = publish(event)
    assert duplicate["replayed"] is True and duplicate["status"] == "PUBLISHED"
    approval_id = waiting["approval_id"]

    compose("stop", "workflow-coordinator")
    try:
        decision = approve(waiting)
        assert decision["status"] == "APPROVED"
        assert_configuration(tenant, "customer_id")
        compose("restart", "tool-gateway")
    finally:
        compose("up", "-d", "--no-deps", "--wait", "workflow-coordinator")

    wait_for_health(f"{WORKFLOW_URL}/health/ready")
    completed = wait_for_workflow(event, change_id, {"COMPLETED"})
    assert completed["approval_id"] == approval_id
    assert len(completed["tasks"]) == 3
    assert_configuration(tenant, "customer_uuid")
    audit = request_json(
        "GET",
        f"{TOOL_GATEWAY_URL}/v1/audit?limit=100",
        token=auditor_token(tenant),
    )
    assert sum(row["event_type"] == "APPROVAL_GRANTED" for row in audit["items"]) == 1
    assert sum(row["event_type"] == "TOOL_EXECUTION_SUCCEEDED" for row in audit["items"]) == 3
    change_audit = request_json(
        "GET",
        f"{CONTROL_API_URL}/v1/changes/{change_id}/audit",
        tenant_id=tenant,
    )
    assert sum(row["event_type"] == "WORKFLOW_STEP_SUCCEEDED" for row in change_audit["items"]) == 3
    # Replay only after the automatic recovery assertions have passed.
    assert approve(waiting)["version"] == decision["version"]
    time.sleep(1.5)
    assert wait_for_workflow(event, change_id, {"COMPLETED"})["version"] == completed["version"]
    print("Approval recovered after Tool Gateway restart. One decision and three tool writes.")


if __name__ == "__main__":
    main()
