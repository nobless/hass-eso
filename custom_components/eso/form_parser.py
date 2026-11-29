from html.parser import HTMLParser


class FormParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.form: dict = {}
        self.form_ids: set[str] = set()

    def handle_starttag(self, tag: str, attrs: tuple) -> None:
        if tag != "input":
            return
        self.handle_input_tag(attrs)

    def get(self, attribute: str) -> str | None:
        if attribute not in self.form:
            return None
        return self.form[attribute]

    def set(self, attribute: str, value: str) -> None:
        self.form[attribute] = value

    def handle_input_tag(self, attrs: tuple) -> None:
        attributes = dict(attrs)
        if "name" in attributes and attributes["name"] in ["form_token", "form_build_id", "form_id"]:
            name = attributes["name"]
            value = attributes.get("value") or ""
            self.form[name] = value
            if name == "form_id":
                self.form_ids.add(value)
