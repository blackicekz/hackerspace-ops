import unittest
from unittest.mock import AsyncMock, MagicMock

from hackerspace_agent.infrastructure.event_telegram import TelegramEventAnnouncements
from telegram.error import BadRequest, NetworkError


class EventTelegramAmendmentsTest(unittest.IsolatedAsyncioTestCase):
    async def test_marks_only_original_channel_and_records_separate_notice(self) -> None:
        bot = AsyncMock()
        announcements = TelegramEventAnnouncements(
            bot, {"main": -1000000000123, "dnd": -1000000000321}
        )
        bot.send_photo.return_value = MagicMock(chat_id=-1000000000123, message_id=10)
        original = await announcements.send("main", "Митап", "cover")
        self.assertEqual("https://t.me/c/123/10", original)
        assert original is not None
        self.assertFalse(await announcements.mark("dnd", original, "Отменено"))
        bot.edit_message_caption.assert_not_awaited()

        bot.edit_message_caption.side_effect = [
            NetworkError("fixture"),
            BadRequest("Message is not modified"),
        ]
        self.assertFalse(await announcements.mark("main", original, "Отменено"))
        self.assertTrue(await announcements.mark("main", original, "Отменено"))
        bot.edit_message_caption.assert_awaited_with(
            chat_id=-1000000000123, message_id=10, caption="Отменено", parse_mode="HTML"
        )
        bot.send_message.return_value = MagicMock(chat_id=-1000000000123, message_id=11)
        notice = await announcements.send_notice("main", "Митап отменён.")
        self.assertEqual("https://t.me/c/123/11", notice)
        bot.send_message.assert_awaited_once_with(chat_id=-1000000000123, text="Митап отменён.")
