"""Thin async wrapper around the Vapi AI REST API.

Ref: https://docs.vapi.ai/api-reference/calls/create

Only the surface the app needs is wrapped (outbound call creation). The
wrapper stays small and explicit so field changes on Vapi's side are easy to
track.

Notes on Vapi's model:
- Outbound calls need a `phoneNumberId` (a UUID for a number you own in Vapi),
  not an E.164 caller ID.
- Per-call context is passed via `assistantOverrides.variableValues` and read
  in the assistant prompt as {{variable}}.
- The post-call webhook and the structured-data extraction schema are also
  sent per call (`assistantOverrides.server` / `.analysisPlan`), so the app
  works against a stock assistant with no dashboard wiring.
"""

import asyncio
import os
from typing import Any, Dict, Optional

import httpx

DEFAULT_API_BASE = "https://api.vapi.ai"

_TIMEOUT = httpx.Timeout(30.0, connect=10.0)
# Transient statuses worth retrying automatically.
_RETRYABLE_STATUS = {429, 500, 502, 503, 504}


class VapiError(Exception):
    """Raised when the Vapi API rejects a request or is unreachable."""


def _api_base() -> str:
    """Base URL, read at call time.

    This module is imported before server.py loads the .env file, so reading
    the value at import time would ignore whatever is configured there.
    """
    return (os.environ.get("VAPI_API_BASE") or "").strip().rstrip("/") or DEFAULT_API_BASE


def _api_key() -> str:
    key = (os.environ.get("VAPI_API_KEY") or "").strip()
    if not key:
        raise VapiError("VAPI_API_KEY is not configured — set it in backend/.env")
    return key


def _headers() -> Dict[str, str]:
    return {
        "Authorization": f"Bearer {_api_key()}",
        "Content-Type": "application/json",
    }


async def create_call(
    *,
    assistant_id: str,
    phone_number_id: str,
    customer_number: str,
    customer_name: Optional[str] = None,
    variables: Optional[Dict[str, Any]] = None,
    webhook_url: Optional[str] = None,
    webhook_secret: Optional[str] = None,
    analysis_plan: Optional[Dict[str, Any]] = None,
    max_retries: int = 2,
) -> Dict[str, Any]:
    """Start an outbound call via POST /call.

    - `assistant_id` is the Vapi assistant ID (dashboard: assistant page).
    - `phone_number_id` is the ID of the Vapi/imported number to call FROM.
    - `variables` land in the prompt as {{key}} and come back on the webhook
      under message.call.assistantOverrides.variableValues.
    - `analysis_plan` (structuredDataSchema/Prompt) makes Vapi return extracted
      fields at message.analysis.structuredData.

    Returns {"call_id": ..., "status": ..., "raw": <full response>}.
    Raises VapiError on non-retryable errors or after retries run out.
    """
    overrides: Dict[str, Any] = {}
    if variables:
        # Vapi expects plain strings; anything else may not substitute cleanly.
        overrides["variableValues"] = {
            str(k): "" if v is None else str(v) for k, v in variables.items()
        }
    if webhook_url:
        server: Dict[str, Any] = {"url": webhook_url}
        if webhook_secret:
            # Delivered back to us as the X-Vapi-Secret header.
            server["secret"] = webhook_secret
        overrides["server"] = server
    if analysis_plan:
        overrides["analysisPlan"] = analysis_plan

    customer: Dict[str, Any] = {"number": customer_number}
    if customer_name:
        customer["name"] = customer_name

    body: Dict[str, Any] = {
        "assistantId": assistant_id,
        "phoneNumberId": phone_number_id,
        "customer": customer,
    }
    if overrides:
        body["assistantOverrides"] = overrides

    url = f"{_api_base()}/call"
    headers = _headers()
    last_error = "unknown error"

    async with httpx.AsyncClient(timeout=_TIMEOUT) as http:
        for attempt in range(max_retries + 1):
            try:
                resp = await http.post(url, headers=headers, json=body)
            except httpx.HTTPError as exc:
                last_error = f"network error: {exc}"
            else:
                if resp.status_code < 400:
                    data = resp.json() if resp.content else {}
                    return {
                        "call_id": data.get("id"),
                        "status": data.get("status"),
                        "raw": data,
                    }
                if resp.status_code in _RETRYABLE_STATUS:
                    last_error = f"{resp.status_code} {resp.text}"
                else:
                    raise VapiError(f"Vapi create_call failed: {resp.status_code} {resp.text}")
            if attempt < max_retries:
                await asyncio.sleep(1.5 * (attempt + 1))

    raise VapiError(f"Vapi create_call failed after {max_retries + 1} attempts: {last_error}")
