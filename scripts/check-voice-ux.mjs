// Local renderer regression. No permission requests, microphone, system input or model calls.
import assert from 'node:assert/strict';
import { existsSync, mkdirSync } from 'node:fs';
import { resolve, join } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { chromium } from 'playwright';

const html = pathToFileURL(resolve(process.argv[2] || fileURLToPath(new URL('../desktop-agent/web/index.html', import.meta.url)))).href;
const out = process.argv[3];
if (out) mkdirSync(out, { recursive: true });
const executablePath = [process.env.CHROME_PATH, chromium.executablePath(),
  join(process.env.LOCALAPPDATA || '', 'Google/Chrome/Application/chrome.exe'),
  'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe'].find(p => p && existsSync(p));
const browser = await chromium.launch({ headless: true, executablePath });
const page = await browser.newPage({ viewport: { width: 760, height: 550 }, reducedMotion: 'reduce', offline:true, serviceWorkers:'block' });
const errors = [];
page.on('pageerror', e => errors.push(e.message));
page.setDefaultTimeout(8000);
await page.route(/^https?:/, route => route.abort());
await page.addInitScript(() => {
  const st = window.testState = { ready: true, busy: false, phase: 'idle', status: '就绪 · 说一句话，或直接打字', status_kind: 'info',
    model: { route: 'cloud', model: '多模态模型', ok: true }, routes: {}, network_mode: 'internet',
    mode: 'single', voice_enabled: true, voice_route: 'sensevoice', voice_auto_stop: true, voice_silence_ms: 500,
    voice_cloud_model: '原模型', voice_cloud_base_url: 'https://example.invalid', voice_hotwords: ['词库'],
    voice_smart_correction: true, voice_corrections: [['原词', '修正词']], ui_edge_snap: true,
    permanent_grant: { grantable: ['send', 'delete'], enabled: false, categories: [] } };
  const calls = window.testCalls = [];
  const snapshot = () => structuredClone(st);
  const bridge = {
    ready: snapshot, get_state: pulse => {
      if (st.phase === 'confirm' || st.voice_review) return snapshot();
      if (pulse === 'mini' && st.mini) {
        return {signal_only:true, ...Object.fromEntries(['mini','busy','voice_recording','voice_busy','phase',
          'status_kind','continuous','listening_paused','result','mic_level','voice_generation','vad_phase'].map(k=>[k,st[k]]))};
      }
      if (!st.mini && st.voice_recording && pulse != null && pulse === st.voice_generation) {
        return {signal_only:true, mini:false, voice_generation:pulse, mic_level:st.mic_level, vad_phase:st.vad_phase};
      }
      return snapshot();
    },
    resize_height: h => { window.testHeight = h; return { ok: true }; },
    reader_control: (command, key) => {
      const r = st.reader;
      if (!key || r?.key !== key || st.busy || st.voice_review || st.phase === 'confirm') return {ok:false,error:'回答已更新'};
      if (['expand','collapse','next','prev','top','bottom','show'].includes(command)) r.expanded = command !== 'collapse';
      if (command === 'larger') r.font_size = Math.min(24, r.font_size + 2);
      if (command === 'smaller') r.font_size = Math.max(12, r.font_size - 2);
      r.command = command;
      r.seq++;
      return {ok:true, state:snapshot()};
    },
    set_compact: compact => { st.compact = compact; },
    set_mini: mini => { st.mini = mini; st.smooth_mini_edge = mini && !window.testNoLayer; },
    set_edge_snap: on => { st.ui_edge_snap = on; },
    set_edge_auto_hide: on => { st.ui_edge_auto_hide = on; },
    set_mode: mode => { Object.assign(st,{mode,continuous:mode==='continuous',voice_recording:mode==='continuous',
      phase:mode==='continuous'?'recording':'idle',voice_generation:7,mic_level:.42,vad_phase:'speaking'}); },
    set_bubble_position: value => { st.voice_bubble_position=value; },
    set_pointer_blocked: value => { st.pointer_blocked = value; st.status = value ? '已禁止坐标点击' : '已恢复所选操作方式'; },
    set_pointer_mode: value => {
      if (window.testRejectPointer) return {ok:false, error:'未能保存，原指针模式保持不变。'};
      st.pointer_mode=value; st.status='指针模式已保存';
    },
    list_voice_input_devices: () => ({ok:true, selected:'0', devices:[{index:0,name:'测试麦克风',hostapi:'WASAPI',rate:48000}]}),
    set_voice_preferences: (review, pause) => { st.voice_review_before_send=review; st.voice_silence_ms=pause; },
    set_voice_cloud_config: cfg => { st.voice_cloud_base_url=cfg.base_url; st.voice_cloud_model=cfg.model; },
    confirm: () => { Object.assign(st, { phase:'idle', busy:false, plan:null }); },
    send_review: () => { Object.assign(st, { phase:'done', voice_review:false, busy:false, voice_review_truncated_seconds:null }); },
    discard_voice: () => { Object.assign(st, { phase:'idle', voice_review:false, voice_transcript:'', busy:false, voice_review_truncated_seconds:null }); },
    stop: () => { Object.assign(st, { phase:'idle', voice_recording:false, voice_busy:false, busy:false }); },
    voice_start: () => {
      if (!window.testMic) return {ok:false, error:'没有可用的麦克风'};
      Object.assign(st, {voice_recording:true, voice_generation:10, phase:'recording', mic_level:0, vad_phase:'listening'});
    },
    voice_stop: () => { Object.assign(st, {voice_recording:false, voice_busy:true, phase:'thinking'}); },
  };
  window.pywebview = { api: new Proxy(bridge, { get(obj, key) {
    return async (...args) => {
      if (key !== 'get_state') calls.push([key, ...args]);
      return obj[key]?.(...args) || {ok:true, state:snapshot()};
    };
  }}) };
});
const el = id => page.locator('#' + id);
const shot = async name => {
  if (!out) return;
  const clip = await el('panel').boundingBox();
  assert.ok(clip && clip.width > 0 && clip.height > 0);
  await page.screenshot({path:join(out, name+'.png'), clip, animations:'disabled', omitBackground:true});
};
const set = async patch => {
  await page.evaluate(p => Object.assign(window.testState, p), patch);
  await page.waitForTimeout(680); // prove edits and messages survive multiple backend polls
};
const answer = [
  '建议先看三项：本月支出、预算差额、下月到期的合同。',
  '1. 核对支出。把已付款和待付款分开，避免同一张发票记两次。',
  '2. 标出差额。按部门汇总，先检查变化最大的三项。',
  '3. 留出复核时间。把待补的材料、负责人和截止日放在同一行。',
  '', '月末复核清单',
  ...Array.from({length:12}, (_,i) => `${i+1} 月｜核对合同编号、签署日期及收款方名称。\n如有缺失，保留原始记录并标注原因。`),
  '', '以上是整理建议，原文件没有改动。',
].join('\n');
const reader = (patch={}) => ({key:'reply-1', text:'', expanded:false, font_size:14, seq:0, command:'', ...patch});
const reply = (say, options={}) => ({phase:'done',status:'已回复',result:{ok:true,executed:0,say},reader:reader(options)});
const reading = () => el('readerText').evaluate(e => ({top:e.scrollTop, height:e.clientHeight,
  range:e.scrollHeight-e.clientHeight, line:parseFloat(getComputedStyle(e).lineHeight), size:parseFloat(getComputedStyle(e).fontSize)}));
const readerCalls = () => page.evaluate(() => window.testCalls.filter(([k]) => k==='reader_control'));
const openSafety = async () => {
  await el('settingsBtn').click();
  await page.locator('[data-section=safetyPrefs]').click();
};
const section = id => page.locator(`[data-section=${id}]`).click();
const probeCalls = () => page.evaluate(() => window.testCalls.filter(([k]) =>
  !['ready','resize_height','list_voice_input_devices'].includes(k)));
