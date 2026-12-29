"""Server-to-server client for organization-scoped approval operations."""

from typing import Any

import httpx
from changeops_core import ServiceAuthenticationError, build_service_auth_provider
from changeops_core.config import Settings
from pydantic import JsonValue, TypeAdapter, ValidationError

from control_api.admission.models import Identity
from control_api.errors import ControlApiError

_PAYLOAD = TypeAdapter(dict[str, JsonValue])


class OrganizationApprovalClient:
    def __init__(self, settings: Settings) -> None:
        self._base = settings.tool_gateway_base_url.rstrip("/")
        self._secret = settings.enterprise_approval_secret
        self._auth = build_service_auth_provider(settings)

    async def call(
        self,
        identity: Identity,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        decision: str | None = None,
    ) -> dict[str, JsonValue]:
        if self._secret is None:
            raise ControlApiError(
                "approvals_unavailable", "Organization approvals are unavailable.", 503
            )
        try:
            headers = {
                **await self._auth.headers(self._base),
                "X-Enterprise-Approval-Secret": self._secret,
            }
            async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
                url = f"{self._base}/internal/v1/organizations/{path}"
                if body is None:
                    headers["X-Enterprise-Subject"] = identity.subject
                    response = await client.get(url, headers=headers)
                else:
                    payload = {**body, "subject": identity.subject}
                    if decision is not None:
                        payload["mfa"] = identity.mfa
                    response = await client.post(
                        url,
                        headers=headers,
                        json=payload,
                        params={"decision": decision} if decision is not None else None,
                    )
            if response.is_success:
                return _PAYLOAD.validate_json(response.content)
        except (httpx.HTTPError, ServiceAuthenticationError, ValidationError) as error:
            raise ControlApiError(
                "approvals_unavailable", "Organization approvals are unavailable.", 503
            ) from error
        if response.status_code == 403:
            raise ControlApiError(
                "access_denied", "You cannot perform this approval operation.", 403
            )
        if response.status_code == 404:
            raise ControlApiError("approval_not_found", "Approval was not found.", 404)
        if response.status_code == 409:
            raise ControlApiError("approval_conflict", "Refresh the plan before continuing.", 409)
        raise ControlApiError(
            "approvals_unavailable", "Organization approvals are unavailable.", 503
        )
