import json
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import Request

from hackerspace_agent.budget_loop import Json
from hackerspace_agent.infrastructure.event_caption import editorial_warnings
from hackerspace_agent.infrastructure.event_intake import (
    _caption,
    _missing_fields,
    _public_event,
    _resolve_event_times,
)
from hackerspace_backend.adapters.event_google_calendar import GoogleEventCalendar
from hackerspace_backend.adapters.event_sqlite import SqliteEventProposalStore
from hackerspace_backend.application.prepare_event import PrepareEvent
from hackerspace_backend.domain.event_proposal import EventPreview


class EventParticipationTest(unittest.IsolatedAsyncioTestCase):
    def test_date_and_clocks_can_arrive_in_separate_messages(self) -> None:
        fields: dict[str, Json] = {
            "title": "Морг-Борк",
            "description": "Городское фэнтези",
            "channel": "dnd",
            "venue": "Дндшная",
            "venue_code": "dnd-room",
            "participation": "paid",
            "fee_kzt": 4000,
            "starts_at": None,
            "ends_at": None,
            "start_local_time": "19:00",
            "end_local_time": "22:00",
            "missing": ["starts_at", "ends_at"],
        }
        self.assertEqual(["дату события"], _missing_fields(fields))
        completed = _resolve_event_times(fields | {"local_date": "2026-12-20"})
        self.assertEqual([], _missing_fields(completed))
        self.assertEqual("2026-12-20T19:00:00+05:00", completed["starts_at"])
        self.assertEqual("2026-12-20T22:00:00+05:00", completed["ends_at"])

    def test_dnd_caption_matches_channel_layout(self) -> None:
        event = _public_event(
            {
                "title": "Фонарь над развалинами",
                "description": "В башне горит фонарь.\n\nНайдите смотрителя.",
                "starts_at": "2026-12-27T19:00:00+05:00",
                "ends_at": "2026-12-27T22:00:00+05:00",
                "venue": "Дндшная",
                "venue_code": "dnd-room",
                "participation": "paid",
                "fee_kzt": 4000,
                "speaker": "София",
                "game_system": "D&D 5e (2014)",
                "difficulty": "Подходит новичкам",
                "open_seats": 4,
                "public_contact": "@dargso",
            }
        )
        caption = _caption(event, "dnd")
        self.assertEqual(
            "🎲 <b>Фонарь над развалинами</b>\n\n"
            "В башне горит фонарь.\n\nНайдите смотрителя.\n\n"
            "📅 <b>Дата: 27.12.2026 19:00 – 22:00</b>\n"
            "🧙 <b>ГМ: София</b>\n"
            "🎮 <b>Система: D&amp;D 5e (2014)</b>\n"
            "🪓 <b>Сложность: Подходит новичкам</b>\n"
            "💰 <b>Стоимость: 4000 ₸</b>\n"
            "🪄 <b>Свободных мест: 4</b>\n"
            '📍 <b>Где:</b> <a href="https://t.me/blackicehackerspace/115">'
            "Дндшная, Алматы, ул. Жибек жолы, 66/1</a>\n\n"
            "🗡️ <b>Бронь мест:</b> @dargso",
            caption,
        )

        custom = replace(event, dnd_emoji={"title": "🐉", "gm": "🧝🏽‍♀️", "booking": "💬"})
        self.assertEqual(
            caption.replace("🎲 ", "🐉 ").replace("🧙 ", "🧝🏽‍♀️ ").replace("🗡️ ", "💬 "),
            _caption(custom, "dnd"),
        )
        self.assertEqual(_caption(event), _caption(custom))

    async def test_public_terms_survive_preview_storage_and_calendar_write(self) -> None:
        public: dict[str, Json] = {
            "title": "Митап",
            "description": "Собираем схему",
            "description_highlight": "схему",
            "starts_at": "2026-12-18T19:00:00+05:00",
            "start_local_time": "19:00",
            "end_local_time": None,
            "ends_at": "2026-12-18T21:00:00+05:00",
            "venue": "Холл",
            "venue_code": "hall",
            "channel": "main",
        }

        prepared = _public_event(
            public
            | {
                "participation": "free",
                "preparation": "Возьмите ножницы.",
            }
        )
        self.assertIn(
            "Собираем <b>схему</b>\n\n<b>Подготовка</b> · Возьмите ножницы.\n\n🎟 Вход:",
            _caption(prepared),
        )

        offsite = public | {
            "venue": "Библиотека",
            "venue_code": "off-site",
            "participation": "free",
        }
        self.assertEqual([], _missing_fields(offsite))
        unlinked = _caption(_public_event(offsite))
        self.assertIn("2ГИС", " ".join(editorial_warnings(unlinked, has_emphasis=True)))
        linked = _caption(_public_event(offsite | {"venue_url": "https://2gis.kz/almaty/firm/123"}))
        self.assertEqual([], editorial_warnings(linked, has_emphasis=True))
        self.assertIn(
            "После эмодзи нужен пробел.",
            editorial_warnings(linked.replace("Собираем", "🔥Собираем"), has_emphasis=True),
        )
        mapped = offsite | {"venue_url": "https://2gis.kz/almaty/firm/123"}
        self.assertEqual([], _missing_fields(mapped))
        self.assertIn('href="https://2gis.kz/almaty/firm/123"', _caption(_public_event(mapped)))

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
                    self.assertIn(label.removeprefix("Вход "), caption)
                    self.assertIn("Когда: <b>пятница, 18 декабря 2026</b>", caption)
                    self.assertIn("Время: <b>19:00 – 21:00</b>", caption)
                    self.assertIn("Где: <a", caption)
                    self.assertTrue(caption.startswith("<b>Митап</b>"))
                    self.assertIn("Собираем <b>схему</b>", caption)
                    self.assertIn('href="https://t.me/blackicehackerspace/115"', caption)
                    self.assertNotIn("старое", caption)
                    proposal_id = str(index)
                    prepare.start(proposal_id, "701", verified_resident=True)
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

        self.assertEqual(["цена"], _missing_fields(public))
        self.assertEqual(
            ["можно ли прийти без оплаты"],
            _missing_fields(public | {"participation": None, "missing": ["participation"]}),
        )
