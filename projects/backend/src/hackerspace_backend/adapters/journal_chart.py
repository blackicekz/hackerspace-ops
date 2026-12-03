from enum import StrEnum
from io import BytesIO

from PIL import Image, ImageDraw, ImageFont

from hackerspace_backend.application.journal_report import DateAxis, JournalReport, format_kzt

MAX_CHART_GROUPS = 12
_FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"


class ChartMeasure(StrEnum):
    INCOME_EXPENSE = "income_expense"
    INCOME = "income"
    EXPENSE = "expense"
    NET = "net"
    COUNT = "count"


def render_chart(report: JournalReport, measure: ChartMeasure) -> bytes:
    groups = report.groups or (("Итого", report.total),)
    if len(groups) > MAX_CHART_GROUPS:
        raise ValueError("too many groups for a chart")
    names = {
        "income": "Приходы",
        "expense": "Расходы",
        "net": "Сальдо",
        "count": "Операции",
    }
    measures = ("income", "expense") if measure is ChartMeasure.INCOME_EXPENSE else (measure.value,)
    series = tuple(
        (
            names[item],
            tuple(
                {
                    "income": a.income_minor,
                    "expense": a.expense_minor,
                    "net": a.net_minor,
                    "count": a.count,
                }[item]
                for _, a in groups
            ),
        )
        for item in measures
    )
    values = [value for _, row in series for value in row]
    low = min(0, *values)
    high = max(0, *values)
    width, height = 1200, 640
    image = Image.new("RGB", (width, height), "#151918")
    draw = ImageDraw.Draw(image)
    title = ImageFont.truetype(_FONT, 33)
    font = ImageFont.truetype(_FONT, 21)
    narrow = ImageFont.truetype(_FONT, 15)
    query = report.query
    axis = "Дата операции" if query.axis is DateAxis.PAID else "Целевой месяц"
    unit = "шт." if measure is ChartMeasure.COUNT else "₸"
    heading = "Бюджет Black Ice"
    draw.text((40, 28), heading, font=title, fill="#f2f3ef")
    draw.text(
        (40, 78),
        f"{query.status} · {axis} · {query.start:%d.%m.%Y} – {query.end:%d.%m.%Y} (до) · {unit}",
        font=font,
        fill="#c1cec6",
    )
    colors = ("#8cbaa2", "#efaa79")
    for idx, (name, _) in enumerate(series):
        left = 42 + 220 * idx
        draw.rectangle((left, 122, left + 20, 140), fill=colors[idx])
        draw.text((left + 29, 119), name, font=font, fill="#f2f3ef")

    top, bottom = 184, 536
    span = max(high - low, 1)

    def ordinate(value: int) -> int:
        return bottom - ((value - low) * (bottom - top)) // span

    zero = ordinate(0)
    draw.line((42, zero, width - 42, zero), fill="#9eaaa3", width=2)
    step = (width - 84) // len(groups)
    bar_width = min(98, (step - 14) // len(series))
    for idx, (label, _) in enumerate(groups):
        center = 42 + idx * step + step // 2
        while len(label) > 1 and draw.textlength(label, font=narrow) > step - 4:
            label = label[:-1] if not label.endswith("…") else label[:-2] + "…"
            if not label.endswith("…"):
                label += "…"
        draw.text((center, 579), label, anchor="mm", font=narrow, fill="#f2f3ef")
        first_left = center - bar_width * len(series) // 2
        for j, (_, row) in enumerate(series):
            value = row[idx]
            left = first_left + j * bar_width
            y = ordinate(value)
            if value:
                draw.rectangle(
                    (left, min(y, zero), left + bar_width - 4, max(y, zero)), fill=colors[j]
                )
            text = str(value) if measure is ChartMeasure.COUNT else format_kzt(value)
            draw.text(
                (left + bar_width // 2, y - 12 if value >= 0 else y + 12),
                text,
                anchor="mm",
                font=narrow,
                fill="#f2f3ef",
            )
    stream = BytesIO()
    image.save(stream, format="PNG")
    return stream.getvalue()
