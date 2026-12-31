// Async view-state race regressions for file preview and Flow Center.
// Pure browser fixture + stateful mock pywebview bridge only: no web server, no real model,
// no Python bridge, no desktop input. All races are driven by deferred bridge promises.
import assert from 'node:assert/strict';
import { existsSync } from 'node:fs';
import { join, resolve } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { chromium } from 'playwright';

const root = fileURLToPath(new URL('..', import.meta.url));
const html = pathToFileURL(resolve(process.argv[2] || join(root, 'desktop-agent/web/index.html'))).href;
const executablePath = [process.env.CHROME_PATH, chromium.executablePath(),
  join(process.env.LOCALAPPDATA || '', 'Google/Chrome/Application/chrome.exe'),
  'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe'].find(p => p && existsSync(p));
const browser = await chromium.launch({ headless: true, executablePath });
const page = await browser.newPage({ viewport: { width: 760, height: 640 }, reducedMotion: 'reduce', offline: true, serviceWorkers: 'block' });
page.setDefaultTimeout(8000);
const errors = [];
page.on('pageerror', e => errors.push(e.message));
await page.route(/^https?:/i, route => route.abort());

await page.addInitScript(() => {
  const st = window.testState = {
    ready: true, busy: false, phase: 'done', status: '已完成', status_kind: 'ok',
    model: { route: 'local', model: 'stub-local', ok: true }, routes: {}, network_mode: 'internet',
    mode: 'single', voice_enabled: true, voice_route: 'sensevoice', voice_auto_stop: true, voice_silence_ms: 500,
    voice_cloud_model: '原模型', voice_cloud_base_url: 'https://example.invalid', voice_hotwords: [],
    voice_smart_correction: true, voice_corrections: [], ui_edge_snap: true, execution_style: 'fluid',
    permanent_grant: { grantable: ['send', 'delete'], enabled: false, categories: [] },
    category_labels: { send: '发送消息', delete: '删除文件' },
    result: {
      ok: true, executed: 1, say: '已生成两份文件',
      files: [
        { path: 'C:/example/a.txt', name: 'a.txt', size: 12 },
        { path: 'C:/example/b.txt', name: 'b.txt', size: 34 },
      ],
    },
    reader: { key: 'reply-1', text: '已生成两份文件', expanded: false, font_size: 14, seq: 0, command: '' },
  };
  window.__calls = [];
  window.__overrides = {};
  const now = 1798000000;
  const mkDoc = (id, title, ver) => ({
    format: 'ds-flow/1.0', schema_version: 1, flow_id: id, version: ver, revision: 'rev-' + id,
    title, description: title + '说明', category: '办公报表', tags: [], favorite: false, is_tool: false, runnable: true,
    inputs_schema: { type: 'object', properties: {}, required: [], additionalProperties: false },
    param_ui: {}, triggers: [], steps: [{ type: 'step', id: 'n_' + id, name: '写入文件', tool: 'files_write', enabled: true, args: {} }],
  });
  const mkStats = (runs, ok) => ({
    runs, success_runs: ok, verified_runs: ok, failed_runs: runs - ok, debug_runs: 0, dry_runs: 0, cancelled_runs: 0,
    success_rate: runs ? ok / runs : null, last_run_at: runs ? now - 60 : null, last_ok: runs ? ok > 0 : null,
  });
  window.__flowData = {
    f_alpha: {
      doc: mkDoc('f_alpha', '阿尔法流程甲', 1), stats: mkStats(7, 5),
      runs: [{ run_id: 'run_alpha_1', flow_id: 'f_alpha', status: 'done', ok: true, verified: true, trigger: 'manual', started_at: now - 30, duration_ms: 120, version: 1, verified_count: 1 }],
    },
    f_beta: {
      doc: mkDoc('f_beta', '贝塔流程乙', 3), stats: mkStats(2, 1),
      runs: [{ run_id: 'run_beta_1', flow_id: 'f_beta', status: 'done', ok: true, verified: true, trigger: 'manual', started_at: now - 20, duration_ms: 80, version: 3, verified_count: 1 }],
    },
  };

  const bridge = {
    ready: () => structuredClone(window.testState),
    get_state: () => structuredClone(window.testState),
    resize_height: h => { window.testHeight = h; return { ok: true }; },
    script_list: () => ({ ok: true, scripts: [] }),
    list_profile_models: () => ({ ok: true, models: [] }),
    list_voice_input_devices: () => ({ ok: true, selected: '0', devices: [] }),
    preview_file: path => new Promise(resolve => {
      (window.__previews = window.__previews || []).push({ path, resolve });
    }),
    flow_list: () => ({ ok: true, flows: Object.values(window.__flowData).map(e => ({ ...e.doc })), categories: ['办公报表'], all_total: 2 }),
    flow_healing_config: () => ({ ok: true, local_enabled: true, ai_enabled: false, model_ready: true, notice: '' }),
    flow_get: fid => {
      const e = window.__flowData[fid];
      return { ok: true, flow: structuredClone(e.doc), parameters: [], stats: structuredClone(e.stats) };
    },
    flow_runs: fid => {
      const e = window.__flowData[fid];
      return { ok: true, runs: structuredClone(e.runs), stats: structuredClone(e.stats) };
    },
    flow_run_detail: (fid, runId) => ({ ok: true, run: { run_id: runId, flow_id: fid, version: 1, status: 'done', verified: true, trigger: 'manual', started_at: 1798000000, duration_ms: 50, steps_log: [] } }),
    flow_versions: fid => ({ ok: true, versions: [{ version: window.__flowData[fid].doc.version, change_note: '当前', updated_at: now, created_at: now }] }),
    flow_version_detail: () => ({ ok: true, diff: { summary: 'ok' } }),
    flow_healing_suggestions: () => ({ ok: true, suggestions: [] }),
    flow_schedules: fid => ({ ok: true, schedules: [] }),
    flow_debug_control: () => ({ ok: true, controller: { status: 'running', mode: 'step' } }),
    flow_debug_state: () => ({ ok: true, active: true, controller: { status: 'running' }, run_record: null, last_run: null }),
  };
  window.pywebview = { api: new Proxy(bridge, {
    get(obj, key) {
      return async (...args) => {
        if (key !== 'get_state') window.__calls.push([key, ...args]);
        if (window.__overrides[key]) return await window.__overrides[key](...args);
        return obj[key] ? await obj[key](...args) : { ok: true };
      };
    },
  }) };
});

