from enum import StrEnum
from io import BytesIO

from PIL import Image, ImageDraw, ImageFont

from hackerspace_backend.application.journal_report import DateAxis, JournalReport, format_kzt

_FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"


class ChartMeasure(StrEnum):
    INCOME_EXPENSE = "income_expense"
    INCOME = "income"
    EXPENSE = "expense"
    NET = "net"
    COUNT = "count"


def render_chart(report: JournalReport, measure: ChartMeasure) -> bytes:
    groups = report.groups or (("Итого", report.total),)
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
    width, height = max(1200, min(1600, 110 * len(groups))), 640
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
    plot_left = 130
    plot_right = width - 42
    plot_width = plot_right - plot_left
    for value in {low, high, 0}:
        y = ordinate(value)
        draw.line((plot_left, y, plot_right, y), fill="#323d38")
        if value == 0 or abs(y - zero) >= 16:
            label = str(value) if measure is ChartMeasure.COUNT else format_kzt(value)
            draw.text((plot_left - 8, y), label, font=narrow, fill="#c1cec6", anchor="rm")
    draw.line((plot_left, zero, plot_right, zero), fill="#9eaaa3", width=2)
    step = plot_width // len(groups)
    label_stride = max(1, (95 + step - 1) // step)
    gap = min(14, step // 4)
    bar_width = min(98, (step - gap) // len(series))
    for idx, (label, _) in enumerate(groups):
        center = plot_left + (2 * idx + 1) * plot_width // (2 * len(groups))
        if idx % label_stride == 0:
            label_width = step * label_stride - 4
            if draw.textlength(label, font=narrow) > label_width:
                label = label.rstrip("…")
                while label and draw.textlength(label + "…", font=narrow) > label_width:
                    label = label[:-1]
                label += "…"
            half = int(draw.textlength(label, font=narrow) / 2) + 4
            tick = min(width - half, max(half, center))
            draw.text((tick, 579), label, anchor="mm", font=narrow, fill="#f2f3ef")
        first_left = center - bar_width * len(series) // 2
        for j, (_, row) in enumerate(series):
            value = row[idx]
            left = first_left + j * bar_width
            y = ordinate(value)
            if value:
                draw.rectangle(
                    (left, min(y, zero), left + max(0, bar_width - 4), max(y, zero)),
                    fill=colors[j],
                )
            text = str(value) if measure is ChartMeasure.COUNT else format_kzt(value)
            if draw.textlength(text, font=narrow) <= bar_width - 4:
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
