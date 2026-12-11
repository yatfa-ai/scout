"""scout_mail: build, dry-run render and deliver email for Scout (stdlib only).

Slice 1 of the email channel. This package builds an RFC 5322 message from a
plain spec (`message.build_message`), renders it without touching the network
(`render.render`, `python3 -m scout_mail render`) and holds an SMTP transport
(`transport.load_config`, `transport.deliver`) that is a library function only:
there is deliberately no command that sends.

The Django app in `web-django/` never imports this package.
"""

from .message import MessageError, build_message
from .render import render
from .transport import ConfigError, DeliveryError, SmtpConfig, deliver, load_config

__all__ = [
    'ConfigError',
    'DeliveryError',
    'MessageError',
    'SmtpConfig',
    'build_message',
    'deliver',
    'load_config',
    'render',
]
