import asyncio
import hashlib
import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

from hackerspace_backend.application.apply_event_amendment import CalendarAmendmentRejected
from hackerspace_backend.domain.event_amendment import EventAmendment
from hackerspace_backend.domain.event_proposal import PublicEvent

_LOG = logging.getLogger(__name__)


def _request_json(request: Request) -> object:
    with urlopen(request, timeout=30) as response:
        body = response.read()
        return json.loads(body) if body else {}


class GoogleEventCalendar:
    def __init__(
        self,
        calendar_id: str,
        access_token: Callable[[], str],
        *,
        request_json: Callable[[Request], object] = _request_json,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._url = (
            f"https://www.googleapis.com/calendar/v3/calendars/{quote(calendar_id, safe='')}/events"
        )
        self._access_token = access_token
        self._request_json = request_json
        self._clock = clock

    async def create(self, event_id: str, event: PublicEvent) -> str | None:
        payload = _payload(event_id, event)
        result = await asyncio.to_thread(self._request, self._url, payload)
        return _matching_id(result, payload)

    async def find(self, event_id: str, event: PublicEvent) -> str | None:
        payload = _payload(event_id, event)
        result = await asyncio.to_thread(self._request, f"{self._url}/{payload['id']}")
        return _matching_id(result, payload)

    async def apply(
        self, calendar_ref: str, amendment: EventAmendment, original: PublicEvent
    ) -> bool:
        return await asyncio.to_thread(self._apply_amendment, calendar_ref, amendment, original)

    async def reconcile(
        self, calendar_ref: str, amendment: EventAmendment, original: PublicEvent
    ) -> bool:
        resource = self._resource(calendar_ref)
        try:
            result = await asyncio.to_thread(self._request, resource, report_http_error=True)
        except HTTPError as error:
            return amendment.replacement is None and error.code == 410
        return self._matches_amendment(result, calendar_ref, amendment)

    def _resource(self, calendar_ref: str) -> str:
        return f"{self._url}/{quote(calendar_ref, safe='')}"

    def _apply_amendment(
        self, calendar_ref: str, amendment: EventAmendment, original: PublicEvent
    ) -> bool:
        resource = self._resource(calendar_ref)
        before = self._request(resource)
        if self._matches_amendment(before, calendar_ref, amendment):
            return True
        expected = _payload(amendment.event_id, original) | {"id": calendar_ref}
        if _matching_id(before, expected) is None:
            raise CalendarAmendmentRejected("Calendar could not confirm the original event")
        assert isinstance(before, dict)
        etag = before.get("etag")
        if not isinstance(etag, str) or not etag:
            raise CalendarAmendmentRejected("Calendar did not provide a version for the event")

        replacement = amendment.replacement
        now = self._clock()
        if now >= original.starts_at or (
            replacement is not None and now >= replacement.event.starts_at
        ):
            raise CalendarAmendmentRejected("an affected event has already started")
        try:
            if replacement is None:
                result = self._request(resource, method="DELETE", etag=etag, report_http_error=True)
                return result is not None
            payload = _payload(amendment.event_id, replacement.event)
            payload.pop("id")
            result = self._request(
                resource, payload, method="PATCH", etag=etag, report_http_error=True
            )
        except HTTPError as error:
            if error.code in {400, 401, 403, 404, 412}:
                raise CalendarAmendmentRejected(
                    "Calendar rejected the conditional change"
                ) from None
            return False
        return self._matches_amendment(result, calendar_ref, amendment)

    @staticmethod
    def _matches_amendment(result: object, calendar_ref: str, amendment: EventAmendment) -> bool:
        replacement = amendment.replacement
        if replacement is None:
            return (
                isinstance(result, dict)
                and result.get("id") == calendar_ref
                and result.get("status") == "cancelled"
            )
        expected = _payload(amendment.event_id, replacement.event) | {"id": calendar_ref}
        return _matching_id(result, expected) is not None

    def _request(
        self,
        url: str,
        payload: dict[str, object] | None = None,
        *,
        method: str | None = None,
        etag: str | None = None,
        report_http_error: bool = False,
    ) -> object:
        try:
            data = json.dumps(payload, ensure_ascii=False).encode() if payload else None
            headers = {
                "Authorization": f"Bearer {self._access_token()}",
                "Content-Type": "application/json",
            }
            if etag is not None:
                headers["If-Match"] = etag
            return self._request_json(Request(url, data=data, headers=headers, method=method))
        except HTTPError as error:
            if report_http_error:
                raise
            _LOG.info("Calendar event operation returned HTTP %d", error.code)
        except (OSError, ValueError) as error:
            _LOG.warning("Calendar event acknowledgement unavailable (%s)", type(error).__name__)
        return None


def _payload(event_id: str, event: PublicEvent) -> dict[str, object]:
    description = [event.description, event.participation_text]
    if event.public_contact:
        description.append(event.public_contact)
    return {
        "id": hashlib.sha256(event_id.encode()).hexdigest(),
        "summary": event.title,
        "location": event.venue,
        "description": "\n\n".join(description),
        "start": {"dateTime": event.starts_at.isoformat()},
        "end": {"dateTime": event.ends_at.isoformat()},
    }


def _matching_id(result: object, expected: dict[str, object]) -> str | None:
    if not isinstance(result, dict) or result.get("status") != "confirmed":
        return None
    if result.get("recurrence") or result.get("recurringEventId"):
        return None
    if any(
        result.get(key) != expected[key] for key in ("id", "summary", "location", "description")
    ):
        return None
    for boundary in ("start", "end"):
        actual = _date_time(result.get(boundary))
        if actual is None or actual != _date_time(expected[boundary]):
            return None
    event_id = expected["id"]
    assert isinstance(event_id, str)
    return event_id


def _date_time(value: object) -> datetime | None:
    date_time = value.get("dateTime") if isinstance(value, dict) else None
    if isinstance(date_time, str):
        try:
            return datetime.fromisoformat(date_time)
        except ValueError:
            pass
    return None
