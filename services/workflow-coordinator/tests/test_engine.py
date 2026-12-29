"""Phase 6 durable workflow, retry, dead-letter, and rollback gates."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import ClassVar
from uuid import uuid4

import pytest
from changeops_contracts import (
    ChangeDetails,
    ChangeEvent,
    ChangeSource,
    ChangeSubject,
    RemediationPlan,
    RemediationStep,
    RiskLevel,
    WorkflowState,
    calculate_plan_hash,
    derive_change_id,
    sha256_digest,
)
from changeops_persistence import FirestoreChangeStateRepository, InMemoryChangeStateRepository
from changeops_workflow_coordinator.clients import DependencyCallError, SnapshotRecord
from changeops_workflow_coordinator.engine import WorkflowEngine
from changeops_workflow_coordinator.errors import WorkflowPermanentError
from changeops_workflow_coordinator.firestore_repository import FirestoreWorkflowRepository
from changeops_workflow_coordinator.models import (
    ApprovalCallbackRequest,
    WorkflowRuntimeStatus,
    WorkflowTaskStatus,
)
from changeops_workflow_coordinator.repository import InMemoryWorkflowRepository
from changeops_workflow_coordinator.retry import RetryPolicy
from google.auth.credentials import AnonymousCredentials
from google.cloud.firestore_v1 import Client

NOW = datetime(2026, 8, 28, 12, 0, tzinfo=UTC)


def build_event(
    *,
    event_id: str = "evt_phase6_workflow",
    event_type: str = "api.contract.changed",
) -> ChangeEvent:
    return ChangeEvent(
        schema_version="1.0",
        event_id=event_id,
        tenant_id=f"tenant_{event_id}",
        event_type=event_type,
        source=ChangeSource(
            type="github",
            external_id="pr-42",
            url="https://example.invalid/pr/42",
        ),
        occurred_at=NOW,
        received_at=NOW,
        subject=ChangeSubject(
            system_id="customer-api",
            resource_type="api-contract",
            resource_id="customer-v2",
        ),
        change=ChangeDetails(
            summary="Rename customer_id to customer_uuid",
            old_version="1.4.0",
            new_version="2.0.0",
            artifact_refs=("artifact://contracts/customer-v2-diff.json",),
        ),
        correlation_id=f"correlation_{event_id}",
        trace_id=f"trace_{event_id}",
    )


def build_plan(event: ChangeEvent) -> RemediationPlan:
    change_id = derive_change_id(event)
    systems = (
        ("crm", "crm.update_field_mapping"),
        ("analytics", "analytics.update_field_mapping"),
        ("support", "support.update_lookup_field"),
    )
    steps = tuple(
        RemediationStep(
            step_id=f"step_{system}",
            order=index,
            agent_id=system,
            tool_name=tool,
            resource=f"{system}://tenant/{event.tenant_id}/configuration",
            arguments={"old_field": "customer_id", "new_field": "customer_uuid"},
            depends_on=(),
            risk_level=RiskLevel.HIGH,
            requires_approval=True,
            idempotency_key=f"{change_id}:{system}:rename",
        )
        for index, (system, tool) in enumerate(systems, start=1)
    )
    return RemediationPlan(
        plan_id=f"plan_{event.event_id}",
        tenant_id=event.tenant_id,
        change_id=change_id,
        version=1,
        risk_level=RiskLevel.HIGH,
        summary="Update all managed customer identifier mappings.",
        preconditions=("sandbox services healthy",),
        steps=steps,
        verification_steps=("verify all three systems independently",),
        rollback_steps=("restore all three bound snapshots",),
        evidence_refs=("evidence://phase6/impact",),
        created_at=NOW,
    )


class FakeFleet:
    def __init__(self, plan: RemediationPlan, *, error_code: str | None = None) -> None:
        self.plan = plan
        self.calls = 0
        self.error_code = error_code
        self.feedback: list[str | None] = []

    async def analyze(
        self, *, revision_feedback: str | None = None, **_: object
    ) -> SimpleNamespace:
        self.calls += 1
        self.feedback.append(revision_feedback)
        if self.error_code is not None:
            raise DependencyCallError(self.error_code, transient=False)
        return SimpleNamespace(
            draft_plan=self.plan,
            draft_plan_hash=calculate_plan_hash(self.plan),
        )


class FakeSandboxes:
    SYSTEM_BY_TOOL: ClassVar[dict[str, str]] = {
        "crm.update_field_mapping": "crm",
        "analytics.update_field_mapping": "analytics",
        "support.update_lookup_field": "support",
    }

    def __init__(self, *, fail_support_verification: bool = False) -> None:
        self.original_hashes = {
            system: sha256_digest({"system": system, "field": "customer_id"})
            for system in ("crm", "analytics", "support")
        }
        self.current_hashes = dict(self.original_hashes)
        self.fail_support_verification = fail_support_verification
        self.restored: list[str] = []

    def system_for_step(self, step: RemediationStep) -> str:
        return self.SYSTEM_BY_TOOL[step.tool_name]

    async def snapshot(self, *, system: str, tenant_id: str, **_: object) -> SnapshotRecord:
        return SnapshotRecord(
            snapshot_id=f"snapshot_{system}",
            tenant_id=tenant_id,
            system_id=system,
            configuration={"system": system, "field": "customer_id"},
            configuration_hash=self.original_hashes[system],
            created_at=NOW,
        )

    async def verify(self, *, system: str, **_: object) -> SimpleNamespace:
        passed = not (system == "support" and self.fail_support_verification)
        return SimpleNamespace(passed=passed)

    async def restore(
        self, *, system: str, expected_configuration_hash: str | None = None, **_: object
    ) -> SimpleNamespace:
        original = self.original_hashes[system]
        if self.current_hashes[system] == original:
            return SimpleNamespace(
                outcome="already_restored" if system in self.restored else "no_mutation",
                configuration_hash=original,
            )
        if self.current_hashes[system] != expected_configuration_hash:
            raise DependencyCallError("rollback_conflict", transient=False)
        self.current_hashes[system] = self.original_hashes[system]
        self.restored.append(system)
        return SimpleNamespace(outcome="restored", configuration_hash=original)


class FakeGateway:
    def __init__(self, sandboxes: FakeSandboxes, *, transient_analytics: bool) -> None:
        self.sandboxes = sandboxes
        self.transient_analytics = transient_analytics
        self.approval_calls = 0
        self.attempts: defaultdict[str, int] = defaultdict(int)
        self.executions: dict[str, SimpleNamespace] = {}
        self.mutations: defaultdict[str, int] = defaultdict(int)

    async def create_approval(self, **_: object) -> None:
        self.approval_calls += 1

    async def execute(self, *, step: RemediationStep, **_: object) -> SimpleNamespace:
        system = self.sandboxes.system_for_step(step)
        self.attempts[system] += 1
        if system == "analytics" and self.transient_analytics and self.attempts[system] == 1:
            raise DependencyCallError("TRANSIENT_ANALYTICS_FAILURE", transient=True)
        if step.idempotency_key in self.executions:
            result = self.executions[step.idempotency_key]
            return SimpleNamespace(**{**vars(result), "replayed": True})
        self.mutations[system] += 1
        new_hash = sha256_digest({"system": system, "field": "customer_uuid"})
        self.sandboxes.current_hashes[system] = new_hash
        result = SimpleNamespace(
            execution_id=f"execution_{system}",
            output_hash=new_hash,
            output={
                "system_id": system,
                "field_name": "field",
                "before": "customer_id",
                "after": "customer_uuid",
                "idempotency_key": step.idempotency_key,
                "configuration_hash": new_hash,
                "replayed": False,
            },
            replayed=False,
        )
        self.executions[step.idempotency_key] = result
        return result


def build_engine(
    event: ChangeEvent,
    *,
    transient_analytics: bool = False,
    fail_support_verification: bool = False,
    fleet_error_code: str | None = None,
) -> tuple[
    WorkflowEngine,
    InMemoryWorkflowRepository,
    InMemoryChangeStateRepository,
    FakeFleet,
    FakeGateway,
    FakeSandboxes,
]:
    plan = build_plan(event)
    workflows = InMemoryWorkflowRepository()
    changes = InMemoryChangeStateRepository()
    sandboxes = FakeSandboxes(fail_support_verification=fail_support_verification)
    fleet = FakeFleet(plan, error_code=fleet_error_code)
    gateway = FakeGateway(sandboxes, transient_analytics=transient_analytics)
    engine = WorkflowEngine(
        workflows=workflows,
        changes=changes,
        fleet=fleet,  # type: ignore[arg-type]
        gateway=gateway,  # type: ignore[arg-type]
        sandboxes=sandboxes,  # type: ignore[arg-type]
        retry_policy=RetryPolicy(
            maximum_attempts=3,
            base_delay_seconds=0.001,
            jitter=lambda: 0.0,
        ),
        clock=lambda: NOW,
    )
    return engine, workflows, changes, fleet, gateway, sandboxes


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["execution", "verification", "rollback", "completion"])
async def test_restart_recovers_accepted_decision_without_repeating_mutations(
    stage: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    event = build_event()
    engine, workflows, changes, fleet, gateway, sandboxes = build_engine(
        event, fail_support_verification=stage == "rollback"
    )
    waiting = await engine.process_event(event)
    decision = approval_callback(waiting)
    if stage == "execution":
        execute = gateway.execute

        async def interrupt_execution(**kwargs):
            result = await execute(**kwargs)
            if gateway.sandboxes.system_for_step(kwargs["step"]) == "crm":
                raise asyncio.CancelledError
            return result

        monkeypatch.setattr(gateway, "execute", interrupt_execution)
    elif stage == "verification":

        async def interrupt_verification(**_):
            raise asyncio.CancelledError

        monkeypatch.setattr(sandboxes, "verify", interrupt_verification)
    elif stage == "rollback":
        restore = sandboxes.restore

        async def interrupt_restore(*, system, **kwargs):
            result = await restore(system=system, **kwargs)
            if system == "analytics":
                raise asyncio.CancelledError
            return result

        monkeypatch.setattr(sandboxes, "restore", interrupt_restore)
    else:

        async def interrupt_completion(*_, **__):
            raise asyncio.CancelledError

        monkeypatch.setattr(engine, "_terminal", interrupt_completion)

    with pytest.raises(asyncio.CancelledError):
        await engine.resume_approval(decision)
    monkeypatch.undo()
    interrupted = workflows.get(waiting.tenant_id, waiting.change_id, waiting.workflow_execution_id)
    assert interrupted.pending_decision == decision
    assert interrupted.recovery_due_at is not None
    assert (await engine.process_event(event)).version == interrupted.version
    started = interrupted.recovery_due_at + timedelta(seconds=1)
    restarted = WorkflowEngine(
        workflows=workflows,
        changes=changes,
        fleet=fleet,  # type: ignore[arg-type]
        gateway=gateway,  # type: ignore[arg-type]
        sandboxes=sandboxes,  # type: ignore[arg-type]
        retry_policy=RetryPolicy(maximum_attempts=3, base_delay_seconds=0.001),
        clock=lambda: started,
    )
    await asyncio.gather(restarted.recover_due(), restarted.resume_approval(decision))
    finished = workflows.get(waiting.tenant_id, waiting.change_id, waiting.workflow_execution_id)
    expected = (
        WorkflowRuntimeStatus.FAILED if stage == "rollback" else (WorkflowRuntimeStatus.COMPLETED)
    )
    assert finished.status is expected
    assert finished.pending_decision is None
    assert workflows.list_due(started, limit=10) == ()
    assert gateway.mutations == {"crm": 1, "analytics": 1, "support": 1}
    if stage == "rollback":
        assert sandboxes.restored == ["support", "analytics", "crm"]
        assert finished.last_error_code == "SUPPORT_VERIFICATION_FAILED"


@pytest.mark.asyncio
async def test_revision_recovers_approval_creation_and_requires_new_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    event = build_event()
    engine, workflows, changes, fleet, gateway, _ = build_engine(event)
    original = await engine.process_event(event)
    original_decision = approval_callback(original)
    feedback = "Recheck the affected mappings against the latest evidence."
    revision = original_decision.model_copy(
        update={"status": "CHANGES_REQUESTED", "revision_feedback": feedback}
    )
    monkeypatch.setattr(engine, "_clock", lambda: NOW + timedelta(minutes=1))

    async def interrupt_creation(**_):
        raise asyncio.CancelledError

    with monkeypatch.context() as patch:
        patch.setattr(gateway, "create_approval", interrupt_creation)
        with pytest.raises(asyncio.CancelledError):
            await engine.resume_approval(revision)
    prepared = workflows.get(original.tenant_id, original.change_id, original.workflow_execution_id)
    assert prepared.plan and original.plan
    assert prepared.plan.version == original.plan.version + 1
    assert prepared.approval_id != original.approval_id
    assert prepared.plan.plan_id != original.plan.plan_id
    assert prepared.plan_hash != original.plan_hash
    assert prepared.approval_expires_at and original.approval_expires_at
    assert prepared.approval_expires_at > original.approval_expires_at
    assert fleet.feedback == [None, feedback]
    assert not gateway.mutations

    monkeypatch.setattr(engine, "_clock", lambda: NOW + timedelta(minutes=5))
    await engine.recover_due()
    revised = await engine.resume_approval(
        revision.model_copy(update={"decided_at": revision.decided_at + timedelta(seconds=1)})
    )
    assert revised.status is WorkflowRuntimeStatus.WAITING_APPROVAL
    assert revised.approval_id == prepared.approval_id
    assert revised.pending_decision is None
    assert fleet.calls == 2
    assert gateway.approval_calls == 2
    with pytest.raises(WorkflowPermanentError) as error:
        await engine.resume_approval(original_decision)
    assert error.value.code == "APPROVAL_CALLBACK_SCOPE_MISMATCH"
    assert changes.get(original.tenant_id, original.change_id).plan_hash == revised.plan_hash
    assert not gateway.mutations
    completed = await engine.resume_approval(approval_callback(revised))
    assert completed.status is WorkflowRuntimeStatus.COMPLETED
    assert gateway.mutations == {"crm": 1, "analytics": 1, "support": 1}


@pytest.mark.asyncio
@pytest.mark.firestore
async def test_firestore_recovery_survives_new_repository_and_excludes_active_leases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = f"demo-recovery-{uuid4().hex[:12]}"

    def repositories():
        client = Client(project=project, credentials=AnonymousCredentials())
        return FirestoreWorkflowRepository(client), FirestoreChangeStateRepository(client)

    event = build_event()
    _, _, _, fleet, gateway, sandboxes = build_engine(event)

    def start_engine(workflows, changes, *, offset: timedelta = timedelta()):
        return WorkflowEngine(
            workflows=workflows,
            changes=changes,
            fleet=fleet,
            gateway=gateway,
            sandboxes=sandboxes,
            retry_policy=RetryPolicy(maximum_attempts=3, base_delay_seconds=0.001),
            clock=lambda: datetime.now(UTC) + offset,
        )

    workflows, changes = repositories()
    engine = start_engine(workflows, changes)
    waiting = await engine.process_event(event)
    callback = approval_callback(waiting).model_copy(update={"decided_at": datetime.now(UTC)})

    async def interrupt_verification(**_):
        raise asyncio.CancelledError

    with monkeypatch.context() as patch:
        patch.setattr(sandboxes, "verify", interrupt_verification)
        with pytest.raises(asyncio.CancelledError):
            await engine.resume_approval(callback)
    fresh_workflows, fresh_changes = repositories()
    interrupted = fresh_workflows.get(
        waiting.tenant_id, waiting.change_id, waiting.workflow_execution_id
    )
    assert interrupted.status is WorkflowRuntimeStatus.VERIFYING
    assert interrupted.pending_decision == callback
    assert fresh_workflows.list_due(datetime.now(UTC), limit=10) == ()
    assert interrupted.recovery_due_at is not None
    assert fresh_workflows.list_due(interrupted.recovery_due_at, limit=10) == (interrupted,)
    restarted = start_engine(fresh_workflows, fresh_changes, offset=timedelta(minutes=4))
    await restarted.recover_due()
    completed = fresh_workflows.get(
        waiting.tenant_id, waiting.change_id, waiting.workflow_execution_id
    )
    assert completed.status is WorkflowRuntimeStatus.COMPLETED
    assert completed.pending_decision is None
    assert fresh_workflows.list_due(datetime.now(UTC) + timedelta(hours=1), limit=10) == ()
    assert gateway.mutations == {"crm": 1, "analytics": 1, "support": 1}


def approval_callback(waiting: object) -> ApprovalCallbackRequest:
    record = waiting
    return ApprovalCallbackRequest(
        tenant_id=record.tenant_id,  # type: ignore[attr-defined]
        change_id=record.change_id,  # type: ignore[attr-defined]
        approval_id=record.approval_id,  # type: ignore[attr-defined]
        plan_hash=record.plan_hash,  # type: ignore[attr-defined]
        plan_version=record.plan.version,  # type: ignore[attr-defined,union-attr]
        status="APPROVED",
        decided_at=NOW,
    )


@pytest.mark.asyncio
async def test_transient_step_retries_once_and_duplicate_event_does_not_reexecute() -> None:
    event = build_event()
    engine, _, changes, fleet, gateway, _ = build_engine(
        event,
        transient_analytics=True,
    )

    waiting = await engine.process_event(event)
    duplicate_waiting = await engine.process_event(event)
    completed = await engine.resume_approval(approval_callback(waiting))
    duplicate_callback = await engine.resume_approval(approval_callback(waiting))

    assert waiting.status is WorkflowRuntimeStatus.WAITING_APPROVAL
    assert duplicate_waiting == waiting
    assert fleet.calls == 1
    assert gateway.approval_calls == 1
    assert gateway.attempts == {"crm": 1, "analytics": 2, "support": 1}
    assert completed.status is WorkflowRuntimeStatus.COMPLETED
    assert duplicate_callback == completed
    assert all(task.status is WorkflowTaskStatus.SUCCEEDED for task in completed.tasks)
    analytics = next(task for task in completed.tasks if task.system_id == "analytics")
    assert analytics.attempt_count == 2
    assert changes.get(event.tenant_id, derive_change_id(event)).status is WorkflowState.COMPLETED
    audit_types = {
        item.event_type for item in changes.list_audit(event.tenant_id, derive_change_id(event))
    }
    assert "WORKFLOW_STEP_RETRY_SCHEDULED" in audit_types
    assert "WORKFLOW_VERIFICATION_SUCCEEDED" in audit_types


@pytest.mark.asyncio
async def test_verification_failure_restores_every_bound_snapshot() -> None:
    event = build_event(event_id="evt_phase6_rollback")
    engine, _, changes, _, _, sandboxes = build_engine(
        event,
        fail_support_verification=True,
    )

    waiting = await engine.process_event(event)
    failed = await engine.resume_approval(approval_callback(waiting))

    assert failed.status is WorkflowRuntimeStatus.FAILED
    assert failed.last_error_code == "SUPPORT_VERIFICATION_FAILED"
    assert all(task.status is WorkflowTaskStatus.ROLLED_BACK for task in failed.tasks)
    assert sandboxes.current_hashes == sandboxes.original_hashes
    assert sandboxes.restored == ["support", "analytics", "crm"]
    assert changes.get(event.tenant_id, derive_change_id(event)).status is WorkflowState.FAILED


@pytest.mark.asyncio
async def test_rollback_conflict_preserves_followup_write_and_restores_other_systems(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    event = build_event()
    engine, _, changes, _, _, sandboxes = build_engine(event, fail_support_verification=True)
    waiting = await engine.process_event(event)
    verify = sandboxes.verify
    independent_hash = sha256_digest({"system": "crm", "field": "operator_field"})

    async def concurrent_change(*, system, **kwargs):
        if system == "support":
            sandboxes.current_hashes["crm"] = independent_hash
        return await verify(system=system, **kwargs)

    monkeypatch.setattr(sandboxes, "verify", concurrent_change)
    completed = await engine.resume_approval(approval_callback(waiting))
    assert completed.status is WorkflowRuntimeStatus.NEEDS_ATTENTION
    assert changes.get(waiting.tenant_id, waiting.change_id).status is WorkflowState.NEEDS_ATTENTION
    tasks = {task.system_id: task for task in completed.tasks}
    assert tasks["crm"].status is WorkflowTaskStatus.ROLLBACK_FAILED
    assert tasks["crm"].error_code == "rollback_conflict"
    assert tasks["analytics"].status is WorkflowTaskStatus.ROLLED_BACK
    assert tasks["support"].status is WorkflowTaskStatus.ROLLED_BACK
    assert sandboxes.current_hashes["crm"] == independent_hash
    assert sandboxes.restored == ["support", "analytics"]
    assert "WORKFLOW_ROLLBACK_CONFLICT" in {
        item.event_type for item in changes.list_audit(event.tenant_id, waiting.change_id)
    }


@pytest.mark.asyncio
async def test_permanent_event_is_dead_lettered_once_without_retry_loop() -> None:
    event = build_event(event_id="evt_phase6_permanent", event_type="unknown.changed")
    engine, workflows, _, fleet, _, _ = build_engine(event)

    first = await engine.process_event(event)
    duplicate = await engine.process_event(event)
    dead_letters = workflows.list_dead_letters(event.tenant_id, limit=10)

    assert first.status is WorkflowRuntimeStatus.DEAD_LETTERED
    assert duplicate == first
    assert first.delivery_attempts == 1
    assert first.last_error_code == "UNSUPPORTED_EVENT_TYPE"
    assert len(dead_letters) == 1
    assert fleet.calls == 0


@pytest.mark.asyncio
async def test_prompt_injection_is_blocked_and_audited_before_any_tool_call() -> None:
    event = build_event(event_id="evt_phase8_injection")
    engine, workflows, changes, fleet, gateway, _ = build_engine(
        event,
        fleet_error_code="PROMPT_INJECTION_BLOCKED",
    )

    blocked = await engine.process_event(event)

    assert blocked.status is WorkflowRuntimeStatus.FAILED
    assert blocked.last_error_code == "PROMPT_INJECTION_BLOCKED"
    assert fleet.calls == 1
    assert gateway.approval_calls == 0
    assert gateway.attempts == {}
    change = changes.get(event.tenant_id, derive_change_id(event))
    assert change.status is WorkflowState.BLOCKED
    audit = changes.list_audit(event.tenant_id, change.change_id)
    assert any(item.event_type == "SECURITY_PROMPT_INJECTION_BLOCKED" for item in audit)
    assert workflows.list_dead_letters(event.tenant_id, limit=10) == ()
