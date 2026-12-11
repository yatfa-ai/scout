# scout_mail

Slice 1 of the email channel. Python standard library only (smtplib, email, mimetypes,
socketserver for the tests); needs Python 3.10 or newer. The Django app in `web-django/` never
imports it, and nothing here touches the database.

## Dry run (never sends)

```sh
PYTHONPATH=mail python3 -m scout_mail render mail/examples/sample.json     # or "-" for stdin
```

Run it from the repository root: attachment paths in a spec are relative to the current
directory, and the sample spec's are written for the repository root. The dry run prints the RFC
5322 text with each attachment body elided to `[N bytes, type]` and opens no socket.

## Spec

`from`, `to` (one address or a list), `subject`, `body_text` are required. Optional: `body_html`
(an HTML alternative), `signature_text` (appended after a `-- ` line), `signature_html` (needs
`signature_text` and `body_html`; without it the text signature is carried into the HTML part),
`attachments` (file paths), `reply_to`, `in_reply_to`, `references` (headers only). Unknown keys,
CR or LF in any header value, addresses without a domain or with non-ASCII characters in the
address itself, an empty recipient list and a missing attachment are refused.

## Transport

`scout_mail.load_config(environ)` reads `SCOUT_SMTP_HOST`, `SCOUT_SMTP_PORT`,
`SCOUT_SMTP_SECURITY` (`starttls` default, `ssl`, `none`), `SCOUT_SMTP_USER` and
`SCOUT_SMTP_PASSWORD` from the environment and from an optional git-ignored env file
(`SCOUT_ENV_FILE`, default `./.env`); the environment wins. `none` is refused unless the host is
loopback. `scout_mail.deliver(message, config)` sends `message.as_bytes()` and returns the
mapping of refused recipients. It is a library function only: there is deliberately no command
that sends, because sending must go through approved text and policy checks that do not exist yet.
The password never appears in an exception message. Messages are built on a 7-bit policy, so a
non-ASCII body is transfer-encoded and goes out valid on a server that does not advertise
`8BITMIME`.

## Tests

```sh
python3 -m unittest discover -s mail/tests -t mail     # from the repository root
```
