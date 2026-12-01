import { createGMPlugin, opusRecordingToOgg } from './vendor/gm-plugin-web-sdk.esm.js';
import {
  CONFIG_STORAGE_KEY,
  KEYS_STORAGE_KEY,
  buildAuthHeaders,
  effectiveVoiceKey,
  effectiveVoiceUrl,
  formatHostLabel,
  normalizeConfig,
  urlOrigin,
  validateApiKey,
  validateServerUrl,
} from './config.js';

const AGENT_TIMEOUT_MS = 170_000; // relay allows an agent 150 s for a full turn with tools
const UPLOAD_TIMEOUT_MS = 90_000;
const POLL_WAIT_S = 25; // long-poll; the server answers at once when something is waiting
const HUD_CHARS = 220; // roughly what fits the 600x350 card
const TP_PAGE_CHARS = 200;
const CAPTION_EVERY_MS = 1500; // re-transcribe the rolling window every 1.5 s
const CAPTION_WINDOW_FRAMES = 1500; // up to last 30 s of 20 ms Opus frames
const CAPTION_TIMEOUT_MS = 8000;
const CAPTURE_LIMIT_MS = { talk: 60_000, answer: 60_000, memo: 10 * 60_000, captions: 30 * 60_000 };
const REQUEST_TTL_MS = 60_000; // matches the server's control-op expiry
const CURSOR_KEY = 'anvil-agent.cursor';
const AGENT_KEY = 'anvil-agent.agent';
const HUD_MAX_RETRIES = 6;

const gm = createGMPlugin();
const $ = (id) => document.getElementById(id);
const els = {
  viewAgent: $('view-agent'),
  viewSettings: $('view-settings'),
  btnSettings: $('btn-settings'),
  btnSettingsBack: $('btn-settings-back'),
  setupBanner: $('setup-banner'),
  btnOpenSetup: $('btn-open-setup'),
  device: $('st-device'),
  runtime: $('st-runtime'),
  agentState: $('st-agent'),
  agentsCard: $('agents'),
  agentList: $('agent-list'),
  request: $('request'),
  requestFrom: $('request-from'),
  requestText: $('request-text'),
  accept: $('request-accept'),
  decline: $('request-decline'),
  talk: $('talk'),
  status: $('status'),
  live: $('live'),
  stop: $('stop'),
  cancel: $('cancel'),
  form: $('ask'),
  input: $('question'),
  send: $('send'),
  conversation: $('conversation'),
  notifications: $('notifications'),
  foot: $('foot'),
  toast: $('toast'),
  settingsForm: $('settings-form'),
  cfgAgentUrl: $('cfg-agent-url'),
  cfgAgentKey: $('cfg-agent-key'),
  cfgAgentKeyBadge: $('cfg-agent-key-badge'),
  cfgAgentKeyClear: $('cfg-agent-key-clear'),
  cfgDefaultAgent: $('cfg-default-agent'),
  cfgVoiceUrl: $('cfg-voice-url'),
  cfgVoiceKey: $('cfg-voice-key'),
  cfgVoiceKeyBadge: $('cfg-voice-key-badge'),
  cfgVoiceKeyClear: $('cfg-voice-key-clear'),
  cfgRememberKeys: $('cfg-remember-keys'),
  cfgFeedback: $('cfg-feedback'),
  cfgReset: $('cfg-reset'),
  cfgTest: $('cfg-test'),
  cfgSave: $('cfg-save'),
};

let config = normalizeConfig({});
let secrets = { agentKey: '', voiceKey: '' };
let pendingClearAgentKey = false;
let pendingClearVoiceKey = false;
let storageAvailable = false;
let settingsOpen = false;
let userMutatedSettings = false;
let toastTimer = null;

let configGeneration = 0;
let captureToken = 0;
let agents = []; // [{id, label}] the configured gateway reports
let agentId = '';
let hasMic = false;
// activity: null | { kind: 'talk'|'answer'|'memo'|'captions', phase: 'opening'|'listening'|'sending', ... }
let activity = null;
let mic = null; // { session, done, frames, captioned }
let turnAbort = null;
let loadAgentsAbort = null;
let captionAbort = null;
let pending = null; // an agent request that needs the wearer's press (LS, RC, MR, ASK)
let pendingTimer = null;
let tp = null; // teleprompter { pages, index }
let cards = []; // HUD cards, the front one is shown: { kind, text }
let captionTimer = null;
let captionBusy = false;
let captionText = '';
let active = false; // lifecycle is 'running'
let pollGeneration = 0;
let pollAbort = null;
let cursor = 0;
let closed = false;

// Serialized HUD writer state
let pageCreated = false;
let hudRetryTimer = null;
let hudRetryCount = 0;
let hudInFlight = false;
let hudQueuedText = null;

// SDK teardown handles
const sdkUnsubs = [];
let deviceSubId = null;

const head = (text, n) => (text.length > n ? `${text.slice(0, n - 1)}…` : text);
const tail = (text, n) => (text.length > n ? `…${text.slice(-(n - 1))}` : text);
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const agentLabel = () => agents.find((a) => a.id === agentId)?.label || 'Agent';
const isConfigured = () => Boolean(config.agentUrl);

// ---- Safe storage helpers ----

async function storageGet(key) {
  if (!storageAvailable) return null;
  try {
    const res = await gm.storage.get(key);
    return res?.value ?? null;
  } catch {
    return null;
  }
}

async function storageSet(key, value) {
  if (!storageAvailable) return false;
  try {
    await gm.storage.set(key, value);
    return true;
  } catch {
    return false;
  }
}

async function storageRemove(key) {
  if (!storageAvailable) return false;
  try {
    await gm.storage.remove(key);
    return true;
  } catch {
    return false;
  }
}

function toast(message) {
  els.toast.textContent = message;
  els.toast.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { els.toast.hidden = true; }, 1800);
}

// ---- States: glasses link, app runtime and agent task are shown separately ----

function tone(el, text, value) {
  el.textContent = text;
  el.dataset.tone = value;
}
const showDevice = (connected) => tone(els.device, connected === true ? 'Connected' : connected === false ? 'Disconnected' : 'Unknown',
  connected === true ? 'ok' : connected === false ? 'bad' : 'muted');
const showRuntime = (state) => tone(els.runtime, state === 'running' ? 'Running' : state === 'suspended' ? 'Paused' : state,
  state === 'running' ? 'ok' : 'busy');
const showAgent = (text, value) => tone(els.agentState, text, value);
const note = (text) => { els.status.textContent = text; };

