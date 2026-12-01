import assert from 'node:assert/strict';
import test from 'node:test';

import {
  buildAuthHeaders,
  effectiveVoiceKey,
  effectiveVoiceUrl,
  formatHostLabel,
  normalizeConfig,
  validateApiKey,
  validateServerUrl,
} from '../memomind/config.js';

test('validateServerUrl accepts https and loopback http, stripping trailing slashes', () => {
  assert.deepEqual(validateServerUrl('https://agent.example.test:8455///'), {
    ok: true,
    url: 'https://agent.example.test:8455',
  });
  assert.deepEqual(validateServerUrl('http://127.0.0.1:8792/'), {
    ok: true,
    url: 'http://127.0.0.1:8792',
  });
  assert.deepEqual(validateServerUrl('http://[::1]:8792/'), {
    ok: true,
    url: 'http://[::1]:8792',
  });
});

test('validateServerUrl rejects non-loopback http, embedded creds, queries, fragments, and bad schemes', () => {
  for (const bad of [
    'http://agent.example.test:8792',
    'https://user:pass@agent.example.test',
    'https://agent.example.test?token=1',
    'https://agent.example.test#frag',
    'javascript:alert(1)',
    'ftp://agent.example.test',
  ]) {
    assert.equal(validateServerUrl(bad).ok, false, `expected reject for ${bad}`);
  }
});

test('validateApiKey rejects spaces, control chars, non-ASCII, and oversized tokens', () => {
  assert.deepEqual(validateApiKey('  valid_token-123.xyz  '), { ok: true, key: 'valid_token-123.xyz' });
  assert.equal(validateApiKey('has space').ok, false);
  assert.equal(validateApiKey('line\nbreak').ok, false);
  assert.equal(validateApiKey('non-ascii-\u00e9').ok, false);
  assert.equal(validateApiKey('a'.repeat(5000)).ok, false);
});

test('effectiveVoiceUrl and effectiveVoiceKey isolate cross-origin voice servers', () => {
  const sameHost = normalizeConfig({ agentUrl: 'https://agent.example.test:8455', voiceUrl: '' });
  assert.equal(effectiveVoiceUrl(sameHost), 'https://agent.example.test:8455');
  assert.equal(effectiveVoiceKey(sameHost, { agentKey: 'ak', voiceKey: '' }), 'ak');

  const diffHost = normalizeConfig({
    agentUrl: 'https://agent.example.test:8455',
    voiceUrl: 'https://scribe.example.test:8454',
  });
  assert.equal(effectiveVoiceUrl(diffHost), 'https://scribe.example.test:8454');
  // Must NEVER leak agentKey to a different voice origin
  assert.equal(effectiveVoiceKey(diffHost, { agentKey: 'ak', voiceKey: '' }), '');
  assert.equal(effectiveVoiceKey(diffHost, { agentKey: 'ak', voiceKey: 'vk' }), 'vk');
  assert.equal(formatHostLabel(diffHost.agentUrl), 'agent.example.test:8455');
  assert.deepEqual(buildAuthHeaders('tok'), { Authorization: 'Bearer tok' });
});
