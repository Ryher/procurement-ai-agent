"""ERP client with timeouts, retries and idempotency (SPEC §9).

- Retried: timeouts, connection errors, HTTP 5xx and 429 (exponential backoff with jitter).
- Not retried: other 4xx, they fail immediately.
- The same Idempotency-Key is sent on every attempt, so a retry after a lost response cannot
  create a duplicate requisition.
"""

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

import httpx2 as httpx
from tenacity import Retrying, retry_if_exception_type, stop_after_attempt, wait_exponential_jitter

from procurement_agent.db.models import PurchaseRequest
from procurement_agent.domain.rules import money_str

AttemptOutcome = Literal["success", "retryable_error", "non_retryable_error"]


@dataclass(frozen=True)
class AttemptInfo:
    attempt: int
    outcome: AttemptOutcome
    status_code: int | None
    error: str | None
    duration_ms: int


@dataclass(frozen=True)
class ErpResult:
    requisition_number: str
    replayed: bool  # True if the ERP answered 200: it already had this Idempotency-Key
    attempts: int


class ErpError(Exception):
    def __init__(self, message: str, *, attempts: int) -> None:
        super().__init__(message)
        self.attempts = attempts


class ErpUnavailable(ErpError):
    """All attempts failed with retryable errors."""


class ErpRejected(ErpError):
    """The ERP refused the request (4xx or invalid response); retrying would not help."""

    def __init__(self, message: str, *, attempts: int, status_code: int | None) -> None:
        super().__init__(message, attempts=attempts)
        self.status_code = status_code


class _Retryable(Exception):
    pass


def requisition_payload(request: PurchaseRequest) -> dict[str, Any]:
    """ERP request body (SPEC §8). Money is sent as decimal strings."""
    return {
        "external_id": str(request.id),
        "cost_center": request.cost_center_code,
        "requester": request.requester,
        "currency": "EUR",
        "total_amount": money_str(request.total_amount),
        "lines": [
            {
                "sku": line["sku"],
                "name": line["name"],
                "quantity": line["quantity"],
                "unit_price": line["unit_price"],
                "line_total": line["line_total"],
            }
            for line in request.lines
        ],
    }


class ErpClient:
    def __init__(
        self,
        base_url: str = "",
        timeout_s: float = 3.0,
        max_attempts: int = 3,
        *,
        transport: httpx.BaseTransport | None = None,
        http_client: httpx.Client | None = None,
        backoff_initial_s: float = 0.5,
        backoff_max_s: float = 4.0,
    ) -> None:
        self._http = http_client or httpx.Client(
            base_url=base_url, timeout=timeout_s, transport=transport
        )
        self._max_attempts = max_attempts
        self._backoff_initial_s = backoff_initial_s
        self._backoff_max_s = backoff_max_s

    def close(self) -> None:
        self._http.close()

    def health(self) -> bool:
        try:
            return self._http.get("/health").status_code == 200
        except httpx.HTTPError:
            return False

    def create_requisition(
        self,
        payload: dict[str, Any],
        idempotency_key: str,
        *,
        on_attempt: Callable[[AttemptInfo], None] | None = None,
    ) -> ErpResult:
        attempt = 0

        def report(outcome: AttemptOutcome, started: float, code: int | None, error: str | None):
            if on_attempt:
                duration_ms = int((time.monotonic() - started) * 1000)
                on_attempt(AttemptInfo(attempt, outcome, code, error, duration_ms))

        def single_attempt() -> ErpResult:
            nonlocal attempt
            attempt += 1
            started = time.monotonic()
            try:
                response = self._http.post(
                    "/purchase-requisitions",
                    json=payload,
                    headers={"Idempotency-Key": idempotency_key},
                )
            except httpx.TransportError as exc:  # timeouts and connection errors
                error = f"{type(exc).__name__}: {exc}"
                report("retryable_error", started, None, error)
                raise _Retryable(error) from exc

            code = response.status_code
            if code >= 500 or code == 429:
                error = f"HTTP {code}"
                report("retryable_error", started, code, error)
                raise _Retryable(error)
            if code not in (200, 201):
                error = f"HTTP {code}: {response.text[:200]}"
                report("non_retryable_error", started, code, error)
                raise ErpRejected(f"non-retryable: {error}", attempts=attempt, status_code=code)
            try:
                number = response.json()["requisition_number"]
            except (ValueError, KeyError, TypeError):
                error = f"invalid response body: {response.text[:200]}"
                report("non_retryable_error", started, code, error)
                raise ErpRejected(
                    f"non-retryable: {error}", attempts=attempt, status_code=code
                ) from None

            report("success", started, code, None)
            return ErpResult(requisition_number=number, replayed=code == 200, attempts=attempt)

        retrying = Retrying(
            stop=stop_after_attempt(self._max_attempts),
            wait=wait_exponential_jitter(
                multiplier=self._backoff_initial_s,
                max=self._backoff_max_s,
                jitter=self._backoff_initial_s / 2,
            ),
            retry=retry_if_exception_type(_Retryable),
            reraise=True,
        )
        try:
            return retrying(single_attempt)
        except _Retryable as exc:
            raise ErpUnavailable(
                f"ERP unavailable after {attempt} attempts: {exc}", attempts=attempt
            ) from exc
