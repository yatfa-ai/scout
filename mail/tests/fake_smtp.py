"""An in-process fake SMTP server on 127.0.0.1 for the transport tests (socketserver only).

EHLO advertises `AUTH XOAUTH2` when `token` is set (else `AUTH PLAIN` when credentials are) and
the AUTH handler answers XOAUTH2 in the one-line form smtplib sends -- the base64 XOAUTH2 SASL
string on the AUTH line itself -- or, on a mismatch, the provider failure flow: a base64 error
continuation, one more client line (whatever smtplib sends for it -- the fake does not validate
it), then 535, echoing the client's answer back in the refusal when `echo_token` is set. Token
mode expects the SASL user in `credentials[0]` (the password slot is unused there). `token` may also be
a list, tuple or set of tokens, any of which authenticates (a pass that fetches a fresh token per chunk);
each session's `auth_answers` lists the base64 AUTH answers the client sent.
"""

import base64
import socketserver
import threading


class _Handler(socketserver.StreamRequestHandler):
    def reply(self, line):
        self.wfile.write(line.encode('ascii') + b'\r\n')
        self.wfile.flush()

    def handle(self):
        server = self.server
        session = {'commands': [], 'messages': [], 'rcpt': [], 'refused': [], 'sender': None, 'mail_lines': [],
                   'auth_answers': []}
        server.sessions.append(session)
        authed = not server.credentials and server.token is None
        self.reply('220 fake.local ESMTP')
        while True:
            raw = self.rfile.readline()
            if not raw:
                return
            line = raw.rstrip(b'\r\n').decode('latin-1')
            verb = line.split(' ', 1)[0].upper()
            session['commands'].append(verb if verb != 'AUTH' else 'AUTH ' + line.split(' ')[1].upper())
            if verb == 'EHLO':
                self.wfile.write(b'250-fake.local\r\n')
                if server.token is not None:
                    self.wfile.write(b'250-AUTH XOAUTH2\r\n')
                elif server.credentials:
                    self.wfile.write(b'250-AUTH PLAIN\r\n')
                if server.eightbitmime:
                    self.wfile.write(b'250-8BITMIME\r\n')
                self.reply('250 SIZE 10485760')
            elif verb == 'AUTH':
                fields = line.split(' ', 2)
                mechanism = fields[1].upper() if len(fields) > 1 else ''
                if mechanism == 'XOAUTH2':
                    if server.token is None:
                        self.reply('504 5.5.4 mechanism not supported')
                        continue
                    tokens = [server.token] if isinstance(server.token, str) else list(server.token)
                    expected = [
                        base64.b64encode(
                            b'user=%s\x01auth=Bearer %s\x01\x01'
                            % (server.credentials[0].encode('utf-8'), token.encode('utf-8'))
                        ).decode('ascii')
                        for token in tokens
                    ]
                    answer = fields[2] if len(fields) > 2 else ''
                    session['auth_answers'].append(answer)
                    if answer in expected:
                        authed = True
                        self.reply('235 2.7.0 ok')
                    else:
                        # The provider XOAUTH2 failure flow: a base64 error continuation, one more
                        # client line (whatever smtplib sends for it -- the fake does not validate
                        # it), then the refusal. echo_token repeats the client's answer back in the
                        # refusal, the hostile-server analogue of the PLAIN echo below.
                        self.reply(
                            '334 %s' % base64.b64encode(b'{"status":"400","schemes":"Bearer"}').decode('ascii')
                        )
                        continuation = self.rfile.readline().rstrip(b'\r\n').decode('latin-1')
                        echo = ' rejected %s' % continuation if server.echo_token else ''
                        self.reply('535 5.7.8 authentication failed%s' % echo)
                else:
                    _, mechanism, blob = fields
                    parts = base64.b64decode(blob).split(b'\0')
                    if mechanism.upper() == 'PLAIN' and (parts[1].decode(), parts[2].decode()) == server.credentials:
                        authed = True
                        self.reply('235 2.7.0 ok')
                    else:
                        # A hostile server: echo the secret it was given back in the refusal.
                        self.reply('535 5.7.8 rejected %s' % parts[2].decode())
            elif verb == 'MAIL':
                if not authed:
                    self.reply('530 5.7.0 authentication required')
                    continue
                session['mail_lines'].append(line)
                session['sender'] = line.split(':', 1)[1].strip().split('>')[0].strip('<')
                self.reply('250 ok')
            elif verb == 'RCPT':
                recipient = line.split(':', 1)[1].strip().strip('<>')
                if recipient in server.reject:
                    session['refused'].append(recipient)
                    self.reply('550 5.1.1 no such user')
                else:
                    session['rcpt'].append(recipient)
                    self.reply('250 ok')
            elif verb == 'DATA':
                self.reply('354 go ahead')
                chunks = []
                while True:
                    row = self.rfile.readline()
                    if row == b'.\r\n' or not row:
                        break
                    chunks.append(row[1:] if row.startswith(b'..') else row)
                session['messages'].append(b''.join(chunks))
                self.reply('250 queued')
            elif verb == 'QUIT':
                self.reply('221 bye')
                return
            else:
                self.reply('250 ok')


class FakeSmtpServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, credentials=None, reject=(), eightbitmime=True, token=None, echo_token=False):
        super().__init__(('127.0.0.1', 0), _Handler)
        self.credentials = credentials
        self.eightbitmime = eightbitmime
        self.reject = set(reject)
        self.token = token  # the XOAUTH2 credential; None means AUTH XOAUTH2 is not advertised
        self.echo_token = echo_token
        self.sessions = []
        self._thread = threading.Thread(target=self.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)

    @property
    def port(self):
        return self.server_address[1]

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc_info):
        self.shutdown()
        self.server_close()
        self._thread.join(5)