function updateFooter() {
  if (!isConfigured()) {
    els.foot.textContent = 'Configure your own server in Settings. Nothing is sent until you connect. Agents cannot start the microphone without your press.';
    return;
  }
  const agentHost = formatHostLabel(config.agentUrl);
  const voiceUrl = effectiveVoiceUrl(config);
  const voiceHost = formatHostLabel(voiceUrl);
  const dest = voiceUrl && voiceUrl !== config.agentUrl
    ? `${agentHost} (voice previews & memos: ${voiceHost})`
    : agentHost;
  els.foot.textContent = `Audio and text go only to ${dest}. Nothing is sent to MemoMind or a third-party cloud. Agents cannot start the microphone without your press.`;
}

// ---- HUD (serialized single text card; a display failure never breaks a turn) ----

function clearHudRetry() {
  clearTimeout(hudRetryTimer);
  hudRetryTimer = null;
}

function hud(text) {
  if (closed) return Promise.resolve();
  hudQueuedText = text;
  if (hudInFlight) return Promise.resolve();
  return drainHudQueue();
}

async function drainHudQueue() {
  hudInFlight = true;
  try {
    while (hudQueuedText !== null && !closed) {
      const nextText = hudQueuedText;
      hudQueuedText = null;
      try {
        if (!pageCreated) {
          await gm.display.createPage();
          if (closed) return;
          pageCreated = true;
        }
        await gm.display.updateText({ id: 1, x: 20, y: 20, width: 560, height: 310, border: 1, radius: 8, text: nextText });
        hudRetryCount = 0;
        clearHudRetry();
      } catch (error) {
        pageCreated = false;
        console.warn('glasses display failed', error);
        if (error?.code === 'CAPABILITY_UNAVAILABLE' && !closed && hudRetryCount < HUD_MAX_RETRIES && !hudRetryTimer) {
          const waitMs = Math.min(4000, 800 * (2 ** hudRetryCount));
          hudRetryCount += 1;
          hudRetryTimer = setTimeout(() => {
            hudRetryTimer = null;
            if (!closed) void renderHud();
          }, waitMs);
        }
        break;
      }
    }
  } finally {
    hudInFlight = false;
  }
}

function requestHudText(p) {
  const from = p.title || 'Your agent';
  const choice = '\nPress to start · double press to decline';
  if (p.op === 'ASK') return `${from} asks:\n${head(p.content, 150)}\nPress to answer · double press to decline`;
  if (p.op === 'LS') return `${from} wants live captions${choice}`;
  return `${from} wants to record ${p.op === 'MR' ? 'meeting minutes' : 'a voice memo'}${p.op === 'RC' && p.mode ? ` (${p.mode})` : ''}${choice}`;
}

// Priority: what you're doing now > a request that needs you > teleprompter > newest card > idle/setup.
// ASCII markers only: the glasses font left '●' blank in Studio.
function renderHud() {
  if (!isConfigured()) return hud('Anvil Agent\nOpen Settings on phone\nto connect your server');
  if (activity) {
    const { kind, phase } = activity;
    if (phase === 'opening') return hud('Starting microphone…');
    if (kind === 'captions') return hud(captionText ? tail(captionText, HUD_CHARS) : 'Captions on\nHold to stop');
    if (phase === 'sending') {
      if (kind === 'talk') return hud(activity.typed ? `You: ${head(activity.typed, 120)}\n\n${agentLabel()} is thinking…`
        : `${agentLabel()} is thinking…\nHold to stop waiting`);
      return hud(kind === 'memo' ? 'Saving memo…' : 'Sending your answer…');
    }
    if (kind === 'talk') {
      return hud(captionText ? `${tail(captionText, HUD_CHARS - 34)}\n\nPress to send · hold to cancel`
        : `Listening for ${agentLabel()}…\nPress to send · hold to cancel`);
    }
    if (kind === 'answer') {
      return hud(captionText ? `${tail(captionText, HUD_CHARS - 35)}\n\nPress to send · hold to decline`
        : `Your answer:\n${head(activity.question, 120)}\nPress to send · hold to decline`);
    }
    return hud(`REC · ${activity.label}\nPress to stop and save · hold to discard`);
  }
  if (pending) return hud(requestHudText(pending));
  if (tp) return hud(`${tp.pages[tp.index]}\n\n${tp.index + 1}/${tp.pages.length} · press: next · hold: close`);
  const [front] = cards;
  if (!front) return hud(agents.length ? `${agentLabel()} ready\nPress to talk` : 'No agent configured');
  const more = cards.length > 1 ? `\n\n+${cards.length - 1} more · double press for next` : '';
  return hud(head(front.text, HUD_CHARS) + more);
}

function addCard(card) {
  const others = cards.filter((c) => c.kind !== 'reply');
  cards = card.kind === 'reply' ? [card, ...others] : [...others, card];
}

// ---- Active work teardown (on Reset or server config change) ----

async function teardownActiveWork() {
  captureToken += 1;
  clearInterval(captionTimer);
  captionTimer = null;
  captionAbort?.abort('reset');
  captionAbort = null;
  captionBusy = false;
  captionText = '';
  clearTimeout(pendingTimer);
  pendingTimer = null;
  pending = null;
  loadAgentsAbort?.abort('reset');
  loadAgentsAbort = null;
  turnAbort?.abort('reset');
  turnAbort = null;
  stopPolling();
  const activeMic = mic;
  mic = null;
  activity = null;
  if (activeMic) {
    await activeMic.session.stop().catch(() => {});
    await activeMic.done.catch(() => {});
  }
}

// ---- Settings view ----

function setFeedback(message, toneValue = '') {
  if (!message) {
    els.cfgFeedback.hidden = true;
    els.cfgFeedback.textContent = '';
    els.cfgFeedback.dataset.tone = '';
    return;
  }
  els.cfgFeedback.textContent = message;
  els.cfgFeedback.dataset.tone = toneValue;
  els.cfgFeedback.hidden = false;
}

function syncKeyBadges() {
  const hasAgentKey = Boolean(secrets.agentKey) && !pendingClearAgentKey;
  const hasVoiceKey = Boolean(secrets.voiceKey) && !pendingClearVoiceKey;
  els.cfgAgentKeyBadge.hidden = !hasAgentKey;
  els.cfgAgentKeyClear.hidden = !hasAgentKey;
  els.cfgAgentKey.placeholder = hasAgentKey ? 'Key configured (enter new value to replace)' : 'Optional Bearer token';
  els.cfgVoiceKeyBadge.hidden = !hasVoiceKey;
  els.cfgVoiceKeyClear.hidden = !hasVoiceKey;
  els.cfgVoiceKey.placeholder = hasVoiceKey ? 'Key configured (enter new value to replace)' : 'Optional Bearer token for voice server';
}

