"""Read-only IMAP fetch transport: configuration from the environment, and `fetch_new`.

Slice 3 of the email channel. `fetch_new` logs in, opens one mailbox read-only and returns the raw
RFC 5322 bytes of messages newer than a UID the caller already holds, which is exactly what
`inbound.classify(raw)` consumes. It touches no database and stores nothing: the caller owns the
cursor, the pair (`FetchResult.uidvalidity`, highest UID processed). If the server reports a
different UIDVALIDITY than the one the caller stored, the stored UIDs mean nothing and the caller
must start over; this module only reports the value.

Configuration follows `transport.load_config`: environment variables plus an optional git-ignored
env file (path in SCOUT_ENV_FILE, default `./.env`), the environment wins, an empty value counts
as unset.

    SCOUT_IMAP_HOST       required
    SCOUT_IMAP_PORT       default 993 (ssl), 143 (starttls, none)
    SCOUT_IMAP_SECURITY   ssl (default) | starttls | none; none only for loopback
    SCOUT_IMAP_USER       required, with one of the two credentials below
    SCOUT_IMAP_PASSWORD   the mailbox password; or SCOUT_IMAP_TOKEN, never both
    SCOUT_IMAP_TOKEN      an OAuth access token the caller already holds (XOAUTH2; Scout
                          performs no OAuth exchange of its own)
    SCOUT_IMAP_TOKEN_COMMAND
                          a command the OPERATOR configures that prints a fresh access token on the first
                          line of its stdout (run without a shell, see `transport.fetch_token`), once per
                          connection `fetch_new` / `sent.append_sent` opens; needs SCOUT_IMAP_USER and
                          excludes SCOUT_IMAP_TOKEN and SCOUT_IMAP_PASSWORD
    SCOUT_IMAP_MAILBOX    default INBOX
    SCOUT_IMAP_SENT_MAILBOX  default Sent; the folder `sent.append_sent` files Scout's mail into

Read-only by construction: the mailbox is opened with EXAMINE, messages are fetched with
BODY.PEEK[] (which never sets \\Seen), and the only commands ever sent are CAPABILITY, STARTTLS,
then LOGIN (password mode) or AUTHENTICATE XOAUTH2 (token mode), EXAMINE, UID SEARCH (also with
SINCE, when the caller asks for a start date), UID FETCH and LOGOUT. There is no STORE, EXPUNGE, DELETE or APPEND.
Neither the password nor the token appears in an exception message: everything raised from
`fetch_new` is scrubbed.
`fetch_new` stays read-only whatever else the package does: filing a sent copy (IMAP APPEND) lives
in `sent.py`, a separate module that this one never imports.
"""

import base64
import dataclasses
import datetime
import imaplib
import os
import shlex
import ssl
from typing import List, Optional, Tuple

from .transport import (
    DEFAULT_TIMEOUT,
    ConfigError,
    TokenCommandError,
    _is_loopback,
    _scrubber,
    fetch_token,
    read_settings,
    xoauth2_sasl,
)

SECURITY_MODES = ('ssl', 'starttls', 'none')
DEFAULT_PORTS = {'ssl': 993, 'starttls': 143, 'none': 143}
DEFAULT_MAILBOX = 'INBOX'
DEFAULT_SENT_MAILBOX = 'Sent'
DEFAULT_LIMIT = 100


class FetchError(Exception):
    """Fetching failed. The message has the password or the token scrubbed out of it."""


class UidValidityChanged(FetchError):
    """The server's UIDVALIDITY is not the one the caller expected.

    Raised by `fetch_new(expect_uidvalidity=...)` after the mailbox is opened and before any UID
    SEARCH or UID FETCH, so nothing is read. `uidvalidity` is the value the server reported.
    """

    def __init__(self, uidvalidity, expected):
        self.uidvalidity = uidvalidity
        self.expected = expected
        super().__init__(
            'UIDVALIDITY changed: the server reports %d, expected %d' % (uidvalidity, expected)
        )


