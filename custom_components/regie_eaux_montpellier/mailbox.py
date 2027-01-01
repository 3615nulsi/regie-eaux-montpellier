"""Read the emailed sign-in code from the subscriber's own mailbox over IMAP.

Folders are opened read-only and messages stay unread. The only change ever made, when
the subscriber asked for it, is to delete the one message whose code was accepted.
Only messages that arrive after the code was requested are ever downloaded, and only
those from the accepted sender when one is set.
Every function here blocks and must run in an executor.
"""

from __future__ import annotations

import re
import ssl
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from email import message_from_bytes, policy
from email.message import EmailMessage
from html.parser import HTMLParser
from imaplib import IMAP4, IMAP4_SSL

CONF_MAILBOX = "mailbox"
CONF_MAILBOX_ENABLED = "mailbox_enabled"
DEFAULT_PORT = 993
DEFAULT_FOLDER = "INBOX"
MAX_MESSAGES = 10
MAX_BYTES = 200_000
TIMEOUT = 20

# Servers announce these folders (RFC 6154). The names are for those that do not.
_JUNK = (b"\\junk", ("junk", "spam", "quarantaine", "junk e-mail", "bulk mail"))
_TRASH = (b"\\trash", ("trash", "corbeille", "deleted items", "deleted messages"))
_FOLDER = re.compile(rb'\((?P<flags>[^)]*)\) (?:"(?:[^"\\]|\\.)*"|NIL) (?P<name>"(?:[^"\\]|\\.)*"|[^\s"]+)$')

_UTILITY = re.compile(r"r[ée]gie\s+des\s+eaux|regiedeseaux", re.IGNORECASE)
# The portal sends "Votre code est: AB3DEF". Codes are random, so some have no digit:
# a token without one is only accepted right after this label.
_LABELLED = re.compile(
    r"\bcode\b(?!\s+(?:postal|client))[^:\n]{0,40}:\s*([A-Z0-9]{4,10})(?![\w/@-])"
)
# Elsewhere, a digit is required, so that ordinary words are never mistaken for a code.
_TOKEN = r"(?<![\w/.,@#+-])(?!0\d{9}\b)(?=[A-Z0-9]*[0-9])[A-Z0-9]{4,10}(?![\w/@%€]|[.,:-]\w)"
_CANDIDATE = re.compile(_TOKEN)
_ALONE = re.compile(rf"^\W*({_TOKEN})\W*$", re.MULTILINE)
_BEFORE = re.compile(rf"({_TOKEN})\s+(?:est|is)\s+(?:votre|le|your|the)\s+(?:\w+\s+)?code\b", re.IGNORECASE)
_LABEL = re.compile(r"\bcode\b(?!\s+postal)", re.IGNORECASE)
_SPLIT_DIGITS = re.compile(r"(?<!\d)(?<!\d[ \u00a0\u202f-])(\d{3})[ \u00a0\u202f-](\d{3})(?![ \u00a0\u202f-]?\d)")
_YEAR = re.compile(r"(?:19|20)\d\d")


class MailboxError(Exception):
    """The mailbox is unreachable. Messages are static and contain no secrets."""


class MailboxAuthError(MailboxError):
    """The mail server refused the credentials or the folder."""


class _Text(HTMLParser):
    """Keep the visible text of an HTML message, one block per line."""

    _HIDDEN = ("style", "script", "head", "title")
    _BLOCKS = ("p", "div", "br", "td", "tr", "table", "li", "h1", "h2", "h3", "h4")

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._hidden = 0

    def handle_starttag(self, tag, attrs) -> None:
        if tag in self._HIDDEN:
            self._hidden += 1
        elif tag in self._BLOCKS:
            self.parts.append("\n")

    def handle_endtag(self, tag) -> None:
        if tag in self._HIDDEN:
            self._hidden = max(0, self._hidden - 1)
        elif tag in self._BLOCKS:
            self.parts.append("\n")

    def handle_data(self, data) -> None:
        if not self._hidden:
            self.parts.append(data)


def _quoted(value: str) -> str:
    """Quote an IMAP string."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _body(message: EmailMessage) -> str:
    part = message.get_body(preferencelist=("plain", "html"))
    if part is None:
        return ""
    text = part.get_content()
    if part.get_content_subtype() == "html":
        parser = _Text()
        parser.feed(text)
        parser.close()
        text = "".join(parser.parts)
    return text


def find_code(text: str) -> str | None:
    """Return the most plausible one-time code, or nothing rather than a guess."""
    text = _SPLIT_DIGITS.sub(r"\1\2", text)
    if match := _LABELLED.search(text):
        return match[1]
    if match := _ALONE.search(text):
        if not _YEAR.fullmatch(match[1]):
            return match[1]
    if match := _BEFORE.search(text):
        return match[1]
    for label in _LABEL.finditer(text):
        for match in _CANDIDATE.finditer(text, label.end(), label.end() + 200):
            if not _YEAR.fullmatch(match[0]):
                return match[0]
    return None


def code_from_message(raw: bytes, sender: str = "") -> str | None:
    """Read the code from a message that comes from the utility."""
    try:
        message = message_from_bytes(raw, policy=policy.default)
        origin, subject = str(message.get("From", "")), str(message.get("Subject", ""))
        body = _body(message)
    except (LookupError, ValueError, KeyError, AttributeError):
        return None
    if sender:
        if sender.casefold() not in origin.casefold():
            return None
    elif not _UTILITY.search("\n".join((origin, subject, body))):
        return None
    return find_code(f"{body}\n{subject}")


def _find_folder(connection: IMAP4_SSL, kind: tuple[bytes, tuple[str, ...]]) -> str | None:
    """Return the junk or trash folder, written as the server expects it."""
    flag, names = kind
    status, rows = connection.list()
    if status != "OK":
        return None
    folders = [match for row in rows if isinstance(row, bytes) and (match := _FOLDER.match(row))]
    for match in folders:
        if flag in match["flags"].lower().split():
            return match["name"].decode("ascii", "replace")
    for match in folders:
        name = match["name"].decode("ascii", "replace")
        if re.split(r"[./]", name.strip('"'))[-1].casefold() in names:
            return name
    return None


@dataclass(frozen=True, repr=False)
class FoundCode:
    """A code, and where its message is."""

    code: str
    folder: str
    validity: bytes | None
    uid: int


def _validity(connection: IMAP4_SSL) -> bytes | None:
    """Identify the folder's numbering, which a server may restart."""
    return connection.response("UIDVALIDITY")[1][0]


