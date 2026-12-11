"""Build an RFC 5322 message from a plain spec.

`build_message(spec)` returns an `email.message.EmailMessage` on the SMTP policy
(CRLF line endings), so `message.as_bytes()` is exactly what goes on the wire. The policy is 7-bit, so a non-ASCII
body is transfer-encoded and every octet is below 128.

Spec keys (a dict, normally loaded from JSON):

    from, to, subject, body_text         required (`to` is one address or a list)
    body_html                            optional HTML alternative
    signature_text, signature_html       optional, appended to the matching part
    attachments                          optional list of file paths
    reply_to, in_reply_to, references    optional header values

Anything else in the spec is refused, so a misspelt key cannot silently drop
content. Everything refused raises `MessageError` before a message exists.
"""

import hashlib
import html
import mimetypes
import os
import re
from email import policy, utils
from email.message import EmailMessage

SPEC_KEYS = frozenset(
    {
        'from',
        'to',
        'subject',
        'body_text',
        'body_html',
        'signature_text',
        'signature_html',
        'attachments',
        'reply_to',
        'in_reply_to',
        'references',
    }
)

# SMTP policy (CRLF line endings) restricted to 7-bit output: a non-ASCII body is encoded
# (base64 or quoted-printable) instead of going out as raw 8-bit octets, so the bytes are valid
# on a server that does not advertise 8BITMIME. smtplib does not negotiate BODY=8BITMIME itself.
WIRE_POLICY = policy.SMTP.clone(cte_type='7bit')

# The conventional signature delimiter: dash, dash, space, newline.
SIGNATURE_SEPARATOR = '-- \n'

_ADDRESS = re.compile(
    r"^[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*"
    r'@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)*$'
)


class MessageError(ValueError):
    """The spec cannot be turned into a safe message."""


def _no_newlines(name, value):
    if '\r' in value or '\n' in value:
        raise MessageError('%s must not contain a CR or LF character' % name)


def _string(name, value):
    if not isinstance(value, str):
        raise MessageError('%s must be a string' % name)
    return value


def _address(name, value):
    """Validate one address and return (display_name, addr_spec)."""
    _string(name, value)
    _no_newlines(name, value)
    if len(utils.getaddresses([value])) != 1:
        raise MessageError('%s must hold exactly one address' % name)
    display, addr = utils.parseaddr(value)
    if '@' not in addr:
        raise MessageError('%s is not an address with a domain: %r' % (name, value))
    if not _ADDRESS.match(addr):
        raise MessageError('%s is not a valid ASCII address: %r' % (name, value))
    return display, addr


def _address_list(name, value):
    if isinstance(value, str):
        value = [value] if value.strip() else []
    if not isinstance(value, (list, tuple)) or not value:
        raise MessageError('%s needs at least one recipient' % name)
    return [_address(name, item) for item in value]


def _text_part(name, value):
    return _string(name, value)


def _attachment_paths(value):
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise MessageError('attachments must be a list of file paths')
    paths = []
    for path in value:
        _string('attachment path', path)
        _no_newlines('attachment path', path)
        if not os.path.isfile(path):
            raise MessageError('attachment not found: %s' % path)
        paths.append(path)
    return paths


def _header_value(name, value):
    if isinstance(value, (list, tuple)):
        if not all(isinstance(item, str) for item in value):
            raise MessageError('%s must be a string or a list of strings' % name)
        value = ' '.join(value)
    _string(name, value)
    _no_newlines(name, value)
    return value.strip()


def _text_signature(text, signature):
    body = text.rstrip('\n')
    return '%s\n\n%s%s\n' % (body, SIGNATURE_SEPARATOR, signature.strip('\n'))


def _html_from_text_signature(signature):
    lines = [html.escape(line) for line in signature.strip('\n').splitlines()]
    return '<div>-- <br>%s</div>' % '<br>'.join(lines)


def _content_type(path):
    guessed, encoding = mimetypes.guess_type(path)
    if guessed is None or encoding is not None or '/' not in guessed:
        return 'application', 'octet-stream'
    maintype, subtype = guessed.split('/', 1)
    return maintype, subtype


def _pin_boundaries(message):
    """Give every multipart a boundary derived from its content.

    The library picks a random boundary at serialisation time, which would make
    two builds of one spec differ in more than Date and Message-ID.
    """
    digest = hashlib.sha256()
    for part in message.walk():
        if not part.is_multipart():
            digest.update(part.get_payload(decode=True) or b'')
    seed = digest.hexdigest()[:24]
    for index, part in enumerate(p for p in message.walk() if p.is_multipart()):
        part.set_boundary('=_scout_%s_%d' % (seed, index))


def build_message(spec):
    if not isinstance(spec, dict):
        raise MessageError('the spec must be a JSON object')
    unknown = sorted(set(spec) - SPEC_KEYS)
    if unknown:
        raise MessageError('unknown spec key(s): %s' % ', '.join(unknown))
    for key in ('from', 'to', 'subject', 'body_text'):
        if key not in spec:
            raise MessageError('the spec needs %r' % key)

    from_name, from_addr = _address('from', spec['from'])
    recipients = _address_list('to', spec['to'])
    reply_to = _address('reply_to', spec['reply_to']) if spec.get('reply_to') else None
    subject = _string('subject', spec['subject'])
    _no_newlines('subject', subject)
    body_text = _text_part('body_text', spec['body_text'])
    body_html = spec.get('body_html')
    signature_text = spec.get('signature_text')
    signature_html = spec.get('signature_html')
    if body_html is not None:
        _text_part('body_html', body_html)
    if signature_text is not None:
        _text_part('signature_text', signature_text)
    if signature_html is not None:
        _text_part('signature_html', signature_html)
    if signature_html and not signature_text:
        raise MessageError('signature_html needs signature_text: the text part would go out unsigned')
    if signature_html and not body_html:
        raise MessageError('signature_html given but there is no body_html to carry it')
    in_reply_to = _header_value('in_reply_to', spec['in_reply_to']) if spec.get('in_reply_to') else None
    references = _header_value('references', spec['references']) if spec.get('references') else None
    paths = _attachment_paths(spec.get('attachments'))

    text = body_text
    if signature_text:
        text = _text_signature(body_text, signature_text)
    elif not text.endswith('\n'):
        text += '\n'

    message = EmailMessage(policy=WIRE_POLICY)
    message['From'] = utils.formataddr((from_name, from_addr))
    message['To'] = ', '.join(utils.formataddr(pair) for pair in recipients)
    if reply_to:
        message['Reply-To'] = utils.formataddr(reply_to)
    message['Subject'] = subject
    message['Date'] = utils.formatdate(localtime=True)
    message['Message-ID'] = utils.make_msgid(domain=from_addr.rsplit('@', 1)[1])
    if in_reply_to:
        message['In-Reply-To'] = in_reply_to
    if references:
        message['References'] = references

    message.set_content(text)
    if body_html:
        rendered = body_html
        if signature_html:
            rendered = '%s\n%s' % (body_html.rstrip('\n'), signature_html)
        elif signature_text:
            rendered = '%s\n%s' % (body_html.rstrip('\n'), _html_from_text_signature(signature_text))
        message.add_alternative(rendered, subtype='html')

    for path in paths:
        maintype, subtype = _content_type(path)
        filename = os.path.basename(path)
        _no_newlines('attachment filename', filename)
        with open(path, 'rb') as handle:
            data = handle.read()
        message.add_attachment(data, maintype=maintype, subtype=subtype, filename=filename)

    _pin_boundaries(message)
    return message
