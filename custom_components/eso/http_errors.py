"""Describe HTTP failures without copying URLs, tickets, or payloads."""

from requests.exceptions import RequestException


def request_failure(error: RequestException) -> str:
    response = error.response
    error_type = type(error).__name__
    if response is not None:
        return f"{error_type}, HTTP {response.status_code}"
    return error_type
