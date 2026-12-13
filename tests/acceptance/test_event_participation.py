import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import Request

from hackerspace_agent.budget_loop import Json
from hackerspace_agent.infrastructure.event_intake import _caption, _missing_fields, _public_event
from hackerspace_backend.adapters.event_google_calendar import GoogleEventCalendar
from hackerspace_backend.adapters.event_sqlite import SqliteEventProposalStore
from hackerspace_backend.application.prepare_event import PrepareEvent
from hackerspace_backend.domain.event_proposal import EventPreview


class EventParticipationTest(unittest.IsolatedAsyncioTestCase):
    async def test_public_terms_survive_preview_storage_and_calendar_write(self) -> None:
        public: dict[str, Json] = {
            "title": "Митап",
            "description": "Собираем схему",
            "starts_at": "2026-12-18T19:00:00+05:00",
            "start_local_time": "19:00",
            "end_local_time": None,
            "ends_at": "2026-12-18T21:00:00+05:00",
            "venue": "Холл",
            "venue_code": "hall",
            "channel": "main",
        }

        payloads: list[dict[str, str]] = []

        def provider(request: Request) -> object:
            assert isinstance(request.data, bytes)
            result = json.loads(request.data)
            payloads.append(result)
            return result | {"status": "confirmed"}

        calendar = GoogleEventCalendar("fixture", lambda: "fixture", request_json=provider)
        cases: list[tuple[dict[str, Json], str]] = [
            (
                {"participation": "free", "fee_kzt": 4000, "payment_instructions": "старое"},
                "Бесплатно",
            ),
            ({"participation": "donation"}, "Вход свободный, донат по желанию"),
            (
                {"participation": "donation", "fee_kzt": 1500, "payment_instructions": "на входе"},
                "Рекомендуемый донат 1500 ₸",
            ),
            (
                {"participation": "minimum", "fee_kzt": 2000, "payment_instructions": "на входе"},
                "Вход от 2000 ₸",
            ),
        ]
        with TemporaryDirectory() as directory:
            database = Path(directory) / "events.sqlite"
            prepare = PrepareEvent(SqliteEventProposalStore(database))
            for index, (terms, label) in enumerate(cases):
                with self.subTest(terms=terms):
                    facts = public | terms
                    self.assertEqual([], _missing_fields(facts))
                    event = _public_event(facts)
                    caption = _caption(event)
                    self.assertIn(label, caption)
                    self.assertNotIn("старое", caption)
                    proposal_id = str(index)
                    prepare.start(proposal_id, "701")
                    prepare.set_preview(
                        proposal_id, "701", 0, EventPreview(event, "main", caption, "cover")
                    )
                    restored = SqliteEventProposalStore(database).get(proposal_id)
                    assert restored is not None and restored.draft.preview is not None
                    self.assertIsNotNone(
                        await calendar.create(proposal_id, restored.draft.preview.event)
                    )
                    self.assertIn(label, payloads[-1]["description"])
                    self.assertNotIn("старое", payloads[-1]["description"])

        self.assertEqual(["цена", "способ оплаты"], _missing_fields(public))
        self.assertEqual(
            ["можно ли прийти без оплаты"],
            _missing_fields(public | {"participation": None, "missing": ["participation"]}),
        )