@dataclasses.dataclass(frozen=True)
class ImapConfig:
    host: str
    port: int
    security: str
    user: str
    password: str = dataclasses.field(repr=False)
    token: str = dataclasses.field(default=None, repr=False)
    mailbox: str = DEFAULT_MAILBOX
    sent_mailbox: str = DEFAULT_SENT_MAILBOX
    # The operator's SCOUT_IMAP_TOKEN_COMMAND (a command line). When it is set `token` starts None and
    # `fresh_config` supplies a fresh one for each connection.
    token_command: str = dataclasses.field(default=None, repr=False)


@dataclasses.dataclass(frozen=True)
class FetchResult:
    """`uidvalidity` of the mailbox and `messages` as (uid, raw bytes), oldest first.

    `start_after_uid` is the UID the fetch actually started above: the caller's `after_uid`, or the
    one `fetch_new(since=...)` resolved. None for a fetch function that does not say.
    """

    uidvalidity: int
    messages: List[Tuple[int, bytes]]
    start_after_uid: Optional[int] = None


def load_imap_config(environ=None):
    """Build an `ImapConfig` from `environ` (default `os.environ`) and the env file."""
    environ = os.environ if environ is None else environ
    merged = read_settings(environ, 'SCOUT_IMAP_')

    def get(name):
        value = merged.get(name)
        return value.strip() if value and value.strip() else None

    host = get('SCOUT_IMAP_HOST')
    if not host:
        raise ConfigError('SCOUT_IMAP_HOST is not set')
    security = (get('SCOUT_IMAP_SECURITY') or 'ssl').lower()
    if security not in SECURITY_MODES:
        raise ConfigError('SCOUT_IMAP_SECURITY must be one of %s' % ', '.join(SECURITY_MODES))
    if security == 'none' and not _is_loopback(host):
        raise ConfigError('SCOUT_IMAP_SECURITY=none is only allowed for a loopback host')
    raw_port = get('SCOUT_IMAP_PORT')
    if raw_port is None:
        port = DEFAULT_PORTS[security]
    else:
        try:
            port = int(raw_port)
        except ValueError:
            raise ConfigError('SCOUT_IMAP_PORT must be a number') from None
        if not 1 <= port <= 65535:
            raise ConfigError('SCOUT_IMAP_PORT must be between 1 and 65535')
    user = get('SCOUT_IMAP_USER')
    password = merged.get('SCOUT_IMAP_PASSWORD') or None
    token = merged.get('SCOUT_IMAP_TOKEN') or None
    token_command = get('SCOUT_IMAP_TOKEN_COMMAND')
    if password is not None and token is not None:
        raise ConfigError('SCOUT_IMAP_PASSWORD and SCOUT_IMAP_TOKEN must not both be set')
    if token_command is not None:
        if password is not None or token is not None:
            raise ConfigError(
                'SCOUT_IMAP_TOKEN_COMMAND must not be set together with SCOUT_IMAP_PASSWORD or SCOUT_IMAP_TOKEN'
            )
        if user is None:
            raise ConfigError('SCOUT_IMAP_USER is required with SCOUT_IMAP_TOKEN_COMMAND')
        try:
            if not shlex.split(token_command):
                raise ValueError
        except ValueError:
            raise ConfigError('SCOUT_IMAP_TOKEN_COMMAND is not a usable command line') from None
    else:
        if user is None:
            raise ConfigError('SCOUT_IMAP_USER is required with SCOUT_IMAP_PASSWORD or SCOUT_IMAP_TOKEN')
        if password is None and token is None:
            raise ConfigError('SCOUT_IMAP_PASSWORD or SCOUT_IMAP_TOKEN is required beside SCOUT_IMAP_USER')
    mailbox = get('SCOUT_IMAP_MAILBOX') or DEFAULT_MAILBOX
    if not all(' ' <= c <= '~' for c in mailbox):
        raise ConfigError('SCOUT_IMAP_MAILBOX must be printable ASCII')
    sent_mailbox = get('SCOUT_IMAP_SENT_MAILBOX') or DEFAULT_SENT_MAILBOX
    if not all(' ' <= c <= '~' for c in sent_mailbox):
        raise ConfigError('SCOUT_IMAP_SENT_MAILBOX must be printable ASCII')
    return ImapConfig(
        host=host,
        port=port,
        security=security,
        user=user,
        password=password,
        token=token,
        mailbox=mailbox,
        sent_mailbox=sent_mailbox,
        token_command=token_command,
    )


