// The `posts` vocabulary (schema.sql). No imports and no database, so `soc post` and the importer
// share ONE list. It is posts' own and is deliberately not drafts' or templates' kind set.
export const POST_KINDS = ['post', 'comment', 'repost'];
