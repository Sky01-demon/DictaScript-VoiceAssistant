// Phase 4 product-level UI/UX + voice interaction regression (local file, offline).
// No permission prompts, microphone, OS input, real model or network. Images are
// only written when an output directory argument is supplied.
import assert from 'node:assert/strict';
import { existsSync, mkdirSync } from 'node:fs';
import { join, resolve } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { chromium } from 'playwright';

// Usage: node scripts/check-phase4-ux.mjs [html] [screenshot-dir]
// Passing one argument that is not an .html file is treated as the screenshot dir.
const arg2 = process.argv[2] || '';
const htmlArg = /\.html?$/i.test(arg2) ? arg2 : '';
const out = process.argv[3] || (htmlArg ? '' : arg2);
if (out) mkdirSync(out, { recursive: true });
const html = pathToFileURL(resolve(htmlArg || fileURLToPath(new URL('../desktop-agent/web/index.html', import.meta.url)))).href;
const executablePath = [process.env.CHROME_PATH, chromium.executablePath(),
  join(process.env.LOCALAPPDATA || '', 'Google/Chrome/Application/chrome.exe'),
  'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe'].find(p => p && existsSync(p));
const browser = await chromium.launch({ headless: true, executablePath });
const context = await browser.newContext({ viewport: { width: 632, height: 680 }, offline: true, serviceWorkers: 'block', reducedMotion: 'reduce' });
const page = await context.newPage();
const errors = [];
const external = [];
page.on('pageerror', e => errors.push(e.message));
page.on('request', r => { if (/^https?:/i.test(r.url())) external.push(r.url()); });
page.setDefaultTimeout(8000);
await page.route(/^https?:/, route => route.abort());

