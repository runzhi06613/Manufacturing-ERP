"""Layout for the dashboard. Source rows come from its existing Beijing-day aggregate."""
from decimal import ROUND_CEILING, Decimal


def _indexes(length, limit):
    if length <= limit:
        return set(range(length))
    return {round(i * (length - 1) / (limit - 1)) for i in range(limit)}


def _chart(rows, currency, amounts, order_count):
    # Four equal bands. Round up to a readable step without losing cents.
    quarter = max(amounts) / 4
    unit = Decimal(1).scaleb(max(quarter.adjusted(), -2))
    step = (quarter / unit).to_integral_value(rounding=ROUND_CEILING) * unit or Decimal(1)
    ceiling = step * 4
    ticks = _indexes(len(rows), 7)
    compact_ticks = _indexes(len(rows), 4)
    coordinates, markers, dates = [], [], []
    for i, (row, value) in enumerate(zip(rows, amounts, strict=True)):
        # Percent coordinates remain locale-independent, unlike formatted money labels.
        x = f"{100 * i / (len(rows) - 1):.3f}" if len(rows) > 1 else "50"
        y = f"{100 * (ceiling - value) / ceiling:.3f}"
        coordinates.append(f"{x},{y}")
        if len(rows) <= 31 or i in ticks:
            markers.append({"x": x, "y": y, "date": row["date"], "amount": value})
        if i in ticks or i in compact_ticks:
            dates.append({"x": x, "date": row["date"], "wide": i in ticks, "compact": i in compact_ticks})
    return {
        "currency": currency, "total": sum(amounts), "order_count": order_count,
        "scale": [i * step for i in range(4, -1, -1)],
        "coordinates": " ".join(coordinates) if len(rows) > 1 else "",
        "markers": markers, "dates": dates,
    }


def revenue_charts(revenue_rows):
    """The table shows newest first. Plot oldest first using the same USD totals."""
    rows = list(reversed(revenue_rows))
    return [_chart(rows, "USD", [row["amount"] for row in rows], sum(row["order_count"] for row in rows))]