const el = id => page.locator('#' + id);
const setBridgeState = async patch => {
  await page.evaluate(p => Object.assign(window.testState, p), patch);
  await page.waitForTimeout(260);
};
const openFlowCenter = async () => {
  await el('libraryBtn').click();
  await page.waitForSelector('#scriptLibrary:not(.hidden)');
  await el('openFlowCenterBtn').click();
  await page.waitForSelector('#flowCenter:not(.hidden)');
  await page.waitForSelector('.flow-card-item');
};
const openFlow = async fid => {
  await page.locator(`.flow-open-btn[data-flow-id="${fid}"]`).click();
  await page.waitForSelector('#flowDetailPane:not(.hidden)');
  await page.waitForFunction(id => window.__flowData && document.getElementById('flowDetailTitle')?.textContent === window.__flowData[id].doc.title, fid);
};
const test = async (name, fn) => {
  await page.goto(html);
  await page.waitForFunction(() => window.__agentTest?.ready() && !!window.__agentTest.state().model);
  try { await fn(); tests.push(true); console.log('PASS', name); }
  catch (e) { tests.push(false); console.error('FAIL', name, e.message.slice(0, 500)); }
};

const tests = [];
try {
  await test('file preview applies only the latest click when responses arrive out of order', async () => {
    await page.locator('.file-chip[data-path="C:/example/a.txt"]').click();
    await page.locator('.file-chip[data-path="C:/example/b.txt"]').click();
    await page.waitForFunction(() => (window.__previews || []).length === 2);
    await page.evaluate(() => {
      const list = window.__previews;
      const b = list.find(x => x.path === 'C:/example/b.txt');
      const a = list.find(x => x.path === 'C:/example/a.txt');
      b.resolve({ ok: true, kind: 'text', path: b.path, name: 'b.txt', size: 34, text: 'LATEST_CONTENT_B' });
      setTimeout(() => a.resolve({ ok: true, kind: 'text', path: a.path, name: 'a.txt', size: 12, text: 'STALE_CONTENT_A' }), 20);
    });
    await page.waitForTimeout(160);
    assert.ok(await el('filePreview').isVisible());
    assert.equal(await el('filePreviewName').innerText(), 'b.txt');
    assert.equal(await el('filePreviewBody').innerText(), 'LATEST_CONTENT_B');
  });

  await test('Escape during pending file preview cancels load so late response never reopens it', async () => {
    await page.locator('.file-chip[data-path="C:/example/a.txt"]').click();
    await page.waitForFunction(() => (window.__previews || []).length === 1);
    await page.keyboard.press('Escape');
    await page.evaluate(() => {
      const p = window.__previews[0];
      p.resolve({ ok: true, kind: 'text', path: p.path, name: 'a.txt', size: 12, text: 'LATE_AFTER_ESC' });
    });
    await page.waitForTimeout(180);
    assert.ok(await el('filePreview').isHidden());
    assert.equal((await el('filePreviewBody').innerText()).trim(), '');
  });

  await test('closing settings before flow_get resolves never reveals detail behind closed settings', async () => {
    await openFlowCenter();
    await page.evaluate(() => {
      window.__origGet = window.__overrides.flow_get;
      window.__slowGet = [];
      window.__overrides.flow_get = fid => new Promise(resolve => {
        window.__slowGet.push({ fid, resolve });
      });
    });
    await page.locator('.flow-card-item', { hasText: '阿尔法流程甲' }).click();
    await page.waitForFunction(() => (window.__slowGet || []).length === 1);
    await page.keyboard.press('Escape');
    await page.waitForFunction(() => !window.__agentTest.state().settingsOpen);
    await page.evaluate(() => {
      const e = window.__flowData.f_alpha;
      const p = window.__slowGet[0];
      p.resolve({ ok: true, flow: structuredClone(e.doc), parameters: [], stats: structuredClone(e.stats) });
    });
    await page.waitForTimeout(150);
    assert.ok(await el('flowDetailPane').isHidden());
    assert.ok(!(await el('flowListPane').getAttribute('class') || '').includes('hidden'));
    assert.equal(await page.evaluate(() => window.__agentTest.state().settingsOpen), false);
  });

  await test('reopening same flow ignores previous session runs and out-of-order run detail', async () => {
    await openFlowCenter();
    await openFlow('f_alpha');
    await el('flowTabRuns').click();
    await page.waitForFunction(() => document.querySelectorAll('#flowRunsList .flow-run-item').length === 1);
    await page.evaluate(() => {
      window.__runsCalls = [];
      window.__overrides.flow_runs = fid => new Promise(resolve => { window.__runsCalls.push({ fid, resolve }); });
    });
    await el('flowRunsRefreshBtn').click();
    await page.waitForFunction(() => (window.__runsCalls || []).length === 1);
    await el('flowDetailBackBtn').click();
    await page.waitForSelector('#flowListPane:not(.hidden)');
    await openFlow('f_alpha');
    await el('flowTabRuns').click();
    await page.waitForFunction(() => (window.__runsCalls || []).length === 2);
    await page.evaluate(() => {
      const [oldCall, newCall] = window.__runsCalls;
      newCall.resolve({ ok: true, runs: [{ run_id: 'run_FRESH_ALPHA', status: 'done', ok: true, trigger: 'manual', started_at: 1798000100, duration_ms: 66, version: 1, verified_count: 1 }], stats: { runs: 9, success_runs: 9, failed_runs: 0, success_rate: 1, last_run_at: 1798000100 } });
      setTimeout(() => oldCall.resolve({ ok: true, runs: [{ run_id: 'run_STALE_OLD_SESSION', status: 'error', ok: false, trigger: 'manual', started_at: 1798000000, duration_ms: 10, version: 1, verified_count: 0 }], stats: { runs: 99, success_runs: 0, failed_runs: 99, success_rate: 0 } }), 20);
    });
    await page.waitForTimeout(160);
    assert.equal(await page.locator('#flowRunsList .flow-run-item[data-run-id="run_FRESH_ALPHA"]').count(), 1);
    assert.equal(await page.locator('#flowRunsList .flow-run-item[data-run-id="run_STALE_OLD_SESSION"]').count(), 0);
    assert.ok((await el('flowDetailStats').innerText()).includes('9'));

    await page.evaluate(() => {
      window.__detailCalls = [];
      window.__overrides.flow_run_detail = (fid, runId) => new Promise(resolve => { window.__detailCalls.push({ runId, resolve }); });
      window.__runsDirect = [{ run_id: 'run_first', status: 'done', ok: true, trigger: 'manual', started_at: 1798000100, duration_ms: 10, version: 1, verified_count: 1 },
        { run_id: 'run_second', status: 'done', ok: true, trigger: 'manual', started_at: 1798000200, duration_ms: 12, version: 1, verified_count: 1 }];
      window.__overrides.flow_runs = () => ({ ok: true, runs: window.__runsDirect, stats: {} });
    });
    await el('flowRunsRefreshBtn').click();
    await page.waitForSelector('.flow-run-detail-btn[data-run-id="run_second"]');
    await page.locator('.flow-run-detail-btn[data-run-id="run_first"]').click();
    await page.locator('.flow-run-detail-btn[data-run-id="run_second"]').click();
    await page.waitForFunction(() => (window.__detailCalls || []).length === 2);
    await page.evaluate(() => {
      const [c1, c2] = window.__detailCalls;
      const mk = id => ({ ok: true, run: { run_id: id, version: 1, status: 'done', verified: true, trigger: 'manual', started_at: 1798000100, duration_ms: 50, steps_log: [] } });
      c2.resolve(mk(c2.runId));
      setTimeout(() => c1.resolve(mk(c1.runId)), 20);
    });
    await page.waitForTimeout(150);
    assert.match(await el('flowRunDetailTitle').innerText(), /run_second/);
  });

  await test('debug state refresh never overlaps in-flight polls and drops stale cross-flow status', async () => {
    await openFlowCenter();
    await openFlow('f_alpha');
    await page.evaluate(() => {
      window.__dbgInFlight = 0; window.__dbgMaxInFlight = 0; window.__dbgPending = [];
      window.__overrides.flow_debug_state = () => {
        window.__dbgInFlight += 1;
        window.__dbgMaxInFlight = Math.max(window.__dbgMaxInFlight, window.__dbgInFlight);
        return new Promise(resolve => {
          window.__dbgPending.push(payload => { window.__dbgInFlight -= 1; resolve(payload); });
        });
      };
    });
    await el('flowDbgStepBtn').click();
    await page.waitForFunction(() => (window.__dbgPending || []).length >= 1);
    await el('flowDbgStepBtn').dispatchEvent('click');
    await el('flowDbgStepBtn').dispatchEvent('click');
    await page.waitForTimeout(80);
    const maxInFlight = await page.evaluate(() => window.__dbgMaxInFlight);
    assert.equal(maxInFlight, 1, 'in-flight flow_debug_state polls must not overlap');
    await page.evaluate(() => {
      const p = window.__dbgPending.shift();
      p({ ok: true, active: true, controller: { status: 'running' }, run_record: null, last_run: null });
    });
    await page.waitForTimeout(80);
    // Fire one more refresh for alpha, then switch to beta before alpha responds.
    await el('flowDbgStepBtn').dispatchEvent('click');
    await page.waitForFunction(() => (window.__dbgPending || []).length >= 1);
    await el('flowDetailBackBtn').click();
    await openFlow('f_beta');
    await page.waitForTimeout(100);
    await page.evaluate(() => {
      for (const resolve of window.__dbgPending.splice(0)) {
        resolve({ ok: true, active: true, controller: { status: 'STALE_ALPHA_STATUS' }, run_record: null, last_run: null });
      }
    });
    await page.waitForTimeout(120);
    assert.doesNotMatch(await el('flowDebugStatus').innerText(), /STALE_ALPHA_STATUS/);
  });
} finally {
  console.log(`${tests.filter(Boolean).length}/${tests.length} passed; JS errors: ${JSON.stringify(errors)}`);
  await browser.close();
  if (errors.length || tests.includes(false) || tests.length !== 5) process.exitCode = 1;
}
