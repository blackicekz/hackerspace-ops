import unittest
from unittest.mock import AsyncMock

from hackerspace_agent.infrastructure.telegram_markdown import send_markdown
from telegram.constants import ParseMode
from telegram.error import BadRequest


class TelegramMarkdownTest(unittest.IsolatedAsyncioTestCase):
    async def test_common_markdown_and_html_escaping(self) -> None:
        send = AsyncMock()
        await send_markdown(send, "## Итог\n\n**42 ₸** и `x < 2`. <b>текст</b>")
        send.assert_awaited_once_with(
            "<b>Итог</b>\n\n<strong>42 ₸</strong> и <code>x &lt; 2</code>. "
            "&lt;b&gt;текст&lt;/b&gt;",
            parse_mode=ParseMode.HTML,
        )

    async def test_caption_falls_back_only_on_parse_error(self) -> None:
        send = AsyncMock(side_effect=[BadRequest("Can't parse entities"), None])
        await send_markdown(send, "**Подпись**", b"image", caption=True)
        self.assertEqual(send.await_count, 2)
        send.assert_awaited_with(b"image", caption="**Подпись**")