function populateSettingsForm() {
  els.cfgAgentUrl.value = config.agentUrl;
  els.cfgVoiceUrl.value = config.voiceUrl;
  els.cfgDefaultAgent.value = config.defaultAgent;
  els.cfgRememberKeys.checked = config.rememberKeys;
  els.cfgAgentKey.value = '';
  els.cfgVoiceKey.value = '';
  pendingClearAgentKey = false;
  pendingClearVoiceKey = false;
  els.cfgReset.dataset.armed = 'false';
  els.cfgReset.textContent = 'Reset';
  setFeedback('');
  syncKeyBadges();
}

function openSettings(open) {
  settingsOpen = open;
  els.viewAgent.hidden = open;
  els.viewSettings.hidden = !open;
  els.btnSettings.setAttribute('aria-expanded', String(open));
  if (open) {
    populateSettingsForm();
  } else {
    // Never leave unsaved password values sitting in hidden DOM inputs.
    els.cfgAgentKey.value = '';
    els.cfgVoiceKey.value = '';
    pendingClearAgentKey = false;
    pendingClearVoiceKey = false;
  }
}

function readCandidateSettings() {
  const agentRes = validateServerUrl(els.cfgAgentUrl.value, { required: true, label: 'Agent server URL' });
  if (!agentRes.ok) return { ok: false, error: agentRes.error };
  const voiceRes = validateServerUrl(els.cfgVoiceUrl.value, { required: false, label: 'Voice server URL' });
  if (!voiceRes.ok) return { ok: false, error: voiceRes.error };

  const agentKeyRes = validateApiKey(els.cfgAgentKey.value, { label: 'Agent API key' });
  if (!agentKeyRes.ok) return { ok: false, error: agentKeyRes.error };
  const voiceKeyRes = validateApiKey(els.cfgVoiceKey.value, { label: 'Voice API key' });
  if (!voiceKeyRes.ok) return { ok: false, error: voiceKeyRes.error };

  // Never replay an existing secret across a different origin or after clearing voiceUrl.
  const sameAgentOrigin = Boolean(config.agentUrl) && urlOrigin(agentRes.url) === urlOrigin(config.agentUrl);
  const sameVoiceOrigin = Boolean(config.voiceUrl) && Boolean(voiceRes.url) && urlOrigin(voiceRes.url) === urlOrigin(config.voiceUrl);

  const nextSecrets = {
    agentKey: agentKeyRes.key || (pendingClearAgentKey || !sameAgentOrigin ? '' : secrets.agentKey),
    voiceKey: !voiceRes.url ? ''
      : (voiceKeyRes.key || (pendingClearVoiceKey || !sameVoiceOrigin ? '' : secrets.voiceKey)),
  };
  const nextConfig = {
    agentUrl: agentRes.url,
    voiceUrl: voiceRes.url,
    defaultAgent: els.cfgDefaultAgent.value.trim().slice(0, 128),
    rememberKeys: els.cfgRememberKeys.checked,
  };
  return { ok: true, config: nextConfig, secrets: nextSecrets };
}

async function testConnection() {
  const parsed = readCandidateSettings();
  if (!parsed.ok) return setFeedback(parsed.error, 'bad');
  els.cfgTest.disabled = true;
  setFeedback('Testing server connection…');
  const results = [];
  let allOk = true;

  // 1. Probe Agent / Hermes server (/v1/agents)
  const agentCtrl = new AbortController();
  const agentTimer = setTimeout(() => agentCtrl.abort(), 10_000);
  try {
    const resp = await fetch(`${parsed.config.agentUrl}/v1/agents`, {
      credentials: 'omit',
      redirect: 'error',
      headers: buildAuthHeaders(parsed.secrets.agentKey),
      signal: agentCtrl.signal,
    });
    if (!resp.ok) {
      allOk = false;
      results.push(`Agent server answered HTTP ${resp.status}${resp.status === 401 || resp.status === 403 ? ' (check API key or allowed origin)' : ''}.`);
    } else {
      const data = await resp.json().catch(() => null);
      const list = Array.isArray(data?.agents) ? data.agents : null;
      if (!list) {
        allOk = false;
        results.push('Agent server answered 200 but did not return an agents list.');
      } else {
        const names = list.map((a) => a.label || a.id).filter(Boolean).join(', ');
        results.push(list.length ? `Agent server OK (${names}).` : 'Agent server reachable (no agents configured yet).');
      }
    }
  } catch (error) {
    allOk = false;
    results.push(`Agent server unreachable (${error.name === 'AbortError' ? 'timeout' : error.message}).`);
  } finally {
    clearTimeout(agentTimer);
  }

  // 2. Probe separate Voice / STT server if configured
  if (parsed.config.voiceUrl && parsed.config.voiceUrl !== parsed.config.agentUrl) {
    const voiceCtrl = new AbortController();
    const voiceTimer = setTimeout(() => voiceCtrl.abort(), 10_000);
    try {
      const resp = await fetch(`${parsed.config.voiceUrl}/v1/memos/profiles`, {
        credentials: 'omit',
        redirect: 'error',
        headers: buildAuthHeaders(effectiveVoiceKey(parsed.config, parsed.secrets)),
        signal: voiceCtrl.signal,
      });
      if (resp.ok || resp.status === 404) {
        results.push('Voice server reachable.');
      } else {
        allOk = false;
        results.push(`Voice server answered HTTP ${resp.status}.`);
      }
    } catch (error) {
      allOk = false;
      results.push(`Voice server unreachable (${error.name === 'AbortError' ? 'timeout' : error.message}).`);
    } finally {
      clearTimeout(voiceTimer);
    }
  }

  els.cfgTest.disabled = false;
  setFeedback(results.join(' '), allOk ? 'ok' : 'bad');
}

