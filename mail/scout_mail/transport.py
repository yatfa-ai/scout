"""SMTP transport: configuration from the environment, and `deliver`.

Configuration comes only from environment variables, plus an optional
git-ignored env file read by a small parser (path in SCOUT_ENV_FILE, default
`./.env`). The environment wins over the file.

    SCOUT_SMTP_HOST       required
    SCOUT_SMTP_PORT       default 587 (starttls), 465 (ssl), 25 (none)
    SCOUT_SMTP_SECURITY   starttls (default) | ssl | none; none only for loopback
    SCOUT_SMTP_USER       with SCOUT_SMTP_PASSWORD, or neither
    SCOUT_SMTP_PASSWORD

An empty value counts as unset, so the placeholders in `.env.example` are inert.
The password never appears in an exception message: errors name variables, not
values, and everything raised from `deliver` is scrubbed.

`deliver` is a library function. The only command that reaches it is `python3 -m scout_mail send
--send` (`sendpass.run_send_pass`), which refuses every item that is not approved with the literal
`true`; the default of that command is a dry run.
"""

import base64
import dataclasses
import ipaddress
import os
import smtplib
import ssl
from email import utils

from .suppress import check_recipients, recipient_addresses

DEFAULT_TIMEOUT = 30.0
SECURITY_MODES = ('starttls', 'ssl', 'none')
DEFAULT_PORTS = {'starttls': 587, 'ssl': 465, 'none': 25}
DEFAULT_ENV_FILE = '.env'


class ConfigError(ValueError):
    """The SMTP configuration is missing, malformed or unsafe."""


class DeliveryError(Exception):
    """Delivery failed. The message has the password scrubbed out of it.

    `refused` is the per-recipient mapping when every recipient was refused.
    """

    def __init__(self, message, refused=None):
        super().__init__(message)
        self.refused = refused


@dataclasses.dataclass(frozen=True)
class SmtpConfig:
    host: str
    port: int
    security: str
    user: str = None
    password: str = dataclasses.field(default=None, repr=False)


def parse_env_file(text):
    """Parse KEY=VALUE lines. No interpolation; `#` comments; optional quotes."""
    values = {}
    for number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        if line.startswith('export '):
            line = line[len('export '):].lstrip()
        key, separator, value = line.partition('=')
        key = key.strip()
        if not separator or not key or any(c.isspace() for c in key):
            # Name the line, never quote it: it may hold a secret.
            raise ConfigError('env file line %d is not KEY=VALUE' % number)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in '"\'':
            value = value[1:-1]
        values[key] = value
    return values


def _is_loopback(host):
    if host.lower() == 'localhost':
        return True
    try:
        return ipaddress.ip_address(host.strip('[]')).is_loopback
    except ValueError:
        return False


def read_settings(environ, prefix):
    """Merge the env file (SCOUT_ENV_FILE, default `./.env`) with `environ`'s `prefix` keys.

    The environment wins over the file. Shared by every transport's config loader.
    """
    path = environ.get('SCOUT_ENV_FILE') or ''
    explicit = bool(path)
    path = path or DEFAULT_ENV_FILE
    merged = {}
    try:
        with open(path, encoding='utf-8') as handle:
            merged.update(parse_env_file(handle.read()))
    except FileNotFoundError:
        if explicit:
            raise ConfigError('SCOUT_ENV_FILE does not exist: %s' % path) from None
    except OSError as error:
        raise ConfigError('cannot read env file %s: %s' % (path, error.strerror)) from None
    merged.update({k: v for k, v in environ.items() if k.startswith(prefix)})
    return merged


