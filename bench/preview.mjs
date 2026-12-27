#!/usr/bin/env node
// browser preview for the visual-world harness — zero npm deps: cached Chromium + raw CDP over Node's built-in WebSocket.
// usage: node bench/preview.mjs --url http://127.0.0.1:8734/index.html --out shots/step-01 --times 1.5
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

function arg(name, def) {
  const i = process.argv.indexOf('--' + name);
  return i >= 0 && process.argv[i + 1] ? process.argv[i + 1] : def;
}
const URL_ = arg('url');
const OUT = arg('out', 'shots/preview');
const WIDTH = Number(arg('width', '1280'));
const HEIGHT = Number(arg('height', '720'));
const EVAL_JS = arg('eval-js', '');
const TIMES = arg('times', '1.5').split(',').map(Number).filter((n) => Number.isFinite(n) && n >= 0);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function findChrome() {
  if (process.env.CHROME_BIN && fs.existsSync(process.env.CHROME_BIN)) return process.env.CHROME_BIN;
  const root = path.join(os.homedir(), '.cache', 'ms-playwright');
  if (fs.existsSync(root)) {
    for (const d of fs.readdirSync(root).filter((x) => x.startsWith('chromium')).sort().reverse()) {
      for (const sub of ['chrome-linux64', 'chrome-linux']) {
        const p = path.join(root, d, sub, 'chrome');
        if (fs.existsSync(p)) return p;
      }
    }
  }
  for (const p of ['/usr/bin/chromium', '/usr/bin/chromium-browser', '/usr/bin/google-chrome', '/usr/local/bin/chromium']) {
    if (fs.existsSync(p)) return p;
  }
  throw new Error('no Chromium found — set CHROME_BIN, or install a Playwright Chromium into ~/.cache/ms-playwright');
}

class CDP {
  constructor(ws) {
    this.ws = ws;
    this.id = 0;
    this.pending = new Map();
    this.handlers = [];
    ws.addEventListener('message', (ev) => {
      const m = JSON.parse(ev.data);
      if (m.id) {
        const p = this.pending.get(m.id);
        if (p) {
          this.pending.delete(m.id);
          if (m.error) p.reject(new Error(m.error.message || JSON.stringify(m.error)));
          else p.resolve(m.result);
        }
      } else this.handlers.forEach((h) => h(m));
    });
  }
  send(method, params = {}) {
    const id = ++this.id;
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      this.ws.send(JSON.stringify({ id, method, params }));
    });
  }
  on(fn) { this.handlers.push(fn); }
}

