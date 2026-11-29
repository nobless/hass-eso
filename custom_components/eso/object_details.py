"""Extract an allowlisted set of fields from the ESO object table."""

import re
from html.parser import HTMLParser

FIELDS = {
    "available_power": "import_limit_kw",
    "power_plant_power": "generation_limit_kw",
    "voltage": "voltage_kv",
    "meter_type": "meter_type",
    "territory": "territory",
    "provider": "electricity_supplier",
    "type": "property_type",
    "tariff_plan": "tariff_plan",
    "accounting_scheme_code": "accounting_scheme",
    "contract_type": "contract_type",
    "payment_method": "payment_method",
    "renewal_time": "restoration_time",
}
NUMERIC = {"import_limit_kw", "generation_limit_kw", "voltage_kv"}


class ObjectDetailsParser(HTMLParser):
    """Read the second cell of recognized rows, ignoring controls."""

    def __init__(self, *, include_meter_number=False):
        super().__init__()
        self.include_meter_number = include_meter_number
        self.details = {}
        self.field = None
        self.cell = 0
        self.fragments = []
        self.in_link = False

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            classes = (dict(attrs).get("class") or "").split()
            fields = FIELDS
            if self.include_meter_number:
                fields = {**FIELDS, "number": "meter_number"}
            self.field = next(
                (fields[name] for name in fields if f"object-row-{name}" in classes),
                None,
            )
            self.cell = 0
            self.fragments = []
        elif tag == "td":
            self.cell += 1
        elif tag == "a":
            self.in_link = True
        elif tag == "img" and self.field == "electricity_supplier" and self.cell == 2:
            self.fragments.append(dict(attrs).get("alt") or "")

    def handle_data(self, data):
        if self.field and self.cell == 2 and not self.in_link and data.strip() != "?":
            self.fragments.append(data)

    def handle_endtag(self, tag):
        if tag == "a":
            self.in_link = False
        elif tag == "td" and self.field and self.cell == 2:
            value = " ".join("".join(self.fragments).split())
            if self.field in NUMERIC:
                number = value.replace(",", ".")
                if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", number):
                    self.details[self.field] = float(number)
            elif value:
                self.details[self.field] = value
        elif tag == "tr":
            self.field = None


def parse_assigned_plants(html: str) -> list[dict]:
    """Extract capacity and assignment date from each plant card."""
    from datetime import date
    from html import unescape

    plants = []
    cards = re.split(r'<span\b[^>]*class=["\']object-body__bottom-blocks["\']', html)
    for card in cards[1:]:
        values = {}
        for label, value in re.findall(
            r'class=["\']value-title["\'][^>]*>([^<]*)</span>\s*'
            r'<span\b[^>]*class=["\']bottom-block__value["\'][^>]*>([^<]*)</span>',
            card, re.S,
        ):
            values[unescape(label).strip()] = unescape(value).strip()
        plant = {}
        capacity = values.get("Objektui priskirta galia, kW", "").replace(",", ".")
        if match := re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)\s*kW", capacity):
            plant["assigned_capacity_kw"] = float(match[1])
        assignment = values.get("Priskyrimo data", "")
        if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", assignment):
            try:
                plant["assigned_on"] = date.fromisoformat(assignment).isoformat()
            except ValueError:
                pass
        if plant:
            plants.append(plant)
    return plants
