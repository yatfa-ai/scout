import contextlib
import io
import json
import os
import socket
import tempfile
import unittest
from unittest import mock

from scout_mail import build_message, render
from scout_mail.__main__ import main


def _no_network(*args, **kwargs):
    raise AssertionError('the dry run opened a socket')


class RenderTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.attachment = os.path.join(self.dir.name, 'report.pdf')
        with open(self.attachment, 'wb') as handle:
            handle.write(b'%PDF-1.4 secret-attachment-bytes')
        self.spec = {
            'from': 'Scout <scout@example.org>',
            'to': ['alice@example.net'],
            'subject': 'Report',
            'body_text': 'See attached.',
            'body_html': '<p>See attached.</p>',
            'attachments': [self.attachment],
        }

    def run_cli(self, argv, stdin=''):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(socket, 'socket', side_effect=_no_network), mock.patch.object(
            socket, 'create_connection', side_effect=_no_network
        ):
            code = main(argv, stdin=io.StringIO(stdin), stdout=out, stderr=err)
        return code, out.getvalue(), err.getvalue()

    def test_render_elides_the_attachment_body_to_size_and_type(self):
        text = render(build_message(self.spec))
        self.assertIn('Content-Disposition: attachment; filename="report.pdf"', text)
        self.assertIn('[%d bytes, application/pdf]' % len(b'%PDF-1.4 secret-attachment-bytes'), text)
        self.assertNotIn('secret-attachment-bytes', text)
        self.assertNotIn('JVBER', text)  # base64 of "%PDF"

    def test_render_does_not_change_the_message_it_was_given(self):
        message = build_message(self.spec)
        before = message.as_bytes()
        render(message)
        self.assertEqual(message.as_bytes(), before)

    def test_cli_prints_a_multipart_message_and_exits_zero_with_sockets_patched_to_raise(self):
        path = os.path.join(self.dir.name, 'spec.json')
        with open(path, 'w', encoding='utf-8') as handle:
            json.dump(self.spec, handle)
        code, out, err = self.run_cli(['render', path])
        self.assertEqual((code, err), (0, ''))
        self.assertIn('Content-Type: multipart/mixed;', out)
        self.assertIn('Content-Type: multipart/alternative;', out)
        self.assertIn('To: alice@example.net', out)
        self.assertNotIn('\r', out)

    def test_cli_reads_the_spec_from_stdin_with_a_dash(self):
        code, out, _ = self.run_cli(['render', '-'], stdin=json.dumps(self.spec))
        self.assertEqual(code, 0)
        self.assertIn('Subject: Report', out)

    def test_cli_reports_a_refused_spec_on_stderr_with_exit_one(self):
        bad = dict(self.spec, subject='x\ny')
        code, out, err = self.run_cli(['render', '-'], stdin=json.dumps(bad))
        self.assertEqual((code, out), (1, ''))
        self.assertIn('refused', err)

    def test_cli_reports_bad_json_and_a_missing_file(self):
        self.assertEqual(self.run_cli(['render', '-'], stdin='{nope')[0], 1)
        self.assertEqual(self.run_cli(['render', os.path.join(self.dir.name, 'absent.json')])[0], 1)

    def test_cli_usage_error_exits_two_and_offers_no_send_command(self):
        for argv in ([], ['render'], ['send', 'spec.json'], ['render', 'a', 'b']):
            with self.subTest(argv=argv):
                code, out, err = self.run_cli(argv)
                self.assertEqual((code, out), (2, ''))
                self.assertIn('usage:', err)

    def test_the_sample_spec_renders_from_the_repo_root(self):
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        with contextlib.ExitStack() as stack:
            previous = os.getcwd()
            os.chdir(root)
            stack.callback(os.chdir, previous)
            code, out, err = self.run_cli(['render', 'mail/examples/sample.json'])
        self.assertEqual((code, err), (0, ''))
        self.assertIn('[37 bytes, text/plain]', out)

    def test_the_command_the_readme_shows_runs_as_written(self):
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'README.md')
        with open(path, encoding='utf-8') as handle:
            readme = handle.read()
        self.assertIn('PYTHONPATH=mail python3 -m scout_mail render mail/examples/sample.json', readme)
        self.assertNotIn('cd mail &&', readme)


if __name__ == '__main__':
    unittest.main()
