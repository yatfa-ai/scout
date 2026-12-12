import html
import unittest

from scout_mail import MessageError, TemplateError, build_message, fill, fill_spec, placeholder_problem


def template(**extra):
    value = {
        'from': 'Scout <scout@example.org>',
        'to': 'x@example.test',
        'subject': 'About {{topic}}',
        'body_text': 'Hi {{first_name}}.',
    }
    value.update(extra)
    return value


class PlaceholderProblemTest(unittest.TestCase):
    def test_well_formed_and_placeholder_free_text_has_no_problem(self):
        for text in ('', 'Plain', 'Hi {{first_name}}, {{a1_b}} {{first_name}}', 'a { b } c', '{x} and {y}'):
            self.assertIsNone(placeholder_problem(text), text)

    def test_the_first_offending_token_is_named_as_written(self):
        cases = [
            ('Hi {{first_name, welcome', '{{first_name,'),
            ('Hi first_name}} welcome', 'first_name}}'),
            ('Hi {{Name}}', '{{Name}}'),
            ('Hi {{ name }}', '{{ name }}'),
            ('Hi {{}} there', '{{}}'),
            ('Hi {{1st}}', '{{1st}}'),
            ('Hi {{first-name}}', '{{first-name}}'),
            ('Hi {{{name}}}', '{{{name}}}'),
            ('{{ok}} and {{bad name}}', '{{bad name}}'),
        ]
        for text, token in cases:
            self.assertEqual(placeholder_problem(text), token, text)


class FillTest(unittest.TestCase):
    def test_fills_every_placeholder_and_repeats(self):
        self.assertEqual(fill('{{n}}, {{n}}! {{m}}', {'n': 'Ann', 'm': 'ok'}), 'Ann, Ann! ok')

    def test_is_one_pass_a_value_with_a_placeholder_is_inserted_literally(self):
        self.assertEqual(fill('A {{a}} B {{b}}', {'a': '{{b}}', 'b': 'x{{a}}'}), 'A {{b}} B x{{a}}')

    def test_missing_names_are_listed_once_each_in_order_of_appearance(self):
        with self.assertRaises(TemplateError) as caught:
            fill('{{c}} {{a}} {{c}} {{b}} {{a}}', {'b': 'SECRET-B'})
        self.assertEqual(str(caught.exception), 'missing field(s): c, a')
        self.assertNotIn('SECRET-B', str(caught.exception))

    def test_a_template_error_is_a_value_error(self):
        self.assertTrue(issubclass(TemplateError, ValueError))

    def test_malformed_tokens_are_refused_naming_the_token(self):
        for text, token in [
            ('Hi {{Name}}', '{{Name}}'),
            ('Hi {{ name }}', '{{ name }}'),
            ('Hi {{a-b}}', '{{a-b}}'),
            ('Hi {{{x}}}', '{{{x}}}'),
            ('Hi {{name', '{{name'),
        ]:
            with self.assertRaises(TemplateError) as caught:
                fill(text, {'name': 'v', 'x': 'v'})
            self.assertIn(token, str(caught.exception))

    def test_a_malformed_token_wins_over_a_missing_field(self):
        with self.assertRaises(TemplateError) as caught:
            fill('{{gone}} {{Bad}}', {})
        self.assertIn('{{Bad}}', str(caught.exception))

    def test_lone_single_braces_are_plain_text(self):
        self.assertEqual(fill('{ {{a}} } {', {'a': '1'}), '{ 1 } {')

    def test_an_empty_string_is_a_value(self):
        self.assertEqual(fill('[{{a}}]', {'a': ''}), '[]')

    def test_non_string_values_are_refused_naming_the_field_not_the_value(self):
        for value in (3, True, None, ['x'], {'k': 'v'}):
            with self.assertRaises(TemplateError) as caught:
                fill('{{a}}', {'a': value})
            self.assertEqual(str(caught.exception), 'field value(s) must be strings: a')

    def test_an_unused_non_string_field_is_not_looked_at(self):
        self.assertEqual(fill('{{a}}', {'a': 'x', 'unused': 3}), 'x')

    def test_only_own_keys_count(self):
        with self.assertRaises(TemplateError):
            fill('{{constructor}}', {})
        with self.assertRaises(TemplateError):
            fill('{{keys}}', {})

    def test_escape_applies_to_values_not_to_the_template_text(self):
        self.assertEqual(fill('<b>{{a}}</b>', {'a': '<i>&'}, escape=html.escape), '<b>&lt;i&gt;&amp;</b>')

    def test_a_non_string_text_or_non_dict_fields_are_refused(self):
        with self.assertRaises(TemplateError):
            fill(3, {})
        with self.assertRaises(TemplateError):
            fill('x', [])

    def test_non_ascii_values_round_trip(self):
        self.assertEqual(fill('Hej {{n}}', {'n': 'Åsa Ünal 日本'}), 'Hej Åsa Ünal 日本')


