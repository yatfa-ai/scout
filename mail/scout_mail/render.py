"""Dry-run rendering: print the message as text, opening no socket.

`python3 -m scout_mail render <spec.json|->` builds the message from the spec
and prints it with every attachment body replaced by `[N bytes, type]`.
"""

import copy
from email import policy

_DRY_POLICY = policy.SMTP.clone(linesep='\n', cte_type='7bit')


def render(message):
    """The RFC 5322 text of `message`, attachment bodies elided. Never sends."""
    shown = copy.deepcopy(message)
    for part in shown.walk():
        if part.is_multipart() or part.get_content_disposition() != 'attachment':
            continue
        size = len(part.get_payload(decode=True) or b'')
        content_type = part.get_content_type()
        del part['Content-Transfer-Encoding']
        part.set_payload('[%d bytes, %s]\n' % (size, content_type))
    return shown.as_string(policy=_DRY_POLICY)
