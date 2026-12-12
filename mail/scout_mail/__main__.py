"""`python3 -m scout_mail render <spec.json|->` and `... send <batch.json|-> [--send] ...`.

`render` is the dry run of one message. `send` runs a send pass over a batch of approved items and
is a dry run too unless `--send` is given (slices 1 to 7).
"""

import json
import sys

from .message import MessageError, build_message
from .render import render
from .sendpass import run_send_pass
from .transport import ConfigError, load_config

USAGE = (
    'usage: python3 -m scout_mail render <spec.json|->\n'
    '  Builds the message from the JSON spec ("-" reads stdin) and prints it with\n'
    '  attachment bodies elided. It opens no network connection and sends nothing.\n'
    '       python3 -m scout_mail send <batch.json|-> [--send] [--limit N]\n'
    '                  [--min-gap-seconds S] [--suppress-file PATH]\n'
    '  Runs a send pass over a JSON list of {"id", "approved": true, "spec"} items and prints the\n'
    '  per-item results as JSON. Without --send it is a dry run: no connection, no SMTP settings.\n'
    '  Exit: 0 no item failed, 1 an item failed, 2 usage, 3 refused batch or config.\n'
)


def _parse_send_args(args):
    """Return (options, None) or (None, error text). Values must be non-negative numbers."""
    options = {'source': None, 'send': False, 'limit': None, 'min_gap_seconds': 0, 'suppress_file': None}
    position = 0
    while position < len(args):
        arg = args[position]
        if arg == '--send':
            options['send'] = True
        elif arg in ('--limit', '--min-gap-seconds', '--suppress-file'):
            position += 1
            if position >= len(args):
                return None, '%s needs a value' % arg
            value = args[position]
            if arg == '--suppress-file':
                options['suppress_file'] = value
            else:
                try:
                    number = int(value) if arg == '--limit' else float(value)
                except ValueError:
                    return None, '%s needs a number' % arg
                if number < 0 or number != number or number == float('inf'):
                    return None, '%s must not be negative' % arg
                options['limit' if arg == '--limit' else 'min_gap_seconds'] = number
        elif arg.startswith('--'):
            return None, 'unknown option %s' % arg
        elif options['source'] is None:
            options['source'] = arg
        else:
            return None, 'unexpected argument %s' % arg
        position += 1
    if options['source'] is None:
        return None, 'the batch file (or "-") is required'
    return options, None


def _send(args, stdin, stdout, stderr):
    options, problem = _parse_send_args(args)
    if problem:
        stderr.write('scout_mail send: %s\n' % problem)
        stderr.write(USAGE)
        return 2
    try:
        if options['source'] == '-':
            raw = stdin.read()
        else:
            with open(options['source'], encoding='utf-8') as handle:
                raw = handle.read()
        items = json.loads(raw)
        if not isinstance(items, list):
            raise ValueError('the batch must be a JSON list of items')
        suppressed = ()
        if options['suppress_file']:
            with open(options['suppress_file'], encoding='utf-8') as handle:
                suppressed = [
                    line.strip() for line in handle if line.strip() and not line.lstrip().startswith('#')
                ]
        config = load_config() if options['send'] else None
        results = run_send_pass(
            items,
            config,
            send=options['send'],
            suppressed=suppressed,
            limit=options['limit'],
            min_gap_seconds=options['min_gap_seconds'],
        )
    except (OSError, ValueError, ConfigError) as error:
        # json.JSONDecodeError is a ValueError; ConfigError is a ValueError too.
        stderr.write('scout_mail send refused: %s\n' % error)
        return 3
    stdout.write(json.dumps(results, indent=2) + '\n')
    return 1 if any(r['status'] == 'failed' for r in results) else 0


def main(argv=None, stdin=None, stdout=None, stderr=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    stderr = stderr or sys.stderr
    if argv and argv[0] == 'send':
        return _send(argv[1:], stdin, stdout, stderr)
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