@dataclass(frozen=True, repr=False)
class Mailbox:
    """Connection settings for one mailbox folder."""

    host: str
    username: str
    password: str
    port: int = DEFAULT_PORT
    folder: str = DEFAULT_FOLDER
    sender: str = ""
    delete_used: bool = False

    @classmethod
    def from_options(cls, options: Mapping) -> Mailbox | None:
        settings = options.get(CONF_MAILBOX)
        return cls(**settings) if settings else None

    @property
    def _quoted_folder(self) -> str:
        return _quoted(self.folder)

    def _criteria(self, uid: int) -> list[str]:
        """Let the server select the sender, so that other messages are never downloaded."""
        criteria = ["UID", f"{uid}:*"]
        if self.sender and self.sender.isascii() and self.sender.isprintable():
            criteria += ["FROM", _quoted(self.sender)]
        return criteria

    @contextmanager
    def _connect(self) -> Iterator[IMAP4_SSL]:
        try:
            connection = IMAP4_SSL(
                self.host, self.port, ssl_context=ssl.create_default_context(), timeout=TIMEOUT
            )
        except (OSError, IMAP4.error, ValueError):
            raise MailboxError("Mail server connection failed") from None
        try:
            try:
                connection.login(self.username, self.password)
            except IMAP4.abort:
                raise MailboxError("Mail server connection failed") from None
            except (IMAP4.error, UnicodeError):
                raise MailboxAuthError("Mail server rejected the credentials") from None
            yield connection
        except (OSError, IMAP4.error, UnicodeError):
            raise MailboxError("Mail server request failed") from None
        finally:
            try:
                connection.logout()
            except (OSError, IMAP4.error):
                pass

    @staticmethod
    def _next_uid(connection: IMAP4_SSL, folder: str) -> int | None:
        status, data = connection.status(folder, "(UIDNEXT)")
        match = re.search(rb"UIDNEXT (\d+)", data[0] or b"") if status == "OK" else None
        return int(match[1]) if match else None

    def mark(self) -> dict[str, int]:
        """Return the identifier the next message will receive in each folder to read.

        Junk is only read when a sender is set, so that the server selects its messages.
        """
        with self._connect() as connection:
            main = self._quoted_folder
            uid = self._next_uid(connection, main)
            if uid is None:
                raise MailboxAuthError("Mail folder is not available")
            marks = {main: uid}
            if self.sender and (junk := _find_folder(connection, _JUNK)):
                if junk.strip('"') != main.strip('"'):
                    if (uid := self._next_uid(connection, junk)) is not None:
                        marks[junk] = uid
            return marks

    def codes_since(self, marks: dict[str, int]) -> list[FoundCode]:
        """Return the codes received since then, latest first in each folder."""
        codes = []
        with self._connect() as connection:
            for folder, uid in marks.items():
                if connection.select(folder, readonly=True)[0] != "OK":
                    raise MailboxError("Mail folder is not available")
                validity = _validity(connection)
                status, data = connection.uid("SEARCH", *self._criteria(uid))
                if status != "OK":
                    raise MailboxError("Mail search failed")
                # "n:*" also returns the last message when nothing is newer.
                found = sorted(
                    (n for n in map(int, (data[0] or b"").split()) if n >= uid), reverse=True
                )
                for number in found[:MAX_MESSAGES]:
                    _, parts = connection.uid("FETCH", str(number), f"(BODY.PEEK[]<0.{MAX_BYTES}>)")
                    for part in parts:
                        if isinstance(part, tuple) and (code := code_from_message(part[1], self.sender)):
                            codes.append(FoundCode(code, folder, validity, number))
        return codes

    def delete(self, found: FoundCode) -> None:
        """Move this message to the trash, or erase it if the mailbox has none."""
        with self._connect() as connection:
            capabilities = (connection.capability()[1][0] or b"").upper().split()
            trash = _find_folder(connection, _TRASH)
            if connection.select(found.folder)[0] != "OK" or _validity(connection) != found.validity:
                raise MailboxError("Message is no longer available")
            uid = str(found.uid)
            if trash and b"MOVE" in capabilities:
                if connection.uid("MOVE", uid, trash)[0] != "OK":
                    raise MailboxError("Message could not be moved to the trash")
                return
            if trash:
                if connection.uid("COPY", uid, trash)[0] != "OK":
                    raise MailboxError("Message could not be moved to the trash")
            elif b"UIDPLUS" not in capabilities:
                raise MailboxError("Mail server cannot delete a single message")
            if connection.uid("STORE", uid, "+FLAGS.SILENT", r"(\Deleted)")[0] != "OK":
                raise MailboxError("Message could not be deleted")
            # A plain EXPUNGE would also erase messages marked by other programs.
            if b"UIDPLUS" in capabilities:
                connection.uid("EXPUNGE", uid)
