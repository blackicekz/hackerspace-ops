from html import unescape
from re import sub

from telegram.constants import MessageLimit


def fits_photo_caption(caption: str) -> bool:
    visible = unescape(sub(r"<[^>]*>", "", caption))
    return len(visible.encode("utf-16-le")) <= 2 * MessageLimit.CAPTION_LENGTH
