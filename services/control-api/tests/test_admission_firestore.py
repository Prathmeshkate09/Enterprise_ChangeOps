"""Run only against an explicitly configured loopback emulator and unique test project."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from changeops_core import Settings
from changeops_persistence import InMemoryChangeStateRepository
from control_api.admission.models import (
    Identity,
    InvitationCreate,
    InvitationRevoke,
    MembershipUpdate,
    Role,
    StatusUpdate,
)
from control_api.admission.service import AdmissionService, user_key
from control_api.admission.store import FirestoreStore
from control_api.app import create_app
from control_api.errors import ControlApiError
from fastapi.testclient import TestClient
from google.auth.credentials import AnonymousCredentials
from google.cloud import firestore
from test_admission import ALICE, OWNER, TestIdentityProvider


@pytest.mark.firestore
def test_firestore_http_admission_lifecycle_across_two_organizations() -> None:
    project = f"demo-access-{uuid4().hex[:16]}"
    store = FirestoreStore(firestore.Client(project=project, credentials=AnonymousCredentials()))
    AdmissionService(store).bootstrap_owner(OWNER.subject)
    settings = Settings(
        _env_file=None,
        APP_ENV="test",
        ENTERPRISE_ACCESS_ENABLED=True,
        IDENTITY_PLATFORM_PROJECT=project,
        GOOGLE_CLOUD_PROJECT=project,
        PERSISTENCE_BACKEND="firestore",
    )

    def fresh_client() -> TestClient:
        return TestClient(
            create_app(
                settings=settings,
                repository=InMemoryChangeStateRepository(),
                identity_provider=TestIdentityProvider(),
            )
        )

    base = "/v1/access"
    me = f"{base}/me"
    orgs = f"{base}/admin/organizations"
    invitations = f"{base}/admin/invitations"
    redeem = f"{base}/invitations/redeem"
    owner = {"Authorization": "Bearer owner-fixture"}

    def invite(client: TestClient, org: str, role: Role) -> tuple[str, str]:
        response = client.post(
            invitations,
            headers=owner,
            json={"email": ALICE.email, "organization_id": org, "role": role},
        )
        assert response.status_code == 201
        result = response.json()
        assert (
            datetime.now(UTC) + timedelta(hours=23, minutes=59)
            < datetime.fromisoformat(result["expires_at"])
            <= datetime.now(UTC) + timedelta(hours=24)
        )
        return str(result["invitation_id"]), str(result["token"])

    def member_orgs(client: TestClient) -> set[str]:
        response = client.get(me, headers=member)
        assert response.status_code == 200
        return {row["organization"]["organization_id"] for row in response.json()["workspaces"]}

    with fresh_client() as client:
        assert client.get(me).status_code == 401
        login = client.post(f"{base}/session", json={"id_token": "alice-fixture"})
        assert login.status_code == 200
        member = {"Authorization": f"Bearer {login.json()['session_cookie']}"}
        assert client.get(me, headers=member).json()["status"] == "not_admitted"
        assert member_orgs(client) == set()
        assert client.get(me, headers=owner).json()["owner"] is True
        assert client.get(me, headers=owner).json()["workspaces"] == []

        first = client.post(orgs, headers=owner, json={"name": "First organization"})
        second = client.post(orgs, headers=owner, json={"name": "Second organization"})
        assert first.status_code == second.status_code == 201
        org_a, org_b = first.json()["organization_id"], second.json()["organization_id"]
        scope_a, scope_b = f"{base}/organizations/{org_a}", f"{base}/organizations/{org_b}"
        assert client.get(f"{orgs}/{org_b}/members", headers=owner).json()["items"] == []
        assert client.get(scope_a, headers=owner).status_code == 403
        assert client.get(scope_a, headers=member).status_code == 403

        _, token_a = invite(client, org_a, Role.ORGANIZATION_ADMIN)
        assert client.post(redeem, headers=owner, json={"token": token_a}).status_code == 403
        assert member_orgs(client) == set()
        assert client.post(redeem, headers=member, json={"token": token_a}).status_code == 200
        assert client.post(redeem, headers=member, json={"token": token_a}).status_code == 403
        assert member_orgs(client) == {org_a}
        assert client.get(scope_b, headers=member).status_code == 403
        assert client.get(f"{base}/admin/users", headers=member).status_code == 403
        assert client.post(orgs, headers=member, json={"name": "Forbidden"}).status_code == 403
        assert (
            client.post(
                invitations,
                headers=member,
                json={"email": OWNER.email, "organization_id": org_a, "role": Role.AUDITOR},
            ).status_code
            == 403
        )

        revoked_id, revoked_token = invite(client, org_b, Role.AUDITOR)
        history = client.get(invitations, headers=owner)
        assert history.status_code == 200
        revoked = next(row for row in history.json()["items"] if row["invitation_id"] == revoked_id)
        assert revoked["status"] == "pending"
        revoke = f"{invitations}/{revoked['record_id']}/revoke"
        assert client.post(revoke, headers=owner, json={"expected_version": 1}).status_code == 204
        assert client.post(redeem, headers=member, json={"token": revoked_token}).status_code == 403
        assert member_orgs(client) == {org_a}

        _, token_b = invite(client, org_b, Role.AUDITOR)
        assert client.post(redeem, headers=member, json={"token": token_b}).status_code == 200
        assert member_orgs(client) == {org_a, org_b}
        member_a = f"{orgs}/{org_a}/members/{user_key(ALICE.subject)}"
        suspend = {"active": False, "role": Role.APPROVER, "expected_version": 1}
        assert client.patch(member_a, headers=member, json=suspend).status_code == 403
        assert client.patch(member_a, headers=owner, json=suspend).status_code == 204
        assert client.get(scope_a, headers=member).status_code == 403
        assert client.get(scope_b, headers=member).status_code == 200

    with fresh_client() as client:
        assert member_orgs(client) == {org_b}
        assert client.patch(member_a, headers=owner, json=suspend).status_code == 409
        reactivate = {**suspend, "active": True, "expected_version": 2}
        assert client.patch(member_a, headers=owner, json=reactivate).status_code == 204
        assert client.get(scope_a, headers=member).json()["membership"]["role"] == Role.APPROVER
        assert member_orgs(client) == {org_a, org_b}

        org_status = f"{orgs}/{org_b}"
        assert (
            client.patch(
                org_status, headers=owner, json={"active": False, "expected_version": 1}
            ).status_code
            == 204
        )
        assert member_orgs(client) == {org_a}
        assert client.get(scope_b, headers=member).status_code == 403
        assert (
            client.patch(
                org_status, headers=owner, json={"active": True, "expected_version": 2}
            ).status_code
            == 204
        )

        user_status = f"{base}/admin/users/{user_key(ALICE.subject)}"
        assert (
            client.patch(
                user_status, headers=owner, json={"active": False, "expected_version": 3}
            ).status_code
            == 204
        )
        assert client.get(me, headers=member).json()["status"] == "suspended"
        assert client.get(scope_a, headers=member).status_code == 403
        assert client.get(scope_b, headers=member).status_code == 403
        assert (
            client.patch(
                user_status, headers=owner, json={"active": True, "expected_version": 4}
            ).status_code
            == 204
        )
        assert member_orgs(client) == {org_a, org_b}

        administrator = f"{base}/admin/administrators/{user_key(ALICE.subject)}"
        appoint = {"active": True, "expected_version": 5}
        assert client.patch(administrator, headers=member, json=appoint).status_code == 403
        assert client.patch(administrator, headers=owner, json=appoint).status_code == 204
        assert client.get(me, headers=member).json()["status"] == "mfa_required"
        assert client.get(f"{base}/admin/users", headers=member).status_code == 403
        assert (
            client.patch(
                administrator, headers=owner, json={"active": False, "expected_version": 6}
            ).status_code
            == 204
        )
        assert client.get(me, headers=member).json()["status"] == "active"

        audit = client.get(f"{base}/admin/audit", headers=owner)
        assert audit.status_code == 200
        assert {row["action"] for row in audit.json()["items"]} >= {
            "invitation_revoked",
            "invitation_redeemed",
            "membership_updated",
            "access_rejected",
            "access_suspended",
            "access_activated",
            "administrator_appointed",
            "administrator_revoked",
        }
        stored_invitations = str(store.list("admission_invitations"))
        for token in (token_a, token_b, revoked_token):
            assert token not in audit.text
            assert token not in stored_invitations
        assert "alice-fixture" not in audit.text


@pytest.mark.firestore
def test_firestore_admission_survives_restart_and_serializes_redemption() -> None:
    project = f"demo-admission-{uuid4().hex[:16]}"

    def fresh() -> AdmissionService:
        return AdmissionService(
            FirestoreStore(
                firestore.Client(
                    project=project,
                    credentials=AnonymousCredentials(),
                )
            )
        )

    owner = Identity(subject="fixture-owner", email="owner@example.test", mfa=True)
    member = Identity(subject="fixture-member", email="member@example.test")
    service = fresh()
    service.bootstrap_owner(owner.subject)
    org = service.create_organization(owner, "Emulator test organization")
    _, token = service.invite(
        owner,
        InvitationCreate(
            email=member.email,
            organization_id=org.organization_id,
            role=Role.AUDITOR,
        ),
    )

    def redeem() -> bool:
        try:
            fresh().redeem(member, token)
            return True
        except ControlApiError:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: redeem(), range(2)))
    assert results.count(True) == 1
    assert fresh().workspace(member, org.organization_id).membership.role == Role.AUDITOR
    with pytest.raises(ControlApiError):
        fresh().workspace(owner, org.organization_id)
    # Exercise Firestore document-reference cursor, including an empty next page.
    rows = fresh().list_records(owner, "organizations")
    assert len(rows) == 1
    assert fresh().list_records(owner, "organizations", after=rows[-1]["record_id"]) == []
    fresh().update_membership(
        owner,
        org.organization_id,
        user_key(member.subject),
        MembershipUpdate(active=False, role=Role.APPROVER, expected_version=1),
    )
    with pytest.raises(ControlApiError):
        fresh().workspace(member, org.organization_id)
    fresh().update_membership(
        owner,
        org.organization_id,
        user_key(member.subject),
        MembershipUpdate(active=True, role=Role.APPROVER, expected_version=2),
    )
    assert fresh().workspace(member, org.organization_id).membership.role == Role.APPROVER
    members = fresh().list_members(owner, org.organization_id)
    assert members[0]["version"] == 3
    assert fresh().list_members(owner, org.organization_id, after=members[0]["record_id"]) == []
    invitation, token = fresh().invite(
        owner,
        InvitationCreate(
            email="new@example.test",
            organization_id=org.organization_id,
            role=Role.AUDITOR,
        ),
    )
    record = next(
        item
        for item in fresh().list_records(owner, "invitations")
        if item["invitation_id"] == invitation.invitation_id
    )
    fresh().revoke_invitation(owner, record["record_id"], InvitationRevoke(expected_version=1))
    with pytest.raises(ControlApiError):
        fresh().redeem(Identity(subject="new", email="new@example.test"), token)
    fresh().set_status(
        owner, "organizations", org.organization_id, StatusUpdate(active=False, expected_version=1)
    )
    with pytest.raises(ControlApiError):
        fresh().workspace(member, org.organization_id)
    assert len(fresh().list_records(owner, "audit")) == 9
    # No cleanup calls: emulator-only project is unique; never enumerate/delete shared records.
