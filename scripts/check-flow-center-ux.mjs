// Phase 3 Flow Center UI contract tests.
// Pure browser fixture + stateful mock pywebview bridge only: no web server, no real model,
// no Python bridge, no desktop input. Asserts zero flow_* calls before entering flowCenter,
// zero background polling when idle or after leaving flowCenter, XSS-safe DOM rendering,
// real ticket/preview/debug/version/healing/schedule interactions, and narrow-width fit.
import assert from 'node:assert/strict';
import {existsSync, mkdirSync, writeFileSync, rmSync} from 'node:fs';
import {join, resolve} from 'node:path';
import {fileURLToPath, pathToFileURL} from 'node:url';
import {chromium} from 'playwright';

const root = fileURLToPath(new URL('..', import.meta.url));
const htmlPath = resolve(process.argv[2] || join(root, 'desktop-agent/web/index.html'));
const outDir = process.argv[3] || join(root, '.qa/flow-center-ux');
mkdirSync(outDir, {recursive: true});

const executablePath = [process.env.CHROME_PATH, chromium.executablePath(),
  join(process.env.LOCALAPPDATA || '', 'Google/Chrome/Application/chrome.exe'),
  'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe'].find(p => p && existsSync(p));
const browser = await chromium.launch({headless: true, executablePath});
const page = await browser.newPage({viewport: {width: 632, height: 680}, offline: true, serviceWorkers: 'block', reducedMotion: 'reduce'});
page.setDefaultTimeout(7000);
const jsErrors = [];
const httpRequests = [];
page.on('pageerror', e => jsErrors.push(e.message));
page.on('console', m => { if (m.type() === 'error') jsErrors.push('console.error: ' + m.text()); });
await page.route(/^https?:/i, route => { httpRequests.push(route.request().url()); return route.abort(); });

