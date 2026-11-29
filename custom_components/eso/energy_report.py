"""Read provider totals from ESO's default energy report."""

import re
from decimal import Decimal
from html import unescape


def _selected_option(html: str, name: str) -> tuple[str, str] | None:
    select = re.search(
        rf'<select\b(?=[^>]*\bname=["\']{re.escape(name)}["\'])[^>]*>(.*?)</select>',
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

    def clean(markup: str) -> str:
        return " ".join(unescape(re.sub(r"<[^>]+>", "", markup)).split())

    def field(label: str, *, table: bool = False) -> str:
        if table:
            pattern = r"<tr\b[^>]*>\s*<td\b[^>]*>((?:(?!</td>).)*)</td>\s*<td\b[^>]*>((?:(?!</td>).)*)</td>"
        else:
            pattern = (
                r'<div\b[^>]*class=["\']info-title["\'][^>]*>(.*?)</div>'
                r'\s*<div\b[^>]*class=["\']info-value["\'][^>]*>(.*?)</div>'
            )
        # Match a single cell or div without consuming surrounding rows.
        for title, value in re.findall(pattern, html, re.S):
            if clean(title).startswith(label):
                return clean(value)
        return ""

    def number(value: str, unit: str) -> Decimal | None:
        compact = "".join(value.split())
        if re.fullmatch(r"[0-9]+(?:,[0-9]+)?" + re.escape(unit), compact):
            return Decimal(compact.removesuffix(unit).replace(",", "."))
        return None

    consumed = number(field("Gauta iš tinklo"), "kWh")
    returned = number(field("Atiduota į tinklą"), "kWh")
    if consumed is None or returned is None:
        return {}
    details = {}
    numeric_fields = (
        ("assigned_plant_count", "Objektui priskirtų elektrinių kiekis", "", True),
        ("assigned_generation_kw", "Objektui priskirta elektrinės", "kW", True),
        ("permitted_generation_kw", "Objekto leistina generuoti galia", "kW", True),
        ("recovered_energy_eur_per_year", "Už atgautą energijos kiekį", "Eur", False),
        ("generation_capacity_eur_per_year", "Už leistiną generuoti", "Eur", False),
        ("generated_energy_eur_per_year", "Atsiskaitymas pagamintomis kilovatvalandėmis", "Eur", False),
        ("peak_export_kw", "Pasiekta maksimali atidavimo į tinklą galia", "kW", False),
        ("generation_limit_utilization_percent", "Galios išnaudojimas", "%", False),
        ("generation_limit_exceedances", "Kiek kartų viršyta galia", "", False),
        ("estimated_battery_capacity_kwh", "Apskaičiuota kaupiklio talpa", "kWh", False),
        ("estimated_summer_backup_hours", "Kiek valandų būtų užtikrinamas tiekimas vasarą", "val.", False),
        ("estimated_winter_backup_hours", "Kiek valandų būtų užtikrinamas tiekimas žiemą", "val.", False),
    )
    for key, label, unit, table in numeric_fields:
        if (value := number(field(label, table=table), unit)) is not None:
            details[key] = float(value)
    if producer := field("Gamintojo tipas", table=True):
        details["producer_type"] = producer
    for key, class_name, prefix in (
        ("recommended_settlement_method", "recommendation-text", "Rekomenduojamas atsiskaitymo būdas:"),
        ("current_settlement_method", "current-payment-method", "Šiuo metu jums priskirtas atsiskaitymo būdas:"),
    ):
        for markup in re.findall(rf'<div\b[^>]*class=["\']{class_name}["\'][^>]*>(.*?)</div>', html, re.S):
            value = clean(markup)
            if value.startswith(prefix):
                details[key] = value.removeprefix(prefix).strip()
                break
    for key, class_name in (
        ("energy_balance_recommendation", "balance-recommendation-text"),
        ("generation_utilization_recommendation", "utilization-recommendation-box"),
    ):
        match = re.search(rf'class=["\']{class_name}["\'][^>]*>\s*<h3\b[^>]*>.*?</h3>\s*<p\b[^>]*>(.*?)</p>', html, re.S)
        if match and (value := clean(match[1])):
            details[key] = value
    return {
        "period": period[1],
        **details,
        "consumed": float(consumed),
        "returned": float(returned),
        "net": float(returned - consumed),
    }


def parse_monthly_summary(html: str, object_id: str) -> dict:
    """Read the portal summary only when its selected object matches."""
    selected = _selected_option(html, "objects[]")
    if not selected or selected[0] != object_id:
        return {}
    summary = {}
    for metric, label in (
        ("consumed", "Šį mėnesį gauta iš tinklo"),
        ("returned", "Šį mėnesį atiduota į tinklą"),
    ):
        match = re.search(
            rf"{label}\s*<strong\b[^>]*>(.*?)</strong>", html, re.S
        )
        if match:
            value = "".join(unescape(re.sub(r"<[^>]+>", "", match[1])).split())
            if re.fullmatch(r"[0-9]+(?:[.,][0-9]+)?kWh", value):
                summary[metric] = float(value[:-3].replace(",", "."))
    if "consumed" in summary:
        comparisons = re.findall(
            r'class=["\']compare-stats-box__value["\'][^>]*>(.*?)</div>',
            html, re.S,
        )
        for key, markup in zip(("previous_month_percent", "previous_year_percent"), comparisons):
            value = re.sub(r"<[^>]+>", "", markup).strip()
            if re.fullmatch(r"[+-]?[0-9]+%", value):
                summary[key] = int(value[:-1])
    return summary