// Mirror the native window's resize in CSS pixels; keep an optional smaller
// work-area limit so a growing scrollport cannot mask a clipped last line.
const fitWindow = async (width=632, limit=900) => {
  await page.waitForFunction(() => window.testHeight > 0 && Math.abs(window.testHeight-window.__agentTest.measure()) <= 1);
  const height = Math.min(limit, await page.evaluate(() => window.testHeight));
  await page.setViewportSize({width,height});
  // A resize first makes room below the old preview, then the WebView's
  // resize observer fits more lines. Don't assert or clip during that gap.
  await page.waitForFunction(cap => {
    const main = document.querySelector('#mainView');
    const panel = document.querySelector('#panel').getBoundingClientRect();
    return (innerHeight===cap || Math.abs(panel.height-innerHeight)<=1) &&
      main.clientHeight && main.scrollTop===0 && main.scrollHeight<=main.clientHeight+1 &&
      document.querySelector('.footline').getBoundingClientRect().bottom<=innerHeight+1;
  },limit);
  return height;
};
const tests = [];
const test = async (name, fn) => {
  await page.goto(html);
  await page.waitForFunction(() => window.__agentTest?.ready() && !!window.__agentTest.state().model);
  try { await fn(); tests.push(true); console.log('PASS', name); }
  catch (e) { tests.push(false); console.error('FAIL', name, e.message.slice(0,350)); }
};
try {
  await test('grouped voice examples fill only and never replace a pending review', async () => {
    await page.setViewportSize({width:632,height:550});
    await el('examplesBtn').click();
    assert.equal(await page.locator('#tryRow .try-group').count(),6);
    assert.ok(await el('tryRow').evaluate(e=>e.scrollHeight<=e.clientHeight+1));
    assert.equal(await el('examplesBtn').getAttribute('aria-expanded'),'true');
    assert.ok(await el('tryRow').evaluate(e=>e.scrollWidth<=e.clientWidth+1));
    await shot('examples');
    const chip = page.locator('[data-fill="提取当前网页商品信息到桌面表格"]');
    await chip.click();
    assert.equal(await el('cmdInput').inputValue(),'提取当前网页商品信息到桌面表格');
    assert.ok(await el('tryRow').isHidden());
    await set({phase:'review',voice_review:true,voice_generation:5,voice_transcript:'草稿'});
    assert.ok(await el('examplesBtn').isDisabled());
    const draft = await el('cmdInput').inputValue();
    await page.locator('[data-fill="画一只鸭子"]').evaluate(e=>e.click());
    assert.equal(await el('cmdInput').inputValue(),draft);
    assert.deepEqual(await page.evaluate(()=>window.testCalls.filter(([k])=>['submit','send_review','voice_start'].includes(k))),[]);
    await page.setViewportSize({width:760,height:550});
  });
  await test('product batch requires the current link preview and deliberate one-time choice', async () => {
    await page.setViewportSize({width:632,height:600});
    await el('examplesBtn').click();
    await page.locator('[data-fill="逐个采集当前页商品详情到桌面表格"]').click();
    assert.equal(await el('cmdInput').inputValue(),'逐个采集当前页商品详情到桌面表格');
    const links = ['blue-cup','bamboo-basket','paper-lamp'].map(name=>'https://shop.example.com/products/'+name);
    const plan = {route:'fast', actions:[{action:'product_batch',limit:10}], gate:{once:true,categories:['save_write']},
      say:'本页共找到 3 个可核实的商品链接。确认后逐个联网读取公开详情，不使用登录信息。结果和下列地址将保存到桌面新表格。请保持列表页面不变。',
      product_preview:links,review_id:'fixture-a'};
    await set({phase:'confirm',busy:true,plan});
    assert.equal(await page.locator('.product-links .act-text').count(),3);
    assert.equal(await el('planGrant').count(),0);
    assert.equal(await el('planApprove').innerText(),'仅采集这 3 件');
    assert.equal(await page.locator('#planHost a').count(),0);
    await shot('product-preview');
    await page.keyboard.press('Enter');
    assert.deepEqual(await page.evaluate(()=>window.testCalls.filter(([k])=>k==='confirm')),[]);
    await set({plan:{...plan,review_id:'fixture-b',product_preview:[...links,'<img onerror="bad()">',...links,...links]}});
    assert.equal(await page.locator('#planHost img').count(),0);
    assert.ok(await page.locator('.product-links').evaluate(e=>e.scrollHeight>e.clientHeight));
    await el('planApprove').click();
    assert.deepEqual(await page.evaluate(()=>window.testCalls.filter(([k])=>k==='confirm')),[['confirm',true,false,'fixture-b']]);
    await page.setViewportSize({width:760,height:550});
  });
  await test('mic error survives poll', async () => {
    await shot('idle');
    await el('micBtn').click();
    await page.waitForTimeout(420);
    assert.match(await el('panel').innerText(), /没有可用的麦克风/);
  });
  await test('recording and ASR are cancellable in both views', async () => {
    await set({phase:'recording', voice_recording:true, status:'正在聆听', mic_level:.7, vad_phase:'speaking'});
    await shot('listening');
    assert.ok(await el('stopBtn').isVisible());
    await set({phase:'thinking',voice_recording:false,voice_busy:true, status:'正在识别语音…'});
    assert.ok(await el('stopBtn').isVisible());
    await el('collapseBtn').click();
    await el('compactStopBtn').waitFor();
    await page.keyboard.press('Escape');
    await page.waitForFunction(() => window.testCalls.some(c => c[0]==='stop'));
  });
  await test('draft survives blur, model selection and polls', async () => {
    await el('settingsBtn').click();
    await shot('settings');
    await section('voicePrefs');
    await page.evaluate(() => document.querySelectorAll('details').forEach(d => d.open=true));
    await el('voiceCloudBaseUrl').fill('https://asr.example.invalid/v1');
    await el('voiceCloudModel').fill('new-id');
    await section('voiceWords');
    await el('voiceHotwords').fill('词条A');
    await el('voiceCorrections').fill('晴天=情天');
    await el('voiceCorrections').blur();
    await set({});
    assert.equal(await el('voiceHotwords').inputValue(), '词条A');
    assert.equal(await el('voiceCorrections').inputValue(), '晴天=情天');
    await section('voicePrefs');
    await el('voiceCloudSave').click();
    const cfg = await page.evaluate(() => window.testCalls.find(c => c[0]==='set_voice_cloud_config')?.[1]);
    assert.equal(cfg.base_url, 'https://asr.example.invalid/v1');
    assert.equal(cfg.model, 'new-id');
    await set({voice_cloud_model:'已从服务更新的值'});
    assert.equal(await el('voiceCloudModel').inputValue(), '已从服务更新的值');
    assert.equal(await el('voiceHotwords').inputValue(), '词条A');
    await el('settingsDone').click();
    await el('settingsBtn').click();
    await section('voiceWords');
    assert.equal(await el('voiceHotwords').inputValue(), '词库');
  });
  await test('grant checkbox survives focus, polling and pending save', async () => {
    await openSafety();
    await page.evaluate(() => {
      const cb = window.testCheckbox = document.querySelector('#grantCategoryList input');
      cb.focus();
      cb.checked = true;
      window.pywebview.api.set_permanent_grant = () => new Promise(resolve => { window.finishGrant = resolve; });
      cb.dispatchEvent(new Event('change',{bubbles:true}));
    });
    await set({status:'状态更新'});
    assert.ok(await page.evaluate(() => document.contains(window.testCheckbox) && window.testCheckbox.checked && document.activeElement === window.testCheckbox));
    await page.evaluate(() => window.finishGrant({ok:true}));
  });
  await test('preferences survive refresh and preview leaves existing draft alone', async () => {
    await el('settingsBtn').click();
    await section('voicePrefs');
    await el('reviewBeforeSend').check();
    await el('voicePause').selectOption('900');
    await set({});
    assert.ok(await el('reviewBeforeSend').isChecked());
    assert.equal(await el('voicePause').inputValue(),'900');
    await el('settingsDone').click();
    await el('cmdInput').fill('原来的草稿');
    await set({phase:'review',voice_review:true,voice_generation:3,voice_transcript:'识别结果'});
    assert.equal(await el('cmdInput').inputValue(),'原来的草稿');
    assert.ok(await el('sendBtn').isDisabled());
    await el('voiceEditBtn').click();
    assert.equal(await el('cmdInput').inputValue(),'识别结果');
  });
  await test('review edits survive poll, no automatic submit', async () => {
    await set({phase:'review',voice_review:true,voice_generation:2,voice_transcript:'打开机算器'});
    assert.equal(await el('cmdInput').inputValue(), '打开机算器');
    await el('cmdInput').fill('打开计算器');
    await set({});
    assert.equal(await el('cmdInput').inputValue(), '打开计算器');
    assert.equal(await page.evaluate(() => window.testCalls.filter(c => ['submit','send_review'].includes(c[0])).length), 0);
    await shot('review');
    await el('sendBtn').click();
    assert.deepEqual(await page.evaluate(() => window.testCalls.filter(c => ['submit','send_review'].includes(c[0]))), [['send_review','打开计算器',2]]);
  });
  await test('truncated review shows the configured limit and preserves edit, send and discard', async () => {
    await page.setViewportSize({width:632,height:680});
    await el('cmdInput').fill('已有草稿');
    await set({phase:'review', voice_review:true, voice_generation:11, busy:false, plan:null,
      voice_transcript:'这是触顶后的识别原文', voice_review_truncated_seconds:20});
    const shown20 = '录音达到最长 20 秒，后段可能未录入。请核对识别文字是否完整，再发送、修改或重录。';
    await page.waitForFunction(() => {
      const n = document.getElementById('reviewNotice');
      return n && !n.classList.contains('hidden') && n.textContent.includes('20') &&
        window.__agentTest.state().voice_review_truncated_seconds === 20;
    });
    assert.equal(await el('reviewNotice').innerText(), shown20);
    assert.equal(await el('reviewNotice').getAttribute('role'), 'status');
    assert.ok(await el('reviewNotice').isVisible());
    assert.ok(await el('reviewDiscard').isVisible());
    assert.equal(await el('cmdInput').inputValue(), '已有草稿');
    assert.ok(await el('sendBtn').isDisabled());
    assert.deepEqual(await page.evaluate(() => window.testCalls.filter(c => ['submit','send_review','discard_voice'].includes(c[0]))), []);
    await shot('review-truncated');

    // The limit comes from backend state; it is not hard-coded in the renderer.
    await set({voice_review_truncated_seconds: 37.5});
    await page.waitForFunction(() => document.getElementById('reviewNotice').textContent.includes('37.5'));
    assert.equal(await el('reviewNotice').innerText(), shown20.replace('20', '37.5'));

    // Existing edit + send path still sends only the deliberately edited text.
    await el('voiceEditBtn').click();
    assert.equal(await el('cmdInput').inputValue(), '这是触顶后的识别原文');
    await el('cmdInput').fill('修改后的指令');
    assert.ok(await el('sendBtn').isEnabled());
    await el('sendBtn').click();
    assert.deepEqual(await page.evaluate(() => window.testCalls.filter(c => ['submit','send_review'].includes(c[0]))),
      [['send_review','修改后的指令',11]]);
    await page.waitForFunction(() => !window.testState.voice_review &&
      document.getElementById('reviewNotice').classList.contains('hidden'));
    assert.ok(await el('reviewNotice').isHidden());

    // Discard still restores the pre-review draft and removes the notice.
    await el('cmdInput').fill('丢弃后应保留的草稿');
    await set({phase:'review', voice_review:true, voice_generation:12, busy:false, plan:null,
      voice_transcript:'第二次触顶', voice_review_truncated_seconds:20});
    await page.waitForFunction(() => !document.getElementById('reviewNotice').classList.contains('hidden') &&
      window.__agentTest.state().voice_review_truncated_seconds === 20);
    await el('reviewDiscard').click();
    await page.waitForFunction(() => !window.testState.voice_review &&
      document.getElementById('reviewNotice').classList.contains('hidden'));
    assert.deepEqual(await page.evaluate(() => window.testCalls.filter(c => c[0] === 'discard_voice')), [['discard_voice']]);
    assert.equal(await el('cmdInput').inputValue(), '丢弃后应保留的草稿');
    assert.equal(await el('reviewNotice').innerText(), '');
  });
  await test('normal review keeps its existing hint without a truncation notice', async () => {
    await page.setViewportSize({width:632,height:680});
    await set({phase:'review', voice_review:true, voice_generation:3, busy:false, plan:null,
      voice_transcript:'正常静音结束', voice_review_truncated_seconds:null});
    await page.waitForFunction(() => window.__agentTest.state().voice_review_truncated_seconds == null);
    assert.ok(await el('reviewNotice').isHidden());
    assert.equal(await el('reviewNotice').innerText(), '');
    assert.ok(await el('lastHeard').isVisible());
    assert.ok(await el('reviewDiscard').isVisible());
    assert.equal(await el('cmdInput').inputValue(), '正常静音结束');
  });
  await test('discard keeps latest draft edits separate from recognized-text edits', async () => {
    // No draft: editing recognized text must not become a restored draft.
    await el('cmdInput').fill('');
    await set({phase:'review', voice_review:true, voice_generation:30, busy:false, plan:null,
      voice_transcript:'无草稿识别'});
    assert.equal(await el('cmdInput').inputValue(), '无草稿识别');
    await el('cmdInput').fill('无草稿识别（改）');
    await el('reviewDiscard').click();
    await page.waitForFunction(() => !window.testState.voice_review);
    assert.equal(await el('cmdInput').inputValue(), '');

    // Existing draft, unchanged: discard restores it.
    await el('cmdInput').fill('整理报告');
    await set({phase:'review', voice_review:true, voice_generation:31, busy:false, plan:null,
      voice_transcript:'识别一'});
    assert.equal(await el('cmdInput').inputValue(), '整理报告');
    await el('reviewDiscard').click();
    await page.waitForFunction(() => !window.testState.voice_review);
    assert.equal(await el('cmdInput').inputValue(), '整理报告');

    // Existing draft edited during review: discard restores the latest edit.
    await el('cmdInput').fill('整理报告');
    await set({phase:'review', voice_review:true, voice_generation:32, busy:false, plan:null,
      voice_transcript:'识别二'});
    await el('cmdInput').fill('整理报告，仅限本周');
    assert.ok(await el('sendBtn').isDisabled(), '审阅期间原草稿编辑不得绕过确认直接发送');
    await el('reviewDiscard').click();
    await page.waitForFunction(() => !window.testState.voice_review);
    assert.equal(await el('cmdInput').inputValue(), '整理报告，仅限本周');

    // Latest draft is frozen once the user switches to recognized text; edits
    // to recognized text are review-only and discard still restores the draft.
    await el('cmdInput').fill('整理报告');
    await set({phase:'review', voice_review:true, voice_generation:33, busy:false, plan:null,
      voice_transcript:'识别三'});
    await el('cmdInput').fill('整理报告，仅限本周');
    await el('voiceEditBtn').click();
    assert.equal(await el('cmdInput').inputValue(), '识别三');
    await el('cmdInput').fill('识别三（修改）');
    await el('reviewDiscard').click();
    await page.waitForFunction(() => !window.testState.voice_review);
    assert.equal(await el('cmdInput').inputValue(), '整理报告，仅限本周');
    assert.deepEqual(await page.evaluate(() => window.testCalls.filter(c => ['submit','send_review'].includes(c[0]))), []);
  });
  await test('confirm supersedes settings and mini, no duplicate decision', async () => {
    await el('settingsBtn').click();
    await set({phase:'confirm',busy:true,plan:{descriptions:Array(8).fill('很长的操作说明'.repeat(30)), gate:{categories:['delete']}}});
    assert.ok(await el('planCancel').isVisible());
    assert.ok(await el('miniBtn').isDisabled());
    assert.ok(await el('settingsView').isHidden());
    await shot('confirm');
    await page.keyboard.press('Enter');
    await page.waitForFunction(() => window.testCalls.some(c => c[0]==='confirm'));
    assert.deepEqual(await page.evaluate(() => window.testCalls.filter(c => c[0]==='confirm')), [['confirm',true,false]]);
  });
  await test('failed actions never presented as verified success', async () => {
    await set({phase:'error',result:{ok:false,route:'vision',checks:[{ok:false,detail:'目标未找到'}]}});
    assert.doesNotMatch(await el('resultHost').innerText(), /已完成|已验证执行/);
    assert.match(await el('resultHost').innerText(), /目标未找到/);
  });
  await test('narrow compact layout and stop remain in bounds', async () => {
    await page.setViewportSize({width:520,height:350});
    await el('collapseBtn').click();
    await set({busy:true,status:'正在执行'.repeat(20),permanent_grant:{enabled:true,categories:['send']}});
    for (const id of ['compactStopBtn','compactCloseBtn','compactInput']) {
      const box = await el(id).boundingBox();
      assert.ok(box && box.x>=0 && box.x+box.width<=520, id+' clipped');
    }
    await shot('compact');
  });
  await test('mini has no backing card; click and drag are distinct', async () => {
    await page.setViewportSize({width:760,height:300});
    await el('miniBtn').click();
    await el('miniView').waitFor();
    await page.setViewportSize({width:56,height:56});
    await set({});
    const rect = await el('miniView').boundingBox();
    assert.deepEqual(rect,{x:0,y:0,width:56,height:56});
    assert.equal(await el('panel').evaluate(e=>getComputedStyle(e).backgroundColor),'rgba(0, 0, 0, 0)');
    assert.equal(await el('miniView').evaluate(e=>getComputedStyle(e,'::after').display),'none');
    const led = await el('miniLed').boundingBox();
    assert.ok(Math.hypot(led.x+led.width-28,led.y+led.height-28)<28);
    await shot('mini-idle');
    await set({busy:true,phase:'executing'});
    await shot('mini-busy');
    await set({busy:false,phase:'idle'});
    await page.mouse.move(25,25); await page.mouse.down();
    await page.mouse.move(45,25,{steps:5}); await page.mouse.up();
    await set({});
    assert.ok(await el('miniView').isVisible());
    await el('miniView').click();
    // The real set_mini(False) resizes the host HWND. A mock bridge cannot
    // resize Chromium, so verify its request first and then mirror that resize.
    await page.waitForFunction(() => window.testState.mini === false);
    assert.deepEqual(await page.evaluate(() => window.testCalls.filter(c => c[0] === 'set_mini')),
      [['set_mini',true],['set_mini',false]]);
    await page.setViewportSize({width:760,height:300});
    await el('mainView').waitFor();
    assert.ok(!await el('miniView').evaluate(e=>e.classList.contains('smooth-edge')));
    assert.ok(await page.evaluate(() => window.testCalls.some(c=>c[0]==='drag_move')));
  });
  await test('host without alpha composition keeps interactive CSS outline', async () => {
    await page.evaluate(()=>{window.testNoLayer=true;});
    await el('miniBtn').click();
    await page.setViewportSize({width:56,height:56});
    await el('miniView').waitFor();
    assert.notEqual(await el('miniView').evaluate(e=>getComputedStyle(e,'::after').display),'none');
    await el('miniView').click();
    await page.waitForFunction(()=>window.testState.mini===false);
    await page.setViewportSize({width:760,height:350});
  });
  await test('live signal-only polls leave the microphone usable', async () => {
    await page.setViewportSize({width:760,height:350});
    await page.evaluate(() => { window.testMic = true; });
    await el('micBtn').click();
    await set({mic_level:.84, vad_phase:'speaking'});
    assert.ok(await el('micBtn').isEnabled());
    assert.equal(await el('micText').textContent(), '说完了');
    assert.equal(await el('micLevelFill').evaluate(e=>e.style.width),'84%');
    assert.equal(await el('vadLabel').textContent(),'正在听你说…');
    await el('micBtn').click();
    await el('stopBtn').waitFor();
    await page.waitForFunction(()=>document.querySelector('#voiceMark').dataset.signal==='decode');
    assert.deepEqual(await page.evaluate(()=>window.testCalls.filter(([k])=>/^voice_(start|stop)$/.test(k))),[['voice_start'],['voice_stop']]);
  });
  await test('compact strip keeps controls still and preserves its draft', async () => {
    await el('cmdInput').fill('先保留这句话');
    await el('collapseBtn').click();
    await page.setViewportSize({width:460,height:56});
    await set({});
    assert.equal(await el('compactInput').inputValue(),'先保留这句话');
    const mic = await el('compactMicBtn').boundingBox();
    await shot('strip-idle');
    await set({voice_recording:true, voice_generation:9, phase:'recording',mic_level:.33, vad_phase:'speaking',status:'正在听'.repeat(65)});
    assert.deepEqual(await el('compactMicBtn').boundingBox(),mic);
    assert.ok(await el('compactSendBtn').isHidden());
    assert.equal(await el('compactStopBtn').getAttribute('aria-label'),'取消录音');
    await shot('strip-listen');
    await set({voice_recording:false, phase:'executing', busy:true, permanent_grant:{enabled:true,categories:['send']}});
    for (const width of [460, 396, 360, 320]) {
      await page.setViewportSize({width,height:56});
      for (const id of ['compactCloseBtn','compactStopBtn','compactInput','compactGrantBadge','compactStatus']) {
        const box = await el(id).boundingBox();
        assert.ok(box && box.x>=0 && box.x+box.width<=width && box.width>24 && box.y+box.height<=56, `${width} ${id} clipped`);
      }
    }
    await el('compactStopBtn').click();
    await el('compactStopBtn').waitFor({state:'hidden'});
    await el('expandBtn').click();
    await page.setViewportSize({width:760,height:360});
    assert.equal(await el('cmdInput').inputValue(),'先保留这句话');
  });
  await test('disc reflects actual levels, active stop, errors, and return to idle', async () => {
    await el('miniBtn').click();
    await page.setViewportSize({width:56,height:56});
    const mv = el('miniView');
    await mv.waitFor();
    const state = () => mv.getAttribute('data-signal');
    const sample = () => mv.locator('.wave-glyph i').evaluateAll(bars=>bars.map(e=>e.getBoundingClientRect().height));
    assert.equal(await mv.getAttribute('title'), null);
    assert.equal(await state(), 'idle');
    await set({phase:'recording',voice_recording:true,continuous:true,mic_level:0});
    const quiet = await sample();
    assert.equal(await state(), 'listen');
    await set({mic_level:.64, vad_phase:'speaking'});
    const loud = await sample();
    assert.ok(loud.every((h,i)=>h>quiet[i]+5));
    assert.equal(await mv.evaluate(e=>e.getAnimations({subtree:true}).length),0,'reduced motion ignored');
    await shot('mini-listen');
    await mv.click({button:'right'});
    await page.waitForFunction(()=>window.testCalls.some(([k])=>k==='stop'));
    assert.equal(await page.evaluate(()=>window.testCalls.filter(([k])=>k==='stop').length),1);
    assert.ok(await mv.isVisible());
    await set({continuous:false,voice_busy:true,phase:'thinking'});
    assert.equal(await state(),'decode');
    await shot('mini-decode');
    await set({voice_busy:false, busy:true, phase:'executing'});
    assert.equal(await state(),'act');
    await set({busy:false,phase:'done',result:{run_id:'test',ok:true,executed:1}});
    assert.equal(await state(),'done');
    await shot('mini-done');
    await page.waitForFunction(()=>document.getElementById('miniView').dataset.signal==='idle');
    await set({phase:'error',status_kind:'error',result:{ok:false}});
    assert.equal(await state(),'error');
    await shot('mini-error');
    await mv.focus(); await page.keyboard.press('Enter');
    await page.waitForFunction(()=>window.testState.mini===false);
    assert.ok(!await page.evaluate(()=>window.testCalls.some(([k])=>['voice_start','submit','confirm','close_window'].includes(k))));
    await page.setViewportSize({width:760,height:350});
  });
  await test('late drag start flushes once; cancelled gesture never restores', async () => {
    await el('miniBtn').click();
    await page.setViewportSize({width:56,height:56});
    await page.evaluate(()=>{
      window.pywebview.api.drag_start=()=>new Promise(resolve=>{ window.startDrag=resolve; });
    });
    await page.mouse.move(26,26); await page.mouse.down();
    await page.mouse.move(48,24); await page.mouse.up();
    assert.ok(!await page.evaluate(()=>window.testCalls.some(([k])=>k==='drag_move')));
    await page.evaluate(()=>window.startDrag({ok:true}));
    await page.waitForFunction(()=>window.testCalls.some(([k])=>k==='drag_end'));
    assert.deepEqual(await page.evaluate(()=>window.testCalls.filter(([k])=>k==='drag_move')),[['drag_move',true,1]]);
    await page.mouse.down();
    await page.evaluate(()=>{ window.dispatchEvent(new Event('blur')); window.startDrag({ok:true}); });
    await page.mouse.up();
    await page.waitForFunction(()=>window.testCalls.filter(([k])=>k==='drag_end').length===2);
    assert.ok(await el('miniView').isVisible());
    await page.setViewportSize({width:760,height:350});
  });
  await test('confirmation escapes mini even with a pending meter read', async () => {
    await el('miniBtn').click();
    await page.setViewportSize({width:56,height:56});
    await set({voice_recording:true,phase:'recording',voice_generation:1});
    await set({voice_recording:false,mini:false,phase:'confirm',busy:true,plan:{descriptions:['等待确认'],gate:{categories:['send']}}});
    await page.setViewportSize({width:760,height:450});
    await el('planCancel').waitFor();
    assert.ok(await el('miniView').isHidden());
    assert.ok(!await page.evaluate(()=>window.testCalls.some(([k])=>k==='confirm')));
  });
  await test('continuous listening can shrink from either view without stopping the mic',async()=>{
    await page.setViewportSize({width:632,height:440});
    await shot('dialog-ready');
    await el('cmdInput').fill('留到稍后再写');
    await el('modeContinuousBtn').click();
    await page.waitForFunction(()=>window.__agentTest.state().voice_recording);
    assert.ok(await el('miniBtn').isEnabled());
    await shot('dialog-listening');
    await el('miniBtn').click();
    await page.setViewportSize({width:56,height:56});
    await el('miniView').waitFor();
    await set({mic_level:.68});
    assert.equal(await el('miniView').getAttribute('data-signal'),'listen');
    assert.ok(await el('miniView').evaluate(e=>e.hasAttribute('data-continuous')));
    await el('miniView').click();
    await page.waitForFunction(()=>!window.testState.mini);
    await page.setViewportSize({width:632,height:440});
    await el('collapseBtn').click();
    await page.setViewportSize({width:460,height:56});
    assert.ok(await el('compactMiniBtn').isEnabled());
    await el('compactMiniBtn').click();
    await page.setViewportSize({width:56,height:56});
    await set({voice_recording:false,voice_busy:true,phase:'thinking'});
    assert.equal(await el('miniView').getAttribute('data-signal'),'decode');
    await set({voice_busy:false,busy:true,phase:'executing'});
    assert.equal(await el('miniView').getAttribute('data-signal'),'act');
    await set({voice_recording:true,voice_generation:8,busy:false,phase:'recording'});
    assert.equal(await el('miniView').getAttribute('data-signal'),'listen');
    await el('miniView').click();
    await page.waitForFunction(()=>!window.testState.mini);
    await page.setViewportSize({width:460,height:56});
    assert.equal(await el('compactInput').inputValue(),'留到稍后再写');
    assert.deepEqual(await page.evaluate(()=>window.testCalls.filter(([k])=>['voice_start','voice_stop','stop','submit'].includes(k))),[]);
    await page.setViewportSize({width:632,height:440});
  });
  await test('mini pointerup fallback still expands without click but never closes a re-entered mini view',async()=>{
    await page.setViewportSize({width:632,height:440});
    await el('modeContinuousBtn').click();
    await page.waitForFunction(()=>window.testState.voice_recording);
    await el('miniBtn').click();
    await page.waitForFunction(()=>window.testState.mini);
    await el('miniView').waitFor();
    await page.evaluate(()=>{ window.testCalls.length = 0; });
    await el('miniView').dispatchEvent('pointerdown',{button:0,pointerId:91,clientX:28,clientY:28,bubbles:true});
    await el('miniView').dispatchEvent('pointerup',{button:0,pointerId:91,clientX:28,clientY:28,bubbles:true});
    await page.waitForFunction(()=>!window.testState.mini,null,{timeout:2000});
    await page.waitForTimeout(120);
    assert.deepEqual(await page.evaluate(()=>window.testCalls.filter(([k])=>k==='set_mini')),[['set_mini',false]]);
    await el('collapseBtn').click();
    await page.waitForFunction(()=>window.testState.compact);
    await el('compactMiniBtn').click();
    await page.waitForFunction(()=>window.testState.mini);
    await el('miniView').waitFor();
    await page.evaluate(()=>{ window.testCalls.length = 0; });
    await page.evaluate(()=>new Promise(resolve=>{
      const mv=document.querySelector('#miniView');
      mv.dispatchEvent(new PointerEvent('pointerdown',{button:0,pointerId:92,clientX:28,clientY:28,bubbles:true}));
      mv.dispatchEvent(new PointerEvent('pointerup',{button:0,pointerId:92,clientX:28,clientY:28,bubbles:true}));
      mv.dispatchEvent(new MouseEvent('click',{bubbles:true,detail:1}));
      setTimeout(()=>{ document.querySelector('#compactMiniBtn').click(); setTimeout(resolve,160); },20);
    }));
    assert.equal(await page.evaluate(()=>window.testState.mini),true);
    assert.ok(await el('miniView').isVisible());
    assert.deepEqual(await page.evaluate(()=>window.testCalls.filter(([k])=>k==='set_mini')),[['set_mini',false],['set_mini',true]]);
    await page.setViewportSize({width:632,height:440});
  });
  await test('dialog reply stays readable while re-listening; details expand only on demand',async()=>{
    await set({continuous:true,mode:'continuous',voice_recording:true,phase:'recording',voice_generation:8,
      voice_transcript:'把这份报告保存到桌面',mic_level:.44,vad_phase:'speaking',
      result:{ok:true,executed:1,say:'报告已保存到桌面，原文件保留在原来的位置。',checks:[{ok:true,detail:'保存文件'}],elapsed_ms:750}});
    assert.match(await el('resultHost').innerText(),/报告已保存/);
    assert.ok(await page.locator('.res-checks').isHidden());
    await shot('dialog-reply');
    await page.locator('.res-details summary').click();
    await page.locator('.res-checks').waitFor();
    assert.ok(await el('stopBtn').isVisible());
    await page.keyboard.press('Escape');
    await page.waitForFunction(()=>!window.testState.continuous);
    await el('settingsBtn').click();
    await section('windowPrefs');
    await el('voiceBubblePosition').selectOption('off');
    await page.waitForFunction(()=>window.testState.voice_bubble_position==='off');
    await el('settingsDone').click();
  });
  await test('single recording and confirmation stay protected, ASR in continuous remains collapsible',async()=>{
    await set({voice_recording:true,phase:'recording'});
    assert.ok(await el('miniBtn').isDisabled());
    await set({voice_recording:false,continuous:true,mode:'continuous',phase:'thinking',voice_busy:true});
    assert.ok(await el('miniBtn').isEnabled());
    await set({voice_busy:false,busy:true,phase:'confirm',plan:{descriptions:['发送消息'],gate:{categories:['send']}}});
    assert.ok(await el('miniBtn').isDisabled());
    assert.ok(await el('planCancel').isVisible());
    await shot('dialog-confirm');
    await set({phase:'review',busy:false,plan:null,voice_review:true,voice_transcript:'等我确认'});
    assert.ok(await el('miniBtn').isDisabled());
    assert.ok(await el('reviewDiscard').isVisible());
  });
  await test('one-shot pointer requests cannot be granted permanently or by an unrelated Enter',async()=>{
    await page.setViewportSize({width:632,height:460});
    await set({phase:'confirm',busy:true,plan:{route:'vision',descriptions:['单击目标位置'],
      say:'这次需要使用系统鼠标。只有你同意才执行，移动鼠标即可中止。',gate:{pointer:true,once:true,categories:['coordinate_click']}}});
    await el('planApprove').waitFor();
    assert.match(await el('planHost').innerText(), /允许助手使用系统鼠标？/);
    assert.match(await el('planApprove').innerText(), /仅允许这一次/);
    assert.ok(!await el('planGrant').count());
    await page.keyboard.press('Enter');
    assert.ok(!await page.evaluate(()=>window.testCalls.some(([k])=>k==='confirm')));
    await shot('pointer-once');
    await el('planCancel').click();
    assert.deepEqual(await page.evaluate(()=>window.testCalls.filter(([k])=>k==='confirm')), [['confirm',false,false]]);
  });
  await test('pointer block survives polling and no false success for weak effect',async()=>{
    await page.setViewportSize({width:632,height:650});
    await el('settingsBtn').click();
    await page.locator('[data-section=safetyPrefs]').click();
    await el('pointerBlock').check();
    await set({});
    assert.ok(await el('pointerBlock').isChecked());
    await shot('pointer-settings');
    await el('settingsDone').click();
    await set({phase:'done',status_kind:'info',status:'已派发 · 目标结果未核实',result:{run_id:'unverified',ok:true,unverified:true,executed:1,say:'目标结果未核实',checks:[{ok:true,verified:false,detail:'画面有变化'}]}});
    assert.equal(await el('voiceMark').getAttribute('data-signal'),'idle');
    assert.doesNotMatch(await el('resultHost').textContent(),/点击已生效|已完成|已核验/);
  });
  await test('independent pointer is default and changes only through explicit setting',async()=>{
    await page.setViewportSize({width:632,height:620});
    await el('settingsBtn').click();
    await page.locator('[data-section=safetyPrefs]').click();
    assert.equal(await el('pointerMode').inputValue(),'independent');
    assert.match(await el('pointerNote').textContent(),/移动不弹确认/);
    await shot('independent-settings');
    await el('pointerMode').selectOption('physical');
    await set({});
    assert.equal(await el('pointerMode').inputValue(),'physical');
    await el('pointerMode').selectOption('independent');
    await set({});
    assert.deepEqual(await page.evaluate(()=>window.testCalls.filter(([k])=>k==='set_pointer_mode')),[['set_pointer_mode','physical'],['set_pointer_mode','independent']]);
  });
  await test('independent guard asks about an effect not permission to take over the cursor',async()=>{
    await set({phase:'confirm',busy:true,plan:{descriptions:['删除已选文件'],gate:{once:true,independent:true,categories:['delete']}}});
    assert.ok(await el('planCancel').isVisible());
    assert.match(await el('planHost').innerText(),/核对目标和操作/);
    assert.doesNotMatch(await el('planHost').innerText(),/导出|允许助手使用系统鼠标|永久允许/);
  });
  await test('direct pointer persists across polls, respects blocking and can be revoked',async()=>{
    await page.setViewportSize({width:632,height:590});
    await set({pointer_mode:'physical_direct_extra'});
    await el('settingsBtn').click();
    await page.locator('[data-section=safetyPrefs]').click();
    const mode=el('pointerMode');
    assert.equal(await mode.inputValue(),'independent');
    assert.deepEqual(await mode.locator('option').allTextContents(),['独立指针 · 默认','系统鼠标 · 每次询问','系统鼠标 · 直接使用']);
    await mode.selectOption('physical_direct');
    await set({});
    assert.equal(await mode.inputValue(),'physical_direct');
    assert.match(await el('pointerNote').textContent(),/普通点击不再询问.*敏感操作仍需确认.*核对目标.*停止.*滚轮.*接管.*急停/);
    assert.match(await el('pointerNote').textContent(),/进入微信.*直接单击一次/);
    assert.match(await el('tolText').textContent(),/直接使用/);
    assert.doesNotMatch(await el('tolText').textContent(),/逐次|独立指针/);
    assert.ok(!await el('grantEnabled').isChecked());
    await el('settingsDone').click();
    await el('settingsBtn').click();
    await page.locator('[data-section=safetyPrefs]').click();
    assert.equal(await mode.inputValue(),'physical_direct');
    await shot('pointer-direct-settings');
    await el('pointerBlock').check();
    await set({});
    assert.equal(await mode.inputValue(),'physical_direct');
    assert.match(await el('pointerNote').textContent(),/禁止坐标点击.*优先/);
    assert.match(await el('tolText').textContent(),/禁止坐标点击/);
    await el('pointerBlock').uncheck();
    await mode.selectOption('physical');
    await set({});
    assert.match(await el('pointerNote').textContent(),/逐次询问/);
    await mode.selectOption('independent');
    await set({});
    assert.equal(await mode.inputValue(),'independent');
    assert.deepEqual(await page.evaluate(()=>window.testCalls.filter(([k])=>k==='set_pointer_mode' || k==='set_permanent_grant')),
      [['set_pointer_mode','physical_direct'],['set_pointer_mode','physical'],['set_pointer_mode','independent']]);
  });
  await test('failed direct pointer preference does not show success or change mode',async()=>{
    await set({pointer_mode:'physical'});
    await page.evaluate(()=>window.testRejectPointer=true);
    await el('settingsBtn').click();
    await page.locator('[data-section=safetyPrefs]').click();
    await el('pointerMode').selectOption('physical_direct');
    await set({});
    assert.equal(await el('pointerMode').inputValue(),'physical');
    assert.match(await el('settingsMsg').textContent(),/未能保存/);
    assert.match(await el('pointerNote').textContent(),/逐次询问/);
  });
  await test('keyboard WeChat check waits for full panel, submits only the fixed command and preserves drafts',async()=>{
    await page.setViewportSize({width:632,height:590});
    const draft='  这条指令留到稍后再发  ';
    await el('cmdInput').fill(draft);
    await el('cmdInput').evaluate(e=>e.setSelectionRange(3,7));
    await set({pointer_mode:'physical_direct',pointer_blocked:true});
    await openSafety();
    await section('voiceWords');
    await el('voiceHotwords').fill('未保存的词条');
    await page.locator('[data-section=safetyPrefs]').click();
    const probe=page.getByRole('button',{name:'检测微信',exact:true});
    assert.equal(await probe.getAttribute('aria-describedby'),'wechatProbeHint');
    assert.equal(await el('wechatProbeHint').innerText(),'只检测，不点击');
    await el('pointerBlock').focus();
    await page.keyboard.press('Tab');
    await set({status:'就绪'});
    assert.ok(await probe.evaluate(e=>e===document.activeElement && e.matches(':focus-visible')));
    assert.deepEqual(await probeCalls(),[]);
    await shot('wechat-probe-settings');
    await page.evaluate(()=>{
      window.pywebview.api.submit=()=>{
        const ui=window.__agentTest;
        window.testProbeView=!ui.state().settingsOpen && !ui.state().compact &&
          document.querySelector('#mainView').clientHeight>0 && !document.querySelector('#settingsView').clientHeight &&
          window.testHeight===ui.measure() && window.testHeight<590;
        Object.assign(window.testState,{phase:'thinking',busy:true,status:'正在检测微信…'});
        return {ok:true};
      };
    });
    await page.keyboard.press('Enter');
    await page.waitForFunction(()=>window.__agentTest.busy());
    assert.ok(await page.evaluate(()=>window.testProbeView));
    assert.ok(await el('wechatProbe').isDisabled() && await el('resultHost').isHidden());
    const say='微信主窗口和左侧会话列表可见。未点击，也未发送消息。';
    await set({busy:false,phase:'done',status:'已回复 · 未操作电脑',status_kind:'ok',result:{ok:true,executed:0,say}});
    assert.equal(await el('readerText').innerText(),say);
    assert.equal(await el('cmdInput').inputValue(),draft);
    assert.deepEqual(await el('cmdInput').evaluate(e=>[document.activeElement===e,e.selectionStart,e.selectionEnd]),[true,3,7]);
    await fitWindow();
    await shot('wechat-probe-result');
    await page.setViewportSize({width:632,height:590});
    await openSafety();
    assert.equal(await el('voiceHotwords').inputValue(),'未保存的词条');
    assert.ok(await probe.isEnabled() && await el('pointerBlock').isChecked());
    assert.deepEqual(await probeCalls(),[['submit','检测微信']]);
  });
  await test('narrow WeChat check blocks duplicate activation and a delayed receipt cannot erase an error',async()=>{
    await page.setViewportSize({width:360,height:440});
    await el('cmdInput').fill('待编辑的草稿');
    await openSafety();
    for (const id of ['wechatProbe','wechatProbeHint']) {
      const box=await el(id).boundingBox();
      assert.ok(box && box.x>=0 && box.x+box.width<=360 && box.y+box.height<=440, id+' clipped');
    }
    await shot('wechat-probe-narrow');
    await page.evaluate(()=>{
      window.pywebview.api.submit=()=>new Promise(resolve=>{window.finishProbe=resolve;});
    });
    await el('wechatProbe').click();
    await page.waitForFunction(()=>!!window.finishProbe);
    await el('wechatProbe').dispatchEvent('click');
    await el('cmdInput').press('Enter');
    const error='微信主窗口被遮挡，请移开遮挡窗口后再检测。';
    await set({phase:'error',status_kind:'error',status:'检测未通过',result:{ok:false,error}});
    assert.equal(await el('readerText').innerText(),error);
    await page.evaluate(()=>window.finishProbe({ok:true}));
    await set({});
    assert.equal(await el('readerText').innerText(),error);
    assert.equal(await el('cmdInput').inputValue(),'待编辑的草稿');
    assert.ok(await el('sendBtn').isEnabled());
    assert.deepEqual(await probeCalls(),[['submit','检测微信']]);
    await shot('wechat-probe-error');
  });
  await test('WeChat check stays disabled during mic tests, voice, execution, confirmation and review',async()=>{
    await page.setViewportSize({width:632,height:590});
    await openSafety();
    for (const state of [{voice_test_active:true},{voice_test_busy:true},{voice_recording:true},{voice_busy:true},
      {busy:true,phase:'executing'},{phase:'confirm'},{phase:'review',voice_review:true}]) {
      await set({busy:false,phase:'idle',voice_recording:false,voice_busy:false,voice_test_active:false,voice_test_busy:false,...state});
      assert.ok(await el('wechatProbe').isDisabled(),JSON.stringify(state));
      await el('wechatProbe').dispatchEvent('click');
    }
    assert.deepEqual(await probeCalls(),[]);
  });
  await test('WeChat check aborts on a new confirmation while restoring; bridge rejection leaves draft intact',async()=>{
    await el('cmdInput').fill('不要提交');
    await openSafety();
    await page.waitForFunction(()=>window.testHeight===590);
    await page.evaluate(()=>{
      window.pywebview.api.resize_height=()=>window.finishResize ? {ok:true} : new Promise(resolve=>{window.finishResize=resolve;});
    });
    await el('wechatProbe').click();
    await page.waitForFunction(()=>!!window.finishResize);
    await set({phase:'confirm',busy:true,plan:{descriptions:['等待核对'],gate:{once:true}}});
    await page.evaluate(()=>{
      window.pywebview.api.resize_height=()=>({ok:true});
      window.finishResize({ok:true});
    });
    await el('planCancel').waitFor();
    assert.deepEqual(await probeCalls(),[]);
    await set({phase:'idle',busy:false,plan:null});
    await openSafety();
    await page.evaluate(()=>{window.pywebview.api.submit=()=>({ok:false,error:'请先结束录音'});});
    await el('wechatProbe').click();
    await el('inputError').waitFor();
    assert.equal(await el('inputError').innerText(),'请先结束录音');
    assert.equal(await el('cmdInput').inputValue(),'不要提交');
    assert.deepEqual(await probeCalls(),[['submit','检测微信']]);
  });
  await test('direct sensitive and mixed plans confirm the actions only, once, without stale commentary',async()=>{
    await page.setViewportSize({width:632,height:460});
    const gate = {pointer:true,direct:true,once:true,categories:['delete']};
    await set({phase:'confirm',busy:true,pointer_mode:'physical_direct',category_labels:{delete:'删除/清空'},
      plan:{route:'fast',actions:[{action:'click'}],descriptions:['单击「删除已选文件」'],say:'允许助手使用系统鼠标？已完成。',gate}});
    const plan=el('planHost');
    assert.match(await plan.innerText(),/请核对目标和操作/);
    assert.match(await plan.innerText(),/涉及：删除\/清空/);
    assert.match(await plan.innerText(),/单击「删除已选文件」/);
    assert.match(await plan.innerText(),/尚未执行/);
    assert.doesNotMatch(await plan.innerText(),/导出|允许|使用系统鼠标|已完成|已执行/);
    assert.equal(await el('planApprove').innerText(),'确认执行');
    await page.keyboard.press('Enter');
    assert.deepEqual(await page.evaluate(()=>window.testCalls.filter(([k])=>k==='confirm')),[]);
    await shot('pointer-direct-confirm');
    await el('planCancel').click();
    await set({phase:'confirm',busy:true,plan:{route:'vision',descriptions:['点击文档','输入文字「示例」'],
      actions:[{action:'click'},{action:'type'}],gate:{...gate,categories:[]}}});
    assert.deepEqual(await plan.locator('.act-text').allTextContents(),['点击文档','输入文字「示例」']);
    assert.doesNotMatch(await plan.innerText(),/允许|使用系统鼠标|仅本次导出|已完成/);
    await el('planApprove').click();
    assert.deepEqual(await page.evaluate(()=>window.testCalls.filter(([k])=>k==='confirm')),[['confirm',false,false],['confirm',true,false]]);
  });
  await test('only a real export is labeled export, even for other single-use plans',async()=>{
    const gate = {once:true,categories:['save_write']};
    await set({phase:'confirm',busy:true,plan:{actions:[{action:'page_export'}],descriptions:['写入当前页正文'],gate}});
    assert.match(await el('planHost').innerText(),/仅本次导出/);
    await set({plan:{actions:[{action:'click'},{action:'page_export'}],descriptions:['单击目标','写入当前页正文'],gate}});
    assert.doesNotMatch(await el('planHost').innerText(),/仅本次导出|仅导出/);
  });
  await test('WeChat recovery switches only, preserves draft, never repeats the failed action',async()=>{
    await page.setViewportSize({width:632,height:470});
    const err={ok:false,executed:0,error_code:'E_WECHAT_FOREGROUND',error:'请先切到微信主窗口。'};
    await set({phase:'error',result:err});
    const btn=el('wechatActivate');
    assert.ok(await btn.isVisible() && await btn.isEnabled());
    assert.ok(await el('resultSettings').isHidden());
    await el('cmdInput').fill('不要提交的草稿');
    await page.evaluate(()=>{window.pywebview.api.submit=()=>new Promise(resolve=>{window.finishActivate=resolve;});});
    await btn.click();
    await btn.dispatchEvent('click');
    await set({phase:'done',result:{ok:true,executed:1,say:'微信窗口已在前台。'}});
    await page.evaluate(()=>window.finishActivate({ok:true}));
    assert.ok(await btn.isHidden());
    assert.equal(await el('cmdInput').inputValue(),'不要提交的草稿');
    assert.deepEqual(await probeCalls(),[['submit','激活微信']]);
    await set({phase:'error',result:{...err,error_code:'E_WECHAT_ENTRY_PENDING'}});
    assert.ok(await btn.isHidden());
    await set({phase:'recording',voice_recording:true,continuous:true,result:err});
    assert.ok(await btn.isDisabled());
    await btn.dispatchEvent('click');
    assert.deepEqual(await probeCalls(),[['submit','激活微信']]);
  });
  await test('entry failure offers a switch and probe, never a second login click',async()=>{
    await set({phase:'error',result:{ok:false,executed:0,error_code:'E_WECHAT_ENTRY_WINDOW',error:'微信小窗不在前台。'}});
    assert.equal(await el('wechatActivate').innerText(),'切回微信并检测按钮');
    await el('cmdInput').fill('暂不发送的草稿');
    await el('wechatActivate').click();
    assert.deepEqual(await probeCalls(),[['submit','切回微信并检测按钮']]);
    assert.equal(await el('cmdInput').inputValue(),'暂不发送的草稿');
    await set({phase:'done',busy:false,result:{ok:true,executed:0,say:'已核对唯一可见的按钮，未点击。'}});
    assert.ok(await el('wechatActivate').isHidden());
    await shot('entry-probe');
  });
  await test('direct WeChat entry skips assistant confirmation; phone verification stays manual',async()=>{
    await set({pointer_mode:'physical_direct',phase:'executing',busy:true,plan:null});
    assert.ok(await el('planApprove').count()===0);
    await set({phase:'error',busy:false,result:{ok:false,error_code:'E_WECHAT_ENTRY_PENDING',error:'请检查手机确认或登录进度，我不会再点。'}});
    assert.match(await el('readerText').innerText(),/手机确认/);
    assert.equal(await el('planHost').innerText(),'');
    assert.ok(await el('wechatActivate').isHidden());
    assert.deepEqual(await page.evaluate(()=>window.testCalls.filter(([k])=>k==='confirm'||k==='submit')),[]);
  });
  await test('title export still requires one-shot approval and describes a new file',async()=>{
    await set({phase:'confirm',busy:true,plan:{route:'fast',gate:{once:true,categories:['save_write']},actions:[{action:'page_export',format:'notepad_headings'}],descriptions:['用记事本打开标题文件']}});
    assert.ok(await el('planApprove').isVisible());
    assert.match(await el('planHost').innerText(),/只导出当前网页标题/);
    assert.doesNotMatch(await el('planHost').innerText(),/网页可读正文/);
    assert.equal(await el('planGrant').count(),0);
  });
  await test('direct dispatch and weak feedback never show a permission card or claim success',async()=>{
    await set({pointer_mode:'physical_direct',phase:'executing',busy:true,plan:{gate:{pointer:true,direct:true,once:false}}});
    assert.equal(await el('planHost').innerText(),'');
    await set({phase:'done',busy:false,status_kind:'info',status:'已派发 · 目标结果未核实',plan:null,
      result:{ok:true,executed:1,run_id:'direct',unverified:true,checks:[{ok:true,verified:false}]}});
    assert.match(await el('readerText').innerText(),/目标结果未核实/);
    assert.doesNotMatch(await el('resultHost').textContent(),/已完成|已核验|✓/);
    assert.equal(await el('voiceMark').getAttribute('data-signal'),'idle');
    assert.deepEqual(await page.evaluate(()=>window.testCalls.filter(([k])=>k==='confirm' || k==='set_pointer_mode')),[]);
  });
  await test('short replies stay compact; tools depend on actual wrapping, not character count', async()=>{
    await page.setViewportSize({width:632,height:200});
    await set(reply('已收到。这是原来的第一行。\n这是第二行。'));
    assert.ok(await el('readerTools').isHidden());
    assert.equal((await reading()).range, 0);
    assert.equal((await reading()).height, (await reading()).line * 2);
    await fitWindow();
    await shot('reader-short');
    await set({reader:reader({seq:1,command:'size',font_size:20})});
    assert.equal((await reading()).size,20);
    assert.ok(await el('readerTools').isHidden());
    const oneParagraph = '每月最后一天核对账单，保留原件。'.repeat(6);
    await set(reply(oneParagraph, {key:'wrap'}));
    assert.ok(await el('readerTools').isHidden());
    await page.setViewportSize({width:360,height:480});
    await el('readerTools').waitFor();
    assert.ok((await reading()).range > 0);
    await page.setViewportSize({width:632,height:480});
    await el('readerTools').waitFor({state:'hidden'});
    await set(reply('一\n二\n三\n四\n五',{key:'lines'}));
    assert.ok(await el('readerTools').isVisible());
    await el('readerToggle').click();
    assert.equal((await reading()).range,0);
    assert.equal(await el('readerPercent').textContent(),'100%');
    assert.ok(await el('readerNext').isDisabled());
    await el('readerToggle').click();
    assert.equal((await reading()).range,(await reading()).line);
  });
  await test('paging from preview expands without skipping text; preview font changes are independent',async()=>{
    await page.setViewportSize({width:632,height:200});
    await set(reply(answer));
    await fitWindow();
    await el('readerLarger').click();
    await fitWindow();
    const preview = await reading();
    assert.equal(preview.size,16);
    assert.equal(preview.height,preview.line * 4);
    assert.equal(await el('readerToggle').getAttribute('aria-expanded'),'false');
    await el('readerNext').click();
    await fitWindow();
    const full=await reading();
    assert.ok(full.height>preview.height);
    assert.equal(full.top,preview.height-preview.line);
    await set({});
    assert.equal((await reading()).top,full.top);
  });
  await test('native height grows from 200px; page and font buttons preserve progress and the draft', async()=>{
    await page.setViewportSize({width:632,height:200});
    await el('cmdInput').fill('稍后再补上部门名称');
    await set({...reply(answer), voice_transcript:'月底复核应该怎么做？'});
    const preview = await fitWindow();
    const first = await reading();
    assert.equal(first.height, first.line * 4);
    assert.ok(await el('readerPrev').isDisabled());
    assert.equal(await el('readerPercent').textContent(),'0%');
    await shot('reader-preview');
    await el('readerToggle').click();
    const full = await fitWindow();
    const expanded = await reading();
    assert.ok(full > preview + 150 && full <= 650, `${preview} -> ${full}`);
    assert.ok(expanded.height > first.height * 2);
    assert.equal(await el('readerToggle').getAttribute('aria-expanded'),'true');
    await el('readerNext').click();
    const next = await reading();
    assert.equal(next.top, expanded.height-expanded.line);
    await set({status:'已回复'});
    assert.equal((await reading()).top, next.top);
    await el('readerPrev').click();
    assert.equal((await reading()).top, 0);
    await el('readerNext').click();
    await el('readerLarger').click();
    await fitWindow();
    const bigger = await reading();
    assert.equal(bigger.size, 16);
    assert.equal(bigger.top % bigger.line,0);
    assert.ok(Math.abs(next.top / next.range - bigger.top / bigger.range) <= bigger.line / bigger.range);
    await shot('reader-expanded');
    await el('readerSmaller').click();
    await el('readerToggle').click();
    assert.equal(await fitWindow(),preview);
    const smaller = await reading();
    assert.equal(smaller.size,14);
    assert.ok(Math.abs(next.top - smaller.top) <= smaller.line);
    assert.equal(await el('cmdInput').inputValue(),'稍后再补上部门名称');
    assert.deepEqual(await readerCalls(), ['expand','next','prev','next','larger','smaller','collapse'].map(a=>['reader_control',a,'reply-1']));
  });
  await test('voice changes are applied once per seq; selection, scroll and cached answer survive re-listening',async()=>{
    await page.setViewportSize({width:632,height:620});
    await set(reply(answer));
    const voice = (seq,command,patch={}) => reader({expanded:true,seq,command,...patch});
    await set({reader:voice(1,'expand')});
    const start = await reading();
    await set({reader:voice(2,'next')});
    assert.equal((await reading()).top,start.height-start.line);
    await el('readerText').evaluate(e=>{
      window.originalTextNode=e.firstChild;
      getSelection().setBaseAndExtent(e.firstChild,0,e.firstChild,8);
      e.scrollTop=123;
    });
    await set({phase:'recording',voice_recording:true,mode:'continuous',continuous:true,voice_generation:8,
      result:null,reader:voice(2,'next',{text:answer}),mic_level:.4,vad_phase:'speaking'});
    assert.ok(await page.evaluate(()=>window.originalTextNode===document.querySelector('#readerText').firstChild));
    assert.equal(await page.evaluate(()=>getSelection().toString()),answer.slice(0,8));
    assert.equal((await reading()).top,123);
    assert.equal(await el('readerText').textContent(),answer);
    assert.ok(await el('stopBtn').isVisible());
    await set({reader:voice(3,'bottom',{text:answer}),voice_generation:9,voice_transcript:'回答翻到底部'});
    assert.equal((await reading()).top,(await reading()).range);
    assert.equal(await el('readerPercent').textContent(),'100%');
    await set({reader:voice(4,'size',{text:answer,font_size:24}),voice_generation:10});
    assert.equal((await reading()).size,24);
    assert.ok(await el('readerLarger').isDisabled());
    assert.equal((await reading()).top,(await reading()).range);
    await fitWindow();
    await shot('reader-listening-end');
    await set({reader:voice(5,'prev',{text:answer,font_size:24}),voice_generation:11});
    const prev = await reading();
    assert.equal(prev.top,prev.range-prev.height+prev.line);
    await set({reader:voice(6,'top',{text:answer,font_size:12}),voice_generation:12});
    assert.equal((await reading()).top,0);
    assert.ok(await el('readerSmaller').isDisabled());
    await set({reader:voice(7,'reset',{text:answer}),voice_generation:13});
    assert.equal((await reading()).size,14);
    await set({reader:voice(8,'collapse',{text:answer,expanded:false}),voice_generation:14});
    assert.equal(await el('readerToggle').getAttribute('aria-expanded'),'false');
    assert.deepEqual(await readerCalls(),[]);
  });
  await test('untrusted text, code, tabs, long URLs and CJK paragraphs wrap without clipping at 24px',async()=>{
    const text = '示例：\n    if (a < b && b > c) {\n\treturn "<img src=x onerror=alert(1)>";\n    }\n\n'+
      'https://example.invalid/'+'x'.repeat(700)+'\n'+'一段没有空格的内容'.repeat(80)+'\n这是最后一行。';
    await page.setViewportSize({width:360,height:440});
    await set(reply(text,{expanded:true,font_size:24}));
    assert.equal(await el('readerText').textContent(),text);
    assert.ok(await el('readerText').evaluate(e=>!e.childElementCount && getComputedStyle(e).userSelect==='text'));
    for (const width of [632,460,396,360,320]) {
      await page.setViewportSize({width,height:440});
      await fitWindow(width,440);
      for (const id of ['readerText','readerTools','readerLarger','readerToggle','statusbar','cmdInput']) {
        const rect=await el(id).boundingBox();
        assert.ok(rect && rect.x>=0 && rect.x+rect.width<=width && rect.y+rect.height<=440,`${width} ${id}: ${JSON.stringify(rect)}`);
      }
      assert.ok(await el('readerText').evaluate(e=>e.scrollWidth <= e.clientWidth));
      const m = await reading();
      assert.equal(m.height % m.line,0);
    }
    await set({reader:reader({expanded:true,font_size:24,seq:1,command:'bottom'})});
    assert.ok(await el('readerText').evaluate(e=>{
      const r=document.createRange(); r.selectNodeContents(e); r.setStart(e.firstChild,e.textContent.length-1);
      return r.getBoundingClientRect().bottom <= e.getBoundingClientRect().bottom+1;
    }));
    await shot('reader-narrow-end');
  });
  await test('same-key progress returns after review, confirmation and compact restore; new reply starts at top',async()=>{
    await page.setViewportSize({width:632,height:620});
    const previous=reply(answer,{expanded:true});
    await set(previous);
    await el('cmdInput').fill('不要覆盖');
    await el('readerText').evaluate(e=>{ e.scrollTop=120; });
    await set({phase:'thinking',busy:true});
    assert.ok(await el('resultHost').isHidden());
    await set({phase:'confirm',plan:{say:'对这个操作进行核对',descriptions:['关闭当前窗口'],gate:{once:true,categories:['close']}}});
    assert.ok(await el('resultHost').isHidden() && await el('planCancel').isVisible());
    await set({phase:'review',voice_review:true,voice_transcript:'请稍候',voice_generation:3,busy:false,plan:null});
    assert.ok(await el('resultHost').isHidden() && await el('reviewDiscard').isVisible());
    assert.equal(await el('cmdInput').inputValue(),'不要覆盖');
    await set({...previous,voice_review:false,voice_transcript:''});
    assert.equal((await reading()).top,120);
    await el('collapseBtn').click();
    await el('compactInput').fill('一行窗口里的新草稿');
    await el('compactMiniBtn').click();
    await el('miniView').waitFor();
    await page.setViewportSize({width:56,height:56});
    await set({mini:false,compact:false,phase:'idle',result:null,reader:reader({text:answer,expanded:true,seq:1,command:'show'})});
    await page.setViewportSize({width:632,height:620});
    await el('readerText').waitFor();
    assert.equal(await el('cmdInput').inputValue(),'一行窗口里的新草稿');
    assert.equal((await reading()).top,120);
    await set(reply(answer,{key:'reply-2',expanded:true,seq:1}));
    assert.equal((await reading()).top,0);
    assert.deepEqual(await page.evaluate(()=>window.testCalls.filter(([k])=>['confirm','send_review','submit','reader_control'].includes(k))),[]);
  });
  await test('unified accent and state tokens carry through reading, controls, listening and settings',async()=>{
    const css = (selector, prop) => page.locator(selector).first().evaluate((e,p)=>getComputedStyle(e)[p],prop);
    // Deep-blue glass dark theme: original --mist/--veil/--mist-soft glass accents plus
    // unified functional state tokens; Phase 4 compact recording & progress accents remain coherent.
    const blue = 'rgb(157, 180, 255)';       // --p-accent / --mist   #9db4ff
    const text2 = 'rgb(200, 216, 255)';      // --mist-soft            #c8d8ff
    const stopInk = 'rgb(254, 205, 211)';    // stop button glass rose #fecdd3
    const error = 'rgb(251, 113, 133)';      // --p-err (--rose)       #fb7185 (Phase 4 compact recording fill)
    const listenAccent = 'rgb(229, 227, 255)'; // block0 listen signal #e5e3ff
    const veilGrad = 'linear-gradient(120deg, rgb(173, 201, 255), rgb(183, 174, 255))'; // --veil
    assert.equal(await css('#statusDot','backgroundColor'),blue);
    assert.equal(await css('#micBtn','backgroundImage'),veilGrad);
    assert.equal(await css('#micBtn','color'),'rgb(17, 30, 65)'); // --on-mist
    await el('settingsBtn').click();
    assert.match(await el('pointerNote').textContent(),/蓝紫色箭头/);
    assert.equal(await css('[for=pointerMode] path','fill'),blue);
    assert.equal(await css('#reviewBeforeSend','accentColor'),blue);
    assert.equal(await css('#tolText','color'),text2);
    await el('settingsDone').click();
    await set({...reply(answer),status_kind:'ok'});
    assert.equal(await css('#readerTrack i','backgroundImage'),veilGrad);
    assert.equal(await css('#readerPercent','color'),text2);
    await set({mode:'continuous',continuous:true,voice_recording:true,voice_generation:11,phase:'recording',mic_level:.6});
    assert.equal(await css('#micLevelFill','backgroundColor'),blue);
    assert.equal(await css('#stopBtn','color'),stopInk);
    await el('collapseBtn').click();
    await el('compactMicBtn').waitFor();
    assert.equal(await css('#compactMicBtn','backgroundColor'),error);
    await el('compactMiniBtn').click();
    await el('miniView').waitFor();
    assert.equal(await css('#miniView .wave-glyph i','backgroundColor'),listenAccent);
    // Light theme keeps its exact Phase 4 flat blue accent palette untouched.
    await set({mini:false,compact:false,phase:'idle',voice_recording:false,continuous:false,mode:'single'});
    await page.evaluate(() => document.documentElement.setAttribute('data-theme','light'));
    assert.equal(await css('#micBtn','backgroundColor'),'rgb(37, 99, 235)'); // light --p-accent #2563eb
  });
  console.log(`${tests.filter(Boolean).length}/${tests.length} passed; JS errors: ${JSON.stringify(errors)}`);
  if (errors.length || tests.includes(false)) process.exitCode=1;
} finally { await browser.close(); }