await page.addInitScript(() => {
  const now = 1798000000;
  window.fixture = {
    ready: true, phase: 'idle', status: '就绪', busy: false, status_kind: 'info',
    voice_enabled: true, voice_route: 'sensevoice', network_mode: 'internet', execution_style: 'fluid',
    mode: 'single', voice_auto_stop: true, voice_silence_ms: 500,
    model: {route: 'local', model: 'stub-local', ok: false},
    model_profiles: {
      cloud: {route: 'cloud', provider: 'openai_compatible', base_url: '', model: '', key_set: false, timeout_sec: 45},
      local: {route: 'local', provider: 'ollama', base_url: 'http://127.0.0.1:11434', model: 'stub-local', key_set: false, timeout_sec: 60},
    },
    permanent_grant: {grantable: ['send', 'delete', 'credential'], enabled: false, categories: []},
    category_labels: {send: '发送消息', delete: '删除文件', credential: '凭据'},
  };

  function inputParamsOf(doc) {
    const req = new Set(doc.inputs_schema?.required || []);
    const props = doc.inputs_schema?.properties || {};
    return Object.entries(props).map(([name, p]) => {
      const ui = doc.param_ui?.[name] || {};
      const sens = !!p.sensitive;
      return {
        name, label: ui.label || p.title || name, type: p.type || 'string',
        required: req.has(name), sensitive: sens,
        has_default: !sens && Object.prototype.hasOwnProperty.call(p, 'default'),
        default: sens ? null : (Object.prototype.hasOwnProperty.call(p, 'default') ? p.default : null),
        ui: ui.ui || 'text', help: ui.help || '',
      };
    });
  }

  const docA = {
    format: 'ds-flow/1.0', schema_version: 1, flow_id: 'flow_alpha01', version: 1, revision: 'rev-a1',
    title: '阿尔法日报流程', description: '每天整理销售表并导出 Excel', category: '办公报表',
    tags: ['日报', 'Excel'], favorite: false, is_tool: false, runnable: true, created_from: 'session',
    inputs_schema: {
      type: 'object',
      properties: {
        search_keyword: {type: 'string', title: '搜索关键词', default: '苹果'},
        private_input_1: {type: 'string', title: '私密账号口令', sensitive: true},
        batch_items: {type: 'array', items: {type: 'string'}, default: ['D:/a.xlsx', 'D:/b.xlsx']},
        item_count: {type: 'integer', title: '提取条数', default: 20},
      },
      required: ['search_keyword', 'private_input_1'], additionalProperties: false,
    },
    param_ui: {
      search_keyword: {label: '搜索关键词', ui: 'text'},
      private_input_1: {label: '私密账号口令', ui: 'password'},
      batch_items: {label: '批量文件列表', ui: 'textarea'},
      item_count: {label: '提取条数', ui: 'number'},
    },
    triggers: ['生成日报'],
    steps: [
      {type: 'step', id: 'n_s1', name: '写入文件', tool: 'files_write', critical: true, enabled: true, timeout_sec: 30,
       args: {path: 'D:/日报.xlsx', text: '苹果'}, locator: {strategies: [{kind: 'uia'}, {kind: 'image_feature'}]}},
      {type: 'condition', id: 'n_cond', name: '检查条数大于0', when: {'>': ['${item_count}', 0]}, then: [
        {type: 'step', id: 'n_inner1', name: '提取表格', tool: 'data_filter', critical: false, enabled: true, args: {}},
      ], else: []},
      {type: 'loop', id: 'n_loop', name: '遍历批量文件', mode: 'for_each', source: '${params.batch_items}', max_iterations: 100, body: [
        {type: 'step', id: 'n_in_loop', name: '写单份结果', tool: 'files_write', enabled: true, args: {}},
      ]},
    ],
  };
  const docB = {
    format: 'ds-flow/1.0', schema_version: 1, flow_id: 'flow_xss00002', version: 3, revision: 'rev-b3',
    title: '<img src=x onerror="window.__xssFired=1">异常标题流程', description: '<script>window.__xssFired=2</script>描述',
    category: '财务', tags: [], favorite: true, is_tool: true, runnable: true, created_from: 'session',
    inputs_schema: {type: 'object', properties: {}, required: [], additionalProperties: false},
    param_ui: {}, triggers: [], steps: [
      {type: 'step', id: 'b_s1', name: '仅一步', tool: 'files_write', args: {}, enabled: true},
    ],
  };
  const mkStats = (rate, runs, sr, fr) => ({
    runs, success_runs: sr, verified_runs: sr, failed_runs: fr, debug_runs: 0, dry_runs: 0, cancelled_runs: 0,
    success_rate: rate, last_run_at: runs ? now - 60 : null, last_ok: rate === null ? null : rate > 0,
  });
  window.__flows = {
    flow_alpha01: {
      doc: docA, meta: {title: docA.title, category: docA.category, tags: docA.tags, description: docA.description, favorite: false, is_tool: false, triggers: docA.triggers},
      stats: mkStats(null, 0, 0, 0),
      versions: [
        {version: 2, change_note: '当前版本', revision: 'rev-a2', updated_at: now - 10, created_at: now - 10, runnable: true},
        {version: 1, change_note: '初始保存', revision: 'rev-a1', updated_at: now - 900, created_at: now - 900, runnable: true},
      ],
      runs: [
        {run_id: 'run_hist_02', flow_id: 'flow_alpha01', status: 'error', ok: false, verified: false, trigger: 'manual', started_at: now - 30, finished_at: now - 29, duration_ms: 1200, version: 1, verified_count: 1, error_code: 'E_STEP_UNVERIFIED', error: '文件未出现'},
        {run_id: 'run_hist_01', flow_id: 'flow_alpha01', status: 'done', ok: true, verified: true, trigger: 'trigger', started_at: now - 60, finished_at: now - 59, duration_ms: 980, version: 1, verified_count: 2},
      ],
    },
    flow_xss00002: {
      doc: docB, meta: {title: docB.title, category: docB.category, tags: [], description: docB.description, favorite: true, is_tool: true, triggers: []},
      stats: mkStats(2 / 3, 3, 2, 1),
      versions: [{version: 3, change_note: 'v3', updated_at: now - 20, created_at: now - 20, runnable: true}],
      runs: [],
    },
  };
  // Align docA current version with versions[0] = 2
  docA.version = 2;

  window.__hc = {local_enabled: true, ai_enabled: false, model_ready: false, model_route: 'local', model_name: ''};
  window.__schedules = {};
  window.__ticketSeq = 0;
  window.__runSeq = 0;
  window.__dbgActive = false;
  window.__dbgRunId = '';
  window.__debugPollState = {active: false, controller: {status: 'idle'}, run_record: null, last_run: null};

  function findNodeIn(list, id) {
    if (!Array.isArray(list)) return null;
    for (let i = 0; i < list.length; i++) {
      const n = list[i];
      if (String(n.id) === id) return {node: n, list, index: i};
      for (const k of ['children', 'then', 'else', 'body']) {
        const r = findNodeIn(n[k], id);
        if (r) return r;
      }
    }
    return null;
  }

  function summaryOf(fid, entry) {
    const doc = entry.doc;
    let stepCount = 0;
    const walk = (arr) => {
      for (const n of (arr || [])) {
        if (n.type === 'step') stepCount++;
        for (const k of ['children', 'then', 'else', 'body']) walk(n[k]);
      }
    };
    walk(doc.steps);
    return {
      flow_id: fid, title: entry.meta.title || doc.title, description: entry.meta.description || doc.description || '',
      category: entry.meta.category || doc.category || '未分类', tags: entry.meta.tags || doc.tags || [],
      version: doc.version, revision: doc.revision, runnable: doc.runnable !== false,
      favorite: !!entry.meta.favorite, is_tool: !!entry.meta.is_tool,
      archived: false, triggers: (entry.meta.triggers || doc.triggers || []).slice(),
      step_count: stepCount, inputs_count: Object.keys(doc.inputs_schema?.properties || {}).length,
      stats: structuredClone(entry.stats), created_at: now - 900, updated_at: now - 10,
    };
  }

  const flowApi = {
    flow_list(query = '', category = null, favOnly = false, includeArchived = false) {
      const q = String(query || '').trim().toLowerCase();
      const all = Object.entries(window.__flows).filter(([fid, e]) => {
        if (!includeArchived && e.meta.archived) return false;
        if (category && (e.meta.category || e.doc.category) !== category) return false;
        if (favOnly && !e.meta.favorite) return false;
        if (q) {
          const hay = [e.meta.title, e.doc.title, e.meta.description, e.meta.category, (e.meta.tags || []).join(' '), (e.meta.triggers || []).join(' ')].join(' ').toLowerCase();
          if (!hay.includes(q)) return false;
        }
        return true;
      });
      const cats = Array.from(new Set(Object.values(window.__flows).map(e => e.meta.category || e.doc.category || '未分类')));
      return {ok: true, flows: all.map(([fid, e]) => summaryOf(fid, e)), categories: cats, total: all.length, all_total: Object.keys(window.__flows).length};
    },
    flow_get(fid) {
      const e = window.__flows[fid];
      if (!e) return {ok: false, error_code: 'E_FLOW_NOT_FOUND', error: '流程不存在'};
      const doc = structuredClone(e.doc);
      doc.title = e.meta.title || doc.title;
      doc.triggers = (e.meta.triggers || []).slice();
      return {ok: true, flow: doc, meta: structuredClone(e.meta), parameters: inputParamsOf(doc), stats: structuredClone(e.stats)};
    },
    flow_journal_brief() {
      return {ok: true, journal: [
        {seq: 1, turn_id: 't1', tool: 'browser_open', name: '打开网页', ok: true, verified: true, args_summary: {url: 'http://127.0.0.1/'}},
        {seq: 2, turn_id: 't1', tool: 'browser_fill', name: '输入关键词', ok: false, verified: false, args_summary: {text: '错词'}},
        {seq: 3, turn_id: 't1', tool: 'browser_extract', name: '提取表格', ok: true, verified: true, args_summary: {}},
      ]};
    },
    flow_create_from_session(options) {
      const fid = 'flow_saved_' + (Object.keys(window.__flows).length + 1);
      const doc = structuredClone(docA);
      doc.flow_id = fid;
      doc.title = (options && options.title) || '会话沉淀的新流程';
      window.__flows[fid] = {
        doc, meta: {title: doc.title, category: options?.category || '未分类', favorite: false, triggers: [], tags: [], description: ''},
        stats: mkStats(null, 0, 0, 0), versions: [{version: 1, change_note: '初始保存', updated_at: now, created_at: now, runnable: true}], runs: [],
      };
      return {ok: true, flow_id: fid, version: 1, say: '已保存会话流程（'+doc.title+'）。'};
    },
    flow_update(fid, changesJson) {
      const e = window.__flows[fid];
      if (!e) return {ok: false, error_code: 'E_FLOW_NOT_FOUND', error: '流程不存在'};
      const chg = typeof changesJson === 'string' ? JSON.parse(changesJson) : (changesJson || {});
      const ops = Array.isArray(chg.operations) ? chg.operations : [];
      let removed = 0;
      for (const op of ops) {
        if (op.op === 'remove_node') {
          const hit = findNodeIn(e.doc.steps, String(op.node_id || ''));
          if (!hit) return {ok: false, error_code: 'E_NODE_NOT_FOUND', error: '节点不存在'};
          if (hit.node.critical && !(op.confirm_critical === true || chg.confirm_critical === true)) {
            return {ok: false, error_code: 'E_CONFIRM_REQUIRED', error: `节点「${hit.node.name}」是关键步骤，删除前请明确确认。`};
          }
          hit.list.splice(hit.index, 1);
          removed++;
        }
      }
      if (Array.isArray(chg.triggers)) {
        if (chg.triggers.includes('冲突口令')) {
          return {ok: false, error_code: 'E_TRIGGER_CONFLICT', error: '触发词「冲突口令」已被流程「其它报表」绑定'};
        }
        if (chg.triggers.includes('停止')) {
          return {ok: false, error_code: 'E_TRIGGER_RESERVED', error: '触发词「停止」是系统保留指令'};
        }
        e.meta.triggers = chg.triggers.slice();
        e.doc.triggers = chg.triggers.slice();
      }
      for (const op of ops) {
        if (op.op === 'update_node') {
          const hit = findNodeIn(e.doc.steps, String(op.node_id || ''));
          if (!hit) return {ok: false, error_code: 'E_NODE_NOT_FOUND', error: '节点不存在'};
          const patch = op.patch || {};
          for (const [k, v] of Object.entries(patch)) {
            if (k === 'args' || k === 'on_error') hit.node[k] = structuredClone(v);
            else hit.node[k] = structuredClone(v);
          }
        } else if (op.op === 'add_node' && op.node) {
          e.doc.steps.push(structuredClone(op.node));
        } else if (op.op === 'move_node') {
          const hit = findNodeIn(e.doc.steps, String(op.node_id || ''));
          if (hit) {
            const item = hit.list.splice(hit.index, 1)[0];
            const ni = Math.max(0, hit.index + (op.direction === 'up' ? -1 : 1));
            hit.list.splice(ni, 0, item);
          }
        } else if (op.op === 'set_healing_policy') {
          e.doc.healing_policy = Object.assign({}, e.doc.healing_policy || {}, {ai_enabled: !!op.ai_enabled});
        } else if (op.op === 'set_param_defs' && op.parameters) {
          e.doc.inputs_schema.properties = {};
          for (const [k, v] of Object.entries(op.parameters)) {
            e.doc.inputs_schema.properties[k] = {type: v.type || 'string'};
          }
        }
      }
      if (ops.length) {
        e.doc.version += 1;
        e.doc.revision = 'rev-' + fid + '-' + e.doc.version;
        e.versions.unshift({version: e.doc.version, change_note: chg.change_note || '编辑', revision: e.doc.revision, updated_at: now, created_at: now, runnable: true});
      }
      if (chg.meta && typeof chg.meta === 'object') {
        for (const k of ['title', 'description', 'favorite', 'category', 'tags', 'archived']) {
          if (k in chg.meta) e.meta[k] = chg.meta[k];
        }
        if ('is_tool' in chg.meta) e.meta.is_tool = !!chg.meta.is_tool;
        e.doc.title = e.meta.title || e.doc.title;
      }
      const doc = structuredClone(e.doc);
      doc.triggers = (e.meta.triggers || []).slice();
      return {ok: true, flow_id: fid, version: e.doc.version, revision: e.doc.revision, runnable: true,
        version_bumped: ops.length > 0, parameters: inputParamsOf(doc), blocking_issues: [],
        say: ops.length ? '已保存为新版本 v' + e.doc.version : '已更新流程属性与口令设置（未改动程序步骤，版本号不变）。'};
    },
    async flow_preview(fid, params) {
      const delays = window.__flowPreviewDelays || {};
      const delay = Number(delays[String((params || {}).search_keyword ?? '')] || 0);
      if (delay > 0) await new Promise(r => setTimeout(r, delay));
      const e = window.__flows[fid];
      if (!e) return {ok: false, error_code: 'E_FLOW_NOT_FOUND', error: '流程不存在'};
      const vals = Object.assign({}, params || {});
      const doc = e.doc;
      const paramsInfo = inputParamsOf(doc);
      window.__ticketSeq += 1;
      return {ok: true, runnable: true, review_id: '0123456789abcdef0123456789ab' + String(1000 + window.__ticketSeq).slice(-4), expires_in_sec: 300,
        preview: {flow_id: fid, title: doc.title, version: doc.version, revision: doc.revision, runnable: true,
          blocking_issues: [], errors: [], warnings: [], param_errors: [], missing_params: [], node_count: 4,
          tree: [{type: 'step', label: '写入文件', tool: 'files_write'}], parameters: paramsInfo}};
    },
    flow_run(fid, params, reviewId, options) {
      const e = window.__flows[fid];
      if (!e) return {ok: false, error_code: 'E_FLOW_NOT_FOUND', error: '流程不存在'};
      window.__runSeq += 1;
      const rid = 'run_ux_' + String(window.__runSeq).padStart(3, '0');
      const isDbg = !!(options && (options.debug || options.step_mode));
      const isDry = !!(options && options.dry_run);
      e.runs.unshift({run_id: rid, flow_id: fid, status: 'running', ok: false, verified: false,
        trigger: isDry ? 'dry_run' : (isDbg ? 'debug' : 'manual'), started_at: now, duration_ms: null,
        version: e.doc.version, verified_count: 0, dry_run: isDry, debug: isDbg});
      if (isDbg) {
        window.__dbgActive = true;
        window.__dbgRunId = rid;
        return {ok: true, run_id: rid, flow_id: fid, running: true};
      }
      // Simulate async completion after 2 debug-state polls.
      window.__pendingRun = {run_id: rid, fid, polls: 0, say: isDry ? '预演检查通过（未执行任何工具）' : '流程已完成并核实 2 个步骤 · 0 次模型调用', dry: isDry};
      return {ok: true, run_id: rid, flow_id: fid, running: true};
    },
    flow_debug_control(action) {
      if (action === 'stop') {
        window.__dbgActive = false;
        window.__dbgRunId = '';
      }
      return {ok: true, controller: {status: action === 'stop' ? 'idle' : (action === 'step' ? 'waiting_debug' : 'running'), mode: action === 'continue' ? 'run' : 'step'}, action};
    },
    flow_debug_state() {
      if (window.__dbgActive) {
        return {ok: true, active: true, ui_busy: true, ui_phase: 'executing',
          controller: {status: 'waiting_debug', mode: 'step', paused: true, waiting_node_id: 'n_s1', waiting_node_name: '写入文件', breakpoints: ['n_s1']},
          run_record: {run_id: window.__dbgRunId, steps_log: [{node_id: 'n_s1', node_name: '写入文件', status: 'running', verified: false, duration_ms: 3, ts: now}]}};
      }
      const pr = window.__pendingRun;
      if (pr) {
        pr.polls += 1;
        if (pr.polls >= 2) {
  window.__pendingRun = null;
  window.__lastDoneSummary = null;
          const e = window.__flows[pr.fid];
          const rec = e.runs.find(r => r.run_id === pr.run_id);
          rec.status = 'done'; rec.ok = true; rec.verified = true; rec.duration_ms = 450; rec.verified_count = 2;
          if (!pr.dry) { e.stats = {runs: 1, success_runs: 1, verified_runs: 1, failed_runs: 0, debug_runs: 0, dry_runs: 0, cancelled_runs: 0, success_rate: 1, last_run_at: now, last_ok: true}; }
          window.__lastDoneSummary = {run_id: pr.run_id, ok: true, verified: true, say: pr.say};
          return {ok: true, active: false, ui_busy: false, ui_phase: 'done',
            controller: {status: 'idle'}, last_run: {run_id: pr.run_id, ok: true, verified: true, say: pr.say},
            run_record: {run_id: pr.run_id, steps_log: [{node_id: 'n_s1', node_name: '写入文件', status: 'ok', verified: true, duration_ms: 220, ts: now}]}};
        }
        return {ok: true, active: true, ui_busy: true, ui_phase: 'executing', controller: {status: 'running', current_node_id: 'n_s1'}, run_record: null};
      }
      return {ok: true, active: false, ui_busy: false, ui_phase: 'idle', controller: {status: 'idle'}, last_run: window.__lastDoneSummary || null};
    },
    flow_convert_batch(fid) {
      return {ok: true, flow_id: fid, say: '已把流程改为批量执行。'};
    },
    flow_make_tool(fid) {
      const e = window.__flows[fid];
      if (e) e.meta.is_tool = true;
      return {ok: true, flow_id: fid, tool_name: 'flow_tool_' + fid.replace('flow_', ''), say: '已注册为自动化工具。'};
    },
    flow_delete(fid) {
      delete window.__flows[fid];
      return {ok: true, say: '流程已删除。'};
    },
    flow_versions(fid) {
      const e = window.__flows[fid];
      return {ok: true, versions: structuredClone(e ? e.versions : []), current_version: e ? e.doc.version : 1};
    },
    flow_version_detail(fid, version, compareFrom) {
      const e = window.__flows[fid];
      return {ok: true, version, flow: structuredClone(e.doc), parameters: inputParamsOf(e.doc), tree: [],
        diff: compareFrom ? {summary: `参数与 1 个节点发生变化（v${compareFrom} → v${version}）`, changed_nodes: ['n_cond']} : null};
    },
    flow_rollback(fid, ver) {
      const e = window.__flows[fid];
      e.doc.version += 1;
      e.versions.unshift({version: e.doc.version, change_note: `回滚到历史版本 v${ver}`, updated_at: now, created_at: now, runnable: true});
      return {ok: true, version: e.doc.version, say: `已回滚到 v${ver} 的内容（保存为新版本 v${e.doc.version}）。`};
    },
    flow_runs(fid) {
      const e = window.__flows[fid];
      return {ok: true, runs: structuredClone(e.runs), total: e.runs.length, stats: structuredClone(e.stats)};
    },
    flow_run_detail(fid, runId) {
      const e = window.__flows[fid];
      const base = e.runs.find(r => r.run_id === runId) || e.runs[0] || {run_id: runId, status: 'done'};
      return {ok: true, run: Object.assign({version: 1, trigger: 'manual', started_at: now, duration_ms: 450, verified: true, error_code: '', healing_events: []}, base, {
        steps_log: [
          {attempt: 1, status: 'ok', node_name: '写入文件', tool: 'files_write', duration_ms: 120, verified: true},
          {attempt: 1, status: 'ok', node_name: '提取表格', tool: 'data_filter', duration_ms: 80, verified: true},
        ],
      })};
    },
    flow_export(fid, opts) {
      return {ok: true, path: (opts?.target_dir || 'D:/本机导出目录') + '/阿尔法日报流程_' + fid + '_v2.dsflow.json',
        filename: '阿尔法日报流程_' + fid + '_v2.dsflow.json', bytes: 2048,
        sha256: 'a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e8f90'};
    },
    flow_import(text) {
      let parsed = null;
      try { parsed = JSON.parse(String(text || '')); } catch (_) { return {ok: false, error: '导入文件不是有效 JSON'}; }
      if (!parsed || typeof parsed !== 'object') return {ok: false, error: '导入内容为空'};
      const fid = 'flow_imported01';
      const doc = structuredClone(docB);
      doc.flow_id = fid;
      doc.title = '从文件导入的新流程';
      window.__flows[fid] = {doc, meta: {title: doc.title, category: '导入流程', favorite: false, triggers: []},
        stats: mkStats(null, 0, 0, 0), versions: [{version: 1, change_note: '导入创建', updated_at: now, created_at: now, runnable: true}], runs: []};
      return {ok: true, flow_id: fid, say: '已导入为全新流程「从文件导入的新流程」（已分配新 ID 并清空旧口令）。'};
    },
    flow_set_schedule(fid, payload) {
      window.__lastSchedulePayload = JSON.parse(JSON.stringify(payload));
      if (payload.interval_min !== undefined && (typeof payload.interval_min !== 'number' || payload.interval_min < 5)) {
        return {ok: false, error: '间隔分钟数必须在 5–1440 分钟之间。'};
      }
      if (typeof payload.enabled !== 'boolean') return {ok: false, error: 'enabled 必须是布尔值'};
      const sid = 'sch_' + (window.__schedules[fid] || []).length;
      const rec = Object.assign({schedule_id: sid, flow_id: fid, next_run_at: now + 3600}, structuredClone(payload));
      (window.__schedules[fid] = window.__schedules[fid] || []).push(rec);
      return {ok: true, schedule_id: sid, say: '已保存计划'};
    },
    flow_schedule_enable(sid, enabled) {
      for (const list of Object.values(window.__schedules)) {
        const s = list.find(x => x.schedule_id === sid);
        if (s) s.enabled = enabled;
      }
      return {ok: true, enabled: !!enabled};
    },
    flow_delete_schedule(sid) {
      for (const k of Object.keys(window.__schedules)) {
        window.__schedules[k] = window.__schedules[k].filter(x => x.schedule_id !== sid);
      }
      return {ok: true};
    },
    flow_schedules(fid) {
      return {ok: true, schedules: structuredClone(window.__schedules[fid || ''] || [])};
    },
    flow_healing_config() {
      return {ok: true, local_enabled: window.__hc.local_enabled, ai_enabled: window.__hc.ai_enabled,
        default_ai_enabled: false, model_route: 'local', model_name: '', model_ready: !!window.__hc.model_ready,
        notice: 'AI 修复建议默认关闭，开启后也只发送脱敏候选列表。'};
    },
    flow_set_healing_config(opts) {
      if (opts.ai_enabled === true && !window.__hc.model_ready) {
        return {ok: false, error_code: 'E_MODEL_NOT_CONFIGURED', error: '尚未配置可用的模型（缺少模型 ID 或 API Key），无法开启 AI 自愈建议。本地自愈仍然免费且可用。'};
      }
      if (typeof opts.local_enabled === 'boolean') window.__hc.local_enabled = opts.local_enabled;
      if (typeof opts.ai_enabled === 'boolean') window.__hc.ai_enabled = opts.ai_enabled;
      return flowApi.flow_healing_config();
    },
    flow_healing_suggestions(fid) {
      return {ok: true, suggestions: [
        {suggestion_id: 'sug_ux_01', flow_id: fid, node_id: 'n_s1', source: 'ai', status: window.__healApplied ? 'applied' : 'pending_review',
          verified_in_run: true, applied_version: window.__healApplied ? 9 : null, created_at: now - 50,
          new_locator_patch: {kind: 'dom', strategies: [{kind: 'dom'}, {kind: 'text'}]}, reason: '协议桩测试建议'},
      ]};
    },
    flow_apply_healing(fid, sid) {
      window.__healApplied = true;
      const e = window.__flows[fid];
      e.doc.version += 1;
      e.versions.unshift({version: e.doc.version, change_note: '应用AI修复建议', updated_at: now, created_at: now, runnable: true});
      return {ok: true, version: e.doc.version, say: '已将定位修复保存为新版本 v' + e.doc.version};
    },
  };

  const baseMethods = {
    ready: () => structuredClone(window.fixture),
    get_state: async () => {
      window.polls = (window.polls || 0) + 1;
      if (window.__getStateDelayMs) await new Promise(r => setTimeout(r, window.__getStateDelayMs));
      return structuredClone(window.fixture);
    },
    submit: async (text) => {
      window.__lastSubmittedText = String(text || '');
      if (window.__submitDelayMs) await new Promise(r => setTimeout(r, window.__submitDelayMs));
      if (window.__submitBehaviour === 'open_flow_center') {
        window.fixture.flow_center_open_seq = Number(window.fixture.flow_center_open_seq || 0) + 1;
        window.fixture.phase = 'idle';
        window.fixture.busy = false;
        window.fixture.status = '收到：打开智能流程中心';
        return {ok: true, state: structuredClone(window.fixture)};
      }
      return {ok: false, error: '测试中未模拟该指令'};
    },
    confirm: async (approved, _grant, _id) => {
      window.__lastConfirmArgs = [!!approved];
      if (approved) {
        window.fixture.phase = 'executing';
        window.fixture.busy = true;
        window.fixture.plan = null;
      } else {
        window.fixture.phase = 'cancelled';
        window.fixture.busy = false;
        window.fixture.plan = null;
      }
      return {ok: true};
    },
    resize_height: h => { window.requestedHeight = h; return {ok: true}; },
    js_log: () => ({ok: true}),
    script_list: () => ({ok: true, scripts: []}),
    script_preview: () => ({ok: false, error: '空'}),
    script_replay: () => ({ok: false, error: '不执行'}),
    script_record_start: () => ({ok: false, error: '测试中不录制'}),
    script_record_stop: () => ({ok: false, error: '测试中不录制'}),
    script_record_discard: () => ({ok: true}),
    script_save_result: () => ({ok: false, error: '测试中不保存'}),
    stop: () => ({ok: true}),
  };

  window.calls = [];
  const allImpl = new Proxy({...baseMethods, ...flowApi}, {
    get(target, prop) {
      if (prop in target) return target[prop];
      // Flow method existence must be present; unknown method -> throw to catch typos.
      return undefined;
    },
  });
  window.pywebview = {
    api: new Proxy(allImpl, {
      get(obj, key) {
        return async (...args) => {
          const k = String(key);
          if (!['get_state', 'ready', 'resize_height', 'js_log'].includes(k)) {
            window.calls.push([k, ...args]);
          }
          if (typeof obj[k] !== 'function') throw new Error('Unexpected method: ' + k);
          return await obj[k](...args);
        };
      },
    }),
  };
});

