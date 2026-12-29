"""Two-user, two-organization approval acceptance against the live Docker sandbox."""

from __future__ import annotations

import argparse
import os
import time
from typing import Any
from uuid import uuid4

from changeops_contracts import ChangeEvent, UserRole, derive_workflow_id
from changeops_core import Settings
from changeops_persistence.admission import member_path
from changeops_policy_engine import IdentityKind
from changeops_tool_gateway.firestore_repository import FirestoreGovernanceRepository
from changeops_tool_gateway.identity import HmacIdentityVerifier
from changeops_workflow_coordinator.errors import WorkflowNotFoundError
from changeops_workflow_coordinator.firestore_repository import FirestoreWorkflowRepository
from changeops_workflow_coordinator.models import WorkflowRuntimeStatus
from control_api.admission.models import Identity
from control_api.admission.service import AdmissionService, user_key
from control_api.admission.store import FirestoreStore
from control_api.app import create_app
from control_api.errors import ControlApiError
from fastapi.testclient import TestClient
from google.cloud.firestore_v1 import Client
from phase6_scenario import (
    AUDIENCE,
    IDENTITY_KEY,
    TOOL_GATEWAY_URL,
    assert_configuration,
    build_event,
    publish,
    request_json,
    reset_tenant,
)

OWNER = Identity(subject="e1-owner", email="e1-owner@example.test", mfa=True)
MEMBER = Identity(subject="e1-member", email="e1-member@example.test")


class FixtureProvider:
    """Injected only in this local verification script."""

    def verify(self, session: str) -> Identity:
        if session == "fixture-owner":
            return OWNER
        if session == "fixture-member":
            return MEMBER
        if session == "fixture-member-mfa":
            return MEMBER.model_copy(update={"mfa": True})
        raise ControlApiError("session_invalid", "Invalid fixture session.", 401)

    def create_session(self, id_token: str) -> str:
        self.verify(id_token)
        return id_token

    def revoke(self, subject: str) -> None:
        raise AssertionError("The Docker scenario does not exercise provider logout.")


def workflows_ready(
    workflows: FirestoreWorkflowRepository,
    event: ChangeEvent,
    change_id: str,
    status: WorkflowRuntimeStatus,
) -> str:
    deadline = time.monotonic() + 75
    while time.monotonic() < deadline:
        try:
            record = workflows.get(event.tenant_id, change_id, derive_workflow_id(event))
        except WorkflowNotFoundError:
            time.sleep(0.5)
            continue
        if record.status is status:
            assert record.approval_id is not None
            return record.approval_id
        if record.status in {WorkflowRuntimeStatus.FAILED, WorkflowRuntimeStatus.DEAD_LETTERED}:
            raise AssertionError(f"Workflow stopped with {record.last_error_code}.")
        time.sleep(0.5)
    raise TimeoutError(f"Workflow did not reach {status.value}.")


