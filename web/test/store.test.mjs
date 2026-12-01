// The one storage rule that broke in review: random-suffixed blob names
// ("briefs/2026-07-29-abc.html") are only found by extension-free prefixes.

import { test } from 'node:test';
import assert from 'node:assert/strict';

import { blobPrefix } from '../api/_store.mjs';

test('blobPrefix strips the extension so list() matches suffixed names', () => {
  assert.equal(blobPrefix('briefs/2026-07-29.html'), 'briefs/2026-07-29');
  assert.equal(blobPrefix('state/subscribers.json'), 'state/subscribers');
  assert.equal(blobPrefix('state/ratelimit.json'), 'state/ratelimit');
  // A stored name like briefs/2026-07-29-k3j2.html must startWith the prefix.
  assert.ok('briefs/2026-07-29-k3j2.html'.startsWith(blobPrefix('briefs/2026-07-29.html')));
  assert.ok(!'briefs/2026-07-29-k3j2.html'.startsWith('briefs/2026-07-29.html'));
});