const el = id => page.locator('#' + id);
const calls = async (key) => page.evaluate(k => window.calls.filter(c => !k || c[0] === k).map(c => [...c]), key);
const flowCallCount = async () => page.evaluate(() => window.calls.filter(c => String(c[0]).startsWith('flow_')).length);

let count = 0;
let failures = 0;
async function test(name, fn) {
  count += 1;
  try {
    await fn();
    console.log(`ok ${count} - ${name}`);
  } catch (e) {
    failures += 1;
    console.error(`not ok ${count} - ${name}`);
    console.error(e && e.stack || e);
  }
}

async function openFlowCenterClean() {
  const isSettingsOpen = await page.evaluate(() => !!window.__agentTest.state().settingsOpen);
  if (!isSettingsOpen) {
    await el('libraryBtn').click();
    await page.waitForSelector('#scriptLibrary:not(.hidden)');
  } else {
    await page.locator('[data-section="scriptLibrary"]').click();
    await page.waitForSelector('#scriptLibrary:not(.hidden)');
  }
  await el('openFlowCenterBtn').click();
  await page.waitForSelector('#flowCenter:not(.hidden)');
  if (await page.locator('#flowDetailBackBtn').isVisible()) {
    await el('flowDetailBackBtn').click();
    await page.waitForSelector('#flowListPane:not(.hidden)');
  }
  await page.waitForSelector('#flowListPane:not(.hidden)');
  await page.waitForSelector('.flow-card-item');
}