async function saveSettings(event) {
  event.preventDefault();
  const parsed = readCandidateSettings();
  if (!parsed.ok) return setFeedback(parsed.error, 'bad');

  els.cfgSave.disabled = true;
  try {
    userMutatedSettings = true;
    const urlChanged = parsed.config.agentUrl !== config.agentUrl
      || parsed.config.voiceUrl !== config.voiceUrl;
    const keysChanged = parsed.secrets.agentKey !== secrets.agentKey
      || parsed.secrets.voiceKey !== secrets.voiceKey;
    const agentUrlChanged = parsed.config.agentUrl !== config.agentUrl;
    const needsReconnect = urlChanged || keysChanged || !agents.length;

    let gen = configGeneration;
    if (needsReconnect) {
      configGeneration += 1;
      gen = configGeneration;
      await teardownActiveWork();
    }

    config = parsed.config;
    secrets = parsed.secrets;
    pendingClearAgentKey = false;
    pendingClearVoiceKey = false;
    els.cfgAgentKey.value = '';
    els.cfgVoiceKey.value = '';

    const cfgSaved = await storageSet(CONFIG_STORAGE_KEY, config);
    let keyPersistOk = true;
    if (config.rememberKeys && (secrets.agentKey || secrets.voiceKey)) {
      keyPersistOk = await storageSet(KEYS_STORAGE_KEY, secrets);
    } else {
      keyPersistOk = await storageRemove(KEYS_STORAGE_KEY);
    }
    if (closed || gen !== configGeneration) return;

    if (agentUrlChanged) {
      cursor = 0;
      agents = [];
      agentId = config.defaultAgent || '';
      cards = [];
      tp = null;
      els.conversation.replaceChildren();
      els.notifications.replaceChildren();
      els.agentList.replaceChildren();
      els.agentsCard.hidden = true;
      await Promise.all([storageSet(CURSOR_KEY, 0), storageRemove(AGENT_KEY)]);
      if (closed || gen !== configGeneration) return;
    } else if (config.defaultAgent && !activity) {
      if (agents.some((a) => a.id === config.defaultAgent)) agentId = config.defaultAgent;
      else if (!agents.length) agentId = config.defaultAgent;
    }

    updateFooter();
    openSettings(false);
    if (!cfgSaved || !keyPersistOk) {
      toast('Connected (storage unavailable — settings active for this session)');
    } else {
      toast('Settings saved');
    }

    if (needsReconnect) {
      await loadAgents(gen);
      if (closed || gen !== configGeneration) return;
      refresh();
      if (active && isConfigured()) startPolling();
    } else {
      refresh();
    }
  } finally {
    els.cfgSave.disabled = false;
  }
}

async function resetSettings() {
  if (els.cfgReset.dataset.armed !== 'true') {
    els.cfgReset.dataset.armed = 'true';
    els.cfgReset.textContent = 'Confirm reset';
    return;
  }
  userMutatedSettings = true;
  configGeneration += 1;
  await teardownActiveWork();
  config = normalizeConfig({});
  secrets = { agentKey: '', voiceKey: '' };
  agents = [];
  agentId = '';
  cards = [];
  tp = null;
  cursor = 0;
  hudRetryCount = 0;
  clearHudRetry();
  els.conversation.replaceChildren();
  els.notifications.replaceChildren();
  els.agentList.replaceChildren();
  els.agentsCard.hidden = true;
  await Promise.all([
    storageRemove(CONFIG_STORAGE_KEY),
    storageRemove(KEYS_STORAGE_KEY),
    storageRemove(CURSOR_KEY),
    storageRemove(AGENT_KEY),
  ]);
  populateSettingsForm();
  updateFooter();
  showAgent('Setup needed', 'muted');
  note('Configure your server in Settings to connect.');
  refresh();
  toast('Configuration cleared');
}

// ---- Phone UI ----

function updateUi() {
  const configured = isConfigured();
  els.setupBanner.hidden = configured;
  const opening = activity?.phase === 'opening';
  const listening = activity?.phase === 'listening';
  const sending = activity?.phase === 'sending';
  els.talk.dataset.state = listening ? 'recording' : (sending || opening) ? 'uploading' : 'idle';
  els.talk.disabled = closed || !configured || sending || opening || (!hasMic && !listening) || (!agents.length && !pending && !listening);
  els.talk.setAttribute('aria-label', listening ? 'Send' : pending ? 'Accept request' : `Talk to ${agentLabel()}`);
  els.input.disabled = els.send.disabled = closed || !configured || Boolean(activity) || (!agents.length && pending?.op !== 'ASK');
  els.input.placeholder = !configured ? 'Configure a server in Settings'
    : pending?.op === 'ASK' ? 'Type your answer' : `Message ${agentLabel()}`;

  const stopLabel = listening ? { talk: 'Send', answer: 'Send answer', memo: 'Stop and save', captions: 'Stop captions' }[activity.kind]
    : !activity && tp ? 'Close teleprompter' : '';
  els.stop.hidden = !stopLabel;
  els.stop.textContent = stopLabel;
  const cancelLabel = (listening || opening) && activity.kind !== 'captions' ? (activity.kind === 'answer' ? 'Decline' : 'Cancel')
    : sending && activity.kind === 'talk' ? 'Stop waiting' : '';
  els.cancel.hidden = !cancelLabel;
  els.cancel.textContent = cancelLabel;

  const liveListening = listening && (activity.kind === 'captions' || activity.kind === 'talk' || activity.kind === 'answer');
  const liveText = liveListening ? (captionText || 'Listening…')
    : !activity && tp ? `${tp.pages[tp.index]} (${tp.index + 1}/${tp.pages.length})` : '';
  els.live.hidden = !liveText;
  els.live.textContent = liveText;

  els.request.hidden = !pending;
  if (pending) {
    els.requestFrom.textContent = `${pending.title || 'Your agent'} ${pending.op === 'ASK' ? 'asks' : 'requests'}`;
    els.requestText.textContent = pending.op === 'ASK' ? pending.content
      : pending.op === 'LS' ? 'Live captions on the glasses (nothing is saved).'
        : `Record ${pending.op === 'MR' ? 'meeting minutes' : 'a voice memo'}${pending.op === 'RC' && pending.mode ? ` (${pending.mode})` : ''}, saved on your server.`;
    els.accept.textContent = pending.op === 'ASK' ? 'Answer by voice' : 'Start';
    els.accept.disabled = !hasMic || Boolean(activity);
  }
}

function addLine(who, text, kind) {
  const item = document.createElement('li');
  item.className = kind;
  const label = document.createElement('small');
  label.textContent = who;
  item.append(label, document.createTextNode(text));
  els.conversation.append(item);
}

function refresh() {
  updateUi();
  void renderHud();
}

// ---- Microphone (one capture at a time: talk, answer, memo or captions) ----

async function openMic(limitMs) {
  const frames = [];
  const session = await gm.audio.openCapture({
    codec: 'opus',
    sampleRate: 16000,
    channels: 1,
    profile: 'reliable', // a dropped word changes the meaning
    maxDurationMs: limitMs,
    pickupMode: 'frontFocus',
    noiseReduction: true,
  });
  const done = (async () => {
    const reader = session.stream.getReader();
    try {
      while (true) {
        const { value: chunk, done: ended } = await reader.read();
        if (ended) break;
        let offset = 0;
        for (const length of chunk.frameLengths) {
          frames.push(chunk.data.subarray(offset, offset + length));
          offset += length;
        }
      }
    } finally {
      reader.releaseLock();
    }
  })();
  return { session, done, frames, captioned: 0 };
}

