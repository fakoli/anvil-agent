// Pure configuration validation and normalization for Anvil Agent.
// Matches the Anvil Scribe desktop security invariants: https:// for remote hosts,
// http:// strictly for loopback, no embedded credentials, query strings, or fragments.

export const CONFIG_STORAGE_KEY = 'anvil-agent.config.v1';
export const KEYS_STORAGE_KEY = 'anvil-agent.keys.v1';
export const MAX_URL_LENGTH = 2048;
export const MAX_API_KEY_LENGTH = 4096;

const LOOPBACK_HOSTS = new Set(['127.0.0.1', '[::1]', '::1']);
const VISIBLE_ASCII_TOKEN_RE = /^[\x21-\x7e]+$/;

export function validateServerUrl(raw, { required = true, label = 'Server URL' } = {}) {
  const trimmed = String(raw ?? '').trim();
  if (!trimmed) {
    if (!required) return { ok: true, url: '' };
    return { ok: false, error: `Enter an https:// or loopback http://127.0.0.1 ${label}.` };
  }
  if (trimmed.length > MAX_URL_LENGTH) {
    return { ok: false, error: `${label} is too long (maximum ${MAX_URL_LENGTH} characters).` };
  }
  let parsed;
  try {
    parsed = new URL(trimmed);
  } catch {
    return { ok: false, error: `${label} must be a valid https:// or http://127.0.0.1 URL.` };
  }
  if (parsed.username || parsed.password) {
    return { ok: false, error: `${label} must not include embedded credentials.` };
  }
  if (parsed.search || parsed.hash) {
    return { ok: false, error: `${label} must not include query strings or fragments.` };
  }
  if (!parsed.hostname) {
    return { ok: false, error: `${label} must include a hostname.` };
  }
  if (parsed.protocol === 'https:') {
    // Allowed for any valid remote or local host.
  } else if (parsed.protocol === 'http:') {
    if (!LOOPBACK_HOSTS.has(parsed.hostname.toLowerCase())) {
      return { ok: false, error: `${label} must use https:// (plaintext http:// is allowed only for 127.0.0.1 or [::1]).` };
    }
  } else {
    return { ok: false, error: `${label} must use https:// or loopback http://.` };
  }
  const pathname = parsed.pathname.replace(/\/+$/, '');
  return { ok: true, url: `${parsed.origin}${pathname}` };
}

export function validateApiKey(raw, { label = 'API key' } = {}) {
  const trimmed = String(raw ?? '').trim();
  if (!trimmed) return { ok: true, key: '' };
  if (trimmed.length > MAX_API_KEY_LENGTH) {
    return { ok: false, error: `${label} is too long (maximum ${MAX_API_KEY_LENGTH} characters).` };
  }
  if (!VISIBLE_ASCII_TOKEN_RE.test(trimmed)) {
    return { ok: false, error: `${label} must contain only visible ASCII characters with no spaces or line breaks.` };
  }
  return { ok: true, key: trimmed };
}

export function urlOrigin(url) {
  if (!url) return '';
  try {
    return new URL(url).origin;
  } catch {
    return '';
  }
}

export function formatHostLabel(url) {
  if (!url) return '';
  try {
    const parsed = new URL(url);
    return parsed.host || url;
  } catch {
    return url;
  }
}

export function buildAuthHeaders(apiKey, extra = {}) {
  const headers = { ...extra };
  const res = validateApiKey(apiKey);
  if (!res.ok) throw new Error(res.error);
  if (res.key) headers.Authorization = `Bearer ${res.key}`;
  return headers;
}

export function normalizeConfig(raw) {
  const src = raw && typeof raw === 'object' ? raw : {};
  const agentRes = validateServerUrl(src.agentUrl, { required: false, label: 'Agent server URL' });
  const voiceRes = validateServerUrl(src.voiceUrl, { required: false, label: 'Voice server URL' });
  return {
    agentUrl: agentRes.ok ? agentRes.url : '',
    voiceUrl: voiceRes.ok ? voiceRes.url : '',
    defaultAgent: typeof src.defaultAgent === 'string' ? src.defaultAgent.trim().slice(0, 128) : '',
    rememberKeys: src.rememberKeys === true,
  };
}

export function effectiveVoiceUrl(config) {
  return config?.voiceUrl || config?.agentUrl || '';
}

export function effectiveVoiceKey(config, secrets) {
  const voiceUrl = config?.voiceUrl || '';
  if (!voiceUrl) return secrets?.agentKey || '';
  if (config?.agentUrl && urlOrigin(voiceUrl) === urlOrigin(config.agentUrl)) {
    return secrets?.voiceKey || secrets?.agentKey || '';
  }
  return secrets?.voiceKey || '';
}
