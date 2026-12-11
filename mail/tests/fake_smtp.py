"""An in-process fake SMTP server on 127.0.0.1 for the transport tests (socketserver only)."""

import base64
import socketserver
import threading


class _Handler(socketserver.StreamRequestHandler):
    def reply(self, line):
        self.wfile.write(line.encode('ascii') + b'\r\n')
        self.wfile.flush()

    def handle(self):
        server = self.server
        session = {'commands': [], 'messages': [], 'rcpt': [], 'refused': [], 'sender': None, 'mail_lines': []}
        server.sessions.append(session)
        authed = not server.credentials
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
                if server.credentials:
                    self.wfile.write(b'250-AUTH PLAIN\r\n')
                if server.eightbitmime:
                    self.wfile.write(b'250-8BITMIME\r\n')
                self.reply('250 SIZE 10485760')
            elif verb == 'AUTH':
                _, mechanism, blob = line.split(' ', 2)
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

    def __init__(self, credentials=None, reject=(), eightbitmime=True):
        super().__init__(('127.0.0.1', 0), _Handler)
        self.credentials = credentials
        self.eightbitmime = eightbitmime
        self.reject = set(reject)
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