function toOgg(frames) {
  const data = new Uint8Array(frames.reduce((n, f) => n + f.length, 0));
  let offset = 0;
  for (const f of frames) { data.set(f, offset); offset += f.length; }
  return opusRecordingToOgg({ data, frameLengths: frames.map((f) => f.length) });
}

async function startCapture(kind, extra = {}) {
  if (activity || !isConfigured() || closed) return;
  if (!hasMic) throw new Error('the microphone is not granted');
  const token = ++captureToken;
  const gen = configGeneration;
  activity = { kind, phase: 'opening', token, ...extra }; // claim first so double tap can't open two
  note('Starting microphone…');
  refresh();
  let m;
  try {
    m = await openMic(CAPTURE_LIMIT_MS[kind]);
  } catch (error) {
    if (activity?.token === token) activity = null;
    if (closed || gen !== configGeneration || token !== captureToken) return;
    throw error;
  }
  // If cancelled, suspended, disconnected, closed, or config changed during openMic handshake, close immediately.
  if (closed || gen !== configGeneration || token !== captureToken || activity?.token !== token || activity.phase !== 'opening') {
    await m.session.stop().catch(() => {});
    await m.done.catch(() => {});
    return;
  }
  mic = m;
  activity.phase = 'listening';
  // If the cap ends the stream on its own, finish as if the wearer pressed again.
  m.done.then(() => { if (mic === m && gen === configGeneration) void finishCapture(kind !== 'captions'); },
    (error) => { if (mic === m && gen === configGeneration) fail(error); });

  if (kind === 'captions' || kind === 'talk' || kind === 'answer') {
    captionText = '';
    captionTimer = setInterval(() => void captionTick(), CAPTION_EVERY_MS);
  }
  note({ talk: `Listening… press again to send to ${agentLabel()}.`, answer: 'Listening for your answer…',
    memo: `Recording ${extra.label?.toLowerCase() || 'memo'}…`, captions: 'Live captions are on. Nothing is saved.' }[kind]);
  showAgent(kind === 'talk' ? 'Listening' : 'Idle', kind === 'talk' ? 'busy' : 'muted');
  refresh();
}

function declineAsk(askId) {
  void postAnswer(askId, { declined: '1' }).catch((error) => {
    console.warn('decline answer failed', error);
  });
}

// send=false discards the audio (and declines an ASK); captions never send.
async function finishCapture(send) {
  const act = activity;
  if (!act || (act.phase !== 'listening' && act.phase !== 'opening')) return;
  const gen = configGeneration;
  captureToken += 1;
  clearInterval(captionTimer);
  captionTimer = null;
  captionAbort?.abort('capture-end');
  captionAbort = null;

  if (act.phase === 'opening') {
    activity = null;
    captionText = '';
    if (act.kind === 'answer') declineAsk(act.askId);
    note('Cancelled. Nothing was sent.');
    showAgent('Idle', 'muted');
    return refresh();
  }

  const m = mic;
  mic = null;
  act.phase = 'sending';
  if (m) {
    await m.session.stop().catch(() => {});
    await m.done.catch(() => {});
  }
  if (closed || gen !== configGeneration) return;
  const frames = m?.frames || [];
  if (act.kind === 'captions' || !send || frames.length === 0) {
    activity = null;
    captionText = '';
    if (act.kind === 'answer') declineAsk(act.askId);
    note(act.kind === 'captions' ? 'Captions off.' : !send ? 'Cancelled. Nothing was sent.' : 'Nothing was recorded.');
    showAgent('Idle', 'muted');
    return refresh();
  }
  captionText = '';
  refresh();
  let ogg;
  try {
    ogg = toOgg(frames);
  } catch (error) {
    fail(error);
    return;
  }
  if (act.kind === 'talk') {
    const form = new FormData();
    form.append('agent', agentId);
    form.append('audio', ogg, 'turn.ogg');
    return sendTurn(form, '');
  }
  if (act.kind === 'answer') return sendAnswer(act, { audio: ogg });
  return saveMemo(act, ogg, frames.length * 20);
}

async function captionTick() {
  const m = mic;
  const gen = configGeneration;
  const liveKind = activity?.phase === 'listening'
    && (activity.kind === 'captions' || activity.kind === 'talk' || activity.kind === 'answer');
  const voiceBase = effectiveVoiceUrl(config);
  if (captionBusy || !m || !liveKind || !voiceBase || m.frames.length === m.captioned) return;
  captionBusy = true;
  m.captioned = m.frames.length;
  const controller = new AbortController();
  captionAbort = controller;
  const timer = setTimeout(() => controller.abort(), CAPTION_TIMEOUT_MS);
  try {
    const form = new FormData();
    form.append('audio', toOgg(m.frames.slice(-CAPTION_WINDOW_FRAMES)), 'captions.ogg');
    const response = await fetch(`${voiceBase}/v1/memos/preview`, {
      method: 'POST',
      body: form,
      credentials: 'omit',
      redirect: 'error',
      headers: buildAuthHeaders(effectiveVoiceKey(config, secrets)),
      signal: controller.signal,
    });
    if (!response.ok) return;
    const { transcript } = await response.json();
    if (gen === configGeneration && mic === m && activity?.phase === 'listening' && transcript) {
      captionText = transcript;
      refresh();
    }
  } catch {
    // best effort: the next tick tries again
  } finally {
    clearTimeout(timer);
    if (captionAbort === controller) captionAbort = null;
    captionBusy = false;
  }
}

// ---- Server calls ----

async function post(path, form, timeoutMs, controller = new AbortController(), target = 'agent') {
  const base = target === 'voice' ? effectiveVoiceUrl(config) : config.agentUrl;
  if (!base) throw new Error('no server configured');
  const key = target === 'voice' ? effectiveVoiceKey(config, secrets) : secrets.agentKey;
  const timer = setTimeout(() => controller.abort('timeout'), timeoutMs);
  try {
    const response = await fetch(`${base}${path}`, {
      method: 'POST',
      body: form,
      credentials: 'omit',
      redirect: 'error',
      headers: buildAuthHeaders(key),
      signal: controller.signal,
    });
    return { response, data: await response.json().catch(() => ({})) };
  } finally {
    clearTimeout(timer);
  }
}

