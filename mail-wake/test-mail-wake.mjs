import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { test } from 'node:test';

const require = createRequire(import.meta.url);
const wake = require('./mail-wake.cjs');

test('shouldWakeEvent wakes on ack_required, urgent, or wake tags, and ignores passive/self/Re:', () => {
  assert.equal(wake.shouldWakeEvent({ from: 'BlueLake', subject: 'normal sync', ack_required: false }, 'RedHarbor'), false);
  assert.equal(wake.shouldWakeEvent({ from: 'RedHarbor', subject: '[WAKE] self', ack_required: true }, 'RedHarbor'), false);
  assert.equal(wake.shouldWakeEvent({ from: 'BlueLake', subject: 'Re: [WAKE] old thread', ack_required: false }, 'RedHarbor'), false);
  assert.equal(wake.shouldWakeEvent({ from: 'BlueLake', subject: '[REVIEW] check patch', ack_required: false }, 'RedHarbor'), true);
  assert.equal(wake.shouldWakeEvent({ from: 'BlueLake', subject: 'handoff', ack_required: true }, 'RedHarbor'), true);
  assert.equal(wake.shouldWakeEvent({ from: 'BlueLake', subject: 'handoff', importance: 'urgent' }, 'RedHarbor'), true);
});

test('extractExplicitSession and extractOpenCodeSessionId parse tags and JSONL output', () => {
  assert.equal(
    wake.extractExplicitSession([{ subject: '[WAKE] [session:ses_abc123] please review' }]),
    'ses_abc123'
  );
  const sampleOut = 'non-json line\n{"type":"step","part":{"sessionID":"ses_999"}}\n';
  assert.equal(wake.extractOpenCodeSessionId(sampleOut), 'ses_999');
});
