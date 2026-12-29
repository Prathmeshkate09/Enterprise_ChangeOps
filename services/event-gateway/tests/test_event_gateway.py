"""Phase 6 authenticated inbox and publication acceptance tests."""

from __future__ import annotations

import hashlib
import hmac
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from changeops_contracts import (
    ChangeDetails,
    ChangeEvent,
    ChangeSource,
    ChangeSubject,
    derive_change_id,
)
from changeops_core import AppEnvironment, Settings
from changeops_event_gateway.app import create_app
from changeops_event_gateway.firestore_repository import FirestoreEventInboxRepository
from changeops_event_gateway.repository import InMemoryEventInboxRepository
from fastapi.testclient import TestClient
from google.auth.credentials import AnonymousCredentials
from google.cloud.firestore_v1 import Client

NOW = datetime(2026, 8, 28, 12, 0, tzinfo=UTC)
TEST_KEY_MATERIAL = "phase6-event-webhook-test-secret-material"


class RecordingPublisher:
    def __init__(self, *, failures: int = 0) -> None:
        self.failures = failures
        self.publish_count = 0

    def ensure_ready(self) -> None:
        return None

    def check_ready(self) -> None:
        return None

    def publish(self, event: ChangeEvent, change_id: str) -> str:
        del event, change_id
        self.publish_count += 1
        if self.failures:
            self.failures -= 1
            raise RuntimeError("injected publisher failure")
        return f"message-{self.publish_count}"


def build_event(*, summary: str = "Rename customer_id to customer_uuid") -> ChangeEvent:
    return ChangeEvent(
        schema_version="1.0",
        event_id="evt_phase6_gateway",
        tenant_id="tenant_phase6_gateway",
        event_type="api.contract.changed",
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
            summary=summary,
            old_version="1.4.0",
            new_version="2.0.0",
            artifact_refs=("artifact://contracts/customer-v2-diff.json",),
        ),
        correlation_id="correlation-phase6",
        trace_id="trace-phase6",
    )


def signed_headers(body: bytes) -> dict[str, str]:
    signature = hmac.new(TEST_KEY_MATERIAL.encode(), body, hashlib.sha256).hexdigest()
    return {"X-ChangeOps-Signature": f"sha256={signature}"}


def build_app(
    publisher: RecordingPublisher,
    *,
    repository: InMemoryEventInboxRepository | None = None,
    clock: Callable[[], datetime] = lambda: NOW,
) -> TestClient:
    app = create_app(
        settings=Settings(
            app_env=AppEnvironment.TEST,
            event_gateway_webhook_secret=TEST_KEY_MATERIAL,
        ),
        repository=repository or InMemoryEventInboxRepository(),
        publisher=publisher,
        clock=clock,
    )
    return TestClient(app)


def test_authenticated_duplicate_event_publishes_once() -> None:
    publisher = RecordingPublisher()
    event = build_event()
    body = event.model_dump_json().encode()

    with build_app(publisher) as client:
        first = client.post("/v1/events/change", content=body, headers=signed_headers(body))
        duplicate = client.post("/v1/events/change", content=body, headers=signed_headers(body))

    assert first.status_code == 202, first.text
    assert duplicate.status_code == 202, duplicate.text
    assert first.json()["change_id"] == duplicate.json()["change_id"]
    assert first.json()["replayed"] is False
    assert duplicate.json()["replayed"] is True
    assert publisher.publish_count == 1


def test_event_worker_recovers_after_app_restart_without_request_replay() -> None:
    publisher = RecordingPublisher(failures=1)
    body = build_event().model_dump_json().encode()
    repository = InMemoryEventInboxRepository()

    with build_app(publisher, repository=repository) as client:
        failed = client.post("/v1/events/change", content=body, headers=signed_headers(body))
    assert failed.status_code == 202
    assert failed.json()["status"] == "PUBLISH_FAILED"
    resumed_at = NOW + timedelta(seconds=3)
    with build_app(publisher, repository=repository, clock=lambda: resumed_at):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and publisher.publish_count < 2:
            time.sleep(0.05)
    assert publisher.publish_count == 2
    assert repository.list_due(resumed_at + timedelta(hours=1), limit=10) == ()


def test_invalid_signature_and_idempotency_collision_fail_closed() -> None:
    publisher = RecordingPublisher()
    event = build_event()
    body = event.model_dump_json().encode()
    changed_body = build_event(summary="A different payload").model_dump_json().encode()

    with build_app(publisher) as client:
        unauthorized = client.post("/v1/events/change", content=body)
        accepted = client.post("/v1/events/change", content=body, headers=signed_headers(body))
        collision = client.post(
            "/v1/events/change",
            content=changed_body,
            headers=signed_headers(changed_body),
        )

    assert unauthorized.status_code == 401
    assert unauthorized.json()["code"] == "INVALID_SIGNATURE"
    assert accepted.status_code == 202
    assert collision.status_code == 409
    assert collision.json()["code"] == "EVENT_IDEMPOTENCY_CONFLICT"
    assert publisher.publish_count == 1


@pytest.mark.firestore
def test_firestore_event_lease_reclaims_after_crash_and_rejects_stale_completion() -> None:
    project = f"demo-event-{uuid4().hex[:12]}"
    first = FirestoreEventInboxRepository(
        Client(project=project, credentials=AnonymousCredentials())
    )
    fresh = FirestoreEventInboxRepository(
        Client(project=project, credentials=AnonymousCredentials())
    )
    event = build_event()
    now = datetime.now(UTC)
    record = first.accept(event=event, change_id=derive_change_id(event), now=now).record
    assert fresh.list_due(now, limit=10)[0].event_key == record.event_key

    def claim(repo: FirestoreEventInboxRepository):
        return repo.reserve_publish(
            tenant_id=event.tenant_id,
            key=record.event_key,
            now=now,
            expected_version=record.version,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        claimed = [result for result in pool.map(claim, (first, fresh)) if result is not None]
    assert len(claimed) == 1
    assert fresh.list_due(now, limit=10) == ()
    later = datetime.now(UTC) + timedelta(minutes=1)
    due = fresh.list_due(later, limit=10)[0]
    retry = fresh.reserve_publish(
        tenant_id=event.tenant_id,
        key=record.event_key,
        now=later,
        expected_version=due.version,
    )
    assert retry is not None and retry.publish_attempts == 2
    with pytest.raises(RuntimeError, match="reservation is stale"):
        first.mark_published(
            tenant_id=event.tenant_id,
            key=record.event_key,
            expected_version=claimed[0].version,
            message_id="stale",
            now=later,
        )
    fresh.mark_published(
        tenant_id=event.tenant_id,
        key=record.event_key,
        expected_version=retry.version,
        message_id="recovered",
        now=later,
    )
    assert first.list_due(later + timedelta(hours=1), limit=10) == ()
