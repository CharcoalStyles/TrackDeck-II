"""
utils/mail_sources.py
---------------------
The mailboxes events are read from, all read-only, each behind the same small
interface: `list_new(cursor)` names the messages after a position, oldest
first, and `get(ref)` returns one as raw RFC 822 bytes. What a cursor means is
the source's own business. Everything here blocks.

  personal  IMAP with a password (PERSONAL_IMAP_*)
  gmail     IMAP with an app password (GMAIL_*)
  outlook   Microsoft Graph; Outlook.com has no password access, so the user
            signs in once with a code (start_sign_in / finish_sign_in) and the
            refresh token is kept in app.db

An account with no settings is simply off.
"""
from __future__ import annotations

import imaplib
import os
import re
import ssl
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Iterator, Optional, Protocol

import httpx

from utils import mail_store

BACKFILL = timedelta(days=90)
MAX_MESSAGE_BYTES = 25 * 1024 * 1024
TIMEOUT_SECONDS = 30

LABELS = {"personal": "Personal", "gmail": "Gmail", "outlook": "Outlook"}


class MailError(Exception):
    """A mailbox could not be read; the text is shown to the user."""


class SignInNeeded(MailError):
    pass


@dataclass(frozen=True)
class MessageRef:
    id: str
    cursor: str  # where to carry on from once this message is dealt with
    message_id: Optional[str] = None  # the Message-ID header, if known without fetching
    link: str = ""


class MailSource(Protocol):
    account: str
    address: str  # "" when not known

    def session(self): ...  # context manager; list_new and get only work inside it

    def list_new(self, cursor: Optional[str]) -> Iterator[MessageRef]: ...

    def get(self, ref: MessageRef) -> Optional[bytes]: ...  # None if too big or gone


# --- IMAP --------------------------------------------------------------------

_LIST_LINE = re.compile(rb'^\((?P<flags>[^)]*)\) (?:"(?:[^"\\]|\\.)*"|NIL) (?P<name>.+)$')


class ImapSource:
    """The cursor is "<UIDVALIDITY>:<last UID>"; a new UIDVALIDITY means the
    server renumbered the folder, so it is read from the backfill again
    (messages already seen are recognised by their Message-ID)."""

    def __init__(self, account: str, host: str, port: int, username: str, password: str, folder: str = "INBOX"):
        self.account = account
        self.address = username if "@" in username else ""
        self._host, self._port = host, port
        self._username, self._password = username, password
        self._folder = folder
        self._imap: Optional[imaplib.IMAP4_SSL] = None

    @contextmanager
    def session(self):
        try:
            # Without a context of its own imaplib doesn't check the certificate.
            self._imap = imaplib.IMAP4_SSL(
                self._host, self._port, ssl_context=ssl.create_default_context(), timeout=TIMEOUT_SECONDS
            )
        except (OSError, imaplib.IMAP4.error) as e:
            raise MailError(f"Could not reach {self._host}: {e}") from e
        try:
            try:
                self._imap.login(self._username, self._password)
            except imaplib.IMAP4.abort as e:
                raise MailError(f"{self._host} closed the connection: {e}") from e
            except (imaplib.IMAP4.error, UnicodeEncodeError) as e:
                raise SignInNeeded(f"{self._host} refused the login. Check the username and password.") from e
            try:
                yield self
            except (OSError, imaplib.IMAP4.error) as e:
                raise MailError(f"Reading mail from {self._host} failed: {e}") from e
        finally:
            try:
                self._imap.logout()
            except (OSError, imaplib.IMAP4.error):
                pass
            self._imap = None

    def _call(self, name: str, *args):
        status, data = self._imap.uid(name, *args)
        if status != "OK":
            raise MailError(f"{self._host} refused {name}: {data}")
        return data

    def _open_folder(self) -> str:
        """Selects the folder read-only and returns its UIDVALIDITY."""
        folder = self._folder
        if folder == "\\All":
            folder = self._all_mail_folder()
        elif not folder.startswith('"'):
            folder = '"' + folder.replace("\\", "\\\\").replace('"', '\\"') + '"'
        status, data = self._imap.select(folder, readonly=True)
        if status != "OK":
            raise MailError(f"{self._host} has no folder {folder}: {data}")
        return (self._imap.response("UIDVALIDITY")[1] or [b"0"])[0].decode()

    def _all_mail_folder(self) -> str:
        """Gmail's All Mail, whatever language it is named in. It holds
        archived mail too, but not spam or the bin."""
        for line in self._imap.list()[1] or []:
            m = _LIST_LINE.match(line) if isinstance(line, bytes) else None
            if m and b"\\all" in m["flags"].lower().split():
                return m["name"].decode()
        return "INBOX"

    def list_new(self, cursor: Optional[str]) -> Iterator[MessageRef]:
        validity = self._open_folder()
        known, _, last = (cursor or "").partition(":")
        if known == validity and last.isdigit():
            after = int(last)
            found = self._call("SEARCH", None, f"UID {after + 1}:*")
        else:
            after = 0
            since = datetime.now(timezone.utc) - BACKFILL
            month = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")[since.month - 1]
            found = self._call("SEARCH", None, f"SINCE {since.day:02d}-{month}-{since.year}")
        # "n:*" always matches the newest message, even one below n.
        uids = sorted(u for u in map(int, (found[0] or b"").split()) if u > after)
        for uid in uids:
            yield MessageRef(id=str(uid), cursor=f"{validity}:{uid}")

    def get(self, ref: MessageRef) -> Optional[bytes]:
        size = re.search(rb"RFC822\.SIZE (\d+)", b" ".join(
            part if isinstance(part, bytes) else b" ".join(part)
            for part in self._call("FETCH", ref.id, "(RFC822.SIZE)") if part
        ))
        if size is None or int(size[1]) > MAX_MESSAGE_BYTES:
            return None
        # PEEK, so the message is not marked as read.
        for part in self._call("FETCH", ref.id, "(BODY.PEEK[])"):
            if isinstance(part, tuple):
                return part[1]
        return None


