"""scout_mail: build, dry-run render and deliver email for Scout (stdlib only).

Slices 1 and 2 of the email channel. This package builds an RFC 5322 message from a
plain spec (`message.build_message`), renders it without touching the network
(`render.render`, `python3 -m scout_mail render`) and holds an SMTP transport
(`transport.load_config`, `transport.deliver`) that is a library function only:
there is deliberately no command that sends. `inbound.classify` reads raw message bytes and says
whether they are a reply, an automatic reply, a delivery failure or unrelated (no network, no
database).

The Django app in `web-django/` never imports this package.
"""

from .inbound import Inbound, classify
from .message import MessageError, build_message
from .render import render
from .transport import ConfigError, DeliveryError, SmtpConfig, deliver, load_config

__all__ = [
    'ConfigError',
    'DeliveryError',
    'Inbound',
    'MessageError',
    'SmtpConfig',
    'build_message',
    'classify',
    'deliver',
    'load_config',
    'render',
]
