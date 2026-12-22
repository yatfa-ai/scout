// Pins lib/free-mail.mjs, the fixed list `soc unrecorded` uses to decide whether a recipient's domain
// names one organisation (match every contact point on it) or a public mailbox provider (match the
// full address only). No database. Changing the list is a deliberate edit of this file too.
import test from 'node:test';
import assert from 'node:assert/strict';
import { FREE_MAIL_DOMAINS, domainOf, isFreeMailDomain } from '../lib/free-mail.mjs';

test('the free-mail list is exactly the pinned set', () => {
  assert.deepEqual([...FREE_MAIL_DOMAINS].sort(), [
    '126.com', '163.com', 'aol.com', 'bk.ru', 'gmail.com', 'gmx.at', 'gmx.ch', 'gmx.com', 'gmx.de', 'gmx.net',
    'googlemail.com', 'hey.com', 'hotmail.com', 'icloud.com', 'inbox.ru', 'list.ru', 'live.com', 'mac.com',
    'mail.com', 'mail.ru', 'me.com', 'msn.com', 'outlook.com', 'pm.me', 'proton.me', 'protonmail.com', 'qq.com',
    'rambler.ru', 't-online.de', 'tuta.io', 'tutanota.com', 'web.de', 'ya.ru', 'yahoo.co.uk', 'yahoo.com',
    'yahoo.de', 'yahoo.fr', 'yandex.com', 'yandex.ru', 'ymail.com', 'zoho.com',
  ].sort());
});

test('the list is lowercase, unique and holds the providers the ticket names', () => {
  assert.equal(new Set(FREE_MAIL_DOMAINS).size, FREE_MAIL_DOMAINS.length);
  for (const d of FREE_MAIL_DOMAINS) assert.equal(d, d.toLowerCase());
  for (const d of ['gmail.com', 'googlemail.com', 'outlook.com', 'hotmail.com', 'live.com', 'yahoo.com', 'icloud.com',
    'me.com', 'proton.me', 'protonmail.com', 'gmx.de', 'gmx.net', 'mail.ru', 'yandex.ru']) {
    assert.ok(isFreeMailDomain(d), d);
  }
});

test('a company domain, a subdomain of a free provider and a look-alike are not free mail', () => {
  for (const d of ['corp.example', 'mail.gmail.com', 'notgmail.com', 'gmail.com.example']) assert.equal(isFreeMailDomain(d), false, d);
  assert.equal(isFreeMailDomain('GMAIL.COM'), true);
});

test('domainOf reads the text after the last @, lowercase, and is null without one', () => {
  assert.equal(domainOf('Ann@Corp.Example'), 'corp.example');
  assert.equal(domainOf(' a@b@c.org '), 'c.org');
  assert.equal(domainOf('no-at-sign'), null);
});
