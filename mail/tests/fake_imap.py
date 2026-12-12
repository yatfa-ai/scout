"""An in-process fake IMAP server on 127.0.0.1 for the mail tests (socketserver only).

Implements just what `fetch_new` and `append_sent` send: CAPABILITY, STARTTLS (refused), LOGIN,
SELECT/EXAMINE with UIDVALIDITY, UID SEARCH, UID FETCH with BODY.PEEK[] / BODY[] answered as
literals, APPEND (the `{n}` literal is read after a `+` continuation; the bytes and flags are
stored per mailbox in `server.appended`, and a mailbox not in `server.folders` is answered `NO
[TRYCREATE]`), NOOP and LOGOUT. Anything else, including STORE, EXPUNGE and DELETE, is answered
`BAD` and recorded so a test can assert it never arrived. Like a real server,
`UID SEARCH UID n:*` returns the last message when nothing is at or above n.
"""

import re
import socketserver
import threading


class _Handler(socketserver.StreamRequestHandler):
    def send(self, data):
        self.wfile.write(data if isinstance(data, bytes) else data.encode('utf-8'))
        self.wfile.flush()

    def handle(self):
        server = self.server
        session = {'commands': [], 'lines': []}
        server.sessions.append(session)
        selected = False
        authed = False
        self.send('* OK [CAPABILITY IMAP4rev1] fake ready\r\n')
        while True:
            raw = self.rfile.readline()
            if not raw:
                return
            line = raw.rstrip(b'\r\n').decode('latin-1')
            session['lines'].append(line)
            tag, _, rest = line.partition(' ')
            verb, _, args = rest.partition(' ')
            verb = verb.upper()
            if verb == 'UID':
                sub, _, args = args.partition(' ')
                verb = 'UID ' + sub.upper()
            session['commands'].append(verb)
            if verb == 'CAPABILITY':
                self.send('* CAPABILITY IMAP4rev1\r\n%s OK done\r\n' % tag)
            elif verb == 'NOOP':
                self.send('%s OK done\r\n' % tag)
            elif verb == 'LOGIN':
                user, password = self.parse_quoted(args)
                if server.credentials == (user, password):
                    authed = True
                    self.send('%s OK logged in\r\n' % tag)
                elif server.echo_password:
                    # A hostile server: echo the secret it was given back in the refusal.
                    # echo_password='line' echoes the whole LOGIN line, so the password comes back
                    # in its quoted, backslash-escaped form.
                    echoed = 'LOGIN %s' % args if server.echo_password == 'line' else password
                    self.send('%s NO [AUTHENTICATIONFAILED] rejected %s\r\n' % (tag, echoed))
                else:
                    self.send('%s NO [AUTHENTICATIONFAILED] invalid credentials\r\n' % tag)
            elif verb in ('SELECT', 'EXAMINE'):
                if not authed:
                    self.send('%s BAD log in first\r\n' % tag)
                    continue
                name = self.parse_quoted(args)[0]
                if name != server.mailbox:
                    self.send('%s NO [NONEXISTENT] no such mailbox\r\n' % tag)
                    continue
                selected = True
                session['selected'] = (verb, name)
                self.send('* %d EXISTS\r\n' % len(server.messages))
                if server.uidvalidity is not None:
                    self.send('* OK [UIDVALIDITY %d] uids valid\r\n' % server.uidvalidity)
                mode = 'READ-ONLY' if verb == 'EXAMINE' else 'READ-WRITE'
                self.send('%s OK [%s] %s completed\r\n' % (tag, mode, verb))
            elif verb == 'UID SEARCH':
                if not selected:
                    self.send('%s BAD select first\r\n' % tag)
                    continue
                match = re.fullmatch(r'UID (\d+):\*', args)
                if not match:
                    self.send('%s BAD unsupported search\r\n' % tag)
                    continue
                low = int(match.group(1))
                uids = sorted(server.messages)
                hits = [u for u in uids if u >= low]
                if not hits and uids:
                    hits = [uids[-1]]
                self.send('* SEARCH%s\r\n%s OK done\r\n' % (''.join(' %d' % u for u in hits), tag))
            elif verb == 'UID FETCH':
                if not selected:
                    self.send('%s BAD select first\r\n' % tag)
                    continue
                uid_text, _, items = args.partition(' ')
                session.setdefault('fetch_items', []).append(items)
                uid = int(uid_text)
                body = server.messages.get(uid)
                if body is not None:
                    seq = sorted(server.messages).index(uid) + 1
                    self.send(
                        ('* %d FETCH (UID %d %s {%d}\r\n' % (seq, uid, 'BODY[]', len(body))).encode('ascii')
                        + body
                        + b')\r\n'
                    )
                self.send('%s OK done\r\n' % tag)
            elif verb == 'APPEND':
                match = re.fullmatch(
                    r'("(?:[^"\\]|\\.)*"|\S+)(?: \(([^)]*)\))?(?: "[^"]*")? \{(\d+)\+?\}', args
                )
                if not match:
                    self.send('%s BAD unsupported append\r\n' % tag)
                    continue
                size = int(match.group(3))
                self.send('+ ready for literal\r\n')
                body = self.rfile.read(size)
                self.rfile.readline()  # the CRLF that ends the command line after the literal
                if not authed:
                    self.send('%s BAD log in first\r\n' % tag)
                    continue
                name = self.parse_quoted(match.group(1))[0]
                if name not in server.folders:
                    self.send('%s NO [TRYCREATE] no such mailbox %s\r\n' % (tag, name))
                    continue
                flags = (match.group(2) or '').split()
                server.appended.setdefault(name, []).append((flags, body))
                self.send('%s OK [APPENDUID 7 1] append completed\r\n' % tag)
            elif verb == 'STARTTLS':
                self.send('%s NO starttls not available\r\n' % tag)
            elif verb == 'LOGOUT':
                self.send('* BYE bye\r\n%s OK logout\r\n' % tag)
                return
            else:
                self.send('%s BAD unsupported %s\r\n' % (tag, verb))

    @staticmethod
    def parse_quoted(text):
        return [
            re.sub(r'\\(.)', r'\1', token[1:-1]) if token.startswith('"') else token
            for token in re.findall(r'"(?:[^"\\]|\\.)*"|\S+', text)
        ]


class FakeImapServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, messages=None, credentials=('scout', 'secret'), uidvalidity=7,
                 mailbox='INBOX', echo_password=False, folders=('Sent',)):
        super().__init__(('127.0.0.1', 0), _Handler)
        self.messages = dict(messages or {})  # uid -> raw bytes
        self.credentials = credentials
        self.uidvalidity = uidvalidity
        self.mailbox = mailbox
        self.echo_password = echo_password
        self.folders = set(folders)  # mailboxes APPEND may target
        self.appended = {}  # mailbox -> [(flags, bytes)]
        self.sessions = []
        self._thread = threading.Thread(target=self.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)

    @property
    def port(self):
        return self.server_address[1]

    @property
    def commands(self):
        return [verb for session in self.sessions for verb in session['commands']]

    @property
    def lines(self):
        return [line for session in self.sessions for line in session['lines']]

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc_info):
        self.shutdown()
        self.server_close()
        self._thread.join(5)