async function main() {
  if (!URL_) throw new Error('--url is required');
  const chrome = findChrome();
  const profile = fs.mkdtempSync(path.join(os.tmpdir(), 'mbx-preview-'));
  const outDir = path.resolve(OUT);
  fs.mkdirSync(outDir, { recursive: true });
  const args = [
    '--headless=new', '--no-sandbox', '--disable-dev-shm-usage', '--hide-scrollbars', '--mute-audio',
    '--remote-debugging-port=0', `--user-data-dir=${profile}`, `--window-size=${WIDTH},${HEIGHT}`,
    '--use-angle=swiftshader', '--enable-unsafe-swiftshader', '--ignore-gpu-blocklist',
    '--allow-file-access-from-files', 'about:blank',
  ];
  const proc = spawn(chrome, args, { stdio: ['ignore', 'ignore', 'pipe'] });
  let stderr = '';
  proc.stderr.on('data', (d) => { stderr += d.toString(); });
  const portFile = path.join(profile, 'DevToolsActivePort');
  let port = null, wsPath = null;
  for (let i = 0; i < 160; i++) {
    if (fs.existsSync(portFile)) {
      const lines = fs.readFileSync(portFile, 'utf8').trim().split('\n');
      port = Number(lines[0]); wsPath = lines[1];
      if (port && wsPath) break;
    }
    if (proc.exitCode !== null) break;
    await sleep(100);
  }
  if (!port) {
    proc.kill('SIGKILL');
    throw new Error('Chromium did not open a DevTools port: ' + stderr.slice(-500));
  }
  void wsPath;
  const list = await (await fetch(`http://127.0.0.1:${port}/json/list`)).json();
  const target = list.find((t) => t.type === 'page') || list[0];
  if (!target?.webSocketDebuggerUrl) throw new Error('no page target in Chromium');
  const ws = new WebSocket(target.webSocketDebuggerUrl);
  await new Promise((res, rej) => { ws.addEventListener('open', res, { once: true }); ws.addEventListener('error', rej, { once: true }); });
  const cdp = new CDP(ws);

  const consoleErrors = [], consoleWarnings = [], consoleLogs = [], pageErrors = [], networkErrors = [], externalRequests = [], badResponses = [];
  let loadResolve;
  const loaded = new Promise((r) => { loadResolve = r; });
  cdp.on((m) => {
    if (m.method === 'Page.loadEventFired') { loadResolve && loadResolve(); loadResolve = null; }
    else if (m.method === 'Runtime.exceptionThrown') {
      const d = m.params.exceptionDetails || {};
      pageErrors.push((d.exception?.description || d.text || 'exception').slice(0, 4000));
    } else if (m.method === 'Runtime.consoleAPICalled') {
      const text = (m.params.args || []).map((a) => a.value ?? a.description ?? '').join(' ').slice(0, 2000);
      if (m.params.type === 'error') consoleErrors.push(text);
      else if (m.params.type === 'warning') consoleWarnings.push(text);
      else consoleLogs.push(text);
    } else if (m.method === 'Log.entryAdded') {
      const e = m.params.entry || {};
      if (e.level === 'error') consoleErrors.push((e.text || '').slice(0, 2000));
    } else if (m.method === 'Network.requestWillBeSent') {
      const u = m.params.request?.url || '';
      if (u && !/^(data:|blob:|about:|http:\/\/(127\.0\.0\.1|localhost)(:|\/|$))/.test(u)) externalRequests.push(u.slice(0, 500));
    } else if (m.method === 'Network.loadingFailed') {
      const u = m.params.errorText || 'loading failed';
      networkErrors.push(u);
    } else if (m.method === 'Network.responseReceived') {
      const r = m.params.response || {};
      if ((r.status || 0) >= 400) badResponses.push({ url: r.url || '', status: r.status });
    }
  });
  await Promise.all([
    cdp.send('Page.enable'), cdp.send('Runtime.enable'), cdp.send('Log.enable'), cdp.send('Network.enable'),
  ]);
  await cdp.send('Emulation.setDeviceMetricsOverride', { width: WIDTH, height: HEIGHT, deviceScaleFactor: 1, mobile: false });
  await cdp.send('Emulation.setEmulatedMedia', { features: [{ name: 'prefers-reduced-motion', value: 'no-preference' }] });
  try {
    await cdp.send('Page.navigate', { url: URL_ });
  } catch (e) {
    consoleErrors.push('navigate: ' + e.message);
  }
  await Promise.race([loaded, sleep(15000)]);

  const shots = [];
  let last = 0;
  for (let i = 0; i < TIMES.length; i++) {
    const t = TIMES[i];
    if (t > last) await sleep((t - last) * 1000);
    last = t;
    const shot = await cdp.send('Page.captureScreenshot', { format: 'png', fromSurface: true });
    const file = path.join(outDir, `shot-${String(i + 1).padStart(2, '0')}-${t}s.png`);
    fs.writeFileSync(file, Buffer.from(shot.data, 'base64'));
    shots.push({ t, path: file, bytes: fs.statSync(file).size });
  }

  const summaryExpr = `(() => {
    const cs = [...document.querySelectorAll('canvas')];
    return {
      title: document.title, url: location.href,
      viewport: [innerWidth, innerHeight],
      bodyText: ((document.body && document.body.innerText) || '').slice(0, 1500),
      elements: document.querySelectorAll('*').length,
      canvases: cs.map(c => ({ w: c.width, h: c.height, cw: c.clientWidth, ch: c.clientHeight, webgl2: !!c.getContext('webgl2'), webgl: !!c.getContext('webgl') })),
      svgs: document.querySelectorAll('svg').length,
      images: document.querySelectorAll('img').length,
      animations: (document.getAnimations && document.getAnimations().length) || 0,
      scroll: [document.documentElement.scrollWidth, document.documentElement.scrollHeight]
    };
  })()`;
  let summary = null, evalResult = null;
  try {
    const r = await cdp.send('Runtime.evaluate', { expression: summaryExpr, returnByValue: true });
    summary = r.result?.value ?? null;
  } catch (e) { summary = { error: e.message }; }
  if (EVAL_JS) {
    try {
      const r = await cdp.send('Runtime.evaluate', { expression: EVAL_JS, returnByValue: true, awaitPromise: true });
      evalResult = r.result?.value ?? null;
      if (r.exceptionDetails) evalResult = { error: r.exceptionDetails.text || r.exceptionDetails.exception?.description };
    } catch (e) { evalResult = { error: e.message }; }
  }
  try { ws.close(); } catch (_) {}
  try { proc.kill('SIGKILL'); } catch (_) {}
  try { fs.rmSync(profile, { recursive: true, force: true }); } catch (_) {}

  const nonFaviconBad = badResponses.filter((r) => !/\/favicon\.ico(?:$|\?)/.test(r.url));
  const filteredConsoleErrors = consoleErrors.filter((e) => !(nonFaviconBad.length === 0 && /Failed to load resource/.test(e)));
  const report = {
    ok: pageErrors.length === 0 && filteredConsoleErrors.length === 0,
    url: URL_,
    viewport: [WIDTH, HEIGHT],
    shots,
    consoleErrors: filteredConsoleErrors.slice(0, 30),
    badResponses: badResponses.slice(0, 10),
    consoleWarnings: consoleWarnings.slice(0, 15),
    pageErrors: pageErrors.slice(0, 20),
    networkErrors: networkErrors.slice(0, 15),
    externalRequests: [...new Set(externalRequests)].slice(0, 20),
    summary,
    evalResult,
  };
  fs.writeFileSync(path.join(outDir, 'preview.json'), JSON.stringify(report, null, 1));
  process.stdout.write(JSON.stringify(report) + '\n');
  process.exit(0);
}

main().catch((e) => {
  process.stderr.write((e && e.stack || String(e)) + '\n');
  process.exit(1);
});