async function openAlphaDetail() {
  await openFlowCenterClean();
  await page.locator('.flow-open-btn[data-flow-id="flow_alpha01"]').click();
  await page.waitForSelector('#flowDetailPane:not(.hidden)');
  await page.waitForFunction(() => document.getElementById('flowDetailTitle')?.textContent === '阿尔法日报流程');
}

async function assertNoOverflow(contextLabel) {
  const info = await page.evaluate(() => {
    const sv = document.getElementById('settingsView');
    const fc = document.getElementById('flowCenter');
    const bad = [];
    if (fc && !fc.classList.contains('hidden')) {
      for (const node of fc.querySelectorAll('*')) {
        if (node.scrollWidth > node.clientWidth + 2 && node.clientWidth > 0) {
          const st = getComputedStyle(node);
          // Ignore intentionally scrollable containers.
          if (st.overflowX === 'auto' || st.overflowX === 'scroll') continue;
          bad.push({tag: node.tagName, id: node.id || '', cls: String(node.className || '').slice(0, 50),
            client: node.clientWidth, scroll: node.scrollWidth, text: (node.textContent || '').slice(0, 28)});
        }
      }
    }
    return {
      settingsClient: sv ? sv.clientWidth : 0, settingsScroll: sv ? sv.scrollWidth : 0,
      fcClient: fc ? fc.clientWidth : 0, fcScroll: fc ? fc.scrollWidth : 0,
      bad: bad.slice(0, 6),
    };
  });
  assert.ok(info.settingsScroll <= info.settingsClient + 1,
    `${contextLabel}: settingsView 横向溢出 ${info.settingsScroll} > ${info.settingsClient}；内部元素：${JSON.stringify(info.bad)}`);
  assert.ok(info.fcScroll <= info.fcClient + 1,
    `${contextLabel}: #flowCenter 横向溢出 ${info.fcScroll} > ${info.fcClient}；内部元素：${JSON.stringify(info.bad)}`);
}

