"""SMTP transport: configuration from the environment, and `deliver`.

Configuration comes only from environment variables, plus an optional
git-ignored env file read by a small parser (path in SCOUT_ENV_FILE, default
`./.env`). The environment wins over the file.

    SCOUT_SMTP_HOST       required
    SCOUT_SMTP_PORT       default 587 (starttls), 465 (ssl), 25 (none)
    SCOUT_SMTP_SECURITY   starttls (default) | ssl | none; none only for loopback
    SCOUT_SMTP_USER       with SCOUT_SMTP_PASSWORD or SCOUT_SMTP_TOKEN, or neither
    SCOUT_SMTP_PASSWORD   the relay password; or SCOUT_SMTP_TOKEN, never both
    SCOUT_SMTP_TOKEN      an OAuth access token the caller already holds (XOAUTH2; Scout
                          performs no OAuth exchange of its own)
    SCOUT_SMTP_TOKEN_COMMAND
                          a command the OPERATOR configures that prints a fresh access token on the first
                          line of its stdout (run without a shell, see `fetch_token`); needs
                          SCOUT_SMTP_USER and excludes SCOUT_SMTP_TOKEN and SCOUT_SMTP_PASSWORD

An empty value counts as unset, so the placeholders in `.env.example` are inert.
Neither the password nor the token appears in an exception message: errors name
variables, not values, and everything raised from `deliver` is scrubbed.

`deliver` is a library function. The only command that reaches it is `python3 -m scout_mail send
--send` (`sendpass.run_send_pass`), which refuses every item that is not approved with the literal
`true`; the default of that command is a dry run.
"""

import base64
import dataclasses
import ipaddress
import os
import shlex
import smtplib
import ssl
import subprocess
from email import utils

from .suppress import check_recipients, recipient_addresses

DEFAULT_TIMEOUT = 30.0
SECURITY_MODES = ('starttls', 'ssl', 'none')
DEFAULT_PORTS = {'starttls': 587, 'ssl': 465, 'none': 25}
DEFAULT_ENV_FILE = '.env'
TOKEN_COMMAND_TIMEOUT = 30


class ConfigError(ValueError):
    """The SMTP configuration is missing, malformed or unsafe."""


class DeliveryError(Exception):
    """Delivery failed. The message has the password or the token scrubbed out of it.

    `refused` is the per-recipient mapping when every recipient was refused.
    """

    def __init__(self, message, refused=None):
        super().__init__(message)
        self.refused = refused


class TokenCommandError(DeliveryError):
    """SCOUT_SMTP_TOKEN_COMMAND (or SCOUT_IMAP_TOKEN_COMMAND) failed. The message names the exit status or the reason class only:
    never the command's output and never the token."""


@dataclasses.dataclass(frozen=True)
class SmtpConfig:
    host: str
    port: int
    security: str
    user: str = None
    password: str = dataclasses.field(default=None, repr=False)
    token: str = dataclasses.field(default=None, repr=False)
    # The operator's SCOUT_SMTP_TOKEN_COMMAND (a command line). When it is set `token` starts None and
    # `fetch_token` supplies a fresh one per chunk of a send pass.
    token_command: str = dataclasses.field(default=None, repr=False)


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
    token = merged.get('SCOUT_SMTP_TOKEN') or None
    token_command = get('SCOUT_SMTP_TOKEN_COMMAND')
    if password is not None and token is not None:
        raise ConfigError('SCOUT_SMTP_PASSWORD and SCOUT_SMTP_TOKEN must not both be set')
    if token_command is not None:
        if password is not None or token is not None:
            raise ConfigError(
                'SCOUT_SMTP_TOKEN_COMMAND must not be set together with SCOUT_SMTP_PASSWORD or SCOUT_SMTP_TOKEN'
            )
        if user is None:
            raise ConfigError('SCOUT_SMTP_USER is required with SCOUT_SMTP_TOKEN_COMMAND')
        try:
            if not shlex.split(token_command):
                raise ValueError
        except ValueError:
            raise ConfigError('SCOUT_SMTP_TOKEN_COMMAND is not a usable command line') from None
    elif token is not None:
        if user is None:
            raise ConfigError('SCOUT_SMTP_USER is required with SCOUT_SMTP_PASSWORD or SCOUT_SMTP_TOKEN')
    elif (user is None) != (password is None):
        raise ConfigError('SCOUT_SMTP_USER and SCOUT_SMTP_PASSWORD must be set together')
    return SmtpConfig(
        host=host, port=port, security=security, user=user, password=password, token=token,
        token_command=token_command,
    )


