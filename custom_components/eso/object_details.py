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