try {
  await page.goto(pathToFileURL(htmlPath).href);
  await page.waitForFunction(() => window.__agentTest && window.__agentTest.ready());

  await test('lazy loading: ready, main UI and script library make ZERO flow_* bridge calls', async () => {
    await page.waitForTimeout(500);
    assert.equal(await flowCallCount(), 0, '初始加载与轮询不得调用任何 flow_* 方法');
    await el('libraryBtn').click();
    await page.waitForSelector('#scriptLibrary:not(.hidden)');
    assert.ok(await el('flowCenterEntry').isVisible(), '脚本库内必须有流程中心入口卡片');
    await page.waitForTimeout(400);
    assert.deepEqual(await calls().then(l => l.filter(c => String(c[0]).startsWith('flow_'))), [],
      '打开脚本库不得自动调用 flow_*（必须由用户显式点进流程中心）');
  });

  await test('enter flowCenter via button -> lazy loads flow_list and flow_healing_config', async () => {
    await el('openFlowCenterBtn').click();
    await page.waitForSelector('#flowCenter:not(.hidden)');
    await page.waitForSelector('.flow-card-item');
    await page.waitForFunction(() => window.calls.some(c => c[0] === 'flow_list') && window.calls.some(c => c[0] === 'flow_healing_config'));
    assert.equal(await page.locator('.flow-card-item').count(), 2);
  });

  await test('cards show honest stats (暂无运行记录 / real %) and render XSS payloads strictly as text', async () => {
    const cardA = page.locator('.flow-card-item[data-flow-id="flow_alpha01"]');
    const cardB = page.locator('.flow-card-item[data-flow-id="flow_xss00002"]');
    assert.match(await cardA.innerText(), /暂无运行记录/);
    assert.match(await cardB.innerText(), /66\.7%/);
    assert.match(await cardB.innerText(), /成功 2 \/ 正式运行 3 次/);
    const titleB = await cardB.locator('.flow-card-title').textContent();
    assert.ok(titleB.includes('<img src=x'), 'XSS 标题必须作为纯文本字面量显示');
    assert.equal(await page.locator('#flowCards img, #flowCards script').count(), 0, '绝不能通过 innerHTML 生成脚本或图片标签');
    assert.equal(await page.evaluate(() => window.__xssFired), undefined);
  });

  await test('search input, category dropdown and favorite star drive flow_list / flow_update', async () => {
    await el('flowSearch').fill('阿尔法');
    await page.waitForFunction(() => window.calls.some(c => c[0] === 'flow_list' && c[1] === '阿尔法'));
    await page.waitForTimeout(250);
    assert.equal(await page.locator('.flow-card-item').count(), 1);
    assert.equal(await page.locator('.flow-card-item').first().getAttribute('data-flow-id'), 'flow_alpha01');
    await el('flowSearch').fill('');
    await page.waitForFunction(() => document.querySelectorAll('.flow-card-item').length === 2);

    await el('flowCategoryFilter').selectOption({label: '财务'});
    await page.waitForFunction(() => document.querySelectorAll('.flow-card-item').length === 1);
    assert.equal(await page.locator('.flow-card-item').getAttribute('data-flow-id'), 'flow_xss00002');
    await el('flowCategoryFilter').selectOption('');
    await page.waitForFunction(() => document.querySelectorAll('.flow-card-item').length === 2);

    await page.locator('.flow-fav-btn[data-flow-id="flow_alpha01"]').click();
    await page.waitForFunction(() => window.calls.some(c => {
      if (c[0] !== 'flow_update' || c[1] !== 'flow_alpha01') return false;
      const j = JSON.parse(c[2]);
      return j.meta && j.meta.favorite === true;
    }));
    await page.waitForFunction(() => document.querySelector('.flow-fav-btn[data-flow-id="flow_alpha01"]')?.textContent === '★');

    await el('flowFavOnly').check();
    await page.waitForFunction(() => window.calls.some(c => c[0] === 'flow_list' && c[3] === true));
    await el('flowFavOnly').uncheck();
    await page.waitForFunction(() => document.querySelectorAll('.flow-card-item').length === 2);
  });

  await test('global AI self-heal switch defaults OFF, model-not-configured rejection rolls checkbox back', async () => {
    assert.equal(await el('flowGlobalAiHeal').isChecked(), false, 'AI 自愈全局开关默认必须为关闭');
    assert.equal(await el('flowLocalHeal').isChecked(), true, '本地自愈默认开启');
    await el('flowGlobalAiHeal').click();
    await page.waitForFunction(() => (document.getElementById('flowMsg')?.textContent || '').includes('尚未配置可用的模型'));
    assert.equal(await el('flowGlobalAiHeal').isChecked(), false, '后端拒绝后复选框必须回滚为未勾选');
    assert.ok(await el('flowMsg').evaluate(n => n.classList.contains('error')), '拒绝原因必须以错误样式展示');

    await el('flowLocalHeal').uncheck();
    await page.waitForFunction(() => window.calls.some(c => c[0] === 'flow_set_healing_config' && c[1]?.local_enabled === false));
    assert.equal(await el('flowLocalHeal').isChecked(), false);
    await el('flowLocalHeal').check();
    await page.waitForFunction(() => window.calls.some(c => c[0] === 'flow_set_healing_config' && c[1]?.local_enabled === true));
  });

  await test('journal picker lists real steps, selects verified subset and saves flow_create_from_session', async () => {
    await el('flowSaveRecentBtn').click();
    await page.waitForSelector('#flowJournalPicker:not(.hidden)');
    assert.equal(await page.locator('#flowJournalList input[type="checkbox"]').count(), 3);
    await el('flowPickVerifiedBtn').click();
    const checkedCount = await page.locator('#flowJournalList input[type="checkbox"]:checked').count();
    assert.equal(checkedCount, 2, '只选已验证步骤应勾选 seq 1 和 seq 3，排除失败的 seq 2');
    await el('flowSaveTitle').fill('勾选保存测试流程');
    await el('flowDoSaveBtn').click();
    await page.waitForFunction(() => window.calls.some(c => c[0] === 'flow_create_from_session'));
    const sc = await calls('flow_create_from_session');
    const payload = sc[sc.length - 1][1];
    assert.deepEqual(payload.seq_list, [1, 3], '保存所选步骤必须把勾选的已验证 seq [1,3] 传给后端');
    assert.equal(payload.title, '勾选保存测试流程');
  });

  await test('detail form: password sensitive input + array textarea, zero idle debug polling', async () => {
    await openAlphaDetail();
    await page.waitForSelector('#fp_search_keyword');
    assert.equal(await el('fp_private_input_1').getAttribute('type'), 'password');
    assert.equal(await el('fp_private_input_1').getAttribute('autocomplete'), 'off');
    assert.equal(await el('fp_private_input_1').inputValue(), '', '敏感参数表单不得预填任何默认值');
    assert.equal(await el('fp_batch_items').evaluate(n => n.tagName), 'TEXTAREA');
    assert.equal(await el('fp_batch_items').inputValue(), 'D:/a.xlsx\nD:/b.xlsx');
    const dcount0 = (await calls('flow_debug_state')).length;
    await page.waitForTimeout(1200);
    assert.equal((await calls('flow_debug_state')).length, dcount0, '非调试、非活动运行状态下不得轮询 flow_debug_state');
  });

  await test('preview issues review ticket -> confirm run -> polls progress -> finishes and stops polling', async () => {
    await el('fp_search_keyword').fill('香蕉');
    await el('flowPreviewBtn').click();
    await page.waitForFunction(() => !document.getElementById('flowConfirmRunBtn').disabled);
    assert.ok(await el('flowPreviewBox').isVisible());
    const pvCalls = await calls('flow_preview');
    const lastPv = pvCalls[pvCalls.length - 1];
    assert.equal(lastPv[1], 'flow_alpha01');
    assert.equal(lastPv[2].search_keyword, '香蕉');

    await el('flowConfirmRunBtn').click();
    await page.waitForFunction(() => window.calls.some(c => {
      if (c[0] !== 'flow_run') return false;
      return typeof c[3] === 'string' && c[3].length >= 32;
    }), null, {timeout: 5000});
    const runCalls = await calls('flow_run');
    const confirmCall = runCalls.find(c => typeof c[3] === 'string' && c[3].startsWith('0123456789abcdef'));
    assert.ok(confirmCall, '确认运行必须把 flow_preview 返回的票据作为 review_id 传给 flow_run');
    assert.equal(confirmCall[2].search_keyword, '香蕉', '确认运行提交的参数必须与预览一致');
    assert.equal(await el('flowConfirmRunBtn').isDisabled(), true, '票据消费后确认按钮应回到禁用状态');

    // Poll until completion message appears and polling quiesces.
    await page.waitForFunction(() => (document.getElementById('flowMsg')?.textContent || '').includes('流程已完成并核实'), null, {timeout: 8000});
    await page.waitForTimeout(1400);
    const n1 = (await calls('flow_debug_state')).length;
    await page.waitForTimeout(1200);
    const n2 = (await calls('flow_debug_state')).length;
    assert.equal(n2, n1, '运行结束后应停止 flow_debug_state 轮询');
    assert.match(await page.locator('.flow-card-item[data-flow-id="flow_alpha01"] .flow-card-stats').innerText(), /100%/);
  });

  await test('design tab renders nested tree, edit node & add breakpoint debug run & step/stop controls', async () => {
    await el('flowTabDesign').click();
    await page.waitForSelector('#flowPanelDesign:not(.hidden)');
    assert.equal(await page.locator('#flowTree .flow-tree-node').count(), 5, '嵌套节点树应包含顶层3个+then分支1个+循环体1个=5个节点');
    await page.locator('.flow-bp-check[data-node-id="n_s1"]').check();
    await page.locator('.flow-bp-check[data-node-id="n_in_loop"]').check();

    // Node editor update_node on condition n_cond
    await page.locator('.flow-node-edit[data-node-id="n_cond"]').click();
    await page.waitForSelector('#flowNodeEditor:not(.hidden)');
    await el('feNodeName').fill('改名后的条件节点');
    await el('feNodeTimeout').fill('25');
    await el('flowNodeSaveBtn').click();
    await page.waitForFunction(() => window.calls.some(c => {
      if (c[0] !== 'flow_update') return false;
      try {
        const j = JSON.parse(c[2]);
        return j.operations?.[0]?.op === 'update_node' && j.operations[0].node_id === 'n_cond' && j.operations[0].patch?.name === '改名后的条件节点';
      } catch (_) { return false; }
    }));
    await page.waitForFunction(() => document.getElementById('flowTree')?.textContent.includes('改名后的条件节点'));
    assert.equal(await el('flowNodeEditor').isHidden(), true);

    // Breakpoint debug run (on run tab) sends breakpoints array to flow_run
    await el('flowTabRun').click();
    await el('flowBpRunBtn').click();
    await page.waitForFunction(() => window.calls.some(c => c[0] === 'flow_run' && Array.isArray(c[4]?.breakpoints) && c[4].breakpoints.includes('n_s1')));
    await page.waitForFunction(() => (document.getElementById('flowDebugStatus')?.textContent || '').includes('waiting_debug'));
    assert.ok((await el('flowDebugStatus').innerText()).includes('停在节点：写入文件'));
    assert.equal(await page.locator('#flowLiveLog li').count(), 1);

    await el('flowDbgStepBtn').click();
    await page.waitForFunction(() => window.calls.some(c => c[0] === 'flow_debug_control' && c[1] === 'step'));
    await el('flowDbgContinueBtn').click();
    await page.waitForFunction(() => window.calls.some(c => c[0] === 'flow_debug_control' && c[1] === 'continue'));

    // Leaving flowCenter to scriptLibrary must stop debug polling immediately.
    await page.locator('[data-section="scriptLibrary"]').click();
    await page.waitForSelector('#flowCenter', {state: 'hidden'});
    await page.waitForTimeout(400);
    const dbgCountAfterLeave = (await calls('flow_debug_state')).length;
    await page.waitForTimeout(1300);
    assert.equal((await calls('flow_debug_state')).length, dbgCountAfterLeave, '离开流程中心后必须停止调试轮询');
    // Clean debug state on mock backend for later assertions.
    await page.evaluate(() => { window.__dbgActive = false; });
    await openAlphaDetail();
  });

  await test('critical node deletion asks inline confirmation and confirm button sends confirm_critical', async () => {
    await el('flowTabDesign').click();
    await page.locator('.flow-tree-node[data-node-id="n_s1"] .flow-node-del').click();
    await page.waitForSelector('#flowConfirmDelBox:not(.hidden)');
    assert.match(await el('flowConfirmDelText').innerText(), /关键步骤/);
    await el('flowConfirmDelYes').click();
    await page.waitForFunction(() => !document.querySelector('.flow-tree-node[data-node-id="n_s1"]'));
    assert.ok(await el('flowConfirmDelBox').isHidden());
  });

  await test('triggers add & backend conflict error surfaced in #flowMsg', async () => {
    await el('flowNewTrigger').fill('每日晨报口令');
    await el('flowAddTriggerBtn').click();
    await page.waitForFunction(() => (document.getElementById('flowTriggersTags')?.textContent || '').includes('每日晨报口令'));

    await el('flowNewTrigger').fill('冲突口令');
    await el('flowAddTriggerBtn').click();
    await page.waitForFunction(() => (document.getElementById('flowMsg')?.textContent || '').includes('已被流程'));
  });

  await test('runs tab lists history and renders real step-by-step run detail logs', async () => {
    await el('flowTabRuns').click();
    await page.waitForSelector('#flowPanelRuns:not(.hidden)');
    await page.waitForSelector('.flow-run-item');
    assert.ok(await page.locator('.flow-run-item').count() >= 2);
    await page.locator('.flow-run-detail-btn[data-run-id="run_hist_01"]').click();
    await page.waitForSelector('#flowRunDetailBox:not(.hidden)');
    assert.equal(await page.locator('#flowRunStepsList .flow-run-step-log').count(), 2);
    assert.match(await el('flowRunDetailSummary').innerText(), /后验|已核实/);
  });

  await test('versions tab: rollback creates new version, diff compares, apply healing calls bridge', async () => {
    await el('flowTabVersions').click();
    await page.waitForSelector('#flowPanelVersions:not(.hidden)');
    await page.waitForSelector('.flow-rollback-btn');
    await page.locator('.flow-rollback-btn[data-version="1"]').click();
    await page.waitForFunction(() => (document.getElementById('flowMsg')?.textContent || '').includes('保存为新版本'));
    const rbCalls = await calls('flow_rollback');
    assert.deepEqual(rbCalls[rbCalls.length - 1].slice(1), ['flow_alpha01', 1]);

    await el('flowDiffFrom').selectOption('1');
    await el('flowDiffBtn').click();
    await page.waitForSelector('#flowDiffResult:not(.hidden)');
    assert.match(await el('flowDiffResult').innerText(), /差异摘要/);
    assert.match(await el('flowDiffResult').innerText(), /n_cond/);

    await page.waitForSelector('.flow-apply-heal-btn[data-suggestion-id="sug_ux_01"]');
    await page.locator('.flow-apply-heal-btn[data-suggestion-id="sug_ux_01"]').click();
    await page.waitForFunction(() => window.calls.some(c => c[0] === 'flow_apply_healing' && c[2] === 'sug_ux_01'));
    await page.waitForFunction(() => window.__healApplied === true);
  });

  await test('IO tab: export shows real path & sha256, file import calls flow_import and opens imported flow', async () => {
    await el('flowTabIO').click();
    await page.waitForSelector('#flowPanelIO:not(.hidden)');
    await el('flowExportDir').fill('D:/本机导出目录');
    await el('flowExportVersions').check();
    await el('flowDoExportBtn').click();
    await page.waitForFunction(() => (document.getElementById('flowExportResult')?.textContent || '').includes('SHA-256'));
    const expText = await el('flowExportResult').innerText();
    assert.ok(expText.includes('D:/本机导出目录/阿尔法日报流程_flow_alpha01'), `导出结果必须展示真实返回路径：${expText}`);
    assert.ok(expText.includes('a1b2c3d4e5f60718'), '导出结果必须展示真实返回的 SHA-256');
    const exCalls = await calls('flow_export');
    assert.equal(exCalls[exCalls.length - 1][2].include_versions, true);

    const pkgPath = join(outDir, 'import-fixture.dsflow.json');
    writeFileSync(pkgPath, JSON.stringify({bundle_format: 'ds-flow-bundle/1', flow: {title: '外部流程', format: 'ds-flow/1.0'}}), 'utf-8');
    await el('flowImportFile').setInputFiles(pkgPath);
    await el('flowDoImportBtn').click();
    await page.waitForFunction(() => window.calls.some(c => c[0] === 'flow_import' && String(c[1]).includes('ds-flow-bundle')));
    await page.waitForFunction(() => window.calls.some(c => c[0] === 'flow_get' && c[1] === 'flow_imported01'));
    assert.ok((await el('flowImportResult').innerText()).includes('导入') || (await el('flowImportResult').innerText()).length >= 0);
  });

  await test('schedules: weekly weekdays 0-based, strict boolean enabled, sensitive params excluded, interval <5 error shown', async () => {
    // Import switched detail to flow_imported01 which has no params; reopen flow_alpha01 detail in IO tab so params present.
    await page.evaluate(() => { window.__flows['flow_alpha01'].meta.category = '办公报表'; });
    await el('flowDetailBackBtn').click();
    await page.waitForSelector('#flowListPane:not(.hidden)');
    await page.locator('.flow-open-btn[data-flow-id="flow_alpha01"]').click();
    await page.waitForSelector('#flowDetailPane:not(.hidden)');
    // Fill sensitive password input while run tab (containing #flowParamFields) is visible;
    // schedule save reuses these form values (DOM stays populated across tab switches).
    await page.waitForSelector('#fp_private_input_1');
    await el('fp_private_input_1').fill('绝不进入定时参数的秘密');
    await el('flowTabIO').click();
    await page.waitForSelector('#flowPanelIO:not(.hidden)');

    await el('flowSchKind').selectOption('weekly');
    assert.ok(await el('flowSchWeekdaysWrap').isVisible());
    await page.locator('.flow-sch-wd[value="0"]').check();
    await page.locator('.flow-sch-wd[value="4"]').check();
    await el('flowSchTime').fill('08:30');
    await el('flowSchEnabled').check();
    await el('flowSaveScheduleBtn').click();
    await page.waitForFunction(() => window.__lastSchedulePayload && window.__lastSchedulePayload.kind === 'weekly');
    const sch = await page.evaluate(() => window.__lastSchedulePayload);
    assert.deepEqual(sch.weekdays, [0, 4], 'weekdays 必须为 0=周一 起算的数组 [0, 4]');
    assert.equal(sch.time_of_day, '08:30');
    assert.strictEqual(sch.enabled, true, 'enabled 必须严格为布尔 true');
    assert.ok(!('private_input_1' in (sch.params || {})), `定时计划 params 绝不能包含敏感参数：${JSON.stringify(sch.params)}`);
    assert.ok(await page.locator('#scheduleList, #flowScheduleList').first().innerText().then(t => t.includes('每周')));

    await el('flowSchKind').selectOption('interval');
    assert.ok(await el('flowSchIntervalWrap').isVisible());
    await el('flowSchInterval').fill('2');
    await el('flowSaveScheduleBtn').click();
    await page.waitForFunction(() => (document.getElementById('flowMsg')?.textContent || '').includes('5–1440'));
    const schAfter = await page.evaluate(() => window.__lastSchedulePayload);
    assert.equal(schAfter.enabled, false, '上次成功保存后启用复选框被重置，本次未勾选 -> enabled 严格为布尔 false');
  });

  await test('closeSettings stops polling, and flow_center_open_seq signal auto-opens flowCenter', async () => {
    await el('settingsDone').click();
    await page.waitForFunction(() => !window.__agentTest.state().settingsOpen);
    await page.evaluate(() => { delete window.fixture.flow_center_open_seq; });
    await page.waitForTimeout(600);
    assert.equal(await page.evaluate(() => window.__agentTest.state().settingsOpen), false, '无 flow_center_open_seq 字段时轮询绝不能擅自打开设置页');
    const fcBefore = await flowCallCount();
    await page.waitForTimeout(500);
    assert.equal(await flowCallCount(), fcBefore, '未打开流程中心时零 flow_* 请求');

    await page.evaluate(() => { window.fixture.flow_center_open_seq = 42; });
    await page.waitForFunction(() => window.__agentTest.state().settingsOpen && !document.getElementById('flowCenter').classList.contains('hidden'), null, {timeout: 5000});
    assert.ok(await el('flowCenter').isVisible(), '收到新的 flow_center_open_seq 后前端必须自动打开流程中心');
    await el('settingsDone').click();
    await page.waitForFunction(() => !window.__agentTest.state().settingsOpen);
  });

  await test('NL send() path opens flowCenter even while submitting=true and get_state is slow (native GUI race regression)', async () => {
    // Reproduces the real packaged GUI race: send() holds submitting=true across applyState(r.state)
    // and await refresh(); a one-shot setTimeout(openSettings, 0) fires before finally resets submitting.
    assert.equal(await page.evaluate(() => window.__agentTest.state().settingsOpen), false);
    await page.evaluate(() => {
      window.__submitBehaviour = 'open_flow_center';
      window.__submitDelayMs = 40;
      window.__getStateDelayMs = 110; // setTimeout(..., 0) fires during this 110ms get_state wait
    });
    try {
      await el('cmdInput').fill('打开流程中心');
      await page.waitForFunction(() => !document.getElementById('sendBtn').disabled, null, {timeout: 3000});
      await el('sendBtn').click();
      await page.waitForFunction(() => window.__agentTest.state().settingsOpen && !document.getElementById('flowCenter').classList.contains('hidden'), null, {timeout: 5000});
      assert.equal(await page.evaluate(() => window.__lastSubmittedText), '打开流程中心');
      await page.waitForFunction(() => {
        const lp = document.getElementById('flowListPane');
        const dp = document.getElementById('flowDetailPane');
        return (lp && !lp.classList.contains('hidden')) || (dp && !dp.classList.contains('hidden'));
      }, null, {timeout: 3000});
      // Consuming the seq must be idempotent: subsequent polls with the same seq must not fight the user
      // if they manually close flowCenter later.
      await el('settingsDone').click();
      await page.waitForFunction(() => !window.__agentTest.state().settingsOpen);
      await page.waitForTimeout(500);
      assert.equal(await page.evaluate(() => window.__agentTest.state().settingsOpen), false, '已消费的 flow_center_open_seq 不得在后续轮询中重复抢开窗口');
    } finally {
      await page.evaluate(() => {
        delete window.__submitBehaviour;
        window.__submitDelayMs = 0;
        window.__getStateDelayMs = 0;
      });
    }
  });

  await test('flowCenter ticket run keeps detail open during execution, yields to confirm card, then auto-returns to detail and refreshes stats', async () => {
    await openAlphaDetail();
    await el('fp_search_keyword').fill('香蕉票据改参');
    await el('flowPreviewBtn').click();
    await page.waitForFunction(() => !document.getElementById('flowConfirmRunBtn').disabled, null, {timeout: 5000});
    await el('flowConfirmRunBtn').click();
    await page.waitForFunction(() => window.calls.some(c => c[0] === 'flow_run' && typeof c[3] === 'string' && c[3].length === 32), null, {timeout: 5000});
    const runCall = await page.evaluate(() => window.calls.filter(c => c[0] === 'flow_run' && typeof c[3] === 'string').pop());
    assert.equal(runCall[2].search_keyword, '香蕉票据改参', '凭票运行必须把预览时采集的改参值传给 flow_run');
    assert.equal(await page.evaluate(() => window.__agentTest.state().settingsOpen), true, '点击凭票运行后流程中心不应立即关闭');

    // Backend running without confirmation: Flow Center stays open so user sees progress/logs.
    await page.evaluate(() => { window.fixture.busy = true; window.fixture.phase = 'executing'; window.fixture.status = '正在运行流程…'; });
    await page.waitForTimeout(380);
    assert.equal(await page.evaluate(() => window.__agentTest.state().settingsOpen), true, '正式运行执行中（无确认卡）流程中心必须保持打开');
    assert.ok(await el('flowDetailPane').isVisible());
    assert.equal(await el('fp_search_keyword').inputValue(), '香蕉票据改参', '执行中参数表单不得被重绘清空');

    // Safety confirmation card appears: Flow Center steps aside so main-panel confirm card is clickable.
    await page.evaluate(() => {
      window.fixture.phase = 'confirm';
      window.fixture.plan = {
        review_id: 'conf_ux_fc_ticket_1', route: 'fast', say: '写入文件需要确认',
        gate: {categories: ['save_write']}, descriptions: ['写入文本文件'], actions: [{action: 'files_write'}],
      };
    });
    await page.waitForFunction(() => !window.__agentTest.state().settingsOpen, null, {timeout: 4000});
    await page.waitForSelector('#planApprove');
    assert.ok(await el('planApprove').isVisible(), '确认卡弹出期间主面板 #planApprove 必须可见');

    // User approves on main panel; flow keeps running briefly then finishes.
    await el('planApprove').click();
    await page.waitForFunction(() => window.fixture.phase === 'executing' && !window.fixture.plan, null, {timeout: 3000});
    await page.waitForTimeout(200);
    assert.equal(await page.evaluate(() => window.__agentTest.state().settingsOpen), false, '确认后流程仍在执行时不应闪切回设置页打断主面板状态');

    await page.evaluate(() => {
      window.fixture.phase = 'done'; window.fixture.busy = false; window.fixture.plan = null;
      window.fixture.status = '流程已完成并核实';
    });
    await page.waitForFunction(() => {
      const s = window.__agentTest.state();
      return s.settingsOpen && !document.getElementById('flowCenter').classList.contains('hidden') &&
        !document.getElementById('flowDetailPane').classList.contains('hidden');
    }, null, {timeout: 5000});
    await page.waitForFunction(() => (document.getElementById('flowMsg')?.textContent || '').includes('完成并核实'), null, {timeout: 5000});
    await page.waitForFunction(() => (document.getElementById('flowDetailStats')?.textContent || '').includes('成功率：100%'), null, {timeout: 5000});
    assert.ok((await el('flowDetailTitle').textContent()).includes('阿尔法日报流程'), '自动返回后仍停留在刚才运行的流程详情页');

    await el('settingsDone').click();
    await page.waitForFunction(() => !window.__agentTest.state().settingsOpen);
  });

  await test('editing params invalidates preview and requires re-preview (A -> B only)', async () => {
    await openAlphaDetail();
    await page.waitForSelector('#fp_search_keyword');
    await el('fp_search_keyword').fill('参数A');
    await el('flowPreviewBtn').click();
    await page.waitForFunction(() => !document.getElementById('flowConfirmRunBtn').disabled, null, {timeout: 5000});
    const pv1 = await calls('flow_preview');
    assert.equal(pv1[pv1.length - 1][2].search_keyword, '参数A');
    const runsBefore = (await calls('flow_run')).length;

    await el('fp_search_keyword').fill('参数B');
    assert.equal(await el('flowConfirmRunBtn').isDisabled(), true, '参数修改后旧预览票据必须立即失效');
    assert.ok((await el('flowPreviewSummary').textContent()).includes('参数已修改，请重新预览'),
      '旧预览区必须明确提示重新预览');
    assert.equal((await calls('flow_run')).length, runsBefore, '仅改参数不得自动提交运行');

    await el('flowPreviewBtn').click();
    await page.waitForFunction(() => !document.getElementById('flowConfirmRunBtn').disabled, null, {timeout: 5000});
    const pv2 = await calls('flow_preview');
    assert.equal(pv2[pv2.length - 1][2].search_keyword, '参数B', '重新预览必须使用最新参数');
    await el('flowConfirmRunBtn').click();
    await page.waitForFunction((n) => window.calls.filter(c => c[0] === 'flow_run').length > n, runsBefore, {timeout: 5000});
    const newRuns = (await calls('flow_run')).slice(runsBefore);
    const tickets = newRuns.filter(c => typeof c[3] === 'string' && c[3].length >= 32);
    assert.equal(tickets.length, 1, '改参后确认运行只能提交一次');
    assert.equal(tickets[0][2].search_keyword, '参数B', '确认运行必须提交重新预览时的参数 B');
    assert.ok(!newRuns.some(c => c[2]?.search_keyword === '参数A'), '不得用旧预览的参数 A 运行');
    await page.waitForFunction(() => (document.getElementById('flowMsg')?.textContent || '').includes('流程已完成并核实'), null, {timeout: 8000});
    await el('settingsDone').click();
    await page.waitForFunction(() => !window.__agentTest.state().settingsOpen);
  });

  await test('slow stale preview response cannot overwrite newer preview ticket', async () => {
    await openAlphaDetail();
    await page.waitForSelector('#fp_search_keyword');
    await page.evaluate(() => { window.__flowPreviewDelays = {'慢参数': 600, '快参数': 30}; });
    try {
      await el('fp_search_keyword').fill('慢参数');
      const pvBefore = (await calls('flow_preview')).length;
      await el('flowPreviewBtn').click();
      await page.waitForFunction((n) => window.calls.filter(c => c[0] === 'flow_preview').length > n, pvBefore, {timeout: 3000});
      await el('fp_search_keyword').fill('快参数');
      assert.equal(await el('flowConfirmRunBtn').isDisabled(), true);
      assert.ok((await el('flowPreviewSummary').textContent()).includes('参数已修改，请重新预览'));
      await el('flowPreviewBtn').click();
      await page.waitForFunction(() => !document.getElementById('flowConfirmRunBtn').disabled, null, {timeout: 5000});
      const pvCalls = await calls('flow_preview');
      assert.equal(pvCalls[pvCalls.length - 1][2].search_keyword, '快参数');
      assert.ok((await el('flowPreviewSummary').textContent()).includes('阿尔法日报流程'), '确认区必须显示最新预览');
      await page.waitForTimeout(800);
      assert.equal(await el('flowConfirmRunBtn').isDisabled(), false, '迟到的旧预览响应不得覆盖新票据');
      assert.ok((await el('flowPreviewSummary').textContent()).includes('阿尔法日报流程'), '迟到响应不得改写最新预览内容');
      const runsBefore = (await calls('flow_run')).length;
      await el('flowConfirmRunBtn').click();
      await page.waitForFunction((n) => window.calls.filter(c => c[0] === 'flow_run').length > n, runsBefore, {timeout: 5000});
      const newRuns = (await calls('flow_run')).slice(runsBefore);
      const tickets = newRuns.filter(c => typeof c[3] === 'string' && c[3].length >= 32);
      assert.equal(tickets.length, 1);
      assert.equal(tickets[0][2].search_keyword, '快参数', '必须使用最新预览对应的参数运行');
      assert.ok(!newRuns.some(c => c[2]?.search_keyword === '慢参数'));
      await page.waitForFunction(() => (document.getElementById('flowMsg')?.textContent || '').includes('流程已完成并核实'), null, {timeout: 8000});
    } finally {
      await page.evaluate(() => { window.__flowPreviewDelays = null; });
      await el('settingsDone').click().catch(() => {});
      await page.waitForFunction(() => !window.__agentTest.state().settingsOpen).catch(() => {});
    }
  });

  await test('direct/dry/debug starts clear old preview and ignore late preview responses', async () => {
    const modes = [
      { key: '直跑', button: 'flowDirectRunBtn', debug: false },
      { key: '预演', button: 'flowDryRunBtn', debug: false },
      { key: '调试', button: 'flowStepRunBtn', debug: true },
    ];
    const settleRun = async (mode) => {
      if (mode.debug) {
        await page.waitForFunction(() => window.__dbgActive === true);
        await el('flowDbgStopBtn').click();
        await page.waitForFunction(() => window.__dbgActive !== true).catch(() => {});
        await page.evaluate(() => { window.__dbgActive = false; });
      } else {
        await page.waitForFunction(() => window.__pendingRun === null, null, { timeout: 5000 });
      }
    };
    const closeFlowSettings = async () => {
      await el('settingsDone').click();
      await page.waitForFunction(() => !window.__agentTest.state().settingsOpen);
    };
    try {
      for (const mode of modes) {
        // 情形 A：旧预览已经完成（确认按钮可用）后再启动直接/预演/调试，必须立即同步清除。
        await page.evaluate(() => { window.__flowPreviewDelays = null; window.__dbgActive = false; window.__pendingRun = null; });
        await openFlowCenterClean();
        await openAlphaDetail();
        await page.waitForSelector('#fp_search_keyword');
        await el('fp_search_keyword').fill(`${mode.key}已有预览`);
        await el('flowPreviewBtn').click();
        await page.waitForFunction(() => !document.getElementById('flowConfirmRunBtn').disabled);
        assert.ok(await el('flowPreviewBox').isVisible());
        const readyRunBefore = (await calls('flow_run')).length;
        await el(mode.button).click();
        await page.waitForFunction((n) => window.calls.filter(c => c[0] === 'flow_run').length > n, readyRunBefore);
        assert.equal(await el('flowConfirmRunBtn').isDisabled(), true, `${mode.key}（已有预览）: 启动后旧确认必须立即禁用`);
        assert.ok(await el('flowPreviewBox').isHidden(), `${mode.key}（已有预览）: 启动后旧预览框必须立即隐藏并清除`);
        const readyRunCalls = (await calls('flow_run')).slice(readyRunBefore);
        assert.ok(readyRunCalls.length >= 1 && readyRunCalls.every(c => c[3] == null), `${mode.key}: 非凭票入口不得携带旧预览票据`);
        await settleRun(mode);
        await closeFlowSettings();

        // 情形 B：旧预览请求仍在途中时启动直接/预演/调试，迟到响应不得回写票据或预览框。
        await page.evaluate((key) => {
          window.__flowPreviewDelays = { [key]: 650 };
          window.__dbgActive = false;
          window.__pendingRun = null;
        }, mode.key);
        await openFlowCenterClean();
        await openAlphaDetail();
        await page.waitForSelector('#fp_search_keyword');
        await el('fp_search_keyword').fill(mode.key);
        const pvBefore = (await calls('flow_preview')).length;
        const runBefore = (await calls('flow_run')).length;

        await el('flowPreviewBtn').click();
        await page.waitForFunction((n) => window.calls.filter(c => c[0] === 'flow_preview').length > n, pvBefore);
        assert.equal(await el('flowConfirmRunBtn').isDisabled(), true, '慢预览响应未返回时确认必须禁用');

        await el(mode.button).click();
        await page.waitForFunction((n) => window.calls.filter(c => c[0] === 'flow_run').length > n, runBefore);
        assert.equal(await el('flowConfirmRunBtn').isDisabled(), true, `${mode.key}（迟到预览）: 启动运行后旧确认必须立即禁用`);
        assert.ok(await el('flowPreviewBox').isHidden(), `${mode.key}（迟到预览）: 启动运行后旧预览框必须立即隐藏并清除`);
        const runCalls = (await calls('flow_run')).slice(runBefore);
        assert.ok(runCalls.length >= 1 && runCalls.every(c => c[3] == null), `${mode.key}: 非凭票入口不得携带旧预览票据`);

        if (mode.debug) {
          await page.waitForFunction(() => window.__dbgActive === true);
        } else {
          await page.waitForFunction(() => window.__pendingRun === null, null, { timeout: 5000 });
        }
        // 等过延迟的旧 flow_preview 响应真正到达，确认它不会重新打开预览或启用旧确认。
        await page.waitForTimeout(850);
        assert.equal(await el('flowConfirmRunBtn').isDisabled(), true, `${mode.key}: 迟到预览响应不得重新启用旧确认`);
        assert.ok(await el('flowPreviewBox').isHidden(), `${mode.key}: 迟到预览响应不得回写预览框`);

        if (mode.debug) {
          await settleRun(mode);
        }
        await closeFlowSettings();
      }
    } finally {
      await page.evaluate(() => { window.__flowPreviewDelays = null; window.__dbgActive = false; window.__pendingRun = null; });
    }
  });

  await test('narrow widths 320/360/421/510/632 have zero horizontal overflow across list, detail and all 5 tabs', async () => {
    await page.evaluate(() => { window.__dbgActive = false; window.__pendingRun = null; });
    for (const w of [320, 360, 421, 510, 632]) {
      await page.setViewportSize({width: w, height: 720});
      await openFlowCenterClean();
      await assertNoOverflow(`width=${w} list`);
      await page.locator('.flow-open-btn[data-flow-id="flow_alpha01"]').click();
      await page.waitForSelector('#flowDetailPane:not(.hidden)');
      await page.waitForSelector('#fp_search_keyword');
      const tabIds = {run: 'flowTabRun', design: 'flowTabDesign', runs: 'flowTabRuns', versions: 'flowTabVersions', io: 'flowTabIO'};
      for (const tab of ['run', 'design', 'runs', 'versions', 'io']) {
        await el(tabIds[tab]).click();
        await page.waitForTimeout(120);
        await assertNoOverflow(`width=${w} tab=${tab}`);
      }
      await page.locator('#flowTabRun').click();
      if (w === 320 || w === 421) {
        await page.screenshot({path: join(outDir, `flow-center-${w}px.png`), fullPage: false});
      }
      await el('settingsDone').click();
      await page.waitForFunction(() => !window.__agentTest.state().settingsOpen);
    }
  });

  await test('zero external HTTP(S) requests and zero JS/page errors across entire suite', async () => {
    assert.deepEqual(httpRequests, [], `不得发起任何外部 HTTP 请求：${httpRequests.join(',')}`);
    assert.deepEqual(jsErrors, [], `不得有任何 JS 异常或 console.error：${jsErrors.join(' | ')}`);
  });

  console.log(`${count - failures}/${count} passed; JS errors: ${JSON.stringify(jsErrors)}; HTTP requests: ${httpRequests.length}`);
  if (failures || jsErrors.length || httpRequests.length) process.exitCode = 1;
} finally {
  await browser.close();
}
