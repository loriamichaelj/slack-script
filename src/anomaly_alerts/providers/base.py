"""The one interface every cloud implements."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol

from ..models import AuditEvent, MetricSpec, Series


class Provider(Protocol):
    def fetch(self, spec: MetricSpec, start: datetime, end: datetime) -> Series | list[Series]:
        """Return the metric between start and end as a Series, or a list of them when
        the metric is split into groups (GCP group_by). Each is detected on its own.

        Points are (period start, value), oldest first, with missing periods left out.
        Timestamps must be timezone-aware.
        """
        ...


class EventSource(Protocol):
    """Optional: a provider whose audit metrics can name the log entries behind an alert."""

    def events(
        self, spec: MetricSpec, series: Series, start: datetime, end: datetime, limit: int
    ) -> list[AuditEvent]:
        """Up to limit + 1 entries that the metric counted between start and end, newest
        first, so the caller can tell whether there were more than it shows."""
        ...


# A cloud API that is busy or briefly down answers with one of these. Azure Monitor's 529 is
# its own "query service overloaded": load on Microsoft's side that outlasts the SDK retries.
TRANSIENT_STATUS = frozenset({408, 429, 500, 502, 503, 504, 529})
_THROTTLE_CODES = frozenset(
    {"Throttling", "ThrottlingException", "TooManyRequestsException", "RequestLimitExceeded"}
)
_NETWORK_ERRORS = frozenset(
    {
        "ServiceRequestError",  # azure-core: the request never got an answer
        "ServiceResponseError",
        "ConnectTimeoutError",  # botocore
        "ReadTimeoutError",
        "EndpointConnectionError",
        "DeadlineExceeded",  # google-api-core
        "ServiceUnavailable",
    }
)


def transient(exc: BaseException) -> bool:
    """Whether a failed read is the cloud being busy or unreachable for a moment, so the next
    run is likely to succeed, rather than something wrong on our side (auth, a bad query)."""
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    if any(cls.__name__ in _NETWORK_ERRORS for cls in type(exc).__mro__):
        return True
    response = getattr(exc, "response", None)
    if isinstance(response, dict):  # botocore ClientError
        error = response.get("Error") or {}
        if error.get("Code") in _THROTTLE_CODES:
            return True
        status = (response.get("ResponseMetadata") or {}).get("HTTPStatusCode")
    else:
        # azure-core HttpResponseError has status_code; urllib HTTPError and
        # google-api-core errors have an integer code.
        status = getattr(exc, "status_code", None)
        if not isinstance(status, int):
            status = getattr(exc, "code", None)
        if not isinstance(status, int):
            status = getattr(response, "status_code", None)
    return isinstance(status, int) and status in TRANSIENT_STATUS
