"""Phase 5 HTTP security and acceptance gates."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from secrets import token_urlsafe
from typing import Any
from uuid import uuid4

import httpx
import pytest
from changeops_contracts import ChangeEnvironment, UserRole, calculate_plan_hash
from changeops_core import Settings
from changeops_persistence import FirestoreChangeStateRepository
from changeops_persistence.admission import (
    Membership,
    Organization,
    Role,
    User,
    member_path,
    organization_path,
    user_path,
)
from changeops_tool_gateway.app import create_app
from changeops_tool_gateway.callback import HttpApprovalCallbackNotifier
from changeops_tool_gateway.errors import ApprovalCallbackDeliveryError
from changeops_tool_gateway.firestore_repository import FirestoreGovernanceRepository
from changeops_tool_gateway.models import ApprovalRequestRecord, ApprovalRequestStatus
from fastapi.testclient import TestClient
from google.auth.credentials import AnonymousCredentials
from google.cloud.firestore_v1 import Client

from conftest import (
    RecordingCallbackNotifier,
    approve_and_start,
    authorization,
    build_change,
    build_intent,
    build_plan,
)

CALLBACK_TEST_KEY_MATERIAL = "phase6-callback-test-key-material-32bytes"


@pytest.mark.firestore
def test_firestore_approval_requires_live_membership_and_distinct_requester() -> None:
    project = f"demo-member-approval-{uuid4().hex[:8]}"
    client = Client(project=project, credentials=AnonymousCredentials())
    governance = FirestoreGovernanceRepository(client)
    changes = FirestoreChangeStateRepository(client)
    org = Organization(organization_id=f"org_{uuid4().hex}", name="Approval test")
    requester = Membership(
        subject="requester", organization_id=org.organization_id, role=Role.REQUESTER
    )
    approver = Membership(
        subject="approver", organization_id=org.organization_id, role=Role.APPROVER
    )
    client.document(organization_path(org.organization_id)).create(org.model_dump(mode="json"))
    for member in (requester, approver):
        user = User(subject=member.subject, organization_ids=(org.organization_id,))
        client.document(user_path(member.subject)).create(user.model_dump(mode="json"))
        client.document(member_path(org.organization_id, member.subject)).create(
            member.model_dump(mode="json")
        )

    plan = build_plan().model_copy(update={"tenant_id": org.organization_id})
    changes.add(build_change(plan))
    now = datetime.now(UTC)
    approval = ApprovalRequestRecord(
        approval_id="approval_membership",
        tenant_id=org.organization_id,
        change_id=plan.change_id,
        plan_id=plan.plan_id,
        plan_hash=calculate_plan_hash(plan),
        plan_version=plan.version,
        scope=("step_crm",),
        environment=ChangeEnvironment.SANDBOX,
        status=ApprovalRequestStatus.PENDING,
        requested_by="workflow-coordinator",
        requested_at=now,
        expires_at=now + timedelta(minutes=30),
        version=1,
    )
    governance.create_approval_request(record=approval, plan=plan)
    secret = token_urlsafe(32)
    app = create_app(
        settings=Settings.model_validate(
            {
                "PERSISTENCE_BACKEND": "firestore",
                "GOOGLE_CLOUD_PROJECT": project,
                "ENTERPRISE_APPROVAL_SECRET": secret,
                "TOOL_GATEWAY_AUTH_SECRET": token_urlsafe(32),
                "AUTH_AUDIENCE": "test-tool-gateway",
            }
        ),
        change_repository=changes,
        governance_repository=governance,
        approval_callback_notifier=RecordingCallbackNotifier(),
    )
    path = f"/internal/v1/organizations/{org.organization_id}/approvals/{approval.approval_id}"
    headers = {"X-Enterprise-Approval-Secret": secret}
    review = {"subject": requester.subject, "expected_version": 1, "plan_hash": approval.plan_hash}
    decision = {**review, "expected_version": 2, "mfa": True, "comment": "Reviewed exact plan"}
    with TestClient(app) as http:
        response = http.post(f"{path}/request-review", headers=headers, json=review)
        assert response.status_code == 200
        assert response.json()["review_requested_by"] == requester.subject
        requester_ref = client.document(member_path(org.organization_id, requester.subject))
        requester_ref.update({"role": Role.APPROVER.value, "version": 2})
        response = http.post(f"{path}/decision?decision=APPROVED", headers=headers, json=decision)
        assert response.status_code == 403
        requester_ref.update({"role": Role.REQUESTER.value, "version": 3})

        decision["subject"] = approver.subject
        approver_ref = client.document(member_path(org.organization_id, approver.subject))
        approver_ref.update({"active": False, "version": 2})
        response = http.post(f"{path}/decision?decision=APPROVED", headers=headers, json=decision)
        assert response.status_code == 403
        assert (
            governance.get_approval_request(org.organization_id, approval.approval_id).version == 2
        )
        approver_ref.update({"active": True, "version": 3})
        response = http.post(f"{path}/decision?decision=APPROVED", headers=headers, json=decision)
        assert response.status_code == 200
        assert response.json()["decided_by"] == approver.subject

    audits = governance.list_audit(org.organization_id, limit=10)
    assert [event.actor_id for event in audits if event.event_type == "APPROVAL_GRANTED"] == [
        approver.subject
    ]


@pytest.mark.firestore
def test_firestore_callback_lease_and_single_audit_survive_repository_restart(
    gateway_stack: dict[str, Any],
) -> None:
    project = f"demo-callback-{uuid4().hex[:12]}"
    repo = FirestoreGovernanceRepository(
        Client(project=project, credentials=AnonymousCredentials())
    )
    fresh = FirestoreGovernanceRepository(
        Client(project=project, credentials=AnonymousCredentials())
    )
    now = datetime.now(UTC)
    plan = gateway_stack["plan"]
    approval = ApprovalRequestRecord(
        approval_id="approval_leased",
        tenant_id=plan.tenant_id,
        change_id=plan.change_id,
        plan_id=plan.plan_id,
        plan_hash=calculate_plan_hash(plan),
        plan_version=plan.version,
        scope=("step_crm",),
        environment=ChangeEnvironment.SANDBOX,
        status=ApprovalRequestStatus.PENDING,
        requested_by="coordinator",
        requested_at=now,
        expires_at=now + timedelta(minutes=30),
        version=1,
    )
    repo.create_approval_request(record=approval, plan=plan)
    decision_time = datetime.now(UTC) + timedelta(seconds=1)
    decision_args = {
        "tenant_id": plan.tenant_id,
        "approval_id": approval.approval_id,
        "target": ApprovalRequestStatus.APPROVED,
        "expected_version": 1,
        "decided_by": "independent_approver",
        "decided_by_roles": (UserRole.APPROVER,),
        "comment": "Sandbox approval",
        "decided_at": decision_time,
        "enqueue_callback": True,
    }
    repo.decide_approval(**decision_args)
    fresh.decide_approval(**decision_args)
    assert (
        sum(
            row.event_type == "APPROVAL_GRANTED"
            for row in repo.list_audit(plan.tenant_id, limit=10)
        )
        == 1
    )
    assert len(fresh.list_due_callbacks(decision_time, limit=10)) == 1

    def claim(adapter: FirestoreGovernanceRepository):
        return adapter.reserve_callback(plan.tenant_id, approval.approval_id, now=decision_time)

    with ThreadPoolExecutor(max_workers=2) as pool:
        claimed = [result for result in pool.map(claim, (repo, fresh)) if result is not None]
    assert len(claimed) == 1
    assert fresh.list_due_callbacks(decision_time, limit=10) == ()
    later = decision_time + timedelta(minutes=2)
    reclaimed = fresh.reserve_callback(plan.tenant_id, approval.approval_id, now=later)
    assert reclaimed is not None and reclaimed.attempts == 2
    with pytest.raises(RuntimeError, match="reservation is stale"):
        repo.finish_callback(claimed[0], now=later, error_code=None)
    fresh.finish_callback(reclaimed, now=later, error_code=None)
    repo.decide_approval(**decision_args)
    assert repo.list_due_callbacks(later + timedelta(hours=1), limit=10) == ()


def test_missing_authentication_fails_closed(gateway_stack: dict[str, Any]) -> None:
    with TestClient(gateway_stack["app"]) as client:
        response = client.get("/v1/tools")

    assert response.status_code == 401
    assert response.json()["code"] == "AUTHENTICATION_REQUIRED"


def test_approval_creation_and_decision_are_safe_to_retry(
    gateway_stack: dict[str, Any],
) -> None:
    plan = gateway_stack["plan"]
    tokens = gateway_stack["tokens"]
    approval = {
        "approval_id": "approval_phase5",
        "plan": plan.model_dump(mode="json"),
        "environment": "sandbox",
        "scope": ["step_crm"],
        "expires_at": "2026-08-28T10:30:00Z",
    }
    decision = {"expected_version": 1, "comment": "Approved for sandbox execution."}

    with TestClient(gateway_stack["app"]) as client:
        created = client.post(
            "/v1/approvals",
            headers=authorization(tokens["service"]),
            json=approval,
        )
        creation_retry = client.post(
            "/v1/approvals",
            headers=authorization(tokens["service"]),
            json=approval,
        )
        approved = client.post(
            "/v1/approvals/approval_phase5/approve",
            headers=authorization(tokens["approver"]),
            json=decision,
        )
        callback_retry = client.post(
            "/v1/approvals/approval_phase5/approve",
            headers=authorization(tokens["approver"]),
            json=decision,
        )

    assert created.status_code == 201, created.text
    assert creation_retry.status_code == 201, creation_retry.text
    assert approved.status_code == 200, approved.text
    assert callback_retry.status_code == 200, callback_retry.text
    assert approved.json()["version"] == 2
    assert callback_retry.json() == approved.json()
    notifier = gateway_stack["callback_notifier"]
    assert [record.status.value for record in notifier.records] == ["APPROVED"]
    audits = gateway_stack["governance"].list_audit(plan.tenant_id, limit=10)
    assert sum(event.event_type == "APPROVAL_GRANTED" for event in audits) == 1


@pytest.mark.asyncio
async def test_callback_delivery_failure_is_explicit(gateway_stack: dict[str, Any]) -> None:
    approve_and_start(gateway_stack)
    record = gateway_stack["callback_notifier"].records[0]
    transport = httpx.MockTransport(lambda _: httpx.Response(503))
    async with httpx.AsyncClient(transport=transport) as client:
        notifier = HttpApprovalCallbackNotifier(
            "http://workflow-coordinator/internal/v1/approval-callbacks",
            secret=CALLBACK_TEST_KEY_MATERIAL,
            client=client,
        )
        with pytest.raises(ApprovalCallbackDeliveryError):
            await notifier.notify(record)


@pytest.mark.asyncio
async def test_callback_preserves_secret_with_platform_authorization(
    gateway_stack: dict[str, Any],
) -> None:
    approve_and_start(gateway_stack)
    record = gateway_stack["callback_notifier"].records[0]

    class PlatformAuth:
        async def headers(self, audience: str) -> dict[str, str]:
            assert audience == "https://workflow.example.run.app/internal/v1/approval-callbacks"
            return {"X-Serverless-Authorization": "Bearer platform-token"}

    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["X-Workflow-Callback-Secret"] == CALLBACK_TEST_KEY_MATERIAL
        assert request.headers["X-Serverless-Authorization"] == "Bearer platform-token"
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        notifier = HttpApprovalCallbackNotifier(
            "https://workflow.example.run.app/internal/v1/approval-callbacks",
            secret=CALLBACK_TEST_KEY_MATERIAL,
            client=client,
            service_auth=PlatformAuth(),
        )
        await notifier.notify(record)


def test_unapproved_write_is_blocked_and_audited(gateway_stack: dict[str, Any]) -> None:
    approve_and_start(gateway_stack)
    intent = build_intent(gateway_stack["plan"])
    tokens = gateway_stack["tokens"]
    with TestClient(gateway_stack["app"]) as client:
        response = client.post(
            "/internal/v1/tool-intents/evaluate-and-execute",
            headers=authorization(tokens["crm"]),
            json={"intent": intent.model_dump(mode="json")},
        )
        audit = client.get("/v1/audit", headers=authorization(tokens["auditor"])).json()

    assert response.status_code == 409
    assert response.json()["code"] == "APPROVAL_REQUIRED"
    assert gateway_stack["executor"].execution_count == 0
    assert any(item["event_type"] == "TOOL_POLICY_DENIED" for item in audit["items"])


def test_exact_plan_executes_once_and_duplicate_replays(gateway_stack: dict[str, Any]) -> None:
    approve_and_start(gateway_stack)
    intent = build_intent(gateway_stack["plan"])
    tokens = gateway_stack["tokens"]
    payload = {"intent": intent.model_dump(mode="json"), "approval_id": "approval_phase5"}
    with TestClient(gateway_stack["app"]) as client:
        first = client.post(
            "/internal/v1/tool-intents/evaluate-and-execute",
            headers=authorization(tokens["crm"]),
            json=payload,
        )
        duplicate_intent = build_intent(gateway_stack["plan"], intent_id="intent_duplicate")
        second = client.post(
            "/internal/v1/tool-intents/evaluate-and-execute",
            headers=authorization(tokens["crm"]),
            json={
                "intent": duplicate_intent.model_dump(mode="json"),
                "approval_id": "approval_phase5",
            },
        )

    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert first.json()["replayed"] is False
    assert second.json()["replayed"] is True
    assert first.json()["execution_id"] == second.json()["execution_id"]
    assert gateway_stack["executor"].execution_count == 1
    configuration = gateway_stack["sandbox_store"].get("tenant_phase5")
    assert configuration.source_field == "customer_uuid"
    assert configuration.schema_version == 5


def test_old_plan_hash_and_cross_tenant_identity_fail_closed(
    gateway_stack: dict[str, Any],
) -> None:
    approve_and_start(gateway_stack)
    intent = build_intent(gateway_stack["plan"])
    old_document = intent.model_dump(mode="json")
    old_document["plan_hash"] = f"sha256:{'0' * 64}"
    tokens = gateway_stack["tokens"]
    with TestClient(gateway_stack["app"]) as client:
        old_plan = client.post(
            "/internal/v1/tool-intents/evaluate-and-execute",
            headers=authorization(tokens["crm"]),
            json={"intent": old_document, "approval_id": "approval_phase5"},
        )
        cross_tenant = client.post(
            "/internal/v1/tool-intents/evaluate-and-execute",
            headers=authorization(tokens["other_tenant"]),
            json={
                "intent": intent.model_dump(mode="json"),
                "approval_id": "approval_phase5",
            },
        )

    assert old_plan.status_code == 409
    assert old_plan.json()["code"] == "APPROVAL_REQUIRED"
    assert cross_tenant.status_code == 403
    assert gateway_stack["executor"].execution_count == 0


def test_tool_argument_injection_fails_registered_schema(gateway_stack: dict[str, Any]) -> None:
    approve_and_start(gateway_stack)
    intent = build_intent(gateway_stack["plan"]).model_dump(mode="json")
    intent["arguments"] = {
        "old_field": "customer_id",
        "new_field": "customer_uuid",
        "url": "https://attacker.invalid",
    }
    with TestClient(gateway_stack["app"]) as client:
        response = client.post(
            "/internal/v1/tool-intents/evaluate-and-execute",
            headers=authorization(gateway_stack["tokens"]["crm"]),
            json={"intent": intent, "approval_id": "approval_phase5"},
        )

    assert response.status_code == 422
    assert response.json()["code"] == "VALIDATION"
    assert gateway_stack["executor"].execution_count == 0