def fresh_config(config):
    """`config` with a token from its `token_command`, for ONE connection; otherwise `config` itself.

    Runs the command only when `config.token_command` is set and `config.token` is None, so the
    password and fixed-token paths never run anything. The fetched token lives only in the returned
    config (nothing is cached or stored); build the scrubber from the config returned here. A failing
    command raises `FetchError` naming SCOUT_IMAP_TOKEN_COMMAND, never the command's output or the token.
    """
    if not config.token_command or config.token is not None:
        return config
    try:
        token = fetch_token(config, setting='SCOUT_IMAP_TOKEN_COMMAND')
    except TokenCommandError as error:
        raise FetchError(str(error)) from None
    return dataclasses.replace(config, token=token)


def _quote(text):
    return '"%s"' % text.replace('\\', '\\\\').replace('"', '\\"')


def _imap_scrubber(config):
    """The transport scrubber plus the forms a server's echo can give the credential.

    A server that echoes the LOGIN line sends back the IMAP-quoted password (`"` and `\\` escaped),
    and `imaplib` shows server text through a bytes `repr`, which escapes backslashes again. Every
    form is scrubbed, longest first, before the base64 forms the transport scrubber covers.

    A token is scrubbed in three forms, longest first: the raw token, the base64 of its whole
    XOAUTH2 SASL string (what `AUTHENTICATE` carries on the wire, which a hostile server can echo),
    and the base64 of the token alone.
    """
    base = _scrubber(config)
    forms = set()
    if config.password:
        for form in (config.password, _quote(config.password)):
            forms.add(form)
            for shown in (repr(form.encode('utf-8'))[2:-1], repr(form)[1:-1]):
                forms.add(shown)
                forms.add(shown.replace("\\'", "'"))
    if config.token:
        forms.add(config.token)
        forms.add(base64.b64encode(xoauth2_sasl(config.user, config.token)).decode('ascii'))
        forms.add(base64.b64encode(config.token.encode('utf-8')).decode('ascii'))
    ordered = sorted(forms, key=len, reverse=True)

    def scrub(text):
        for form in ordered:
            text = text.replace(form, '***')
        return base(text)

    return scrub


def _connect(config, timeout):
    if config.security == 'ssl':
        return imaplib.IMAP4_SSL(
            config.host, config.port, ssl_context=ssl.create_default_context(), timeout=timeout
        )
    connection = imaplib.IMAP4(config.host, config.port, timeout=timeout)
    if config.security == 'starttls':
        connection.starttls(ssl_context=ssl.create_default_context())
    return connection


_MONTHS = ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')


def imap_date(day):
    """`day` (a `datetime.date`) as an IMAP search date, `d-Mon-yyyy` (English month, whatever the locale)."""
    return '%d-%s-%04d' % (day.day, _MONTHS[day.month - 1], day.year)


def _search_uids(connection, *criteria):
    data = _expect_ok(connection.uid('SEARCH', None, *criteria), 'search')
    return sorted({int(token) for chunk in data if chunk for token in chunk.split()})


def _uidvalidity(connection):
    _, values = connection.response('UIDVALIDITY')
    for value in reversed(values or []):
        if value:
            return int(value)
    raise FetchError('the server did not report UIDVALIDITY for the mailbox')


def _expect_ok(result, what):
    status, data = result
    if status != 'OK':
        detail = b' '.join(part for part in data if isinstance(part, bytes)).decode('utf-8', 'replace')
        raise FetchError('%s failed: %s' % (what, detail or status))
    return data


