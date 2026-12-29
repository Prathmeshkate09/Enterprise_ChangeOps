"""Versioned admission records and strict request/response contracts."""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated

from changeops_persistence.admission import AdmissionModel as Model
from changeops_persistence.admission import Identifier as Identifier
from changeops_persistence.admission import Membership as Membership
from changeops_persistence.admission import Organization as Organization
from changeops_persistence.admission import Role as Role
from changeops_persistence.admission import User as User
from pydantic import AwareDatetime, Field

Email = Annotated[str, Field(min_length=3, max_length=254, pattern=r"^[^\s@]+@[^\s@]+\.[^\s@]+$")]


class Identity(Model):
    subject: Annotated[str, Field(min_length=1, max_length=128)]
    email: Email
    mfa: bool = False


class Invitation(Model):
    invitation_id: Identifier
    email: Email
    organization_id: Identifier
    role: Role
    invited_by: str
    expires_at: AwareDatetime
    redeemed_by: str | None = None
    revoked: bool = False
    version: int = Field(default=1, ge=1)


class OrganizationCreate(Model):
    name: Annotated[str, Field(min_length=2, max_length=120)]


class InvitationCreate(Model):
    email: Email
    organization_id: Identifier
    role: Role


class InvitationRedeem(Model):
    token: Annotated[str, Field(min_length=40, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")]


class StatusUpdate(Model):
    active: bool
    expected_version: int = Field(ge=1)


class InvitationRevoke(Model):
    expected_version: int = Field(ge=1)


class MembershipUpdate(StatusUpdate):
    role: Role


class SessionCreate(Model):
    id_token: Annotated[str, Field(min_length=1, max_length=16384)]


class ApprovalReviewRequest(Model):
    expected_version: int = Field(ge=1)
    plan_hash: Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]


class WorkflowDecision(StrEnum):
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    CHANGES_REQUESTED = "CHANGES_REQUESTED"


class WorkflowDecisionRequest(ApprovalReviewRequest):
    decision: WorkflowDecision
    comment: Annotated[str, Field(min_length=1, max_length=512)]


class Workspace(Model):
    organization: Organization
    membership: Membership


class AccessView(Model):
    subject: str
    email: str
    platform_admin: bool
    owner: bool
    status: str
    workspaces: tuple[Workspace, ...]


class AdmissionAudit(Model):
    event_id: Identifier
    actor: str
    action: str
    resource_id: str
    occurred_at: AwareDatetime