class FillSpecTest(unittest.TestCase):
    def test_fills_the_five_keys_and_leaves_the_template_unchanged(self):
        t = template(
            body_html='<p>{{first_name}} on {{topic}}</p>',
            signature_text='{{first_name}} sig',
            signature_html='<i>{{topic}}</i>',
        )
        before = dict(t)
        spec = fill_spec(t, {'first_name': 'Ann', 'topic': 'approvals'})
        self.assertEqual(t, before)
        self.assertEqual(spec['subject'], 'About approvals')
        self.assertEqual(spec['body_text'], 'Hi Ann.')
        self.assertEqual(spec['body_html'], '<p>Ann on approvals</p>')
        self.assertEqual(spec['signature_text'], 'Ann sig')
        self.assertEqual(spec['signature_html'], '<i>approvals</i>')

    def test_html_parts_get_escaped_values_and_text_parts_get_raw_ones(self):
        t = template(body_html='<p>{{first_name}}</p>', signature_text='s', signature_html='<i>{{topic}}</i>')
        spec = fill_spec(t, {'first_name': 'A<b>&"', 'topic': "<x>'"})
        self.assertEqual(spec['body_text'], 'Hi A<b>&".')
        self.assertEqual(spec['body_html'], '<p>%s</p>' % html.escape('A<b>&"'))
        self.assertEqual(spec['signature_html'], '<i>%s</i>' % html.escape("<x>'"))

    def test_a_non_ascii_value_round_trips_through_build_message(self):
        spec = fill_spec(template(), {'first_name': 'Åsa 日本', 'topic': 'tåg'})
        message = build_message(spec)
        self.assertEqual(message['Subject'], 'About tåg')
        self.assertIn('Hi Åsa 日本.', message.get_body(('plain',)).get_content())

    def test_the_other_keys_are_copied_as_written(self):
        t = template(reply_to='r@example.test', in_reply_to='<a@example.test>', references='<a@example.test>',
                     attachments=['mail/examples/notes.txt'])
        spec = fill_spec(t, {'first_name': 'A', 'topic': 'b'})
        for key in ('from', 'to', 'reply_to', 'in_reply_to', 'references', 'attachments'):
            self.assertEqual(spec[key], t[key])

    def test_a_placeholder_in_a_copied_key_is_refused_as_malformed(self):
        for key, value in [
            ('from', '{{first_name}} <scout@example.org>'),
            ('to', ['{{first_name}}@example.test']),
            ('reply_to', 'a@{{topic}}.test'),
            ('attachments', ['{{topic}}.txt']),
            ('in_reply_to', '<{{x}}@example.test>'),
            ('references', '}}'),
        ]:
            with self.assertRaises(TemplateError) as caught:
                fill_spec(template(**{key: value}), {'first_name': 'A', 'topic': 'b', 'x': 'c'})
            self.assertIn('malformed', str(caught.exception), key)
            self.assertIn(key, str(caught.exception))

    def test_unknown_keys_are_left_for_build_message_to_refuse(self):
        spec = fill_spec(template(cc='y@example.test'), {'first_name': 'A', 'topic': 'b'})
        with self.assertRaises(MessageError):
            build_message(spec)

    def test_a_newline_landing_in_the_subject_is_refused_by_build_message(self):
        spec = fill_spec(template(), {'first_name': 'A', 'topic': 'x\nBcc: evil@example.test'})
        with self.assertRaises(MessageError):
            build_message(spec)

    def test_missing_names_across_keys_are_listed_once_in_key_order(self):
        t = template(subject='{{b}}', body_text='{{a}} {{b}}', body_html='{{c}}')
        with self.assertRaises(TemplateError) as caught:
            fill_spec(t, {})
        self.assertEqual(str(caught.exception), 'missing field(s): b, a, c')

    def test_a_non_dict_template_or_fields_is_refused(self):
        with self.assertRaises(TemplateError):
            fill_spec('x', {})
        with self.assertRaises(TemplateError):
            fill_spec(template(), None)


if __name__ == '__main__':
    unittest.main()