await page.addInitScript(() => {
  const now = Date.now() / 1000;
  const base = {
    ready: true, busy: false, phase: 'idle', status: '就绪 · 说一句话，或直接打字', status_kind: 'info',
    model: { route: 'cloud', model: '测试模型', ok: true }, routes: {}, network_mode: 'internet',
    model_profiles: {
      cloud: { route: 'cloud', provider: 'openai_compatible', base_url: '', model: '', key_set: false, timeout_sec: 60 },
      local: { route: 'local', provider: 'openai_compatible', base_url: 'http://127.0.0.1:11434/v1', model: '', key_set: false, timeout_sec: 60 },
    },
    execution_style: 'fluid', mode: 'single', continuous: false, listening_paused: false,
    voice_enabled: true, voice_route: 'sensevoice', voice_auto_stop: true, voice_silence_ms: 500,
    voice_endpoint_adaptive: true, voice_tts_enabled: false, voice_tts_speaking: false,
    voice_review_before_send: false, voice_cloud_model: '', voice_cloud_base_url: '', voice_cloud_key_set: false,
    voice_cloud_timeout_s: 12, voice_cloud_language: 'zh', voice_cloud_prompt: '', voice_input_device: '',
    voice_hotwords: [], voice_corrections: [], voice_smart_correction: false, voice_bubble_position: 'above',
    ui_edge_snap: true, ui_edge_auto_hide: false, ui_theme: 'dark', subtitle_size: 14,
    pointer_mode: 'independent', pointer_blocked: false,
    permanent_grant: { enabled: false, categories: [], grantable: ['send', 'delete', 'save_write', 'close'],
      excluded_by_default: ['payment', 'credential'], grantable_enabled: true },
    category_labels: { send: '发送/提交', delete: '删除/清空', payment: '支付/购买/转账', credential: '凭据/密码' },
    tool_labels: {}, tolerance: { verify_clicks: true, click_max_attempts: 1, click_verify_timeout_ms: 1500, open_window_timeout_ms: 6000 },
    history: [
      { id: 'h3', ts: now, instruction: '第三条：导出本月表格', reply: '已生成 月报.xlsx', ok: true, pending: false },
      { id: 'h2', ts: now - 60, instruction: '第二条：打开浏览器', reply: '', ok: false, pending: false },
      { id: 'h1', ts: now - 120, instruction: '第一条：打开计算器', reply: '已打开计算器', ok: true, pending: false },
    ],
    agent: { running: false, state: 'idle', phase: 'idle', current_tool: '', current_detail: '', recent_steps: [],
      elapsed_ms: 0, last_verified: null, steps_done: 0, model_calls: 0, cache_hits: 0, can_save_trace: false },
    reader: { key: '', text: '', expanded: false, font_size: 14, seq: 0, command: '' },
    result: null, plan: null, task: null, script_last: null, script_recording: { active: false },
  };
  const st = window.testState = structuredClone(base);
  window.testCalls = [];
  window.testPreview = {
    'C:/demo/商品清单.xlsx': { ok: true, kind: 'table', name: '商品清单.xlsx', path: 'C:/demo/商品清单.xlsx', size: 18240,
      sheet: '销售', sheets: ['销售', '说明'], rows_shown: 3, columns_shown: 3, truncated: false,
      rows: [['商品', '数量', '金额'], ['机械键盘', '3', '1197'], ['无线鼠标', '5', '645']],
      text: '商品\t数量\t金额\n机械键盘\t3\t1197\n无线鼠标\t5\t645' },
    'C:/demo/摘要.txt': { ok: true, kind: 'text', name: '摘要.txt', path: 'C:/demo/摘要.txt', size: 86, truncated: false,
      text: '本日共提取 32 条商品数据。\n<img src=x onerror="window.__p4xss=1"><script>window.__p4xss=2</script>' },
    'C:/demo/预览.png': { ok: true, kind: 'image', name: '预览.png', path: 'C:/demo/预览.png', size: 84, truncated: false, text: '',
      data_url: 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==' },
    'C:/demo/归档.zip': { ok: true, kind: 'binary', name: '归档.zip', path: 'C:/demo/归档.zip', size: 3200, truncated: false, text: '',
      hint: '此类型暂不支持内嵌预览，可在文件所在位置用对应应用打开。' },
  };
  const snapshot = () => structuredClone(st);
  let seq = 40;
  const bridge = {
    ready: snapshot,
    get_state: snapshot,
    resize_height: () => ({ ok: true }),
    set_ui_theme: t => {
      if (window.testThemeReject) return { ok: false, error: '主题未保存：disk' };
      st.ui_theme = t;
      return { ok: true, state: snapshot() };
    },
    set_subtitle_size: n => {
      if (window.testSubtitleReject) return { ok: false, error: '字号未保存：disk' };
      if (typeCheckBad(n)) return { ok: false, error: '字幕字号应在 12 到 24 之间' };
      st.subtitle_size = n;
      st.reader = { ...(st.reader || {}), font_size: n, seq: (st.reader?.seq || 0) + 1 };
      return { ok: true, state: snapshot() };
    },
    set_voice_preferences: (review, pause, adaptive) => {
      if (window.testPrefsReject) return { ok: false, error: '设置未保存：disk' };
      st.voice_review_before_send = review;
      st.voice_silence_ms = pause;
      if (adaptive !== undefined) st.voice_endpoint_adaptive = adaptive;
      return { ok: true, state: snapshot() };
    },
    set_voice_tts: on => { st.voice_tts_enabled = !!on; return { ok: true, state: snapshot() }; },
    submit: text => {
      st.busy = false; st.phase = 'done'; st.status = '已回复 · 未操作电脑'; st.status_kind = 'ok';
      st.result = { ok: true, route: 'fast', executed: 0, total: 0, run_id: 'run_' + (++seq), say: '已收到：' + text,
        error: '', error_code: '', cancelled: false, stop_reason: '', elapsed_ms: 8, checks: [], files: [] };
      st.reader = { key: 'reply-' + seq, text: '', expanded: false, font_size: st.subtitle_size || 14, seq: 1, command: '' };
      st.history = [{ id: 'h' + (++seq), ts: Date.now() / 1000, instruction: text, reply: '已收到：' + text, ok: true, pending: false }, ...st.history].slice(0, 24);
      return { ok: true };
    },
    script_save_result: run_id => {
      if (!st.result || st.result.run_id !== run_id || !st.result.can_save_script) return { ok: false, error: '没有可保存的操作' };
      st.result.can_save_script = false;
      st.script_last = { id: 'script-01', name: '商品整理', steps: 2 };
      st.phase = 'done'; st.status = '脚本已保存到脚本库'; st.status_kind = 'ok';
      return { ok: true, state: snapshot() };
    },
    set_compact: on => { st.compact = !!on; return { ok: true, state: snapshot() }; },
    set_mini: on => { st.mini = !!on; st.smooth_mini_edge = !!on && !window.testNoLayer; return { ok: true, state: snapshot() }; },
    set_mode: mode => { st.mode = mode; st.continuous = mode === 'continuous'; return { ok: true, state: snapshot() }; },
    set_continuous: on => { st.continuous = !!on; st.mode = on ? 'continuous' : 'single'; return { ok: true, state: snapshot() }; },
    stop: () => {
      st.busy = false; st.phase = 'idle'; st.status = '已停止'; st.status_kind = 'info';
      st.agent = { ...(st.agent || {}), running: false, state: 'idle', phase: 'idle', current_tool: '', current_detail: '' };
      return { ok: true };
    },
    voice_start: () => {
      if (st.voice_tts_speaking) {
        st.status = '正在打断播报，准备聆听…'; st.status_kind = 'thinking';
        return { ok: true, barge_in: true, state: snapshot() };
      }
      st.voice_recording = true; st.phase = 'recording'; st.mic_level = 0.25; st.vad_phase = 'listening'; st.voice_generation = (st.voice_generation || 0) + 1;
      st.status = '正在听…说完停顿约 0.5 秒会自动识别'; st.status_kind = 'thinking';
      return { ok: true, state: snapshot() };
    },
    voice_stop: () => { st.voice_recording = false; st.voice_busy = true; st.phase = 'thinking'; return { ok: true, state: snapshot() }; },
    voice_cancel: () => { st.voice_recording = false; st.phase = 'idle'; st.status = '已取消本次语音'; return { ok: true, state: snapshot() }; },
    preview_file: path => {
      if (window.testPreviewError) return { ok: false, error: window.testPreviewError };
      return window.testPreview[path] || { ok: false, error: '只能预览本次结果生成的文件或本机数据目录内的文件' };
    },
    list_voice_input_devices: () => ({ ok: true, selected: '0', devices: [{ index: 0, name: '测试麦克风', hostapi: 'WASAPI', rate: 48000 }] }),
    set_voice_input_device: () => ({ ok: true, state: snapshot() }),
    reader_control: (action, key) => {
      const r = st.reader;
      if (!key || r?.key !== key || st.busy || st.voice_review || st.phase === 'confirm') return { ok: false, error: '回答已更新' };
      if (['expand', 'collapse', 'next', 'prev', 'top', 'bottom', 'show'].includes(action)) r.expanded = action !== 'collapse';
      if (action === 'larger') r.font_size = Math.min(24, r.font_size + 2);
      if (action === 'smaller') r.font_size = Math.max(12, r.font_size - 2);
      r.command = action; r.seq++;
      return { ok: true, state: snapshot() };
    },
  };
  function typeCheckBad(n) { return typeof n !== 'number' || !Number.isInteger(n) || n < 12 || n > 24; }
  window.pywebview = { api: new Proxy(bridge, { get(obj, key) {
    return async (...args) => {
      if (!['get_state', 'ready', 'resize_height'].includes(key)) window.testCalls.push([key, ...args]);
      return obj[key] ? obj[key](...args) : { ok: true, state: snapshot() };
    };
  }}) };
});

const el = id => page.locator('#' + id);
const calls = (name = '') => page.evaluate(n => window.testCalls.filter(c => !n || c[0] === n), name);
const set = async (patch, wait = 380) => {
  await page.evaluate(p => Object.assign(window.testState, p), patch);
  await page.waitForTimeout(wait);
};
const shot = async (name) => {
  if (!out) return;
  await page.screenshot({ path: join(out, name + '.png'), animations: 'disabled' });
};
let count = 0, failed = 0;
async function test(name, fn) {
  count++;
  await page.setViewportSize({ width: 632, height: 680 });
  await page.evaluate(() => { try { localStorage.clear(); sessionStorage.clear(); } catch (e) {} }).catch(() => {});
  await page.goto(html);
  await page.waitForFunction(() => window.__agentTest?.ready());
  try {
    await fn();
    await page.waitForTimeout(60);
    const storage = await page.evaluate(() => [localStorage.length, sessionStorage.length]);
    assert.deepEqual(storage, [0, 0], '主题/历史/设置不得使用浏览器存储');
    console.log('PASS', name);
  } catch (e) {
    failed++;
    console.error('FAIL', name, String(e.message || e).slice(0, 550));
  }
}

// ============================================================ 1. theme tokens & toggle
await test('theme toggle calls real bridge, persists via backend state, and failure rolls back', async () => {
  assert.equal(await page.evaluate(() => window.__agentTest.theme()), 'dark');
  assert.equal(await el('themeBtnText').innerText(), '深色');
  // Dark theme restores pre-Phase-4 deep-blue glass gradients + ambient glow.
  const darkPanelStyle = await el('panel').evaluate(e => {
    const c = getComputedStyle(e);
    return { bgImage: c.backgroundImage, backdrop: c.backdropFilter };
  });
  assert.ok(darkPanelStyle.bgImage.includes('radial-gradient') && darkPanelStyle.bgImage.includes('linear-gradient'),
    '深色主面板应恢复深蓝玻璃渐变: ' + darkPanelStyle.bgImage);
  assert.ok(await page.locator('.ambient').evaluate(e => getComputedStyle(e).display === 'none'), '深色 ambient 层保持原版 block0 的 display:none');
  await el('themeBtn').click();
  await page.waitForFunction(() => document.documentElement.getAttribute('data-theme') === 'light');
  assert.deepEqual((await calls('set_ui_theme')).at(-1), ['set_ui_theme', 'light']);
  assert.equal(await el('themeBtnText').innerText(), '浅色');
  assert.equal(await page.evaluate(() => window.testState.ui_theme), 'light');
  // Light theme remains pure flat white without decorative gradients or ambient glow.
  assert.equal(await el('panel').evaluate(e => getComputedStyle(e).backgroundImage), 'none', '浅色主面板不得使用装饰渐变');
  assert.equal(await el('panel').evaluate(e => getComputedStyle(e).backgroundColor), 'rgb(255, 255, 255)');
  assert.ok(await page.locator('.ambient').evaluate(e => getComputedStyle(e).display === 'none'), '浅色保持无环境辉光层');
  // Same action through settings segmented control + active state.
  await el('settingsBtn').click();
  await page.locator('[data-section=windowPrefs]').click();
  await page.waitForTimeout(250);
  await el('themeDarkBtn').click();
  await page.waitForFunction(() => document.documentElement.getAttribute('data-theme') === 'dark');
  assert.deepEqual((await calls('set_ui_theme')).at(-1), ['set_ui_theme', 'dark']);
  assert.ok(await el('themeDarkBtn').evaluate(e => e.classList.contains('active')));
  // Backend refusal must keep the previous theme and surface an honest error.
  await page.evaluate(() => { window.testThemeReject = true; });
  await el('themeLightBtn').click();
  await page.waitForTimeout(300);
  assert.equal(await page.evaluate(() => window.__agentTest.theme()), 'dark');
  assert.equal(await page.evaluate(() => window.testState.ui_theme), 'dark');
  assert.match(await el('inputError').innerText(), /主题未保存/);
  await page.evaluate(() => { window.testThemeReject = false; });
  await el('themeLightBtn').click();
  await page.waitForFunction(() => document.documentElement.getAttribute('data-theme') === 'light');
  await el('settingsDone').click();
  await shot('p4-01-theme-light');
});

await test('dark and light token sets keep readable contrast and consistent accent', async () => {
  const contrast = await page.evaluate(() => {
    function parse(c) {
      const m = String(c).trim().match(/^#([0-9a-f]{6})$/i);
      if (m) return [0, 2, 4].map(i => parseInt(m[1].slice(i, i + 2), 16));
      const r = String(c).match(/rgba?\((\d+),\s*(\d+),\s*(\d+)/);
      return r ? [Number(r[1]), Number(r[2]), Number(r[3])] : [0, 0, 0];
    }
    function lum(rgb) {
      const a = rgb.map(v => { v /= 255; return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); });
      return 0.2126 * a[0] + 0.7152 * a[1] + 0.0722 * a[2];
    }
    function ratio(a, b) { const l1 = lum(parse(a)), l2 = lum(parse(b)); return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05); }
    function tokens() {
      const cs = getComputedStyle(document.documentElement);
      const get = n => cs.getPropertyValue(n).trim();
      return { surface: get('--p-surface'), text: get('--p-text'), text2: get('--p-text-2'), muted: get('--p-muted'),
        accent: get('--p-accent'), accentInk: get('--p-accent-ink'), ok: get('--p-ok'), warn: get('--p-warn'), err: get('--p-err'), line: get('--p-border') };
    }
    function audit() {
      const t = tokens();
      const pairs = { 'text/surface': ratio(t.text, t.surface), 'text2/surface': ratio(t.text2, t.surface), 'muted/surface': ratio(t.muted, t.surface),
        'accentInk/accent': ratio(t.accentInk, t.accent), 'ok/surface': ratio(t.ok, t.surface), 'warn/surface': ratio(t.warn, t.surface), 'err/surface': ratio(t.err, t.surface) };
      const pc = getComputedStyle(document.getElementById('panel'));
      return { t, pairs, min: Math.min(...Object.values(pairs)), panelBg: pc.backgroundColor, panelBgImage: pc.backgroundImage };
    }
    return { dark: audit(), setLight: (() => { const before = audit(); return before; })() };
  });
  assert.ok(contrast.dark.min >= 4.5, JSON.stringify(contrast.dark));
  assert.equal(contrast.dark.t.surface, '#11192e');
  assert.ok(contrast.dark.panelBgImage.includes('radial-gradient') && contrast.dark.panelBgImage.includes('linear-gradient'),
    '深色面板应使用玻璃渐变而非扁平底色: ' + contrast.dark.panelBgImage);
  await el('themeBtn').click();
  await page.waitForFunction(() => document.documentElement.getAttribute('data-theme') === 'light');
  const light = await page.evaluate(() => {
    const cs = getComputedStyle(document.documentElement);
    const get = n => cs.getPropertyValue(n).trim();
    function parse(c) { const m = String(c).trim().match(/^#([0-9a-f]{6})$/i); return m ? [0, 2, 4].map(i => parseInt(m[1].slice(i, i + 2), 16)) : String(c).match(/rgba?\((\d+),\s*(\d+),\s*(\d+)/).slice(1, 4).map(Number); }
    function lum(rgb) { const a = rgb.map(v => { v /= 255; return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); }); return 0.2126 * a[0] + 0.7152 * a[1] + 0.0722 * a[2]; }
    function ratio(a, b) { const l1 = lum(parse(a)), l2 = lum(parse(b)); return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05); }
    const t = { surface: get('--p-surface'), text: get('--p-text'), text2: get('--p-text-2'), muted: get('--p-muted'), accent: get('--p-accent'), accentInk: get('--p-accent-ink'), ok: get('--p-ok'), warn: get('--p-warn'), err: get('--p-err') };
    const pairs = { 'text/surface': ratio(t.text, t.surface), 'text2/surface': ratio(t.text2, t.surface), 'muted/surface': ratio(t.muted, t.surface), 'accentInk/accent': ratio(t.accentInk, t.accent), 'ok/surface': ratio(t.ok, t.surface), 'warn/surface': ratio(t.warn, t.surface), 'err/surface': ratio(t.err, t.surface) };
    return { t, pairs, min: Math.min(...Object.values(pairs)), panelBg: getComputedStyle(document.getElementById('panel')).backgroundColor, body: getComputedStyle(document.body).backgroundColor };
  });
  assert.ok(light.min >= 4.5, JSON.stringify(light));
  assert.equal(light.t.surface, '#ffffff');
  assert.equal(light.panelBg, 'rgb(255, 255, 255)');
  assert.equal(light.body, 'rgb(238, 241, 246)');
});

// ============================================================ 2. history bar (Spotlight-like)
await test('history button, ArrowUp/Down, click-to-fill and Enter submit use real backend history', async () => {
  assert.equal((await el('historyBtn').getAttribute('aria-expanded')), 'false');
  await el('cmdInput').press('ArrowUp');
  await page.waitForFunction(() => !document.getElementById('historyPopover').classList.contains('hidden'));
  assert.equal(await el('cmdInput').inputValue(), '第三条：导出本月表格');
  assert.equal(await el('historyBtn').getAttribute('aria-expanded'), 'true');
  assert.equal(await page.locator('#historyList .history-item').count(), 3);
  const popTop = await el('historyPopover').evaluate(e => e.getBoundingClientRect().top);
  const compBottom = await el('composer').evaluate(e => e.getBoundingClientRect().bottom);
  assert.ok(popTop >= compBottom, 'history popover must open below the composer');
  await el('cmdInput').press('ArrowUp');
  assert.equal(await el('cmdInput').inputValue(), '第二条：打开浏览器');
  await el('cmdInput').press('ArrowUp');
  assert.equal(await el('cmdInput').inputValue(), '第一条：打开计算器');
  assert.equal(await page.locator('#historyList .history-item.active').count(), 1);
  await el('cmdInput').press('ArrowDown');
  assert.equal(await el('cmdInput').inputValue(), '第二条：打开浏览器');
  await el('cmdInput').press('ArrowDown');
  assert.equal(await el('cmdInput').inputValue(), '第三条：导出本月表格');
  await el('cmdInput').press('ArrowDown');
  assert.equal(await el('cmdInput').inputValue(), '');
  // Esc closes only the popover, never calls stop.
  await page.keyboard.press('Escape');
  assert.ok(await el('historyPopover').isHidden());
  assert.deepEqual(await calls('stop'), []);
  assert.equal(await el('cmdInput').inputValue(), '');
  // A typed draft is protected until the popover is deliberately opened.
  await el('cmdInput').fill('我的草稿');
  await el('cmdInput').press('ArrowUp');
  assert.equal(await el('cmdInput').inputValue(), '我的草稿');
  assert.ok(await el('historyPopover').isHidden());
  await el('historyBtn').click();
  await el('cmdInput').press('ArrowUp');
  assert.equal(await el('cmdInput').inputValue(), '第三条：导出本月表格');
  await el('cmdInput').press('ArrowDown');
  assert.equal(await el('cmdInput').inputValue(), '我的草稿');
  // Clicking a row fills the input and closes; Enter then performs the real submit.
  await page.locator('#historyList .history-item').nth(1).click();
  assert.equal(await el('cmdInput').inputValue(), '第二条：打开浏览器');
  assert.ok(await el('historyPopover').isHidden());
  await el('cmdInput').press('Enter');
  await page.waitForFunction(() => window.testCalls.some(c => c[0] === 'submit'));
  assert.deepEqual((await calls('submit')).at(-1), ['submit', '第二条：打开浏览器']);
  await page.waitForFunction(() => window.testState.history[0].instruction === '第二条：打开浏览器');
  await el('cmdInput').press('ArrowUp');
  assert.equal(await el('cmdInput').inputValue(), '第二条：打开浏览器');
  assert.match(await page.locator('#historyList .history-item').first().getAttribute('class'), /\bok\b/);
  assert.doesNotMatch(await page.locator('#historyList .history-item').first().getAttribute('class'), /\bfail\b/);
  assert.deepEqual(await calls('stop'), []);
  await shot('p4-02-history');
});

await test('history separates finished-unverified from pending and refreshes the same entry', async () => {
  const now = Date.now() / 1000;
  const rows = [
    { id: 'p1', ts: now, instruction: '正在执行的指令', reply: '', ok: null, pending: true },
    { id: 'u1', ts: now - 1, instruction: '已结束但结果未核实的指令', reply: '已派发 · 目标结果未核实', ok: null, pending: false },
    { id: 's1', ts: now - 2, instruction: '成功的指令', reply: '完成', ok: true, pending: false },
    { id: 'f1', ts: now - 3, instruction: '失败的指令', reply: '失败', ok: false, pending: false },
  ];
  await set({ history: rows });
  await page.waitForFunction(expected => window.__agentTest.historyItems().join('|') === expected,
    rows.map(r => r.instruction).join('|'));
  await el('historyBtn').click();
  await page.waitForFunction(() => document.querySelectorAll('#historyList .history-item').length === 4);

  const items = page.locator('#historyList .history-item');
  const classes = await items.evaluateAll(els => els.map(e => e.className));
  assert.match(classes[0], /\bpending\b/);
  assert.match(classes[1], /\bunverified\b/);
  assert.doesNotMatch(classes[1], /\bpending\b/);
  assert.match(classes[2], /\bok\b/);
  assert.match(classes[3], /\bfail\b/);
  assert.deepEqual(await page.locator('#historyList .history-mark').allTextContents(), ['…', '?', '✓', '✕']);
  assert.deepEqual(await page.evaluate(() => window.__agentTest.historyStates().map(x => [x.state, x.mark, x.label])),
    [['pending', '…', '执行中'], ['unverified', '?', '结果未核实'], ['ok', '✓', '成功'], ['fail', '✕', '失败']]);
  assert.equal(await items.nth(1).getAttribute('aria-label'), '结果未核实：已结束但结果未核实的指令');
  assert.equal(await page.getByRole('option', { name: '结果未核实：已结束但结果未核实的指令' }).count(), 1);
  const markColors = await page.locator('#historyList .history-mark').evaluateAll(els => els.map(e => getComputedStyle(e).color));
  assert.notEqual(markColors[1], markColors[0], 'unverified mark must be visually distinct from pending');
  await shot('p4-02b-history-states');

  // Clicking a history row still only fills the instruction draft.
  await items.nth(1).click();
  assert.equal(await el('cmdInput').inputValue(), '已结束但结果未核实的指令');
  assert.ok(await el('historyPopover').isHidden());
  assert.deepEqual(await calls('submit'), []);
  assert.deepEqual(await calls('send_review'), []);

  // The same row can finish without a verified outcome on a later poll.
  await el('cmdInput').fill('');
  await el('historyBtn').click();
  await page.waitForFunction(() => document.querySelectorAll('#historyList .history-item').length === 4);
  const finished = rows.map((r, i) => i === 0
    ? { ...r, pending: false, ok: null, reply: '已派发 · 目标结果未核实' } : r);
  await set({ history: finished }, 600);
  await page.waitForFunction(() => {
    const first = document.querySelector('#historyList .history-item');
    return first && first.classList.contains('unverified') && !first.classList.contains('pending') &&
      first.querySelector('.history-mark')?.textContent === '?';
  });
  assert.equal(await page.locator('#historyList .history-item').first().getAttribute('aria-label'),
    '结果未核实：正在执行的指令');
  assert.equal(await page.locator('#historyList .history-item').nth(1).getAttribute('aria-label'),
    '结果未核实：已结束但结果未核实的指令');
  await shot('p4-02c-history-transition');
});

await test('Ctrl+K focuses the command input, closes settings and works in compact mode', async () => {
  await page.evaluate(() => document.activeElement?.blur());
  await page.keyboard.press('Control+K');
  assert.equal(await page.evaluate(() => document.activeElement?.id), 'cmdInput');
  await el('settingsBtn').click();
  await page.waitForTimeout(250);
  assert.ok(await el('settingsView').isVisible());
  await page.keyboard.press('Control+K');
  assert.ok(await el('settingsView').isHidden());
  await page.waitForFunction(() => document.activeElement?.id === 'cmdInput');
  await el('collapseBtn').click();
  await page.waitForFunction(() => !document.getElementById('compactView').classList.contains('hidden'));
  await page.evaluate(() => { document.getElementById('compactInput').blur(); });
  await page.keyboard.press('Control+K');
  assert.equal(await page.evaluate(() => document.activeElement?.id), 'compactInput');
  // Compact bar has ArrowUp/Down history and Enter send.
  await el('compactInput').fill('紧凑草稿');
  await el('compactInput').press('ArrowUp');
  assert.equal(await el('compactInput').inputValue(), '紧凑草稿', '紧凑输入框中的草稿同样不被历史覆盖');
  await el('compactInput').fill('');
  await el('compactInput').press('ArrowUp');
  assert.equal(await el('compactInput').inputValue(), '第三条：导出本月表格');
  await el('compactInput').press('ArrowDown');
  assert.equal(await el('compactInput').inputValue(), '');
  await el('compactInput').press('ArrowUp');
  await el('compactInput').press('Enter');
  await page.waitForFunction(() => window.testCalls.some(c => c[0] === 'submit'));
  assert.deepEqual((await calls('submit')).at(-1), ['submit', '第三条：导出本月表格']);
});

// ============================================================ 3. activity timeline
await test('execution timeline shows concise friendly steps, current action and verifiable counts only', async () => {
  await set({
    busy: true, phase: 'executing', status: '正在执行智能任务…', status_kind: 'thinking',
    agent: { running: true, state: 'running', phase: 'act', current_tool: 'browser_snapshot',
      current_detail: '准备执行：读取页面：https://example.invalid/secret-path', steps_done: 2, elapsed_ms: 3100,
      recent_steps: [
        { seq: 1, tool: 'browser_open', ok: true, verified: true, elapsed_ms: 520, brief: '商品列表 · 淘宝', args: { url: 'https://secret.invalid' }, error: 'SECRET_ERR' },
        { seq: 2, tool: 'browser_extract', ok: true, verified: true, elapsed_ms: 240, brief: '32 条数据', output: { text: 'PRIVATE_PAGE_TEXT' } },
      ] },
  }, 500);
  assert.ok(await el('activityHost').isVisible());
  const text = await el('activityHost').innerText();
  assert.match(text, /执行过程/);
  assert.match(text, /已打开 商品列表 · 淘宝/);
  assert.match(text, /已提取 32 条数据/);
  assert.match(text, /正在读取页面内容/);
  assert.match(text, /已核实 2 步/);
  assert.doesNotMatch(text, /browser_open|browser_snapshot|browser_extract|准备执行|SECRET_ERR|secret\.invalid|PRIVATE_PAGE_TEXT|\{|\}/);
  assert.equal(await page.locator('#activityHost button').count(), 0, '运行中不堆叠新按钮');
  assert.match(await el('compactStatus').innerText(), /正在读取页面内容/);
  await shot('p4-03-activity-running');
  // An ok step whose own verifier did not confirm must not be counted as "已核实".
  await page.evaluate(() => { window.testState.agent.recent_steps[1].verified = false; });
  await page.waitForFunction(() => document.getElementById('activityHost').textContent.includes('回执待核实'));
  assert.match(await el('activityHost').innerText(), /已核实 1 步 · 1 步回执待核实/);
  await page.evaluate(() => { window.testState.agent.recent_steps[1].verified = true; });
  // Next tool becomes the single current line; prior rows remain.
  await set({ agent: { ...(await page.evaluate(() => window.testState.agent)), current_tool: 'office_sheet_write',
    current_detail: '准备执行：写入表格数据：月报.xlsx' } }, 300);
  assert.match(await el('activityHost').innerText(), /正在生成 Excel/);
  assert.equal(await page.locator('#activityHost .act-now').count(), 1);
  // Paused state never pretends to be running.
  await set({ agent: { ...(await page.evaluate(() => window.testState.agent)), state: 'paused', phase: 'paused' } }, 300);
  assert.match(await el('activityHost').innerText(), /已暂停/);
});

await test('completed task shows save hint, real file cards and zero duplicate save buttons', async () => {
  await set({
    busy: false, phase: 'done', status: '已完成并核实 3 个工具步骤 · 本地工具链（0 次模型调用）', status_kind: 'ok',
    agent: { running: false, state: 'completed', phase: 'complete', current_tool: '', current_detail: '', steps_done: 3, elapsed_ms: 4200,
      recent_steps: [
        { seq: 1, tool: 'browser_open', ok: true, verified: true, elapsed_ms: 520, brief: '商品列表 · 淘宝' },
        { seq: 2, tool: 'browser_extract', ok: true, verified: true, elapsed_ms: 240, brief: '32 条数据' },
        { seq: 3, tool: 'office_sheet_write', ok: true, verified: true, elapsed_ms: 680, brief: '月报.xlsx' },
      ] },
    result: { ok: true, route: 'agent_core', executed: 3, total: 3, run_id: 'run_done_1', say: '已生成 月报.xlsx，共 32 条数据。',
      error: '', error_code: '', cancelled: false, stop_reason: '', elapsed_ms: 4200, checks: [{ ok: true, verified: true, detail: '月报.xlsx 写入成功' }],
      can_save_script: true, files: [
        { name: '商品清单.xlsx', path: 'C:/demo/商品清单.xlsx', size: 18240 },
        { name: '摘要.txt', path: 'C:/demo/摘要.txt', size: 86 },
      ] },
    reader: { key: 'reply-done-1', text: '', expanded: false, font_size: 14, seq: 1, command: '' },
  }, 500);
  const text = await el('activityHost').innerText();
  assert.match(text, /执行结果/);
  assert.match(text, /已生成 月报\.xlsx/);
  assert.match(text, /任务已完成，可以保存为脚本/);
  assert.match(text, /3 \/ 3 步完成/);
  assert.equal(await el('activityHost').locator('button').count(), 0, '完成提示只给一句提示，不复制保存按钮');
  assert.ok(await el('saveResultScript').isVisible());
  assert.ok(await el('saveResultScript').isEnabled());
  assert.equal(await page.locator('#resultFiles .file-chip').count(), 2);
  assert.match(await el('resultFiles').innerText(), /商品清单\.xlsx/);
  assert.match(await el('resultFiles').innerText(), /18 KB/);
  // The real save button calls the real bridge once and the hint updates with state.
  await el('saveResultScript').click();
  await page.waitForFunction(() => window.testCalls.some(c => c[0] === 'script_save_result'));
  assert.deepEqual((await calls('script_save_result')).at(-1), ['script_save_result', 'run_done_1']);
  await page.waitForFunction(() => document.getElementById('saveResultScript').classList.contains('hidden'));
  await page.waitForTimeout(250);
  assert.match(await el('activityHost').innerText(), /任务已完成/);
  await shot('p4-04-activity-completed');
});

await test('failed step, failed task and idle/legacy states render honestly without fabricated steps', async () => {
  // Legacy busy state (no agent journal) must not invent steps or add a block.
  await set({ busy: true, phase: 'thinking', status: '正在理解指令…', status_kind: 'thinking', result: null, agent: null }, 450);
  assert.equal((await el('activityHost').innerText()).trim(), '');
  assert.ok(await el('activityHost').isHidden());
  await set({ busy: false, phase: 'idle', status: '就绪', status_kind: 'info', agent: null }, 400);
  assert.equal((await el('activityHost').innerText()).trim(), '');
  // Partial failure: the failed step is marked, no success claim.
  await set({
    busy: false, phase: 'error', status: '部分动作未完成', status_kind: 'error',
    agent: { running: false, state: 'failed', phase: 'complete', current_tool: '', current_detail: '', steps_done: 1, elapsed_ms: 900,
      recent_steps: [
        { seq: 1, tool: 'files_write', ok: true, verified: true, elapsed_ms: 120, brief: '摘要.txt' },
        { seq: 2, tool: 'browser_click', ok: false, verified: false, elapsed_ms: 300, brief: '' },
      ] },
    result: { ok: false, route: 'agent_core', executed: 1, run_id: 'run_fail', say: '', error: '点击目标未找到', error_code: 'E_NOT_FOUND',
      checks: [], can_save_script: false, files: [] },
    reader: { key: 'reply-fail', text: '', expanded: false, font_size: 14, seq: 1, command: '' },
  }, 450);
  const t = await el('activityHost').innerText();
  assert.match(t, /执行中断/);
  assert.match(t, /已写入 摘要\.txt/);
  assert.match(t, /未完成：点击页面元素/);
  assert.doesNotMatch(t, /任务已完成，可以保存为脚本|可以保存为脚本/);
  assert.ok(await el('saveResultScript').isHidden());
  assert.ok(await el('resultFiles').isHidden());
  assert.equal(await page.locator('#resultFiles .file-chip').count(), 0);
});

// ============================================================ 4. file preview
await test('file cards open read-only previews for table/text/image/binary; errors and Esc never stop tasks', async () => {
  await set({
    busy: false, phase: 'done', status: '已完成', status_kind: 'ok',
    result: { ok: true, route: 'agent_core', executed: 2, run_id: 'run_files', say: '文件已生成。', error: '', error_code: '',
      cancelled: false, checks: [], can_save_script: false,
      files: [
        { name: '商品清单.xlsx', path: 'C:/demo/商品清单.xlsx', size: 18240 },
        { name: '摘要.txt', path: 'C:/demo/摘要.txt', size: 86 },
        { name: '预览.png', path: 'C:/demo/预览.png', size: 84 },
        { name: '归档.zip', path: 'C:/demo/归档.zip', size: 3200 },
      ] },
    reader: { key: 'reply-files', text: '', expanded: false, font_size: 14, seq: 1, command: '' },
  }, 450);
  assert.equal(await page.locator('#resultFiles .file-chip').count(), 4);
  assert.ok(await el('filePreview').isHidden());

  // Table preview: rendered as real table cells, no raw TSV-only blob.
  await page.locator('#resultFiles .file-chip').nth(0).click();
  await page.waitForFunction(() => !document.getElementById('filePreview').classList.contains('hidden'));
  assert.equal(await el('filePreviewName').innerText(), '商品清单.xlsx');
  assert.match(await el('filePreviewMeta').innerText(), /表格/);
  assert.match(await el('filePreviewMeta').innerText(), /工作表 销售/);
  assert.equal(await page.locator('#filePreviewBody table.fp-table tr').count(), 3);
  assert.equal(await page.locator('#filePreviewBody table.fp-table td').first().innerText(), '机械键盘');
  assert.match(await el('filePreviewFoot').innerText(), /只读预览 · 不会修改文件/);
  assert.deepEqual((await calls('preview_file')).at(-1), ['preview_file', 'C:/demo/商品清单.xlsx']);
  await shot('p4-05-preview-table');
  await el('filePreviewClose').click();
  assert.ok(await el('filePreview').isHidden());

  // Text preview: untrusted markup is shown literally, never parsed as HTML.
  await page.locator('#resultFiles .file-chip').nth(1).click();
  await page.waitForFunction(() => !document.getElementById('filePreview').classList.contains('hidden'));
  assert.equal(await page.locator('#filePreviewBody .fp-text').count(), 1);
  assert.match(await el('filePreviewBody').innerText(), /<img src=x onerror=/);
  assert.equal(await page.locator('#filePreviewBody img').count(), 0);
  assert.equal(await page.locator('#filePreviewBody script').count(), 0);
  assert.equal(await page.evaluate(() => window.__p4xss), undefined);
  await page.keyboard.press('Escape');
  assert.ok(await el('filePreview').isHidden());
  assert.deepEqual(await calls('stop'), [], 'Esc 关闭预览不得停止任务');

  // Image preview uses the backend-provided data URL.
  await page.locator('#resultFiles .file-chip').nth(2).click();
  await page.waitForFunction(() => !document.getElementById('filePreview').classList.contains('hidden'));
  const img = page.locator('#filePreviewBody img.fp-image');
  assert.equal(await img.count(), 1);
  assert.match(await img.getAttribute('src'), /^data:image\/png;base64,/);
  await el('filePreviewClose').click();

  // Binary preview gives metadata + honest hint, never pretends to render.
  await page.locator('#resultFiles .file-chip').nth(3).click();
  await page.waitForFunction(() => !document.getElementById('filePreview').classList.contains('hidden'));
  assert.match(await el('filePreviewBody').innerText(), /暂不支持内嵌预览/);
  await el('filePreviewClose').click();

  // A rejected preview is surfaced as an honest error and opens nothing.
  await page.evaluate(() => { window.testPreviewError = '只能预览本次结果生成的文件或本机数据目录内的文件'; });
  await page.locator('#resultFiles .file-chip').nth(0).click();
  await page.waitForTimeout(300);
  assert.ok(await el('filePreview').isHidden());
  assert.match(await el('inputError').innerText(), /只能预览/);
  await page.evaluate(() => { window.testPreviewError = ''; });
  // No files => no dead preview buttons.
  await set({ result: { ok: true, route: 'fast', executed: 0, run_id: 'run_nofile', say: '只是回复。', error: '', checks: [], files: [] } }, 350);
  assert.ok(await el('resultFiles').isHidden());
  assert.equal(await page.locator('#resultFiles .file-chip').count(), 0);
});

// ============================================================ 5. voice interaction UI
await test('voice settings drive adaptive endpoint, subtitle size, TTS toggle and persist with rollback', async () => {
  await set({
    busy: false, phase: 'done', status: '已完成', status_kind: 'ok',
    result: { ok: true, route: 'fast', executed: 0, run_id: 'run_reader', say: '这是一段用于验证字幕字号联动的回答。', error: '', checks: [], files: [] },
    reader: { key: 'reply-reader', text: '', expanded: false, font_size: 14, seq: 1, command: '' },
  }, 400);
  await el('settingsBtn').click();
  await page.locator('[data-section=voicePrefs]').click();
  await page.waitForTimeout(300);
  assert.ok(await el('voiceAdaptive').isChecked());
  await el('voiceAdaptive').uncheck();
  await page.waitForFunction(() => window.testCalls.some(c => c[0] === 'set_voice_preferences'));
  assert.deepEqual((await calls('set_voice_preferences')).at(-1), ['set_voice_preferences', false, 500, false]);
  assert.equal(await page.evaluate(() => window.testState.voice_endpoint_adaptive), false);
  assert.ok(await el('voiceAdaptive').isEnabled());
  await shot('p4-06-settings-voice');

  // Subtitle size from settings -> backend -> reader + floating caption source state.
  await page.locator('[data-section=windowPrefs]').click();
  await page.waitForTimeout(300);
  assert.equal(await el('subtitleSize').inputValue(), '14');
  await el('subtitleSize').selectOption('20');
  await page.waitForFunction(() => window.testCalls.some(c => c[0] === 'set_subtitle_size'));
  assert.deepEqual((await calls('set_subtitle_size')).at(-1), ['set_subtitle_size', 20]);
  await page.waitForFunction(() => window.testState.subtitle_size === 20);
  assert.equal(await page.evaluate(() => window.testState.reader.font_size), 20);
  assert.match(await el('settingsMsg').innerText(), /字幕字号已设为 20 px/);
  await el('settingsDone').click();
  await page.waitForFunction(() => getComputedStyle(document.getElementById('readerText')).fontSize === '20px');
  assert.equal(await el('readerSize').innerText(), '20');
  await shot('p4-07-subtitle-20');

  // TTS toggle reflects barge-in wording and persists through bridge.
  await el('settingsBtn').click();
  await page.locator('[data-section=windowPrefs]').click();
  await page.waitForTimeout(250);
  assert.match(await el('voiceTtsToggle').innerText(), /语音播报：关/);
  await el('voiceTtsToggle').click();
  await page.waitForFunction(() => window.testState.voice_tts_enabled === true);
  assert.deepEqual((await calls('set_voice_tts')).at(-1), ['set_voice_tts', true]);
  assert.match(await el('voiceTtsToggle').innerText(), /可点说话打断/);
  // Failed preference/subtitle writes roll back visible controls with an error.
  await page.locator('[data-section=voicePrefs]').click();
  await page.waitForTimeout(250);
  await page.evaluate(() => { window.testPrefsReject = true; });
  await el('voiceAdaptive').click();
  await page.waitForTimeout(300);
  assert.equal(await page.evaluate(() => window.testState.voice_endpoint_adaptive), false);
  assert.ok(await el('voiceAdaptive').isChecked() === false);
  assert.match(await el('settingsMsg').innerText(), /设置未保存/);
  await page.evaluate(() => { window.testPrefsReject = false; });
  await page.locator('[data-section=windowPrefs]').click();
  await page.waitForTimeout(250);
  await page.evaluate(() => { window.testSubtitleReject = true; });
  await el('subtitleSize').selectOption('16');
  await page.waitForTimeout(300);
  assert.equal(await el('subtitleSize').inputValue(), '20');
  assert.match(await el('settingsMsg').innerText(), /字号未保存/);
  await page.evaluate(() => { window.testSubtitleReject = false; });
});

await test('barge-in affordance, live microphone meter and mini/compact voice states reflect real state', async () => {
  // Idle -> speech playing: mic is an enabled "interrupt speech" control.
  await set({ busy: false, phase: 'done', status: '已完成 1 个动作', status_kind: 'ok', voice_tts_speaking: true,
    voice_tts_enabled: true, result: { ok: true, route: 'fast', executed: 1, run_id: 'run_tts', say: '播报内容', error: '', checks: [], files: [] } }, 450);
  assert.equal(await el('micText').innerText(), '打断播报');
  assert.ok(await el('micBtn').isEnabled());
  assert.match(await el('voiceHint').innerText(), /播报中 · 点说话打断/);
  assert.match(await el('micBtn').getAttribute('aria-label'), /打断播报/);
  assert.ok(await el('miniView').count() === 1);
  await el('micBtn').click();
  await page.waitForFunction(() => window.testCalls.some(c => c[0] === 'voice_start'));
  await page.waitForFunction(() => document.getElementById('micText').textContent === '打断中…');
  assert.ok(await el('micBtn').isDisabled());
  assert.equal(await page.evaluate(() => window.testState.voice_tts_speaking), true);
  // Real recording state drives live level meter and VAD labels.
  await set({ voice_tts_speaking: false, voice_recording: true, voice_generation: 7, phase: 'recording',
    status: '正在听…', status_kind: 'thinking', mic_level: 0.25, vad_phase: 'listening', busy: false }, 500);
  await page.waitForFunction(() => document.getElementById('micText').textContent === '说完了');
  assert.equal(await el('vadLabel').innerText(), '正在听…');
  assert.equal(await el('micLevelFill').evaluate(e => e.style.width), '25%');
  const bars1 = await page.locator('#voiceMark .wave-glyph i').evaluateAll(els => els.map(e => e.style.transform));
  assert.ok(bars1.some(t => t.includes('scaleY')), JSON.stringify(bars1));
  await set({ mic_level: 0.85, vad_phase: 'speaking' }, 450);
  await page.waitForFunction(() => document.getElementById('micLevelFill').style.width === '85%');
  assert.equal(await el('vadLabel').innerText(), '正在听你说…');
  const bars2 = await page.locator('#voiceMark .wave-glyph i').evaluateAll(els => els.map(e => e.style.transform));
  assert.notDeepEqual(bars2, bars1, '实时音量必须驱动可见波形');
  assert.match(await el('vadTip').innerText(), /停顿 0\.5 秒后识别/);
  assert.equal(await el('panel').evaluate(e => e.classList.contains('listening')), true);
  // Compact bar shows the current agent action + progress line while working.
  await set({ voice_recording: false, voice_generation: 7, phase: 'executing', status: '正在执行智能任务…', status_kind: 'thinking', busy: true,
    mic_level: 0, agent: { running: true, state: 'running', phase: 'act', current_tool: 'office_sheet_write', current_detail: '', steps_done: 1, elapsed_ms: 1000,
      recent_steps: [{ seq: 1, tool: 'browser_extract', ok: true, verified: true, elapsed_ms: 200, brief: '32 条数据' }] } }, 450);
  await el('collapseBtn').click();
  await page.waitForFunction(() => !document.getElementById('compactView').classList.contains('hidden'));
  assert.equal(await el('compactView').getAttribute('data-state'), 'working');
  assert.match(await el('compactStatus').innerText(), /正在生成 Excel/);
  assert.ok(await el('compactStopBtn').isVisible());
  assert.match(await el('compactView').evaluate(e => getComputedStyle(e, '::after').backgroundImage), /gradient/);
  await shot('p4-08-compact-working');
  await el('compactStopBtn').click();
  await page.waitForFunction(() => window.testCalls.some(c => c[0] === 'stop'));
  assert.deepEqual((await calls('stop')).at(-1), ['stop']);
  await page.waitForFunction(() => window.testAgentStopped !== false && window.testState.phase === 'idle');
  assert.equal(await el('compactView').getAttribute('data-state'), 'idle');
});

await test('mic test details separate endpoint wait from ASR time and omit inapplicable diagnostics', async () => {
  await el('settingsBtn').click();
  await page.locator('[data-section=voicePrefs]').click();
  await page.waitForTimeout(250);
  const base = {
    ok: true, text: '测试文字', engine: 'sensevoice', model: '测试模型',
    duration_sec: 2.69, elapsed_ms: 80,
  };
  for (const [threshold, tail] of [[350, 352], [500, 512], [620, 640]]) {
    await set({
      voice_test_result: {
        ...base,
        endpoint: {stop_reason: 'endpoint', detection_path: 'silero', adaptive: true,
          threshold_ms: threshold, tail_silence_ms: tail},
      },
    }, 360);
    const diag = await el('voiceMicTestDiagnostics').innerText();
    assert.match(diag, /静音断句/, diag);
    assert.match(diag, /检测路径：Silero VAD/, diag);
    assert.ok(diag.includes(`断句阈值 ${threshold} ms（自适应）`), diag);
    assert.ok(diag.includes(`实际尾静音 ${tail} ms`), diag);
    assert.match(await el('voiceMicTestResult').innerText(), /识别耗时 80 ms/);
  }
  // Disabling adaptive shows the fixed threshold actually used.
  await set({
    voice_test_result: {
      ...base,
      endpoint: {stop_reason: 'endpoint', detection_path: 'silero', adaptive: false,
        threshold_ms: 500, tail_silence_ms: 512},
    },
  }, 360);
  assert.ok((await el('voiceMicTestDiagnostics').innerText()).includes('断句阈值 500 ms（固定）'));
  // Fallback path is labelled honestly and decode time is a child of ASR time.
  await set({
    voice_test_result: {
      ...base, decode_ms: 60,
      endpoint: {stop_reason: 'endpoint', detection_path: 'fallback', adaptive: true,
        threshold_ms: 350, tail_silence_ms: 360},
    },
  }, 360);
  assert.match(await el('voiceMicTestDiagnostics').innerText(), /备用检测（WebRTC\/RMS）/);
  assert.match(await el('voiceMicTestResult').innerText(), /识别耗时 80 ms（解码 60 ms）/);
  // Max-duration and manual stops omit threshold and actual tail silence.
  for (const [reason, label] of [['max', '达到最长录音'], ['manual', '手动停止']]) {
    await set({voice_test_result: {
      ...base,
      endpoint: {stop_reason: reason, detection_path: 'silero'},
    }}, 360);
    const diag = await el('voiceMicTestDiagnostics').innerText();
    assert.ok(diag.includes(label), diag);
    assert.doesNotMatch(diag, /断句阈值|实际尾静音/, diag);
    assert.match(await el('voiceMicTestResult').innerText(), /识别耗时 80 ms/);
  }
  // Old/retry results without endpoint data keep ASR time but show no endpoint line.
  await set({voice_test_result: base}, 360);
  assert.equal((await el('voiceMicTestDiagnostics').innerText()).trim(), '');
  assert.match(await el('voiceMicTestResult').innerText(), /识别耗时 80 ms/);
  await set({voice_test_result: {ok: false, error: '识别失败', duration_sec: 1.0}}, 360);
  assert.equal((await el('voiceMicTestDiagnostics').innerText()).trim(), '');
  assert.match(await el('voiceMicTestResult').innerText(), /测试失败：识别失败/);
});

// ============================================================ 6. mini orb states
await test('mini floating orb distinguishes idle/listen/think/act/error/paused/tts states with real signal attributes', async () => {
  await page.setViewportSize({ width: 56, height: 56 });
  await set({ mini: true, smooth_mini_edge: true, compact: false, busy: false, phase: 'idle', status: '就绪', status_kind: 'info',
    voice_tts_speaking: false, voice_recording: false, voice_busy: false, agent: null }, 500);
  await el('miniView').waitFor();
  assert.equal(await el('miniView').getAttribute('data-signal'), 'idle');
  assert.ok(await el('miniView').evaluate(e => e.classList.contains('smooth-edge')));
  assert.equal(await el('panel').evaluate(e => getComputedStyle(e).backgroundColor), 'rgba(0, 0, 0, 0)');
  assert.equal(await el('miniView').evaluate(e => getComputedStyle(e, '::after').display), 'none');
  assert.match(await el('miniView').getAttribute('aria-label'), /语音助手/);
  await page.screenshot({ path: out ? join(out, 'p4-09-mini-idle.png') : undefined, omitBackground: true, animations: 'disabled' }).catch(() => {});
  // Listen: real mic_level drives mini bars; running data attribute set.
  await set({ voice_recording: true, voice_generation: 9, phase: 'recording', mic_level: 0.7, vad_phase: 'speaking' }, 450);
  await page.waitForFunction(() => document.getElementById('miniView').dataset.signal === 'listen');
  assert.match(await el('miniView').getAttribute('aria-label'), /正在听/);
  assert.equal(await el('miniView').evaluate(e => e.hasAttribute('data-working')), false, '聆听不是工作态');
  assert.ok(await el('miniView').evaluate(e => e.hasAttribute('data-continuous')) === false);
  const miniBars = await page.locator('#miniView .wave-glyph i').evaluateAll(els => els.map(e => e.style.transform));
  assert.ok(miniBars.some(t => t.includes('scaleY')), JSON.stringify(miniBars));
  if (out) await page.screenshot({ path: join(out, 'p4-10-mini-listen.png'), omitBackground: true, animations: 'disabled' });
  // Decode / think / act / error / paused / done states.
  const transitions = [
    [{ voice_recording: false, voice_busy: true, phase: 'thinking', busy: false }, 'decode', /正在识别/],
    [{ voice_busy: false, busy: true, phase: 'executing', agent: { running: true, state: 'running', phase: 'act', current_tool: 'browser_snapshot' } }, 'act', /正在执行/],
    [{ busy: true, phase: 'thinking', agent: { running: true, state: 'running', phase: 'think' } }, 'think', /正在思考/],
    [{ busy: false, phase: 'error', status_kind: 'error', status: '出错了', agent: null }, 'error', /操作出错/],
    [{ phase: 'recording', voice_recording: false, voice_busy: false, busy: false, continuous: true, listening_paused: true, status_kind: 'info' }, 'paused', /聆听已暂停/],
  ];
  for (const [patch, signal, label] of transitions) {
    await set(patch, 420);
    await page.waitForFunction(s => document.getElementById('miniView').dataset.signal === s, signal);
    assert.equal(await el('miniView').getAttribute('data-signal'), signal);
    assert.match(await el('miniView').getAttribute('aria-label'), label);
    if (signal === 'act') assert.ok(await el('miniView').evaluate(e => e.hasAttribute('data-symbol')));
  }
  // TTS playing is visible on the orb via a real attribute, not a fake wave.
  await set({ continuous: false, listening_paused: false, voice_recording: false, busy: false, phase: 'done', status_kind: 'ok',
    voice_tts_speaking: true, voice_tts_enabled: true, result: { ok: true, executed: 0, say: '播报中', run_id: 'r-tts' } }, 420);
  await page.waitForFunction(() => document.getElementById('miniView').hasAttribute('data-tts'));
  assert.match(await el('miniView').getAttribute('aria-label'), /正在播报/);
  await set({ voice_tts_speaking: false, phase: 'idle', status: '就绪', status_kind: 'info', result: null }, 350);
  await page.setViewportSize({ width: 632, height: 680 });
  // Restore full view for later tests; set_mini(false) is the same bridge the click uses.
  await set({ mini: false }, 500);
  assert.ok(await el('mainView').isVisible());
});

// ============================================================ 7. layout / zoom / accessibility
await test('light and dark themes fit 320/360/421/510/632 widths with activity and files present', async () => {
  const doneState = {
    busy: false, phase: 'done', status: '已完成并核实 3 个工具步骤', status_kind: 'ok',
    agent: { running: false, state: 'completed', phase: 'complete', current_tool: '', current_detail: '', steps_done: 3, elapsed_ms: 4200,
      recent_steps: [
        { seq: 1, tool: 'browser_open', ok: true, verified: true, elapsed_ms: 520, brief: '商品列表 · 淘宝' },
        { seq: 2, tool: 'browser_extract', ok: true, verified: true, elapsed_ms: 240, brief: '32 条数据' },
        { seq: 3, tool: 'office_sheet_write', ok: true, verified: true, elapsed_ms: 680, brief: '月报.xlsx' },
      ] },
    result: { ok: true, route: 'agent_core', executed: 3, run_id: 'run_resp', say: '已把提取到的 32 条商品数据整理成表格并保存。',
      error: '', error_code: '', checks: [], can_save_script: true, files: [
        { name: '商品清单.xlsx', path: 'C:/demo/商品清单.xlsx', size: 18240 },
        { name: '一个非常长的结果文件名称用于验证窄窗口省略显示.xlsx', path: 'C:/demo/一个非常长的结果文件名称用于验证窄窗口省略显示.xlsx', size: 81920 },
      ] },
    reader: { key: 'reply-resp', text: '', expanded: false, font_size: 14, seq: 1, command: '' },
  };
  for (const theme of ['dark', 'light']) {
    await set({ ...doneState, ui_theme: theme }, 420);
    for (const width of [632, 510, 421, 360, 320]) {
      await page.setViewportSize({ width, height: 760 });
      await page.waitForTimeout(260);
      const bodyOverflow = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth);
      assert.ok(bodyOverflow <= 1, `${theme} ${width}: body overflow ${bodyOverflow}`);
      for (const sel of ['#panel', '#composer', '#resultHost', '.activity-card', '#resultHost .res', '#statusbar', '#modeRow']) {
        const box = await page.locator(sel).first().boundingBox();
        assert.ok(box && box.x >= -1 && box.x + box.width <= width + 1, `${theme} ${width} ${sel} clipped: ${JSON.stringify(box)}`);
      }
      const act = await page.locator('.activity-card').boundingBox();
      assert.ok(act && act.x >= -1 && act.x + act.width <= width + 1);
      if (width === 320) await shot(`p4-11-${theme}-320`);
    }
    await page.setViewportSize({ width: 632, height: 760 });
    await page.waitForTimeout(200);
    await shot(`p4-12-${theme}-done`);
  }
  // Settings pages in light theme at narrow widths, no horizontal overflow.
  await set({ ...doneState, ui_theme: 'light', busy: false }, 300);
  for (const width of [632, 360, 320]) {
    await page.setViewportSize({ width, height: 720 });
    await page.waitForTimeout(250);
    await el('settingsBtn').click();
    await page.locator('[data-section=windowPrefs]').click();
    await page.waitForTimeout(250);
    let overflow = await page.evaluate(() => {
      const sv = document.getElementById('settingsView');
      return { doc: document.documentElement.scrollWidth - innerWidth, sv: sv.scrollWidth - sv.clientWidth };
    });
    assert.ok(overflow.doc <= 1 && overflow.sv <= 1, `light settings window ${width}: ${JSON.stringify(overflow)}`);
    if (width === 320) await shot('p4-13-settings-light-320');
    await page.locator('[data-section=voicePrefs]').click();
    await page.waitForTimeout(300);
    overflow = await page.evaluate(() => {
      const sv = document.getElementById('settingsView');
      return { doc: document.documentElement.scrollWidth - innerWidth, sv: sv.scrollWidth - sv.clientWidth };
    });
    assert.ok(overflow.doc <= 1 && overflow.sv <= 1, `light settings voice ${width}: ${JSON.stringify(overflow)}`);
    const box = await el('voiceMicTest').boundingBox();
    assert.ok(box && box.x >= -1 && box.x + box.width <= width + 1, `voice button clipped at ${width}`);
    await el('settingsDone').click();
    await page.waitForTimeout(200);
  }
  // Every visible button in the home/settings shell has a meaningful accessible name.
  const nameless = await page.evaluate(() => Array.from(document.querySelectorAll('button')).filter(b => {
    const r = b.getBoundingClientRect();
    if (!r.width || !r.height || b.closest('.hidden')) return false;
    const name = (b.getAttribute('aria-label') || b.title || b.textContent || '').trim();
    return !name;
  }).map(b => b.id || b.className));
  assert.deepEqual(nameless, [], '不允许出现无名称/无效按钮');
});

