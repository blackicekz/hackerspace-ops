from collections.abc import Awaitable, Callable
from html import escape
from typing import Any

from markdown_it import MarkdownIt
from telegram.constants import ParseMode
from telegram.error import BadRequest

_MARKDOWN = MarkdownIt("commonmark", {"html": False}).disable(["image", "list", "hr"])
for token, html in {
    "paragraph_open": "",
    "paragraph_close": "\n\n",
    "heading_open": "<b>",
    "heading_close": "</b>\n\n",
    "softbreak": "\n",
    "hardbreak": "\n",
}.items():
    _MARKDOWN.add_render_rule(token, lambda *_, rendered=html: rendered)


async def send_markdown[Result](
    send: Callable[..., Awaitable[Result]],
    text: str,
    *args: Any,
    caption: bool = False,
    **kwargs: Any,
) -> Result:
    rendered = _MARKDOWN.render(text).strip()
    if rendered and rendered != escape(text.strip(), quote=False):
        try:
            if caption:
                return await send(*args, caption=rendered, parse_mode=ParseMode.HTML, **kwargs)
            return await send(*args, rendered, parse_mode=ParseMode.HTML, **kwargs)
        except BadRequest as error:
            if "parse entities" not in str(error).casefold():
                raise
    if caption:
        return await send(*args, caption=text, **kwargs)
    return await send(*args, text, **kwargs)