async function sendTurn(form, typed) {
  const gen = configGeneration;
  activity = { kind: 'talk', phase: 'sending', typed };
  const label = agentLabel();
  showAgent('Thinking', 'busy');
  note(`${label} is thinking…`);
  if (typed) addLine('You', typed, 'you');
  refresh();
  const controller = new AbortController();
  turnAbort = controller;
  try {
    const { response, data } = await post('/v1/agent/turn', form, AGENT_TIMEOUT_MS, controller, 'agent');
    if (closed || gen !== configGeneration) return;
    if (!typed && data.transcript) addLine('You', data.transcript, 'you');
    if (response.status === 504 || data.unconfirmed) throw Object.assign(new Error('timeout'), { unconfirmed: true });
    if (!response.ok) throw new Error(data.error || `server answered HTTP ${response.status}`);
    const reply = data.reply || `(${label} sent an empty reply)`;
    addLine(label, reply, 'agent');
    addCard({ kind: 'reply', text: `${label}: ${reply}` });
    showAgent('Replied', 'ok');
    note(data.status && data.status !== 'stop' ? `${label} replied (${data.status}).` : `${label} replied.`);
  } catch (error) {
    if (closed || gen !== configGeneration) return;
    const reason = controller.signal.reason;
    if (reason === 'cancel') {
      showAgent('Cancelled', 'muted');
      note(`Stopped waiting. ${label} may still finish in its own session.`);
    } else if (reason === 'timeout' || error.unconfirmed) {
      // Official rule: a timeout is not a failure; the agent may still be working.
      showAgent('Result not yet confirmed', 'busy');
      note(`${label} didn't answer in time. The result is not yet confirmed; it may still finish in its own session.`);
      addCard({ kind: 'reply', text: `${label}: result not yet confirmed` });
    } else {
      showAgent('Failed', 'bad');
      note(`Failed: ${error.message || error}`);
      addCard({ kind: 'reply', text: `${label} turn failed\n${head(error.message || String(error), 160)}` });
    }
  } finally {
    if (turnAbort === controller) turnAbort = null;
    if (gen === configGeneration && !closed) {
      activity = null;
      refresh();
    }
  }
}

async function postAnswer(askId, fields, controller = new AbortController()) {
  const form = new FormData();
  form.append('askId', askId);
  for (const [key, value] of Object.entries(fields)) {
    if (value instanceof Blob) form.append(key, value, 'answer.ogg');
    else form.append(key, value); // a filename argument with a string value throws
  }
  return post('/v1/glasses/answer', form, UPLOAD_TIMEOUT_MS, controller, 'agent');
}

async function sendAnswer(act, fields) {
  const gen = configGeneration;
  activity = { ...act, phase: 'sending' };
  const controller = new AbortController();
  turnAbort = controller;
  refresh();
  try {
    const { response, data } = await postAnswer(act.askId, fields, controller);
    if (closed || gen !== configGeneration) return;
    if (response.status === 404) throw new Error('that question expired before your answer arrived');
    if (!response.ok) throw new Error(data.error || `server answered HTTP ${response.status}`);
    addLine('You answered', data.transcript || fields.text || '', 'you');
    addCard({ kind: 'info', text: 'Answer sent' });
    note('Your answer was sent.');
  } catch (error) {
    if (closed || gen !== configGeneration) return;
    note(`Answer not sent: ${error.message || error}`);
    addCard({ kind: 'info', text: `Answer not sent\n${head(error.message || String(error), 160)}` });
  } finally {
    if (turnAbort === controller) turnAbort = null;
    if (gen === configGeneration && !closed) {
      activity = null;
      refresh();
    }
  }
}

async function saveMemo(act, ogg, durationMs) {
  const gen = configGeneration;
  const controller = new AbortController();
  turnAbort = controller;
  try {
    const form = new FormData();
    form.append('audio', ogg, `memo-${Date.now()}.ogg`);
    form.append('durationMs', String(durationMs));
    if (act.mode) form.append('mode', act.mode);
    note('Saving memo…');
    const { response, data } = await post('/v1/memos', form, UPLOAD_TIMEOUT_MS, controller, 'voice');
    if (closed || gen !== configGeneration) return;
    if (!response.ok) throw new Error(data.error || `server answered HTTP ${response.status}`);
    const text = data.converted || data.transcript || '(empty transcript)';
    addLine(act.label, text, 'agent');
    addCard({ kind: 'info', text: `${act.label} saved\n${text}` });
    note(`${act.label} saved on your server.`);
  } catch (error) {
    if (closed || gen !== configGeneration) return;
    note(`Memo not saved: ${error.message || error}`);
    addCard({ kind: 'info', text: `Memo not saved\n${head(error.message || String(error), 160)}` });
  } finally {
    if (turnAbort === controller) turnAbort = null;
    if (gen === configGeneration && !closed) {
      activity = null;
      refresh();
    }
  }
}

function fail(error) {
  captureToken += 1;
  clearInterval(captionTimer);
  captionTimer = null;
  captionAbort?.abort('fail');
  captionAbort = null;
  if (mic) void mic.session.stop().catch(() => {});
  mic = null;
  activity = null;
  captionText = '';
  const message = error?.message || String(error);
  const full = `${error?.code ? `${error.code}: ` : ''}${message}`;
  note(`Failed: ${full}`);
  showAgent('Idle', 'muted');
  addCard({ kind: 'info', text: `Failed\n${head(full, 160)}` });
  refresh();
}

// ---- Requests from agents (they need the wearer's press) ----

function setPending(event) {
  clearTimeout(pendingTimer);
  pending = event;
  pendingTimer = setTimeout(() => { if (pending === event) { pending = null; refresh(); } },
    event.timeoutMs || REQUEST_TTL_MS);
}

async function acceptRequest() {
  const p = pending;
  if (!p || activity) return;
  pending = null;
  clearTimeout(pendingTimer);
  pendingTimer = null;
  try {
    if (p.op === 'LS') await startCapture('captions');
    else if (p.op === 'ASK') await startCapture('answer', { askId: p.askId, question: p.content });
    else await startCapture('memo', { mode: p.mode, label: p.op === 'MR' ? 'Meeting minutes' : 'Voice memo' });
  } catch (error) {
    fail(error);
  }
}

function declineRequest() {
  const p = pending;
  if (!p) return;
  pending = null;
  clearTimeout(pendingTimer);
  pendingTimer = null;
  if (p.op === 'ASK') declineAsk(p.askId);
  note('Declined.');
  refresh();
}

// A stop (v=0) applies at once; it also withdraws a matching request that is still waiting.
function stopFromAgent(op) {
  if (pending?.op === op) {
    pending = null;
    clearTimeout(pendingTimer);
    pendingTimer = null;
  }
  if (activity?.phase === 'listening' || activity?.phase === 'opening') {
    if (op === 'LS' && activity.kind === 'captions') return void finishCapture(false);
    if ((op === 'RC' || op === 'MR') && activity.kind === 'memo') return void finishCapture(true);
  }
  refresh();
}

function paginate(text, size) {
  const pages = [];
  let page = '';
  for (const word of text.split(/\s+/).filter(Boolean)) {
    if (page && page.length + 1 + word.length > size) { pages.push(page); page = word; } else page = page ? `${page} ${word}` : word;
  }
  if (page) pages.push(page);
  return pages.length ? pages : [''];
}

