import logging
import re
import json
import time
import imaplib
import ssl
import email
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit
import requests
from .const import HTTP_TIMEOUT, IMAP_TIMEOUT
from .energy_report import parse_energy_report, parse_monthly_summary
from .form_parser import FormParser
from .http_errors import request_failure
from .meter_time import METER_TIMEZONE, meter_timestamp
from .object_details import ObjectDetailsParser, parse_assigned_plants
from .objects_parser import (
    SelectObjectsParser,
    clean_object_name,
)
from .readings import finite_reading

BASE_URL = "https://mano.eso.lt"
LOGIN_URL = BASE_URL + "/?destination=/consumption"
GENERATION_URL = BASE_URL + "/consumption?ajax_form=1&_wrapper_format=drupal_ajax"
LOGIN_FORM_ID = "user_login_form"
TFA_FORM_ID = "gpc_tfa_login_auth_form"
CONSUMPTION_FORM_ID = "eso_consumption_history_form"
# Accounts that only received access to an object through ESO's access-rights
# sharing ("atstovavimas") land on a profile with no objects of its own; the
# consumption page then shows "Objektas nerastas" until the session is
# switched to the granting profile. The switch is a plain GET link carrying a
# session-bound CSRF token. ESO renders the account menu inside JSON-escaped
# AJAX payloads, so the pattern tolerates escaped slashes.
PROFILE_SWITCH_RE = re.compile(
    r"access-rights(?:\\/|/)(\d+)(?:\\/|/)switch-to\?token=([A-Za-z0-9_\-\.~%]+)"
)

class ESOError(Exception):
    """Base error for ESO client failures."""


class ESOConnectionError(ESOError):
    """Raised when the ESO service cannot be reached."""


class ESORateLimitError(ESOConnectionError):
    """The energy provider is temporarily limiting requests."""


    def __init__(self, message: str, retry_after: str | None = None) -> None:
        super().__init__(message)
        self.retry_after: float | None = None
        if retry_after:
            try:
                if retry_after.isascii() and retry_after.isdecimal():
                    seconds = float(retry_after)
                else:
                    when = parsedate_to_datetime(retry_after)
                    if when.tzinfo is None:
                        when = when.replace(tzinfo=UTC)
                    seconds = (when - datetime.now(UTC)).total_seconds()
                if seconds < float("inf"):
                    self.retry_after = max(0, seconds)
            except (ValueError, TypeError, OverflowError):
                pass


class ESOLoginPageError(ESOConnectionError):
    """ESO returned a page the client could not identify."""


class ESOAuthError(ESOError):
    """Raised when the supplied ESO credentials are rejected."""


class ESOManualCodeRequired(ESOAuthError):
    """The account needs the user to enter a fresh ESO email code."""


class ESOInvalidCode(ESOAuthError):
    """ESO rejected the code or its challenge expired."""


class ESOChallengeExpired(ESOInvalidCode):
    """The previous challenge can no longer accept a code."""


class ESOTwoFactorError(ESOError):
    """Raised when a 2FA code is required but could not be obtained."""

class ESOCodeFormError(ESOTwoFactorError):
    """ESO redirected to the email-code page without a usable form."""


class ESOIMAPError(ESOTwoFactorError):
    """The configured mailbox could not be opened or read."""


def _check_login_response(
    response: requests.Response, *, handled_statuses: tuple[int, ...] = ()
) -> None:
    url = urlsplit(response.url)
    if url.scheme != "https" or url.netloc != urlsplit(BASE_URL).netloc:
        raise ESOLoginPageError("ESO sign-in redirected away from the expected HTTPS site")
    if response.status_code == 429:
        raise ESORateLimitError("ESO is limiting sign-in attempts (HTTP 429)", response.headers.get("Retry-After"))
    if response.status_code not in handled_statuses:
        response.raise_for_status()


USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
# How long to wait for the 2FA code email to arrive (the message is sent by
# ESO the moment the password POST lands on the TFA page).
OTP_POLL_TIMEOUT = 120
OTP_POLL_INTERVAL = 5
MONTHS = [
    "Sausio", "Vasario", "Kovo", "Balandžio", "Gegužės", "Birželio", "Liepos", "Rugpjūčio", "Rugsėjo", "Spalio", "Lapkričio", "Gruodžio"
]
_LOGGER = logging.getLogger(__name__)


