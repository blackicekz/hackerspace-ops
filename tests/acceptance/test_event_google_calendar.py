import json
import unittest
from dataclasses import replace
from datetime import datetime
from email.message import Message
from urllib.error import HTTPError
from urllib.request import Request

from hackerspace_backend.adapters.event_google_calendar import GoogleEventCalendar
from hackerspace_backend.application.apply_event_amendment import CalendarAmendmentRejected
from hackerspace_backend.domain.event_amendment import AmendmentKind, EventAmendment
from hackerspace_backend.domain.event_proposal import EventPreview, PublicEvent


class EventGoogleCalendarTest(unittest.IsolatedAsyncioTestCase):
    async def test_reconciles_only_existing_calendar_event_matching_approved_facts(self) -> None:
        event = PublicEvent(
            "Митап",
            "Собираем схему",
            datetime.fromisoformat("2026-12-18T19:00:00+05:00"),
            datetime.fromisoformat("2026-12-18T21:00:00+05:00"),
            "Холл",
            4000,
            "на входе",
        )
        stored: dict[str, object] = {}
        requests: list[tuple[str, str]] = []

        def provider(request: Request) -> object:
            requests.append((request.get_method(), request.full_url))
            if request.get_method() == "POST":
                assert isinstance(request.data, bytes)
                stored.update(json.loads(request.data))
                stored["status"] = "confirmed"
                raise TimeoutError()
            return stored

        calendar = GoogleEventCalendar(
            "staging@example.invalid", lambda: "fixture", request_json=provider
        )
        self.assertIsNone(await calendar.create("event-1", event))
        reference = await calendar.find("event-1", event)
        self.assertIsNotNone(reference)
        self.assertRegex(str(reference), "^[0-9a-f]{64}$")
        self.assertEqual(
            [
                (
                    "POST",
                    "https://www.googleapis.com/calendar/v3/calendars/staging%40example.invalid/events",
                ),
                (
                    "GET",
                    f"https://www.googleapis.com/calendar/v3/calendars/staging%40example.invalid/events/{reference}",
                ),
            ],
            requests,
        )
        stored["start"] = {"dateTime": "2026-12-18T14:00:00Z"}
        self.assertEqual(reference, await calendar.find("event-1", event))
        stored["location"] = "Митапхана"
        self.assertIsNone(await calendar.find("event-1", event))
        stored["location"] = event.venue
        stored["status"] = "cancelled"
        self.assertIsNone(await calendar.find("event-1", event))
        stored["status"] = "confirmed"
        stored["recurrence"] = ["RRULE:FREQ=WEEKLY"]
        self.assertIsNone(await calendar.find("event-1", event))
        stored.pop("recurrence")
        stored["recurringEventId"] = reference
        self.assertIsNone(await calendar.find("event-1", event))

    async def test_conditional_move_and_cancellation_reconcile_by_the_same_reference(self) -> None:
        event = PublicEvent(
            "Митап",
            "Собираем схему",
            datetime.fromisoformat("2026-12-18T19:00:00+05:00"),
            datetime.fromisoformat("2026-12-18T21:00:00+05:00"),
            "Холл",
            4000,
            "на входе",
        )
        replacement = replace(event, venue="Митапхана")
        move = EventAmendment(
            "move",
            "event-1",
            2,
            AmendmentKind.MOVE,
            EventPreview(replacement, "main", "Новый анонс", "cover"),
        )
        cancel = EventAmendment("cancel", "event-1", 3, AmendmentKind.CANCEL)
        stored: dict[str, object] = {}
        methods: list[str] = []
        reject = True

        def provider(request: Request) -> object:
            method = request.get_method()
            methods.append(method)
            if method == "POST":
                assert isinstance(request.data, bytes)
                stored.update(json.loads(request.data), status="confirmed", etag='"v1"')
            if method == "PATCH":
                self.assertEqual('"v1"', request.get_header("If-match"))
                if reject:
                    raise HTTPError(request.full_url, 412, "fixture", Message(), None)
                assert isinstance(request.data, bytes)
                fields = json.loads(request.data)
                self.assertNotIn("id", fields)
                stored.update(fields, etag='"v2"')
                raise TimeoutError()
            if method == "DELETE":
                self.assertEqual('"v2"', request.get_header("If-match"))
                stored["status"] = "cancelled"
                return {}
            return dict(stored)

        calendar = GoogleEventCalendar(
            "fixture",
            lambda: "fixture",
            request_json=provider,
            clock=lambda: datetime.fromisoformat("2026-12-17T10:00:00+05:00"),
        )
        reference = await calendar.create("event-1", event)
        assert reference is not None
        with self.assertRaises(CalendarAmendmentRejected):
            await calendar.apply(reference, move, event)
        reject = False
        self.assertFalse(await calendar.apply(reference, move, event))
        self.assertTrue(await calendar.reconcile(reference, move, event))
        self.assertTrue(await calendar.apply(reference, cancel, replacement))
        self.assertTrue(await calendar.reconcile(reference, cancel, replacement))
        self.assertEqual(
            ["POST", "GET", "PATCH", "GET", "PATCH", "GET", "GET", "DELETE", "GET"],
            methods,
        )