await test('high-DPI scale (deviceScaleFactor 2) renders sharp layout and both themes', async () => {
  const hi = await browser.newContext({ viewport: { width: 632, height: 680 }, deviceScaleFactor: 2,
    offline: true, serviceWorkers: 'block', reducedMotion: 'reduce' });
  await hi.addInitScript(() => {
    // Reuse the same minimal mock on the high-DPI page.
    const st = window.testState = { ready: true, busy: false, phase: 'idle', status: '就绪', status_kind: 'info',
      model: { route: 'cloud', model: '测试模型', ok: true }, routes: {}, network_mode: 'internet', mode: 'single',
      voice_enabled: true, voice_route: 'sensevoice', voice_auto_stop: true, voice_silence_ms: 500, voice_endpoint_adaptive: true,
      voice_tts_enabled: false, voice_tts_speaking: false, voice_review_before_send: false, voice_bubble_position: 'above',
      ui_edge_snap: true, ui_edge_auto_hide: false, ui_theme: 'dark', subtitle_size: 14, history: [],
      permanent_grant: { enabled: false, categories: [], grantable: [] }, reader: { key: '', text: '', expanded: false, font_size: 14, seq: 0, command: '' },
      agent: { running: false, state: 'idle', phase: 'idle', current_tool: '', current_detail: '', recent_steps: [], elapsed_ms: 0 } };
    const snapshot = () => structuredClone(st);
    window.pywebview = { api: new Proxy({
      ready: snapshot, get_state: snapshot, resize_height: () => ({ ok: true }),
      set_ui_theme: t => { st.ui_theme = t; return { ok: true, state: snapshot() }; },
      list_voice_input_devices: () => ({ ok: true, selected: '0', devices: [] }),
    }, { get(o, k) { return async (...a) => o[k] ? o[k](...a) : { ok: true, state: snapshot() }; } }) };
  });
  const hp = await hi.newPage();
  await hp.goto(html);
  await hp.waitForFunction(() => window.__agentTest?.ready());
  assert.equal(await hp.evaluate(() => devicePixelRatio), 2);
  await hp.locator('#themeBtn').click();
  await hp.waitForFunction(() => document.documentElement.getAttribute('data-theme') === 'light');
  assert.ok(await hp.locator('#composer').isVisible());
  assert.equal(await hp.evaluate(() => document.documentElement.scrollWidth - innerWidth), 0);
  if (out) await hp.screenshot({ path: join(out, 'p4-14-hidpi-light.png'), animations: 'disabled' });
  await hi.close();
});

console.log(`${count - failed}/${count} passed; JS errors: ${JSON.stringify(errors)}; HTTP requests: ${external.length}`);
if (errors.length || external.length || failed) process.exitCode = 1;
await browser.close();
