import asyncio
import json
from base64 import b64encode
from io import BytesIO
from pathlib import Path
from subprocess import DEVNULL, run
from tempfile import TemporaryDirectory
from threading import Lock
from zoneinfo import ZoneInfo

from hackerspace_backend.domain.event_proposal import Participation, PublicEvent
from PIL import Image

from hackerspace_agent.resources import BLACK_ICE_STREET_ADDRESS

_ALMATY = ZoneInfo("Asia/Almaty")
_RENDER_LOCK = Lock()
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


class EventPosterRenderer:
    def __init__(self, cli_path: Path) -> None:
        self._cli_path = cli_path.resolve()

    async def __call__(
        self,
        event: PublicEvent,
        date_color: str | None,
        photo: bytes | None = None,
        channel: str = "main",
        font: str | None = None,
    ) -> bytes:
        return await asyncio.to_thread(self._render, event, date_color, photo, channel, font)

    def _render(
        self,
        event: PublicEvent,
        date_color: str | None,
        photo: bytes | None,
        channel: str,
        font: str | None,
    ) -> bytes:
        start = event.starts_at.astimezone(_ALMATY)
        end = event.ends_at.astimezone(_ALMATY)
        date = f"{start:%d/%m/%Y}"
        interval = f"{start:%H:%M} – {end:%H:%M}"
        if end.date() != start.date():
            date = f"{start:%d/%m/%Y} – {end:%d/%m/%Y}"
        subtitle = event.participation_label
        if event.participation is Participation.DONATION:
            subtitle = "Донат по желанию"
        if event.weekly_count > 1:
            date = f"Старт {date}"
        template = "event-dd" if channel == "dnd" else "event-default"
        if channel != "dnd" and photo is not None and event.speaker:
            template = "event-meetup"
        address = event.venue
        if event.venue_code not in (None, "off-site"):
            address = f"г. Алматы\n{BLACK_ICE_STREET_ADDRESS}"
        config = {
            "template": template,
            "Дата": date,
            "Время": interval,
            "Заголовок": event.title,
            "Подзаголовок": subtitle,
            "Спикер": event.speaker or "",
            "Подтекст": event.game_system or "",
            "Адрес": address,
            "Цвет даты": date_color or "white",
            "Шрифт заголовка": font if font in {"sans", "serif", "mono"} else "default",
        }
        if photo is not None:
            with Image.open(BytesIO(photo), formats=["JPEG", "PNG", "WEBP"]) as source:
                source.thumbnail((1500, 1100))
                with BytesIO() as output:
                    source.convert("RGB").save(output, "JPEG", quality=87)
                    config["Фото афиши"] = "data:image/jpeg;base64," + b64encode(
                        output.getvalue()
                    ).decode("ascii")
        with TemporaryDirectory(prefix="blackice-event-poster-") as directory:
            draft = Path(directory) / "event.json"
            poster = Path(directory) / "event.png"
            draft.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
            # The extracted CLI writes a shared debug HTML file beside its template.
            with _RENDER_LOCK:
                run(
                    ["node", str(self._cli_path), str(draft), "--output", str(poster)],
                    check=True,
                    timeout=60,
                    stdout=DEVNULL,
                )
            image = poster.read_bytes()
        if not image.startswith(_PNG_SIGNATURE):
            raise ValueError("event renderer did not produce a PNG")
        return image
