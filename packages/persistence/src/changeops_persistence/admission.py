"""Admission records shared by the Control API and transactional approval checks."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from enum import StrEnum
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field

Identifier = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")]
_ORGANIZATION_ID = re.compile(r"org_[0-9a-f]{32}")


def is_organization_id(value: str) -> bool:
    """Recognize the namespace reserved for centrally admitted organizations."""
    return _ORGANIZATION_ID.fullmatch(value) is not None


class AdmissionModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)


class Role(StrEnum):
    ORGANIZATION_ADMIN = "organization_admin"
    REQUESTER = "requester"
    APPROVER = "approver"
    AUDITOR = "auditor"


class User(AdmissionModel):
    subject: str
    active: bool = True
    platform_admin: bool = False
    owner: bool = False
    organization_ids: tuple[Identifier, ...] = Field(default=(), max_length=50)
    version: int = Field(default=1, ge=1)


class Organization(AdmissionModel):
    organization_id: Identifier
    name: Annotated[str, Field(min_length=2, max_length=120)]
    active: bool = True
    version: int = Field(default=1, ge=1)


class Membership(AdmissionModel):
    subject: str
    organization_id: Identifier
    role: Role
    active: bool = True
    version: int = Field(default=1, ge=1)


def user_key(subject: str) -> str:
    return hashlib.sha256(subject.encode()).hexdigest()


def user_path(subject: str) -> str:
    return f"admission_users/{user_key(subject)}"


def organization_path(organization_id: str) -> str:
    return f"admission_organizations/{organization_id}"


def member_path(organization_id: str, subject: str) -> str:
    return f"{organization_path(organization_id)}/members/{user_key(subject)}"


def active_membership(
    read: Callable[[str], dict[str, Any] | None], organization_id: str, subject: str
) -> Membership | None:
    user_doc = read(user_path(subject))
    org_doc = read(organization_path(organization_id))
    member_doc = read(member_path(organization_id, subject))
    if user_doc is None or org_doc is None or member_doc is None:
        return None
    user = User.model_validate(user_doc)
    org = Organization.model_validate(org_doc)
    member = Membership.model_validate(member_doc)
    if (
        user.subject != subject
        or not user.active
        or organization_id not in user.organization_ids
        or org.organization_id != organization_id
        or not org.active
        or member.subject != subject
        or member.organization_id != organization_id
        or not member.active
    ):
        return None
    return member
