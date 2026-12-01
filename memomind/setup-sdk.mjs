#!/usr/bin/env node
// Copy the MemoMind PhoneSDK standalone ESM bundle from a local PhoneSDK checkout
// into memomind/vendor/gm-plugin-web-sdk.esm.js (which is git-ignored so MemoMind's
// SDK is never redistributed in this public repository).
//
// Usage:
//   node memomind/setup-sdk.mjs --sdk /path/to/plugin-open-platform/PhoneSDK
//   MEMOMIND_PHONE_SDK=/path/to/plugin-open-platform/PhoneSDK node memomind/setup-sdk.mjs [--pack]

import { copyFileSync, existsSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, statSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, isAbsolute, join, relative, resolve, sep } from 'node:path';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

const PLUGIN_FILES = [
  'manifest.json',
  'index.html',
  'style.css',
  'plugin.js',
  'config.js',
  'vendor/gm-plugin-web-sdk.esm.js',
];

const here = dirname(fileURLToPath(import.meta.url));
const repoRoot = resolve(here, '..');
const args = process.argv.slice(2);

let sdkRoot = process.env.MEMOMIND_PHONE_SDK || '';
let shouldPack = false;
for (let i = 0; i < args.length; i += 1) {
  const arg = args[i];
  if (arg === '--sdk') {
    const val = args[i + 1];
    if (!val || val.startsWith('-')) {
      console.error('Error: --sdk requires a path argument.');
      process.exit(2);
    }
    sdkRoot = val;
    i += 1;
  } else if (arg === '--pack') {
    shouldPack = true;
  } else if (arg === '--help' || arg === '-h') {
    console.log('Usage: node memomind/setup-sdk.mjs --sdk <path-to-PhoneSDK> [--pack]');
    process.exit(0);
  } else {
    console.error(`Unknown argument: ${arg}`);
    process.exit(2);
  }
}

if (!sdkRoot) {
  console.error('Missing MemoMind PhoneSDK path. Pass --sdk <path-to-PhoneSDK> or set MEMOMIND_PHONE_SDK.');
  process.exit(2);
}

const resolvedSdk = resolve(sdkRoot);
if (!existsSync(resolvedSdk) || !statSync(resolvedSdk).isDirectory()) {
  console.error(`MemoMind PhoneSDK directory not found: ${resolvedSdk}`);
  process.exit(2);
}
const realSdkRoot = realpathSync(resolvedSdk);

function assertInsideSdk(candidatePath) {
  if (!existsSync(candidatePath)) return null;
  const realCandidate = realpathSync(candidatePath);
  const rel = relative(realSdkRoot, realCandidate);
  if (!rel || rel === '..' || rel.startsWith(`..${sep}`) || isAbsolute(rel) || !statSync(realCandidate).isFile()) {
    return null;
  }
  return realCandidate;
}

const candidates = [
  resolve(realSdkRoot, 'dist/gm-plugin-web-sdk.esm.js'),
  resolve(realSdkRoot, 'examples/app-counter/vendor/gm-plugin-web-sdk.esm.js'),
  resolve(realSdkRoot, 'examples/audio-capture-lab/vendor/gm-plugin-web-sdk.esm.js'),
];
const source = candidates.map(assertInsideSdk).find(Boolean);
if (!source) {
  console.error(`Could not locate a regular gm-plugin-web-sdk.esm.js under ${realSdkRoot}. Run PhoneSDK bundle build first.`);
  process.exit(2);
}

const targetDir = resolve(here, 'vendor');
const targetFile = resolve(targetDir, 'gm-plugin-web-sdk.esm.js');
mkdirSync(targetDir, { recursive: true });
copyFileSync(source, targetFile);
console.log(`Copied MemoMind PhoneSDK ESM bundle -> ${targetFile}`);

if (shouldPack) {
  const packer = assertInsideSdk(resolve(realSdkRoot, 'tools/build-mmpkg.mjs'));
  if (!packer) {
    console.error(`Packer script not found inside ${realSdkRoot}: tools/build-mmpkg.mjs`);
    process.exit(2);
  }
  const manifest = JSON.parse(readFileSync(resolve(here, 'manifest.json'), 'utf8'));
  const version = String(manifest.version || '0.0.0').replace(/[^0-9A-Za-z._-]/g, '');
  const distDir = resolve(repoRoot, 'dist');
  mkdirSync(distDir, { recursive: true });
  const outPkg = resolve(distDir, `anvil-agent-${version}.mmpkg`);
  const stageDir = mkdtempSync(join(tmpdir(), 'anvil-agent-mmpkg-'));
  try {
    mkdirSync(join(stageDir, 'vendor'), { recursive: true });
    for (const relPath of PLUGIN_FILES) {
      copyFileSync(resolve(here, relPath), join(stageDir, relPath));
    }
    const res = spawnSync(process.execPath, [packer, stageDir, outPkg], { stdio: 'inherit' });
    process.exitCode = res.status ?? 1;
  } finally {
    rmSync(stageDir, { recursive: true, force: true });
  }
}