def _login(connection, config):
    """Authenticate the connection with the configured credential, and return the reply.

    The password branch is the plain `login` call the tree has always made, byte-identical; the
    token branch is SASL XOAUTH2, whose string `transport.xoauth2_sasl` builds and `imaplib`
    base64-encodes on the wire. Both branches answer the same `(status, data)` pair, so
    `_expect_ok(_login(...), 'login')` wraps either.
    """
    if config.token is not None:
        return connection.authenticate('XOAUTH2', lambda challenge: xoauth2_sasl(config.user, config.token))
    return connection.login(config.user, config.password)


def fetch_new(config, after_uid=0, limit=DEFAULT_LIMIT, timeout=DEFAULT_TIMEOUT, expect_uidvalidity=None, since=None):
    """Return messages in `config.mailbox` with a UID above `after_uid`, oldest first.

    At most `limit` messages come back, so a caller catching up on a large mailbox advances its
    cursor to the highest UID returned and calls again. Never changes anything on the server (see
    the module docstring). Raises `FetchError` with the password or the token scrubbed on any
    failure.

    When `expect_uidvalidity` is given and the server reports another value, raises
    `UidValidityChanged` (a `FetchError`) before searching or fetching anything.

    `since` (a `datetime.date`, only with `after_uid` 0) replaces the caller's start by one resolved on
    the same read-only connection: `UID SEARCH SINCE d-Mon-yyyy`, then the start is the lowest matching
    UID minus one. SINCE is date-granular on the server's INTERNALDATE. When nothing matches the start is
    the mailbox's current highest UID (never 0, which would read the whole history on the next run), or 0
    for an empty mailbox. `FetchResult.start_after_uid` says what was resolved.
    """
    if not isinstance(after_uid, int) or isinstance(after_uid, bool) or after_uid < 0:
        raise ValueError('after_uid must be a non-negative integer')
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        raise ValueError('limit must be a positive integer')
    if since is not None:
        if not isinstance(since, datetime.date) or isinstance(since, datetime.datetime):
            raise ValueError('since must be a date')
        if after_uid:
            raise ValueError('since cannot be combined with an after_uid above 0')
    config = fresh_config(config)
    scrub = _imap_scrubber(config)
    connection = None
    try:
        connection = _connect(config, timeout)
        _expect_ok(_login(connection, config), 'login')
        _expect_ok(connection.select(_quote(config.mailbox), readonly=True), 'selecting the mailbox')
        uidvalidity = _uidvalidity(connection)
        if expect_uidvalidity is not None and uidvalidity != expect_uidvalidity:
            raise UidValidityChanged(uidvalidity, expect_uidvalidity)
        if since is not None:
            matching = _search_uids(connection, 'SINCE', imap_date(since))
            if matching:
                after_uid = matching[0] - 1
            else:
                everything = _search_uids(connection, 'UID 1:*')
                after_uid = everything[-1] if everything else 0
        # A server answers `n:*` with the last message when nothing is above n, so filter.
        found = _search_uids(connection, 'UID %d:*' % (after_uid + 1))
        wanted = [uid for uid in found if uid > after_uid][:limit]
        messages = []
        for uid in wanted:
            reply = _expect_ok(connection.uid('FETCH', str(uid), '(BODY.PEEK[])'), 'fetching UID %d' % uid)
            body = next((part[1] for part in reply if isinstance(part, tuple)), None)
            if body is not None:  # absent when the message was expunged since the search
                messages.append((uid, bytes(body)))
        return FetchResult(uidvalidity=uidvalidity, messages=messages, start_after_uid=after_uid)
    except UidValidityChanged:
        raise
    except FetchError as error:
        raise FetchError(scrub(str(error))) from None
    except (imaplib.IMAP4.error, OSError, ValueError) as error:
        raise FetchError(scrub('%s: %s' % (type(error).__name__, error))) from None
    finally:
        if connection is not None:
            try:
                connection.logout()
            except (imaplib.IMAP4.error, OSError):
                try:
                    connection.shutdown()
                except (imaplib.IMAP4.error, OSError):
                    pass
