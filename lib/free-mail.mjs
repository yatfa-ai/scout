// The domains whose mailboxes belong to many unrelated people: a message to someone@gmail.com says
// nothing about who else at gmail.com Scout knows. `soc unrecorded` matches a recipient on one of
// these domains by the FULL address only; any other domain is treated as an organisation, and a
// recipient there is matched to the people who have ANY contact point on that domain (a colleague at
// the same company is a candidate, never a certainty: the owner confirms).
//
// A fixed list, deliberately: it is a judgement about the world, not data the database can derive. A
// domain missing here is matched as an organisation, which only ever widens the candidates the owner
// is asked to confirm, never files anything. test/free-mail.test.mjs pins the list.
export const FREE_MAIL_DOMAINS = Object.freeze([
  'gmail.com', 'googlemail.com',
  'outlook.com', 'hotmail.com', 'live.com', 'msn.com',
  'yahoo.com', 'yahoo.co.uk', 'yahoo.de', 'yahoo.fr', 'ymail.com',
  'icloud.com', 'me.com', 'mac.com',
  'proton.me', 'protonmail.com', 'pm.me',
  'gmx.com', 'gmx.de', 'gmx.net', 'gmx.at', 'gmx.ch',
  'web.de', 't-online.de',
  'mail.ru', 'bk.ru', 'inbox.ru', 'list.ru', 'yandex.ru', 'yandex.com', 'ya.ru', 'rambler.ru',
  'aol.com', 'mail.com', 'zoho.com', 'hey.com', 'tutanota.com', 'tuta.io',
  'qq.com', '163.com', '126.com',
]);

const FREE = new Set(FREE_MAIL_DOMAINS);

// The domain of an address (the text after its last @), lowercase; null when there is none.
export function domainOf(address) {
  const m = /@([^@\s]+)\s*$/.exec(String(address).trim().toLowerCase());
  return m ? m[1] : null;
}

export const isFreeMailDomain = domain => FREE.has(String(domain).toLowerCase());