def verify(project: str) -> None:
    if (
        not project.startswith("demo-e1-")
        or os.environ.get("FIRESTORE_EMULATOR_HOST") != "127.0.0.1:8085"
    ):
        raise ValueError("Use a fresh demo-e1 project on the loopback Docker Firestore emulator.")
    secret = os.environ["ENTERPRISE_APPROVAL_SECRET"]
    firestore = Client(project=project)
    AdmissionService(FirestoreStore(firestore)).bootstrap_owner(OWNER.subject)
    workflows = FirestoreWorkflowRepository(firestore)
    governance = FirestoreGovernanceRepository(firestore)
    settings = Settings.model_validate(
        {
            "APP_ENV": "test",
            "ENTERPRISE_ACCESS_ENABLED": True,
            "ENTERPRISE_APPROVAL_SECRET": secret,
            "IDENTITY_PLATFORM_PROJECT": project,
            "GOOGLE_CLOUD_PROJECT": project,
            "PERSISTENCE_BACKEND": "firestore",
            "TOOL_GATEWAY_BASE_URL": TOOL_GATEWAY_URL,
        }
    )
    app = create_app(settings=settings, identity_provider=FixtureProvider())

    with TestClient(app) as client:

        def call(
            method: str, path: str, *, user: str | None = "owner", code: int = 200, **kwargs: Any
        ) -> Any:
            headers = {"Authorization": f"Bearer fixture-{user}"} if user else {}
            response = client.request(method, f"/v1/access{path}", headers=headers, **kwargs)
            assert response.status_code == code, (method, path, response.status_code, code)
            return response.json() if code != 204 else None

        org_a, org_b = (
            call("POST", "/admin/organizations", code=201, json={"name": name})["organization_id"]
            for name in ("Approval test A", "Approval test B")
        )

        def admit(org: str, identity: Identity, user: str, role: str) -> None:
            invite = call(
                "POST",
                "/admin/invitations",
                code=201,
                json={
                    "email": identity.email,
                    "organization_id": org,
                    "role": role,
                },
            )
            call("POST", "/invitations/redeem", user=user, json={"token": invite["token"]})

        admit(org_a, OWNER, "owner", "requester")
        admit(org_a, MEMBER, "member", "approver")
        admit(org_b, OWNER, "owner", "requester")
        for org in (org_a, org_b):
            reset_tenant(org)

        def start(org: str) -> tuple[ChangeEvent, str, str]:
            event = build_event(
                tenant_id=org,
                event_id=f"evt_e1_{uuid4().hex[:12]}",
                event_type="api.contract.changed",
            )
            change_id = str(publish(event)["change_id"])
            approval_id = workflows_ready(
                workflows, event, change_id, WorkflowRuntimeStatus.WAITING_APPROVAL
            )
            return event, change_id, approval_id

        event_a, change_a, id_a = start(org_a)
        event_b, change_b, id_b = start(org_b)
        scope_a = f"/organizations/{org_a}/approvals"
        scope_b = f"/organizations/{org_b}/approvals"
        a, b = f"{scope_a}/{id_a}", f"{scope_b}/{id_b}"
        call("GET", scope_a, user=None, code=401)
        call("GET", scope_b, user="member-mfa", code=403)
        call("GET", b, user="member-mfa", code=403)
        call("GET", f"{scope_a}/{id_b}", user="member-mfa", code=404)
        assert [row["approval_id"] for row in call("GET", scope_a, user="member-mfa")["items"]] == [
            id_a
        ]
        approval = call("GET", a, user="member-mfa")["approval"]
        review = {"expected_version": approval["version"], "plan_hash": approval["plan_hash"]}
        decision = {**review, "decision": "APPROVED", "comment": "Reviewed the exact sandbox plan."}
        call("POST", f"{a}/decision", user="member-mfa", code=409, json=decision)
        call("POST", f"{a}/request-review", user="member-mfa", code=403, json=review)
        requested = call("POST", f"{a}/request-review", json=review)
        assert requested["review_requested_by"] == OWNER.subject
        assert call("POST", f"{a}/request-review", json=review)["version"] == requested["version"]
        decision["expected_version"] = requested["version"]
        call("POST", f"{a}/decision", code=403, json=decision)
        role_change = {
            "role": "approver",
            "active": True,
            "expected_version": 1,
        }
        owner_membership = f"/admin/organizations/{org_a}/members/{user_key(OWNER.subject)}"
        # The owner cannot change their own membership through admission. Use the
        # same emulator transaction after checking that the HTTP boundary rejects it.
        call("PATCH", owner_membership, code=403, json=role_change)
        owner_record = firestore.document(member_path(org_a, OWNER.subject))
        owner_record.update({"role": "approver", "version": 2})
        call("POST", f"{a}/decision", code=403, json=decision)
        owner_record.update({"role": "requester", "version": 3})
        call("POST", f"{a}/decision", user="member", code=403, json=decision)
        call("POST", f"{b}/decision", user="member-mfa", code=403, json=decision)
        call(
            "POST",
            f"{a}/decision",
            user="member-mfa",
            code=409,
            json={**decision, "plan_hash": "sha256:" + "0" * 64},
        )
        call(
            "POST",
            f"{a}/decision",
            user="member-mfa",
            code=409,
            json={**decision, "expected_version": 1},
        )
        call(
            "POST",
            f"{a}/decision",
            user="member-mfa",
            code=422,
            json={**decision, "mfa": True, "subject": OWNER.subject},
        )

        membership = f"/admin/organizations/{org_a}/members/{user_key(MEMBER.subject)}"
        call(
            "PATCH",
            membership,
            code=204,
            json={"role": "approver", "active": False, "expected_version": 1},
        )
        call("POST", f"{a}/decision", user="member-mfa", code=403, json=decision)
        call(
            "PATCH",
            membership,
            code=204,
            json={"role": "approver", "active": True, "expected_version": 2},
        )
        legacy_token = HmacIdentityVerifier(IDENTITY_KEY, AUDIENCE).issue(
            subject=MEMBER.subject,
            tenant_id=org_a,
            kind=IdentityKind.USER,
            roles=(UserRole.APPROVER.value,),
        )
        request_json(
            "POST",
            f"{TOOL_GATEWAY_URL}/v1/approvals/{id_a}/approve",
            token=legacy_token,
            expected_status=403,
            payload={"expected_version": requested["version"], "comment": "Legacy path"},
        )
        request_json(
            "POST",
            f"{TOOL_GATEWAY_URL}/internal/v1/organizations/{org_a}/approvals/{id_a}/decision?decision=APPROVED",
            expected_status=401,
            payload={
                "expected_version": requested["version"],
                "comment": "Without service identity",
                "plan_hash": review["plan_hash"],
                "mfa": True,
                "subject": MEMBER.subject,
            },
        )
        assert_configuration(org_a, "customer_id")
        approved = call("POST", f"{a}/decision", user="member-mfa", json=decision)
        assert approved["decided_by"] == MEMBER.subject
        assert (
            call("POST", f"{a}/decision", user="member-mfa", json=decision)["version"]
            == approved["version"]
        )
        workflows_ready(workflows, event_a, change_a, WorkflowRuntimeStatus.COMPLETED)
        assert_configuration(org_a, "customer_uuid")
        assert_configuration(org_b, "customer_id")
        assert (
            workflows.get(org_b, change_b, derive_workflow_id(event_b)).status
            is WorkflowRuntimeStatus.WAITING_APPROVAL
        )
        assert governance.get_approval_request(org_b, id_b).decided_by is None
        audits = governance.list_audit(org_a, limit=100)
        assert [
            row.actor_id for row in audits if row.event_type == "APPROVAL_REVIEW_REQUESTED"
        ] == [OWNER.subject]
        assert [row.actor_id for row in audits if row.event_type == "APPROVAL_GRANTED"] == [
            MEMBER.subject
        ]
        assert sum(row.event_type == "TOOL_EXECUTION_SUCCEEDED" for row in audits) == 3
        print(
            "E1 approval gate passed: two users, two organizations, "
            "one authorized workflow, three sandbox writes."
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True)
    verify(parser.parse_args().project)