function onEvent(event) {
  if (event.op === 'NOTIFY') {
    const kind = event.style === 'task' ? 'task' : 'notify';
    const label = `${kind === 'task' ? 'Task' : 'Note'}${event.title ? ` · ${event.title}` : ''}`;
    const item = document.createElement('li');
    item.textContent = `${label}: ${event.content}`;
    const meta = document.createElement('small');
    meta.textContent = new Date(event.createdAt || Date.now()).toLocaleString();
    item.append(meta);
    els.notifications.prepend(item);
    addCard({ kind, text: `${label}\n${event.content}` });
  } else if (event.op === 'TP') {
    tp = event.v === 1 ? { pages: paginate(event.content, TP_PAGE_CHARS), index: 0 } : null;
  } else if (event.op === 'ASK' || ((event.op === 'LS' || event.op === 'RC' || event.op === 'MR') && event.v === 1)) {
    setPending(event);
  } else if (event.op === 'LS' || event.op === 'RC' || event.op === 'MR') {
    stopFromAgent(event.op);
  }
}

// ---- Input ----

function onGlassesButton(action) {
  if (!isConfigured() || settingsOpen) return;
  if (action === 'single') {
    if (activity) { if (activity.phase === 'listening' && activity.kind !== 'captions') void finishCapture(true); return; }
    if (pending) return void acceptRequest();
    if (tp) { tp.index = Math.min(tp.index + 1, tp.pages.length - 1); return refresh(); }
    if (hasMic && agents.length) void startCapture('talk').catch(fail);
  } else if (action === 'double') {
    if (activity) return;
    if (pending) return declineRequest();
    if (tp) { tp.index = Math.max(tp.index - 1, 0); return refresh(); }
    cards.shift();
    refresh();
  } else if (action === 'long') {
    if (activity?.phase === 'listening' || activity?.phase === 'opening') return void finishCapture(false);
    if (activity?.kind === 'talk') return void turnAbort?.abort('cancel');
    if (pending) return declineRequest();
    if (tp) { tp = null; refresh(); }
  }
}

els.btnSettings.addEventListener('click', () => openSettings(!settingsOpen));
els.btnSettingsBack.addEventListener('click', () => openSettings(false));
els.btnOpenSetup.addEventListener('click', () => openSettings(true));
els.settingsForm.addEventListener('submit', (event) => void saveSettings(event));
els.cfgTest.addEventListener('click', () => void testConnection());
els.cfgReset.addEventListener('click', () => void resetSettings());
els.cfgAgentKeyClear.addEventListener('click', () => {
  pendingClearAgentKey = true;
  els.cfgAgentKey.value = '';
  syncKeyBadges();
  setFeedback('Agent API key will be removed when you tap Save & connect.');
});
els.cfgVoiceKeyClear.addEventListener('click', () => {
  pendingClearVoiceKey = true;
  els.cfgVoiceKey.value = '';
  syncKeyBadges();
  setFeedback('Voice API key will be removed when you tap Save & connect.');
});

els.talk.addEventListener('click', () => {
  if (activity?.phase === 'listening') void finishCapture(activity.kind !== 'captions');
  else if (pending) void acceptRequest();
  else void startCapture('talk').catch(fail);
});
els.stop.addEventListener('click', () => {
  if (activity?.phase === 'listening') void finishCapture(activity.kind !== 'captions');
  else if (tp) { tp = null; refresh(); }
});
els.cancel.addEventListener('click', () => {
  if (activity?.phase === 'listening' || activity?.phase === 'opening') void finishCapture(false);
  else if (activity?.kind === 'talk') turnAbort?.abort('cancel');
});
els.accept.addEventListener('click', () => void acceptRequest());
els.decline.addEventListener('click', () => declineRequest());
els.form.addEventListener('submit', (event) => {
  event.preventDefault();
  const text = els.input.value.trim();
  if (!text || activity || !isConfigured()) return;
  els.input.value = '';
  if (pending?.op === 'ASK') {
    const p = pending;
    pending = null;
    clearTimeout(pendingTimer);
    pendingTimer = null;
    return void sendAnswer({ kind: 'answer', askId: p.askId, question: p.content }, { text });
  }
  const form = new FormData();
  form.append('agent', agentId);
  form.append('text', text);
  void sendTurn(form, text);
});

els.agentList.addEventListener('keydown', (event) => {
  if (event.key !== 'ArrowRight' && event.key !== 'ArrowLeft') return;
  const buttons = [...els.agentList.querySelectorAll('button')];
  const idx = buttons.indexOf(document.activeElement);
  if (idx < 0 || buttons.length < 2) return;
  event.preventDefault();
  const next = buttons[(idx + (event.key === 'ArrowRight' ? 1 : buttons.length - 1)) % buttons.length];
  next.focus();
  next.click();
});

// ---- Agents and the event long-poll (foreground only) ----

async function loadAgents(gen = configGeneration) {
  loadAgentsAbort?.abort('superseded');
  if (!isConfigured()) {
    agents = [];
    els.agentsCard.hidden = true;
    showAgent('Setup needed', 'muted');
    note('Configure your server in Settings to connect.');
    return;
  }
  const controller = new AbortController();
  loadAgentsAbort = controller;
  const timer = setTimeout(() => controller.abort(), 10_000);
  try {
    const response = await fetch(`${config.agentUrl}/v1/agents`, {
      credentials: 'omit',
      redirect: 'error',
      headers: buildAuthHeaders(secrets.agentKey),
      signal: controller.signal,
    });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const data = await response.json();
    if (closed || gen !== configGeneration) return;
    agents = data.agents || [];
  } catch (error) {
    if (closed || gen !== configGeneration || controller.signal.reason === 'superseded' || controller.signal.reason === 'reset') return;
    showAgent('Server unreachable', 'bad');
    note(`Can't reach your server (${error.name === 'AbortError' ? 'timeout' : error.message}).`);
    return;
  } finally {
    clearTimeout(timer);
    if (loadAgentsAbort === controller) loadAgentsAbort = null;
  }
  if (!agents.some((a) => a.id === agentId)) {
    const preferred = config.defaultAgent && agents.find((a) => a.id === config.defaultAgent)?.id;
    agentId = preferred || agents[0]?.id || '';
  }
  els.agentList.replaceChildren(...agents.map((agent) => {
    const chip = document.createElement('button');
    chip.type = 'button';
    chip.textContent = agent.label;
    chip.setAttribute('role', 'radio');
    chip.setAttribute('aria-checked', String(agent.id === agentId));
    chip.tabIndex = agent.id === agentId ? 0 : -1;
    chip.addEventListener('click', () => {
      agentId = agent.id;
      void storageSet(AGENT_KEY, agentId);
      for (const b of els.agentList.children) {
        const selected = b === chip;
        b.setAttribute('aria-checked', String(selected));
        b.tabIndex = selected ? 0 : -1;
      }
      if (!activity) note(`Ready. Press the glasses button to talk to ${agentLabel()}.`);
      refresh();
    });
    return chip;
  }));
  els.agentsCard.hidden = agents.length < 2; // one agent needs no picker
  if (activity) return; // don't overwrite the state of a turn in progress
  if (agents.length) {
    showAgent('Idle', 'muted');
    note(hasMic ? `Ready. Press the glasses button to talk to ${agentLabel()}.` : `Microphone not granted: type to ${agentLabel()} below.`);
  } else {
    showAgent('Not configured', 'bad');
    note('No agent is configured on your server yet.');
  }
}