# --- Outlook.com -------------------------------------------------------------

_AUTHORITY = "https://login.microsoftonline.com/consumers/oauth2/v2.0"
_GRAPH = "https://graph.microsoft.com/v1.0"
_SCOPE = "https://graph.microsoft.com/Mail.Read offline_access"
_SKIPPED_FOLDERS = ("junkemail", "deleteditems", "drafts", "sentitems")
_GRAPH_TIME = "%Y-%m-%dT%H:%M:%SZ"


class GraphSource:
    """The cursor is the last message's received time. Each check looks back
    an hour past it, since mail can arrive out of order; what was already seen
    is recognised by its Message-ID."""

    account = "outlook"
    address = ""

    def __init__(self, client_id: str):
        self._client_id = client_id
        self._http: Optional[httpx.Client] = None

    @contextmanager
    def session(self):
        try:
            with httpx.Client(timeout=TIMEOUT_SECONDS) as self._http:
                self._http.headers["Authorization"] = f"Bearer {self._access_token()}"
                yield self
        except httpx.HTTPError as e:
            raise MailError(f"Reading Outlook mail failed: {e}") from e
        finally:
            self._http = None

    def _access_token(self) -> str:
        refresh = mail_store.get_account(self.account)["token"]
        if not refresh:
            raise SignInNeeded("Not signed in to Outlook.")
        answer = self._http.post(f"{_AUTHORITY}/token", data={
            "client_id": self._client_id, "grant_type": "refresh_token", "refresh_token": refresh, "scope": _SCOPE,
        })
        if answer.status_code == 400 and answer.json().get("error") in ("invalid_grant", "interaction_required"):
            raise SignInNeeded("The Outlook sign-in has run out. Sign in again.")
        answer.raise_for_status()
        tokens = answer.json()
        if tokens.get("refresh_token"):  # each use can hand out a new one
            mail_store.set_token(self.account, tokens["refresh_token"])
        return tokens["access_token"]

    def _get_json(self, url: str, **kwargs) -> dict:
        answer = self._http.get(url, **kwargs)
        answer.raise_for_status()
        return answer.json()

    def list_new(self, cursor: Optional[str]) -> Iterator[MessageRef]:
        if cursor:
            since = datetime.strptime(cursor, _GRAPH_TIME) - timedelta(hours=1)
        else:
            since = datetime.now(timezone.utc) - BACKFILL
        skipped = {self._get_json(f"{_GRAPH}/me/mailFolders/{name}", params={"$select": "id"})["id"]
                   for name in _SKIPPED_FOLDERS}
        page = self._get_json(f"{_GRAPH}/me/messages", params={
            "$filter": f"receivedDateTime ge {since.strftime(_GRAPH_TIME)}",
            "$orderby": "receivedDateTime asc",
            "$select": "id,receivedDateTime,internetMessageId,parentFolderId,webLink",
            "$top": "100",
        })
        while True:
            for item in page.get("value", []):
                if item.get("parentFolderId") not in skipped:
                    yield MessageRef(
                        id=item["id"], cursor=item["receivedDateTime"],
                        message_id=item.get("internetMessageId"), link=item.get("webLink") or "",
                    )
            if not page.get("@odata.nextLink"):
                return
            page = self._get_json(page["@odata.nextLink"])

    def get(self, ref: MessageRef) -> Optional[bytes]:
        with self._http.stream("GET", f"{_GRAPH}/me/messages/{ref.id}/$value") as answer:
            if answer.status_code == 404:  # deleted since it was listed
                return None
            answer.raise_for_status()
            raw = bytearray()
            for chunk in answer.iter_bytes():
                raw += chunk
                if len(raw) > MAX_MESSAGE_BYTES:
                    return None
            return bytes(raw)


