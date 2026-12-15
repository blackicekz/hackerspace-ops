from html import unescape
from re import compile, sub
from urllib.parse import urlsplit

from telegram.constants import MessageLimit

_EMOJI = r"[\U0001F300-\U0001FAFF\u2600-\u27BF]"
_EMOJI_WITHOUT_SPACE = compile(
    rf"{_EMOJI}[\ufe0f\U0001F3FB-\U0001F3FF]?(?:\u200d{_EMOJI}[\ufe0f\U0001F3FB-\U0001F3FF]?)*"
    r"(?=[^\W_])"
)


def visible_caption(caption: str) -> str:
    return unescape(sub(r"<[^>]*>", "", caption))


def fits_photo_caption(caption: str) -> bool:
    return len(visible_caption(caption).encode("utf-16-le")) <= 2 * MessageLimit.CAPTION_LENGTH


def editorial_warnings(caption: str, *, has_emphasis: bool) -> list[str]:
    visible = visible_caption(caption)
    warnings = []
    if len(visible) > 820 or visible.count("\n") > 15:
        warnings.append("Текст может занять больше одного экрана. Попробуйте сократить описание.")
    if not has_emphasis:
        warnings.append("Выделите жирным главное в описании.")
    if _EMOJI_WITHOUT_SPACE.search(visible):
        warnings.append("После эмодзи нужен пробел.")
    if 'href="' not in caption:
        warnings.append("Добавьте ссылку на вход в Black Ice или на площадку в 2ГИС.")
    return warnings


def map_url(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if any(char.isspace() for char in value):
        return None
    try:
        parsed = urlsplit(value)
    except ValueError:
        return None
    if (
        parsed.scheme != "https"
        or parsed.netloc.lower()
        not in {"2gis.kz", "2gis.ru", "www.2gis.kz", "www.2gis.ru", "go.2gis.com", "2gis.com"}
        or parsed.path in ("", "/")
    ):
        return None
    return value
