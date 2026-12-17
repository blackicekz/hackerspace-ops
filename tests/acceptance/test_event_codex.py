import json
import unittest
from typing import Any
from unittest.mock import Mock

from hackerspace_agent.adapters.event_codex import CodexEventExtractor
from hackerspace_agent.budget_loop import Json
from hackerspace_backend.domain.event_proposal import VENUE_CODES


class EventCodexTest(unittest.IsolatedAsyncioTestCase):
    async def test_requests_strict_public_draft_and_preserves_missing_fields(self) -> None:
        facts = {
            "title": "Знакомство с электроникой",
            "description": "Собираем простую схему",
            "starts_at": "2026-12-17T19:00:00+05:00",
            "ends_at": None,
            "local_date": None,
            "start_local_time": "19:00",
            "end_local_time": None,
            "venue": None,
            "venue_code": None,
            "channel": "main",
            "public_contact": None,
            "payment_instructions": None,
            "fee_kzt": None,
            "participation": "paid",
            "weekly_count": 1,
            "cover_date_color": None,
            "dnd_emoji": None,
            "cover_font": None,
            "speaker": None,
            "game_system": None,
            "difficulty": None,
            "preparation": None,
            "open_seats": None,
            "venue_url": None,
            "description_highlight": None,
            "missing": ["ends_at", "venue", "fee_kzt", "payment_instructions"],
        }
        respond = Mock(
            return_value={
                "output": [{"content": [{"type": "output_text", "text": json.dumps(facts)}]}]
            }
        )
        extractor = CodexEventExtractor("test-model", respond, VENUE_CODES)
        result = await extractor.extract(
            "Митап 17 декабря в 19:00. Внутреннее: спикеру 60%.",
            {},
            "2026-12-12T19:00:00+05:00",
        )

        payload = respond.call_args.args[0]
        output_format = payload["text"]["format"]
        self.assertTrue(output_format["strict"])
        self.assertEqual(set(facts), set(output_format["schema"]["required"]))
        self.assertNotIn("private_terms", output_format["schema"]["properties"])
        self.assertEqual(facts, result)
        self.assertNotIn("60%", str(result))

    async def test_revision_ignores_changes_outside_the_requested_fields(self) -> None:
        def respond(payload: dict[str, Any]) -> dict[str, Any]:
            schema = payload["text"]["format"]["schema"]
            facts = dict.fromkeys(schema["required"])
            facts.update(
                changed_fields=["description", "public_contact", "dnd_emoji.title"],
                description="Обновлённый текст",
                dnd_emoji={"title": "🐉", "booking": None},
                participation=None,
                starts_at="2030-01-01T19:00:00+05:00",
                missing=["participation", "venue"],
            )
            return {"output": [{"content": [{"type": "output_text", "text": json.dumps(facts)}]}]}

        extractor = CodexEventExtractor("test-model", Mock(side_effect=respond), VENUE_CODES)
        current: dict[str, Json] = {
            "description": "Исходный текст",
            "participation": "donation",
            "starts_at": "2026-12-17T19:00:00+05:00",
            "public_contact": "@organizer",
            "dnd_emoji": {"title": "🎲", "booking": "💬"},
            "missing": ["ends_at"],
        }
        result = await extractor.extract(
            "Перепиши текст, убери контакт и поставь 🐉 в заголовке",
            current,
            "2026-12-12T19:00:00+05:00",
        )
        self.assertEqual(
            current
            | {
                "description": "Обновлённый текст",
                "public_contact": None,
                "dnd_emoji": {"title": "🐉", "booking": "💬"},
            },
            result,
        )
