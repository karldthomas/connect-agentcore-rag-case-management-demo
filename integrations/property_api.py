"""Authenticated client for the synthetic property-management API."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen


class PropertyApiError(RuntimeError):
    """Raised when the property API cannot complete a request."""


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _sign_request(request: Request, payload: bytes | None) -> None:
    """Sign a Function URL request with the Lambda service's IAM identity."""

    try:
        from botocore.awsrequest import AWSRequest
        from botocore.auth import SigV4Auth
        from botocore.session import get_session
    except ImportError as exc:  # pragma: no cover - boto3 is a runtime dependency.
        raise PropertyApiError("botocore is required for IAM property API calls") from exc

    credentials = get_session().get_credentials()
    if credentials is None:
        raise PropertyApiError("AWS credentials are required for the property API")
    frozen = credentials.get_frozen_credentials()
    aws_request = AWSRequest(
        method=request.method,
        url=request.full_url,
        data=payload,
        headers=dict(request.headers),
    )
    region = _env("AWS_REGION") or _env("AWS_DEFAULT_REGION", "us-east-1")
    SigV4Auth(frozen, "lambda", region).add_auth(aws_request)
    for key, value in aws_request.headers.items():
        request.headers[key] = value


@dataclass(slots=True)
class PropertyApiClient:
    """Small service client that keeps authorization at the API boundary."""

    base_url: str
    timeout_seconds: float = 8.0

    @property
    def auth_mode(self) -> str:
        return _env("HORIZON_PROPERTY_API_AUTH", "none").casefold()

    def request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, object] | None = None,
        headers: dict[str, str] | None = None,
    ) -> dict[str, object]:
        url = f"{self.base_url.rstrip('/')}/{path.lstrip('/')}"
        payload = json.dumps(body).encode("utf-8") if body is not None else None
        request = Request(
            url,
            data=payload,
            headers={"Accept": "application/json", **(headers or {})},
            method=method,
        )
        if body is not None:
            request.headers["Content-Type"] = "application/json"
        if self.auth_mode == "aws_iam":
            _sign_request(request, payload)
        try:
            with urlopen(request, timeout=self.timeout_seconds) as response:  # noqa: S310 - deployment config.
                raw = response.read().decode("utf-8")
        except (HTTPError, URLError, TimeoutError) as exc:
            detail = ""
            if isinstance(exc, HTTPError):
                try:
                    detail = exc.read().decode("utf-8")[:500]
                except Exception:  # pragma: no cover - defensive network boundary.
                    detail = ""
            raise PropertyApiError(f"property API request failed: {method} {url} {detail}") from exc
        try:
            value = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise PropertyApiError("property API returned malformed JSON") from exc
        if not isinstance(value, dict):
            raise PropertyApiError("property API returned an unexpected payload")
        return value

    def identify_residents(self, phone: str) -> list[dict[str, object]]:
        response = self.request("GET", f"/residents/by-phone/{quote(phone, safe='')}")
        residents = response.get("residents")
        return [item for item in residents if isinstance(item, dict)] if isinstance(residents, list) else []

    def resident_context(
        self,
        resident_id: str,
        *,
        tier: str = "csr_assisted",
        scoped_resident_id: str | None = None,
        verification_id: str | None = None,
    ) -> dict[str, object]:
        headers = {"x-horizon-tier": tier}
        if scoped_resident_id:
            headers["x-horizon-resident-id"] = scoped_resident_id
        if verification_id:
            headers["x-horizon-verification-id"] = verification_id
        return self.request("GET", f"/residents/{quote(resident_id, safe='')}", headers=headers)

    def verify_resident(
        self,
        resident_id: str,
        verification_code: str,
        *,
        actor_id: str,
    ) -> dict[str, object]:
        return self.request(
            "POST",
            f"/residents/{quote(resident_id, safe='')}/verify",
            body={"verification_code": verification_code},
            headers={"x-horizon-actor": actor_id},
        )

    def maintenance(
        self,
        resident_id: str,
        *,
        tier: str,
        scoped_resident_id: str | None = None,
        verification_id: str | None = None,
    ) -> dict[str, object]:
        headers = {"x-horizon-tier": tier}
        if scoped_resident_id:
            headers["x-horizon-resident-id"] = scoped_resident_id
        if verification_id:
            headers["x-horizon-verification-id"] = verification_id
        return self.request(
            "GET",
            f"/residents/{quote(resident_id, safe='')}/maintenance",
            headers=headers,
        )

    def create_maintenance(
        self,
        resident_id: str,
        request: dict[str, object],
        *,
        tier: str,
        scoped_resident_id: str | None = None,
        verification_id: str | None = None,
    ) -> dict[str, object]:
        headers = {"x-horizon-tier": tier}
        if scoped_resident_id:
            headers["x-horizon-resident-id"] = scoped_resident_id
        if verification_id:
            headers["x-horizon-verification-id"] = verification_id
        return self.request(
            "POST",
            f"/residents/{quote(resident_id, safe='')}/maintenance",
            body=request,
            headers=headers,
        )