def token_command_setting(environ=None):
    """The configured SCOUT_SMTP_TOKEN_COMMAND (a stripped string) or None. Reads settings, runs nothing."""
    environ = os.environ if environ is None else environ
    value = read_settings(environ, 'SCOUT_SMTP_').get('SCOUT_SMTP_TOKEN_COMMAND')
    return value.strip() if value and value.strip() else None


def fetch_token(config, run=subprocess.run, timeout=None, setting='SCOUT_SMTP_TOKEN_COMMAND'):
    """Run the operator's `config.token_command` and return the access token it prints.

    `setting` is the name of the environment variable the command came from; it is what every
    `TokenCommandError` message names (SMTP by default, `SCOUT_IMAP_TOKEN_COMMAND` for the IMAP login).

    The command is split with `shlex.split` and run WITHOUT a shell; the first line of its stdout,
    stripped, is the token. A non-zero exit, a timeout, a command that cannot be started and an empty
    or unusable first line raise `TokenCommandError`, whose message names the exit status or the
    reason class only (the timeout is `TOKEN_COMMAND_TIMEOUT`, 30 seconds, unless given): nothing the command printed (stdout or stderr) is ever put in a message.
    """
    timeout = TOKEN_COMMAND_TIMEOUT if timeout is None else timeout
    try:
        done = run(shlex.split(config.token_command), capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise TokenCommandError('%s timed out after %g seconds' % (setting, timeout)) from None
    except UnicodeDecodeError:
        raise TokenCommandError('%s printed output that is not text' % setting) from None
    except (OSError, ValueError):
        raise TokenCommandError('%s could not be run' % setting) from None
    if done.returncode != 0:
        raise TokenCommandError('%s failed with exit status %d' % (setting, done.returncode))
    lines = (done.stdout or '').splitlines()
    token = lines[0].strip() if lines else ''
    if not token:
        raise TokenCommandError('%s printed no token' % setting)
    if not token.isascii() or not token.isprintable():
        raise TokenCommandError('%s printed a token that is not printable ASCII' % setting)
    return token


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
    if config.token:
        # The forms a server's echo can give the token, longest first: the raw token, the base64 of
        # its whole XOAUTH2 SASL string (what AUTH carries on the wire, which a hostile server can
        # echo back), and the base64 of the token alone.
        forms = [
            config.token,
            base64.b64encode(xoauth2_sasl(config.user, config.token)).decode('ascii'),
            base64.b64encode(config.token.encode('utf-8')).decode('ascii'),
        ]
        secrets.extend(sorted(forms, key=len, reverse=True))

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
    if config.token_command is not None and config.token is None:
        raise DeliveryError('SCOUT_SMTP_TOKEN_COMMAND is set but no token was fetched for this message')
    scrub = _scrubber(config)
    data = message.as_bytes()
    smtp = None
    try:
        if config.security == 'ssl':
            smtp = smtplib.SMTP_SSL(
                config.host, config.port, timeout=timeout, context=ssl.create_default_context()
            )
            if config.token is not None:
                smtp.ehlo()
        else:
            smtp = smtplib.SMTP(config.host, config.port, timeout=timeout)
            if config.security == 'starttls':
                smtp.ehlo()
                smtp.starttls(context=ssl.create_default_context())
                smtp.ehlo()
            elif config.token is not None:
                smtp.ehlo()
        # Token mode greets like the password path does: `login` sends EHLO itself, but `auth`
        # does not, so without the explicit greeting above AUTH XOAUTH2 is the session's first
        # command and servers refuse it until EHLO (verified against Python 3.11).
        if config.token is not None:
            # The token branch mirrors imap._login's, reusing `xoauth2_sasl`. smtplib's authobject
            # contract is a str it ascii-encodes and base64s itself (returning the raw bytes raises
            # AttributeError, verified on Python 3.11), so hand it the decoded string.
            smtp.auth('XOAUTH2', lambda challenge=None: xoauth2_sasl(config.user, config.token).decode('ascii'))
        elif config.user:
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