def load_config(environ=None):
    """Build an `SmtpConfig` from `environ` (default `os.environ`) and the env file."""
    environ = os.environ if environ is None else environ
    merged = read_settings(environ, 'SCOUT_SMTP_')

    def get(name):
        value = merged.get(name)
        return value.strip() if value and value.strip() else None

    host = get('SCOUT_SMTP_HOST')
    if not host:
        raise ConfigError('SCOUT_SMTP_HOST is not set')
    security = (get('SCOUT_SMTP_SECURITY') or 'starttls').lower()
    if security not in SECURITY_MODES:
        raise ConfigError('SCOUT_SMTP_SECURITY must be one of %s' % ', '.join(SECURITY_MODES))
    if security == 'none' and not _is_loopback(host):
        raise ConfigError('SCOUT_SMTP_SECURITY=none is only allowed for a loopback host')
    raw_port = get('SCOUT_SMTP_PORT')
    if raw_port is None:
        port = DEFAULT_PORTS[security]
    else:
        try:
            port = int(raw_port)
        except ValueError:
            raise ConfigError('SCOUT_SMTP_PORT must be a number') from None
        if not 1 <= port <= 65535:
            raise ConfigError('SCOUT_SMTP_PORT must be between 1 and 65535')
    user = get('SCOUT_SMTP_USER')
    password = merged.get('SCOUT_SMTP_PASSWORD') or None
    if (user is None) != (password is None):
        raise ConfigError('SCOUT_SMTP_USER and SCOUT_SMTP_PASSWORD must be set together')
    return SmtpConfig(host=host, port=port, security=security, user=user, password=password)


def xoauth2_sasl(user, token):
    """The SASL string XOAUTH2 authenticates with: `user=<user>\\x01auth=Bearer <token>\\x01\\x01`.

    `imaplib.authenticate` and `smtplib.auth` take this string from their auth callback and
    base64-encode it on the wire, so these bytes are what the server base64-decodes (verified
    against Python 3.11). Slice 2 of the token section reuses it for the SMTP login point.
    """
    return b'user=%s\x01auth=Bearer %s\x01\x01' % (user.encode('utf-8'), token.encode('utf-8'))


def _scrubber(config):
    secrets = []
    if config.password:
        secrets.append(config.password)
        for raw in (config.password, '\0%s\0%s' % (config.user or '', config.password)):
            secrets.append(base64.b64encode(raw.encode('utf-8')).decode('ascii'))

    def scrub(text):
        for secret in secrets:
            text = text.replace(secret, '***')
        return text

    return scrub


def _envelope(message):
    sender = utils.parseaddr(str(message['From'] or ''))[1]
    recipients = recipient_addresses(message)
    if not sender or not recipients:
        raise DeliveryError('the message needs a From address and at least one To or Cc recipient')
    return sender, recipients


def deliver(message, config, timeout=DEFAULT_TIMEOUT, suppressed=()):
    """Send `message.as_bytes()` through the configured server.

    Returns the mapping of refused recipients to (code, response); it is empty
    when every recipient was accepted. Raises `DeliveryError` when nothing was
    accepted or the conversation failed. The bytes sent are exactly
    `message.as_bytes()` (build messages with `build_message`, which uses the
    SMTP policy, so those bytes already carry CRLF line endings).

    `suppressed` is an optional collection of addresses (see `suppress.suppressed_from`). When it is
    non-empty and any To or Cc address is in it, `suppress.SuppressedRecipient` is raised before any
    socket is opened and nothing is sent; the whole message is refused, never trimmed.
    """
    sender, recipients = _envelope(message)
    if suppressed:
        check_recipients(message, suppressed)
    scrub = _scrubber(config)
    data = message.as_bytes()
    smtp = None
    try:
        if config.security == 'ssl':
            smtp = smtplib.SMTP_SSL(
                config.host, config.port, timeout=timeout, context=ssl.create_default_context()
            )
        else:
            smtp = smtplib.SMTP(config.host, config.port, timeout=timeout)
            if config.security == 'starttls':
                smtp.ehlo()
                smtp.starttls(context=ssl.create_default_context())
                smtp.ehlo()
        if config.user:
            smtp.login(config.user, config.password)
        return smtp.sendmail(sender, recipients, data)
    except smtplib.SMTPRecipientsRefused as error:
        raise DeliveryError(
            scrub('every recipient was refused: %s' % (error.recipients,)), refused=error.recipients
        ) from None
    except (smtplib.SMTPException, OSError) as error:
        raise DeliveryError(scrub('%s: %s' % (type(error).__name__, error))) from None
    finally:
        if smtp is not None:
            try:
                smtp.quit()
            except (smtplib.SMTPException, OSError):
                smtp.close()