@dataclass(frozen=True)
class SignIn:
    user_code: str
    verification_uri: str
    interval: int
    expires_at: float
    device_code: str


# The one sign-in in progress; lost on a restart, when the user starts again.
_sign_in: Optional[SignIn] = None
_sign_in_lock = threading.Lock()


def outlook_client_id() -> str:
    return os.environ.get("OUTLOOK_CLIENT_ID", "").strip()


def start_sign_in() -> SignIn:
    global _sign_in
    try:
        answer = httpx.post(f"{_AUTHORITY}/devicecode", timeout=TIMEOUT_SECONDS,
                            data={"client_id": outlook_client_id(), "scope": _SCOPE})
    except httpx.HTTPError as e:
        raise MailError(f"Could not reach Microsoft: {e}") from e
    if answer.status_code != 200:
        raise MailError(f"Microsoft refused to start the sign-in: {_oauth_error(answer)}")
    data = answer.json()
    with _sign_in_lock:
        _sign_in = SignIn(
            user_code=data["user_code"], verification_uri=data["verification_uri"],
            interval=int(data.get("interval", 5)), expires_at=time.time() + int(data["expires_in"]),
            device_code=data["device_code"],
        )
        return _sign_in


def finish_sign_in() -> bool:
    """True once the user has entered the code; False while still waiting."""
    global _sign_in
    with _sign_in_lock:
        if _sign_in is None:
            raise MailError("No sign-in is in progress. Start again.")
        try:
            answer = httpx.post(f"{_AUTHORITY}/token", timeout=TIMEOUT_SECONDS, data={
                "client_id": outlook_client_id(), "device_code": _sign_in.device_code,
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            })
        except httpx.HTTPError:
            return False  # a network blip; the page asks again
        if answer.status_code == 200:
            _sign_in = None
            mail_store.forget_account("outlook")  # maybe a different account: read it from the start
            mail_store.set_token("outlook", answer.json()["refresh_token"])
            return True
        if answer.status_code >= 500 or _oauth_code(answer) in ("authorization_pending", "slow_down"):
            return False
        _sign_in = None
        raise MailError(f"The sign-in did not go through: {_oauth_error(answer)}")


def _oauth_code(answer: httpx.Response) -> str:
    try:
        return str(answer.json().get("error", ""))
    except ValueError:
        return ""


def _oauth_error(answer: httpx.Response) -> str:
    try:
        # The first line; the rest is trace ids.
        return str(answer.json().get("error_description") or _oauth_code(answer)).splitlines()[0]
    except (ValueError, IndexError):
        return f"HTTP {answer.status_code}"


# --- which accounts are on ----------------------------------------------------

def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, "").strip() or default


def is_configured(account: str) -> bool:
    if account == "personal":
        return bool(_env("PERSONAL_IMAP_USERNAME") and _env("PERSONAL_IMAP_PASSWORD"))
    if account == "gmail":
        return bool(_env("GMAIL_ADDRESS") and _env("GMAIL_APP_PASSWORD"))
    return bool(outlook_client_id())


def configured_sources() -> list[MailSource]:
    sources: list[MailSource] = []
    if is_configured("personal"):
        sources.append(ImapSource(
            "personal", _env("PERSONAL_IMAP_HOST", "mail.privateemail.com"), int(_env("PERSONAL_IMAP_PORT", "993")),
            _env("PERSONAL_IMAP_USERNAME"), _env("PERSONAL_IMAP_PASSWORD"), _env("PERSONAL_IMAP_FOLDER", "INBOX"),
        ))
    if is_configured("gmail"):
        sources.append(ImapSource(
            "gmail", "imap.gmail.com", 993, _env("GMAIL_ADDRESS"),
            _env("GMAIL_APP_PASSWORD").replace(" ", ""),  # Google shows it in groups of four
            "\\All",
        ))
    if is_configured("outlook") and mail_store.get_account("outlook")["token"]:
        sources.append(GraphSource(outlook_client_id()))
    return sources
