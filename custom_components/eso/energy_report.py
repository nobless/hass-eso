"""Read provider totals from ESO's default energy report."""

import re
from decimal import Decimal
from html import unescape


def _selected_option(html: str, name: str) -> tuple[str, str] | None:
    select = re.search(
        rf'<select\b(?=[^>]*\bname=["\']{name}["\'])[^>]*>(.*?)</select>',
        html, re.S,
    )
    if not select:
        return None
    options = re.findall(r"<option\b([^>]*)>(.*?)</option>", select[1], re.S)
    for attrs, label in options:
        if len(options) == 1 or re.search(r"\sselected\b", attrs):
            value = re.search(r'\bvalue=["\']([^"\']*)["\']', attrs)
            if value:
                return unescape(value[1]), " ".join(unescape(label).split())
    return None


def parse_energy_report(html: str, meter_number: str) -> dict:
    """Accept only a report explicitly associated with this meter."""
    meter = _selected_option(html, "object")
    period = _selected_option(html, "energy_report")
    if not meter or meter[0] != meter_number or not period or not period[1]:
        return {}

    def amount(label: str) -> Decimal | None:
        match = re.search(
            rf'<div\b[^>]*class=["\']info-title["\'][^>]*>\s*{label}[^<]*</div>'
            r'\s*<div\b[^>]*class=["\']info-value["\'][^>]*>([^<]+)</div>',
            html,
        )
        if match:
            value = "".join(unescape(match[1]).split())
            if re.fullmatch(r"[0-9]+(?:,[0-9]+)?kWh", value):
                return Decimal(value[:-3].replace(",", "."))
        return None

    consumed = amount("Gauta iš tinklo")
    returned = amount("Atiduota į tinklą")
    if consumed is None or returned is None:
        return {}
    return {
        "period": period[1],
        "consumed": float(consumed),
        "returned": float(returned),
        "net": float(returned - consumed),
    }