function stopPolling() {
  pollGeneration += 1;
  pollAbort?.abort();
  pollAbort = null;
}

function startPolling() {
  if (!active || closed || !isConfigured()) return;
  const gen = ++pollGeneration;
  const cfgGen = configGeneration;
  void (async () => {
    let backoff = 0;
    while (active && !closed && gen === pollGeneration && cfgGen === configGeneration && isConfigured()) {
      const controller = new AbortController();
      pollAbort = controller;
      const timer = setTimeout(() => controller.abort(), (POLL_WAIT_S + 10) * 1000);
      try {
        const response = await fetch(`${config.agentUrl}/v1/glasses/events?after=${cursor}&wait=${POLL_WAIT_S}`, {
          credentials: 'omit',
          redirect: 'error',
          headers: buildAuthHeaders(secrets.agentKey),
          signal: controller.signal,
        });
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const { events = [], nextCursor } = await response.json();
        if (gen !== pollGeneration || cfgGen !== configGeneration || closed) break;
        const hadBackoff = backoff > 0;
        backoff = 0;
        const prevCursor = cursor;
        if (events.length) {
          for (const event of events) {
            if (typeof event.id === 'number' && Number.isFinite(event.id)) {
              cursor = Math.max(cursor, event.id);
            }
            onEvent(event);
          }
          refresh();
        }
        if (typeof nextCursor === 'number' && Number.isFinite(nextCursor)) {
          cursor = Math.max(cursor, nextCursor);
        }
        if (cursor !== prevCursor) {
          void storageSet(CURSOR_KEY, cursor);
        }
        if (!agents.length || hadBackoff) { await loadAgents(cfgGen); refresh(); }
      } catch {
        if (!active || closed || gen !== pollGeneration || cfgGen !== configGeneration) break;
        if (!activity) showAgent('Server unreachable', 'bad');
        backoff = backoff ? Math.min(backoff * 2, 15_000) : 1000;
        await sleep(backoff);
      } finally {
        clearTimeout(timer);
        if (pollAbort === controller) pollAbort = null;
      }
    }
  })();
}

// ---- Lifecycle ----

function setActive(state) {
  showRuntime(state);
  active = state === 'running';
  if (active && isConfigured()) return startPolling();
  stopPolling();
  if (activity?.phase === 'listening' || activity?.phase === 'opening') {
    void finishCapture(false); // the host stops audio when hidden anyway
  }
}

async function start() {
  try {
    await gm.ready();
    const capabilities = await gm.runtime.getCapabilities();
    hasMic = Boolean(capabilities?.audio);
    storageAvailable = capabilities?.storage !== false;

    // Hydrate saved config & optional keys BEFORE subscribing to device.connection so
    // configured boots do not flash the "Open Settings" prompt on the glasses.
    const savedCfg = await storageGet(CONFIG_STORAGE_KEY);
    if (!userMutatedSettings) {
      config = normalizeConfig(savedCfg);
      if (config.rememberKeys) {
        const savedKeys = await storageGet(KEYS_STORAGE_KEY);
        if (savedKeys && typeof savedKeys === 'object') {
          const ak = validateApiKey(savedKeys.agentKey);
          const vk = validateApiKey(savedKeys.voiceKey);
          secrets = {
            agentKey: ak.ok ? ak.key : '',
            voiceKey: config.voiceUrl && vk.ok ? vk.key : '',
          };
        }
      } else {
        void storageRemove(KEYS_STORAGE_KEY);
      }
      cursor = Number(await storageGet(CURSOR_KEY)) || 0;
      agentId = String((await storageGet(AGENT_KEY)) || config.defaultAgent || '');
    }

    sdkUnsubs.push(gm.on('device.button', (event) => onGlassesButton(event.action)));
    sdkUnsubs.push(gm.on('device.connection', (event) => {
      const connected = event.connected === true;
      pageCreated = false;
      hudRetryCount = 0;
      clearHudRetry();
      showDevice(connected);
      if (!connected && (activity?.phase === 'listening' || activity?.phase === 'opening')) {
        void finishCapture(false);
      }
      if (connected) void renderHud();
    }));
    sdkUnsubs.push(gm.on('runtime.lifecycleChanged', ({ state }) => setActive(state)));
    try {
      const sub = await gm.device.subscribeEvents(['button', 'connection']);
      deviceSubId = sub?.subscriptionId ?? null;
    } catch (error) {
      console.warn('device.subscribeEvents failed', error);
    }
    try { showDevice((await gm.device.getInfo()).connected === true); } catch { showDevice(null); }

    updateFooter();
    if (isConfigured()) {
      await loadAgents(configGeneration);
    } else {
      showAgent('Setup needed', 'muted');
      note('Configure your server in Settings to connect.');
    }
    refresh();
    setActive((await gm.runtime.getLifecycleState()).state);
  } catch (error) {
    showAgent('Failed', 'bad');
    note(`${error.code || 'ERROR'}: ${error.message || String(error)}. Check permissions, then reload.`);
  }
}

window.addEventListener('pagehide', () => {
  closed = true;
  captureToken += 1;
  clearHudRetry();
  stopPolling();
  clearInterval(captionTimer);
  clearTimeout(pendingTimer);
  loadAgentsAbort?.abort('close');
  captionAbort?.abort('close');
  turnAbort?.abort('close');
  if (mic) void mic.session.stop().catch(() => {});
  mic = null;
  secrets = { agentKey: '', voiceKey: '' };
  els.cfgAgentKey.value = '';
  els.cfgVoiceKey.value = '';
  for (const unsub of sdkUnsubs.reverse()) {
    try { unsub?.(); } catch {}
  }
  if (deviceSubId && gm.device?.unsubscribeEvents) {
    void gm.device.unsubscribeEvents(deviceSubId).catch(() => {});
  }
  gm.close();
});

void start();
