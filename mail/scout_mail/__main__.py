"""`python3 -m scout_mail render <spec.json|->`: the dry run. There is no send command."""

import json
import sys

from .message import MessageError, build_message
from .render import render

USAGE = (
    'usage: python3 -m scout_mail render <spec.json|->\n'
    '  Builds the message from the JSON spec ("-" reads stdin) and prints it with\n'
    '  attachment bodies elided. It opens no network connection and sends nothing.\n'
)


def main(argv=None, stdin=None, stdout=None, stderr=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    stderr = stderr or sys.stderr
    if len(argv) != 2 or argv[0] != 'render':
        stderr.write(USAGE)
        return 2
    source = argv[1]
    try:
        if source == '-':
            raw = stdin.read()
        else:
            with open(source, encoding='utf-8') as handle:
                raw = handle.read()
        spec = json.loads(raw)
        text = render(build_message(spec))
    except (OSError, ValueError) as error:
        # MessageError and json.JSONDecodeError are both ValueError.
        kind = 'refused' if isinstance(error, MessageError) else 'error'
        stderr.write('scout_mail render %s: %s\n' % (kind, error))
        return 1
    stdout.write(text)
    return 0


if __name__ == '__main__':
    sys.exit(main())