def session_filename(username: str, *, manual_2fa: bool = False) -> str:
    """Keep cached sessions scoped to the ESO account and login mode."""
    account_key = sha256(username.lower().encode()).hexdigest()
    prefix = "eso_manual_session" if manual_2fa else "eso_session"
    return f"{prefix}_{account_key}.json"


class ESOClient:
    def __init__(
        self,
        username: str,
        password: str,
        imap_config: dict | None = None,
        session_file: str | None = None,
        *,
        manual_2fa: bool = False,
    ):
        self.username: str = username
        self.password: str = password
        self.imap_config: dict | None = imap_config
        self.session_file: str | None = session_file
        self.manual_2fa = manual_2fa
        self._manual_challenge: tuple[str, str] | None = None
        self.session: requests.Session = self._new_session()
        self.cookies: dict | None = None
        self.form_parser: FormParser = FormParser()
        self.dataset: dict = {}
        self._last_page_html: str = ""

    @staticmethod
    def _new_session() -> requests.Session:
        session = requests.Session()
        session.headers.update({"User-Agent": USER_AGENT})
        return session

    def login(self) -> None:
        """Establish an authenticated ESO session.

        Strategy: try to reuse a persisted Drupal session cookie, falling back
        to a full password -> email-OTP login when it is gone. NOTE: ESO runs
        Drupal's autologout module (see the Drupal.visitor.autologout_login
        cookie), which terminates idle sessions after a short inactivity
        window. A stored session was observed dead only a few hours later, so a
        once-daily run almost always faces a dead session and performs a full
        login. Reuse only helps for repeated fetches in quick succession. ESO
        emails a fresh
        code on *every* login. After successful authentication, servers with
        UIDPLUS let us remove just the message that supplied that code.
        """
        self.dataset = {}
        if self.manual_2fa:
            # Imports can reuse a verified session. Only a user-facing flow
            # starts a new challenge, so retries cannot send unsolicited codes.
            try:
                if self._load_session() and self._open_consumption():
                    return
            except requests.exceptions.RequestException as err:
                raise ESOConnectionError(f"ESO request failed ({request_failure(err)})") from err
            raise ESOManualCodeRequired("ESO session expired or missing")
        try:
            if self._load_session() and self._open_consumption():
                _LOGGER.debug("ESO: reused stored session")
                return
            _LOGGER.info("ESO: no valid stored session, performing full login")
            self.session = self._new_session()
            used_message = self._full_login()
            self._save_session()
            if used_message is not None:
                self._delete_otp(*used_message)
            _LOGGER.info("ESO: full login successful")
        except ssl.SSLCertVerificationError as err:
            raise ESOIMAPError("IMAP TLS certificate verification failed; check the hostname and trusted CA") from err
        except requests.exceptions.RequestException as err:
            raise ESOConnectionError(f"ESO login failed ({request_failure(err)})") from err
        except (OSError, imaplib.IMAP4.error) as err:
            raise ESOIMAPError(f"Cannot access the ESO code mailbox ({type(err).__name__})") from err

    # ---- config-flow helpers ----------------------------------------------

    def check_mailbox(self) -> None:
        """Verify mailbox credentials and read access without requesting an email."""
        try:
            self._otp_watermark()
        except ssl.SSLCertVerificationError as err:
            raise ESOIMAPError("IMAP TLS certificate verification failed") from err
        except (OSError, imaplib.IMAP4.error) as err:
            raise ESOIMAPError(f"Cannot access the ESO code mailbox ({type(err).__name__})") from err

    def check_password(self) -> bool:
        """Validate the ESO username/password without completing 2FA.

        Submits the login form on a throwaway session and reports whether the credentials were accepted:
        ESO either redirects to the TFA page (2FA enabled, credentials correct) or straight to the consumption page (no 2FA).
        A re-rendered login form means the credentials were rejected.

        Raises a typed ESO error when the portal or challenge is unavailable.
        """
        try:
            with self._new_session() as session:
                response = self._post_credentials(session)
        except ESOAuthError:
            return False
        except requests.exceptions.RequestException as err:
            raise ESOConnectionError(f"ESO request failed ({request_failure(err)})") from err
        if self._tfa_challenge(response) is not None:
            return True
        parser = FormParser()
        parser.feed(response.text)
        if CONSUMPTION_FORM_ID in parser.form_ids or PROFILE_SWITCH_RE.search(response.text):
            return True
        if LOGIN_FORM_ID in parser.form_ids:
            return False
        raise ESOLoginPageError("ESO returned an unrecognized page after the password request")

    def discover_objects(self) -> list[dict]:
        """Return the account's objects as ``[{"id", "name"}]``.

        Performs a full login and scrapes the object IDs from the
        consumption-page selector. The display name is the option label with
        the trailing meter number stripped off.

        Raises:
            ESOConnectionError: ESO could not be reached.
            ESOAuthError: login did not reach the authenticated consumption page
                (wrong credentials or a 2FA step that could not be completed).
        """
        self.login()
        return self.discover_authenticated_objects()

    def discover_authenticated_objects(self) -> list[dict]:
        """Read objects using the session already verified by the OTP flow."""
        if self.form_parser.get("form_id") != CONSUMPTION_FORM_ID:
            raise ESOAuthError("Login did not reach the consumption page")
        try:
            response = self.session.get(LOGIN_URL, allow_redirects=True, timeout=HTTP_TIMEOUT)
            _check_login_response(response, handled_statuses=(401,))
        except requests.exceptions.RequestException as e:
            raise ESOConnectionError(f"ESO request failed ({request_failure(e)})") from e
        form = FormParser()
        form.feed(response.text)
        if response.status_code == 401 or CONSUMPTION_FORM_ID not in form.form_ids:
            if self.manual_2fa and (response.status_code == 401 or LOGIN_FORM_ID in form.form_ids):
                raise ESOManualCodeRequired("ESO session expired before object discovery")
            raise ESOLoginPageError("ESO did not return the object discovery page")
        select_parser = SelectObjectsParser()
        select_parser.feed(response.text)

        objects: list[dict] = []
        for obj_id, label in select_parser.objects.items():
            objects.append({"id": obj_id, "name": clean_object_name(label)})
        return objects

    def _open_consumption(self) -> bool:
        """GET the consumption page with the current session and parse its
        Drupal form tokens. Returns True when the session is authenticated
        (i.e. the consumption form is present rather than the login form).

        When the form is missing but the session offers an access-rights
        profile switch link, follow it once and retry: the account itself may
        have no objects, with the real objects living on a profile shared
        with it via ESO access rights (delegated account)."""
        if self._load_consumption_form():
            return True
        if self.cookies is None or LOGIN_FORM_ID in self.form_parser.form_ids:
            return False
        if self._switch_profile():
            return self._load_consumption_form()
        return False

    def _load_consumption_form(self) -> bool:
        response = self.session.get(LOGIN_URL, allow_redirects=True, timeout=HTTP_TIMEOUT)
        _check_login_response(response, handled_statuses=(401,))
        if response.status_code == 401:
            self.form_parser = FormParser()
            self.cookies = None
            self._last_page_html = ""
            return False
        return self._read_consumption_form(response)

    def _read_consumption_form(self, response: requests.Response) -> bool:
        self.form_parser = FormParser()
        self.cookies = requests.utils.dict_from_cookiejar(self.session.cookies)
        self._last_page_html = response.text
        self.form_parser.feed(response.text)
        return self.form_parser.get("form_id") == CONSUMPTION_FORM_ID

    def _switch_profile(self) -> bool:
        """Follow the first access-rights profile switch link offered to the
        session, looking first at the last fetched page and falling back to
        the /access-rights management page. Returns True when a switch link
        was found and requested."""
        match = PROFILE_SWITCH_RE.search(self._last_page_html or "")
        if not match:
            try:
                page = self.session.get(
                    BASE_URL + "/access-rights", allow_redirects=True,
                    timeout=HTTP_TIMEOUT,
                )
                _check_login_response(page)
            except requests.exceptions.RequestException as err:
                _LOGGER.debug("ESO: /access-rights request failed (%s)", request_failure(err))
                return False
            match = PROFILE_SWITCH_RE.search(page.text)
            if not match:
                return False
        url = "%s/access-rights/%s/switch-to?token=%s" % (
            BASE_URL,
            match.group(1),
            match.group(2),
        )
        _LOGGER.info("ESO: switching to a delegated profile")
        response = self.session.get(url, allow_redirects=True, timeout=HTTP_TIMEOUT)
        _check_login_response(response)
        return True

    def _require_consumption(self, response: requests.Response, *, after_code: bool = False) -> None:
        if self._read_consumption_form(response):
            return
        # An explicit login form is a rejection. A dashboard or delegated
        # profile may still require opening the consumption page separately.
        if LOGIN_FORM_ID not in self.form_parser.form_ids and self._open_consumption():
            return
        if self.cookies is None or LOGIN_FORM_ID in self.form_parser.form_ids:
            if after_code:
                raise ESOChallengeExpired("The ESO code session ended; request a new code")
            raise ESOAuthError("ESO returned to the account login form")
        raise ESOLoginPageError("ESO did not return a recognizable consumption page")

    def begin_manual_login(self) -> bool:
        """Start a manual login. Return True if ESO did not require a code."""
        self.session = self._new_session()
        self._manual_challenge = None
        try:
            response = self._post_credentials(self.session)
            self._manual_challenge = self._tfa_challenge(response)
            if self._manual_challenge is not None:
                return False
            self._require_consumption(response)
        except requests.exceptions.RequestException as err:
            raise ESOConnectionError(f"ESO request failed ({request_failure(err)})") from err
        self._save_session()
        return True

    def submit_manual_code(self, code: str) -> None:
        """Complete the pending challenge using the same HTTP session."""
        if self._manual_challenge is None:
            raise ESOChallengeExpired("Request a fresh ESO code")
        try:
            response = self._post_otp(*self._manual_challenge, code)
            self._manual_challenge = self._tfa_challenge(response)
            if self._manual_challenge is not None:
                raise ESOInvalidCode("ESO rejected the email code")
            self._require_consumption(response, after_code=True)
        except (ESOChallengeExpired, ESOCodeFormError):
            self._manual_challenge = None
            raise
        except requests.exceptions.RequestException as err:
            raise ESOConnectionError(f"ESO request failed ({request_failure(err)})") from err
        self._save_session()

    def _post_credentials(self, session: requests.Session) -> requests.Response:
        response = session.post(
            LOGIN_URL,
            data={
                "name": self.username,
                "pass": self.password,
                "login_type": 1,
                "form_id": LOGIN_FORM_ID,
            },
            allow_redirects=True,
            timeout=HTTP_TIMEOUT,
        )
        _check_login_response(response, handled_statuses=(401,))
        if response.status_code == 401:
            raise ESOAuthError("ESO rejected the account sign-in (HTTP 401)")
        return response

    def _tfa_challenge(self, response: requests.Response) -> tuple[str, str] | None:
        url = urlsplit(response.url)
        if "/user/login/tfa/" not in url.path:
            return None
        if build_id := self._extract_tfa_build_id(response.text):
            return response.url, build_id
        raise ESOCodeFormError("ESO's email-code page is missing the challenge form")

    def _post_otp(self, url: str, build_id: str, code: str) -> requests.Response:
        response = self.session.post(
            url,
            data={
                "code": code,
                "submit_code": "Submit code",
                "form_build_id": build_id,
                "form_id": TFA_FORM_ID,
            },
            allow_redirects=True,
            timeout=HTTP_TIMEOUT,
        )
        expired_statuses = (401, 403, 404, 410)
        _check_login_response(response, handled_statuses=(400, *expired_statuses))
        if response.status_code in expired_statuses:
            raise ESOChallengeExpired(f"ESO's email-code challenge ended (HTTP {response.status_code})")
        if response.status_code == 400:
            raise ESOInvalidCode("ESO rejected the email-code submission (HTTP 400)")
        return response

    def _full_login(self) -> tuple[bytes, int] | None:
        """Complete the automatic IMAP login and return the used message UID."""
        # Record the mailbox watermark before the password POST sends a code.
        watermark = self._otp_watermark() if self.imap_config else None
        login_started = datetime.now(UTC).replace(microsecond=0)
        response = self._post_credentials(self.session)
        challenge = self._tfa_challenge(response)
        if challenge is None:
            self._require_consumption(response)
            return None
        if watermark is None:
            raise ESOIMAPError("ESO requires an email code, but no mailbox is configured")
        otp = self._fetch_otp(login_started, *watermark)
        if otp is None:
            raise ESOTwoFactorError("Timed out waiting for the ESO email code")
        uid, code = otp
        try:
            response = self._post_otp(*challenge, code)
            if self._tfa_challenge(response) is not None:
                raise ESOInvalidCode("ESO rejected the email code")
            self._require_consumption(response, after_code=True)
        except ESOInvalidCode as err:
            raise ESOTwoFactorError("ESO rejected or expired the automatic email code") from err
        return watermark[0], uid

    @staticmethod
    def _extract_tfa_build_id(html: str) -> str | None:
        """Pull form_build_id out of the gpc-tfa-login-auth-form only, so we
        don't pick up another form's token from the same page."""
        marker = "gpc-tfa-login-auth-form"
        if marker not in html:
            return None
        segment = html.split(marker, 1)[1].split("</form>", 1)[0]
        parser = FormParser()
        parser.feed(segment)
        return parser.get("form_build_id") or None

    # ---- IMAP one-time-code retrieval -------------------------------------

    def _imap_connection(self) -> imaplib.IMAP4_SSL:
        cfg = self.imap_config
        # IMAP4_SSL's default encrypts the connection without checking its peer.
        return imaplib.IMAP4_SSL(
            cfg["host"],
            cfg.get("port", 993),
            ssl_context=ssl.create_default_context(),
            timeout=IMAP_TIMEOUT,
        )

    def _select_otp_folder(self, conn: imaplib.IMAP4_SSL, *, readonly: bool) -> bytes:
        cfg = self.imap_config
        conn.login(cfg["username"], cfg["password"])
        status, _ = conn.select(cfg.get("folder", "INBOX"), readonly=readonly)
        if status != "OK":
            raise ESOIMAPError("Cannot open the ESO code mailbox folder")
        _, data = conn.response("UIDVALIDITY")
        if not data or not data[0]:
            raise ESOIMAPError("ESO code mailbox did not report UIDVALIDITY")
        return data[0]

    def _otp_watermark(self) -> tuple[bytes, int]:
        """Capture the first UID eligible for the next login challenge."""
        with self._imap_connection() as conn:
            uid_validity = self._select_otp_folder(conn, readonly=True)
            _, data = conn.response("UIDNEXT")
            if data and data[0]:
                return uid_validity, int(data[0])
            status, data = conn.uid("SEARCH", None, "ALL")
            if status != "OK":
                raise ESOIMAPError("Cannot read the ESO code mailbox message watermark")
            existing_uids = map(int, (data[0] or b"").split()) if data else ()
            return uid_validity, max(existing_uids, default=0) + 1

    def _fetch_otp(
        self, login_started: datetime, uid_validity: bytes, first_uid: int
    ) -> tuple[int, str] | None:
        deadline = time.monotonic() + OTP_POLL_TIMEOUT
        while time.monotonic() < deadline:
            try:
                otp = self._poll_imap_once(login_started, uid_validity, first_uid)
                if otp is not None:
                    return otp
            except (OSError, imaplib.IMAP4.error) as err:
                _LOGGER.debug("ESO: IMAP poll error (%s)", type(err).__name__)
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(OTP_POLL_INTERVAL, remaining))
        return None

    def _poll_imap_once(
        self, login_started: datetime, uid_validity: bytes, first_uid: int
    ) -> tuple[int, str] | None:
        with self._imap_connection() as conn:
            if self._select_otp_folder(conn, readonly=True) != uid_validity:
                # UIDs from the previous mailbox generation are incomparable.
                raise ESOIMAPError("ESO code mailbox changed during sign-in")
            sender = json.dumps(self.imap_config["sender"])
            status, data = conn.uid("SEARCH", None, f"UID {first_uid}:*", f"FROM {sender}")
            if status != "OK" or not data or not data[0]:
                return None
            for uid in sorted(map(int, data[0].split()), reverse=True):
                # IMAP ranges are unordered. If * is below first_uid, the
                # server can still return the old last message in that range.
                if uid < first_uid:
                    continue
                status, data = conn.uid("FETCH", str(uid), "(BODY.PEEK[])")
                if status != "OK" or not data:
                    continue
                body = next((row[1] for row in data if isinstance(row, tuple)), None)
                if not body:
                    continue
                msg = email.message_from_bytes(body)
                msg_date = self._parse_msg_date(msg)
                # A validation email can arrive after the watermark was read.
                # Reject it by sent time as well as by mailbox UID.
                if msg_date is None or msg_date < login_started:
                    continue
                if code := self._extract_code(self._message_text(msg)):
                    return uid, code
        return None

    def _delete_otp(self, uid_validity: bytes, uid: int) -> None:
        """Best-effort cleanup after ESO confirms authentication."""
        try:
            with self._imap_connection() as conn:
                if "UIDPLUS" not in conn.capabilities:
                    # Plain EXPUNGE would also purge unrelated deleted mail.
                    return
                if self._select_otp_folder(conn, readonly=False) != uid_validity:
                    return
                status, _ = conn.uid("STORE", str(uid), "+FLAGS.SILENT", r"(\Deleted)")
                if status == "OK":
                    conn.uid("EXPUNGE", str(uid))
        except (OSError, imaplib.IMAP4.error, ESOIMAPError) as err:
            _LOGGER.warning("ESO: could not delete consumed OTP email (%s)", type(err).__name__)

    @staticmethod
    def _parse_msg_date(msg) -> datetime | None:
        try:
            sent = parsedate_to_datetime(msg.get("Date", ""))
        except (TypeError, ValueError, OverflowError):
            return None
        # RFC 5322 -0000 can yield a naive UTC datetime.
        return sent if sent.tzinfo is not None else sent.replace(tzinfo=UTC)

    @staticmethod
    def _message_text(msg) -> str:
        parts = []
        if msg.is_multipart():
            for part in msg.walk():
                ctype = part.get_content_type()
                if ctype in ("text/plain", "text/html"):
                    payload = part.get_payload(decode=True)
                    if payload:
                        charset = part.get_content_charset() or "utf-8"
                        parts.append(payload.decode(charset, errors="replace"))
        else:
            payload = msg.get_payload(decode=True)
            if payload:
                charset = msg.get_content_charset() or "utf-8"
                parts.append(payload.decode(charset, errors="replace"))
        return "\n".join(parts)

    @staticmethod
    def _extract_code(text: str) -> str | None:
        if not text:
            return None
        # Strip HTML tags so "Jūsų kodas:" and the code aren't split by markup.
        plain = re.sub(r"<[^>]+>", " ", text)
        plain = re.sub(r"\s+", " ", plain)
        # Anchor on the "kodas" label, then take the next 6-digit group.
        m = re.search(r"kodas\D{0,40}?(\d{6})", plain, re.IGNORECASE)
        if m:
            return m.group(1)
        # Fallback: any standalone 6-digit number.
        m = re.search(r"(?<!\d)(\d{6})(?!\d)", plain)
        return m.group(1) if m else None

    # ---- session persistence ----------------------------------------------

    def _save_session(self) -> None:
        if not self.session_file:
            return
        path = Path(self.session_file)
        temp_path = None
        try:
            jar = requests.utils.dict_from_cookiejar(self.session.cookies)
            # Session cookies are credentials. Use a private temporary file
            # and replace the previous session only once all cookies are written.
            with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as fh:
                temp_path = Path(fh.name)
                json.dump(jar, fh)
            temp_path.replace(path)
        except (OSError, ValueError, TypeError) as err:
            if self.manual_2fa:
                raise ESOConnectionError("Cannot save the authenticated ESO session") from err
            _LOGGER.warning("ESO: could not save session: %s", err)
        finally:
            if temp_path is not None:
                with suppress(OSError):
                    temp_path.unlink(missing_ok=True)

    def _load_session(self) -> bool:
        if not self.session_file:
            return False
        try:
            with open(self.session_file) as fh:
                jar = json.load(fh)
        except FileNotFoundError:
            return False
        except Exception as e:  # noqa: BLE001
            _LOGGER.warning("ESO: could not load session: %s", e)
            return False
        if not jar:
            return False
        self.session = self._new_session()
        self.session.cookies = requests.utils.cookiejar_from_dict(jar)
        return True

    def fetch(
        self,
        obj: str,
        date: datetime,
        date_range: tuple[datetime, datetime] | None = None,
        stored: bool = False,
    ) -> list:
        if not self.cookies or self.form_parser.get("form_id") != CONSUMPTION_FORM_ID:
            if self.manual_2fa:
                raise ESOManualCodeRequired("ESO session is missing its consumption form")
            raise ESOConnectionError("ESO session is missing its consumption form")
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "X-Requested-With": "XMLHttpRequest",
        }
        data = {
            "objects[]": obj,
            "objects_mock": "",
            "display_type": "hourly",
            "period": "week",
            "energy_type": "general",
            "scales": "total",
            "active_date_value": date.strftime("%Y-%m-%d 00:00"),
            "made_energy_status": 1,
            "visible_scales_field": 0,
            "visible_last_year_comparison_field": 0,
            "form_build_id": self.form_parser.get("form_build_id"),
            "form_token": self.form_parser.get("form_token"),
            "form_id": self.form_parser.get("form_id"),
            "_drupal_ajax": "1",
            "_triggering_element_name": "display_type",
        }
        if date_range is not None:
            # The weekly view ignores active_date_value and always renders the
            # last 7 days; the "Kita" (custom) period is the only server-side
            # path to historical hourly data.
            data["period"] = "other"
            data["other_start"] = date_range[0].strftime("%Y-%m-%d")
            data["other_end"] = date_range[1].strftime("%Y-%m-%d")
        if stored:
            # The "Rodyti sukauptos energijos kiekį" (show stored energy)
            # checkbox only renders in the monthly view; it adds a `stored`
            # dataset to the response.
            data["display_type"] = "monthly"
            data["period"] = "year"
            data["stored_energy"] = 1
            data["_triggering_element_name"] = "stored_energy"
        try:
            response = self.session.post(
                GENERATION_URL,
                data=data,
                headers=headers,
                cookies=self.cookies,
                allow_redirects=False,
                timeout=HTTP_TIMEOUT,
            )
            # The portal can expire the session between login and the AJAX fetch.
            if response.is_redirect or response.status_code == 401:
                if self.manual_2fa:
                    raise ESOManualCodeRequired("ESO session expired while fetching data")
                raise ESOConnectionError("ESO session expired while fetching data")
            if response.status_code == 429:
                raise ESORateLimitError("ESO is limiting data requests (HTTP 429)", response.headers.get("Retry-After"))
            response.raise_for_status()
            result = response.json()
        except requests.exceptions.RequestException as err:
            raise ESOConnectionError(f"ESO consumption request failed ({request_failure(err)})") from err
        if not isinstance(result, list) or not result:
            raise ESOConnectionError("ESO returned no consumption data")
        return result

    def fetch_dataset(self, obj: str, date: datetime) -> dict | None:
        if obj in self.dataset:
            return self.dataset[obj]
        self.dataset[obj] = {}
        self._merge_response(obj, self.fetch(obj, date))
        return self.dataset[obj]

    def fetch_dataset_range(
        self, obj: str, date_from: datetime, date_to: datetime
    ) -> dict:
        """Fetch hourly data for an arbitrary date range (history backfill).

        Uses the form's "Kita" (custom) period, which returns the whole range
        hourly in one response; very long ranges are split into ~90-day
        requests. The merged series is sorted chronologically because the
        statistics writer builds cumulative sums in iteration order."""
        self.dataset[obj] = {}
        consecutive_failures = 0
        start = date_from
        while start <= date_to:
            end = min(start + timedelta(days=89), date_to)
            try:
                self._merge_response(obj, self.fetch(obj, end, date_range=(start, end)))
                consecutive_failures = 0
            except ESORateLimitError:
                raise
            except ESOConnectionError as err:
                consecutive_failures += 1
                _LOGGER.warning("ESO object %s: could not fetch %s to %s (%s)", obj, start.date(), end.date(), err)
            start = end + timedelta(days=1)
            if consecutive_failures >= 3 and start <= date_to:
                _LOGGER.warning(
                    "ESO backfill stopped after %d consecutive failures; "
                    "unattempted dates: %s through %s",
                    consecutive_failures, start.date(), date_to.date(),
                )
                break
            if start <= date_to:
                time.sleep(1)
        for consumption_type, series in self.dataset[obj].items():
            self.dataset[obj][consumption_type] = dict(sorted(series.items()))
        return self.dataset[obj]

    def _merge_response(self, obj: str, data: list) -> None:
        for d in data:
            if d.get("command") == "update_build_id":
                self.form_parser.set("form_build_id", d["new"])
                continue
            if d.get("command") != "settings":
                continue
            if "eso_consumption_history_form" not in d["settings"] or not d["settings"]["eso_consumption_history_form"]:
                continue
            datasets = d["settings"]["eso_consumption_history_form"]["graphics_data"]["datasets"]
            for dataset in datasets:
                consumption_type = dataset["key"]
                if consumption_type not in self.dataset[obj]:
                    self.dataset[obj][consumption_type] = {}
                self.dataset[obj][consumption_type].update(self.parse_dataset(dataset))

    def fetch_object_details(self, obj: str) -> dict:
        """Read the signed-in object page with the current session."""
        if not re.fullmatch(r"[0-9]+", str(obj)):
            return {}
        response = self.session.get(
            f"{BASE_URL}/objects/{obj}", cookies=self.cookies,
            allow_redirects=False, timeout=HTTP_TIMEOUT,
        )
        if response.status_code != 200:
            return {}
        parser = ObjectDetailsParser(include_meter_number=True)
        parser.feed(response.text)
        details = parser.details
        if not details:
            return details
        try:
            plants = self.session.get(
                f"{BASE_URL}/objects/{obj}/leased-power-plant",
                cookies=self.cookies, allow_redirects=False, timeout=HTTP_TIMEOUT,
            )
            if plants.status_code == 200:
                if assigned := parse_assigned_plants(plants.text):
                    details["assigned_power_plants"] = assigned
        except requests.exceptions.RequestException:
            _LOGGER.debug("Could not read ESO assigned power plants")
        return details

    def fetch_monthly_summary(self, obj: str) -> dict:
        """Read the consumption landing page without mutating the import form."""
        response = self.session.get(
            f"{BASE_URL}/consumption", cookies=self.cookies,
            allow_redirects=False, timeout=HTTP_TIMEOUT,
        )
        if response.status_code != 200:
            return {}
        return parse_monthly_summary(response.text, str(obj))

    def fetch_energy_report(self, meter_number: str) -> dict:
        """Fetch the default report and verify its selected meter."""
        response = self.session.get(
            f"{BASE_URL}/energy-report", cookies=self.cookies,
            allow_redirects=False, timeout=HTTP_TIMEOUT,
        )
        if response.status_code != 200:
            return {}
        return parse_energy_report(response.text, meter_number)

    def fetch_stored(self, obj: str) -> dict[str, float]:
        """Return the storage-bank balance ESO reports for each month.

        Keys are ``YYYY-MM`` strings, values are the bank balance (kWh) at that
        month's end as shown by the portal's "Rodyti sukauptos energijos
        kiekį" toggle. The balance never goes below zero (a deficit month
        drains the bank at most to 0) and the current, still-open month is
        always reported as 0 until ESO closes it."""
        series: dict[str, float] = {}
        for d in self.fetch(obj, datetime.now(METER_TIMEZONE), stored=True):
            if d.get("command") == "update_build_id":
                self.form_parser.set("form_build_id", d["new"])
                continue
            if d.get("command") != "settings":
                continue
            form = d["settings"].get("eso_consumption_history_form")
            if not form:
                continue
            for dataset in form["graphics_data"]["datasets"]:
                if dataset.get("key") != "stored":
                    continue
                for record in dataset.get("record", []):
                    value = finite_reading(record.get("value"))
                    if value is not None:
                        series[record["date"]] = value
        return series

    def get_dataset(self, obj: str) -> dict | None:
        if obj not in self.dataset:
            return None
        return self.dataset[obj]

    @staticmethod
    def parse_dataset(dataset: dict) -> dict:
        result: dict[float, float] = {}
        seen: set[float] = set()
        skipped = 0
        for record in dataset["record"]:
            try:
                dt = datetime.strptime(record["date"], "%Y%m%d%H%M")
                timestamp = meter_timestamp(dt, seen)
            except (KeyError, TypeError, ValueError, OverflowError):
                timestamp = None
            if timestamp is None:
                skipped += 1
                continue
            seen.add(timestamp)
            value = finite_reading(record.get("value"))
            if value is None:
                skipped += 1
                continue
            result[timestamp] = abs(value)
        if skipped:
            _LOGGER.debug("ESO hourly response: skipped %d invalid timestamps or readings", skipped)
        return result
