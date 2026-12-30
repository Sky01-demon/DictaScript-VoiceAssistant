// UI-only contract tests. No web server, real model, Python bridge, microphone or desktop input.
import assert from 'node:assert/strict';
import {existsSync, mkdirSync} from 'node:fs';
import {join, resolve} from 'node:path';
import {fileURLToPath, pathToFileURL} from 'node:url';
import {chromium} from 'playwright';

const html = pathToFileURL(resolve(process.argv[2] || fileURLToPath(new URL('../desktop-agent/web/index.html', import.meta.url)))).href;
const out = process.argv[3];
if (out) mkdirSync(out, {recursive:true});
const executablePath = [process.env.CHROME_PATH, chromium.executablePath(),
  join(process.env.LOCALAPPDATA || '', 'Google/Chrome/Application/chrome.exe'),
  'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe'].find(p => p && existsSync(p));
const browser = await chromium.launch({headless:true, executablePath});
const page = await browser.newPage({viewport:{width:632,height:590}, offline:true, serviceWorkers:'block', reducedMotion:'reduce'});
const errors = [];
page.setDefaultTimeout(5000);
page.on('pageerror', e => errors.push(e.message));
await page.route(/^https?:/, route => { errors.push('unexpected HTTP request'); return route.abort(); });
await page.addInitScript(() => {
  const state = window.fixture = {
    ready:true, phase:'idle', status:'就绪', busy:false, status_kind:'info', voice_enabled:true, voice_route:'sensevoice',
    network_mode:'internet', execution_style:'fluid', mode:'single', voice_auto_stop:true, voice_silence_ms:500,
    model:{route:'cloud',model:'未配置',ok:false},
    model_profiles:{
      cloud:{route:'cloud',provider:'openai_compatible',base_url:'',model:'',key_set:false,timeout_sec:45},
      local:{route:'local',provider:'ollama',base_url:'http://127.0.0.1:11434',model:'qwen3-vl:2b-instruct',key_set:false,timeout_sec:60},
    },
    permanent_grant:{grantable:['send','delete','credential'],enabled:false,categories:[]},
    category_labels:{send:'发送消息',delete:'删除文件',credential:'凭据'},
  };
  const calls = window.calls = [];
  const snapshot = () => structuredClone(state);
  // A preview fixture only; the replay endpoint below records a request and
  // rejects it. Execution progress is injected independently like other polls.
  const preview = window.preview = {
    ok:true,id:'saved-01',name:'整理本周订单',steps:2,runnable:true,review_id:'review-a',
    actions:['打开订单表格','输入本周的报表标题'],warnings:['请确认已打开正确的工作表。'],
    parameters:[{name:'标题',description:'留空可使用录制时的标题',sensitive:false,default_set:true},
      {name:'批次编号',description:'仅用于这次操作',sensitive:true,default_set:false}],
  };
  window.polls = 0;
  const methods = {
    ready:snapshot, get_state:() => { window.polls++; return snapshot(); },
    resize_height:h => { window.requestedHeight=h; return {ok:true}; },
    save_model_profile:d => {
      if (window.rejectSave) return {ok:false,error:'未能写入。'};
      const {route,provider,base_url,model,timeout_sec,api_key,clear_key} = d;
      const key_set = !clear_key && (!!api_key || state.model_profiles[route].key_set);
      state.model_profiles[route] = {route,provider,base_url,model,timeout_sec,key_set};
      state.model = {route,model,ok:route==='local' || key_set};
      return {ok:true,state:snapshot()};
    },
    // Never claim that a model connection succeeded or that real models exist.
    test_model_profile:d => ({ok:false,error:'未连接测试端点 · ' + d.api_key}),
    list_profile_models:() => ({ok:true,models:['fixture-id','fixture-id','<img src=bad>']}),
    set_network_mode:mode => {state.network_mode=mode; return {ok:true,state:snapshot()};},
    set_execution_style:style => {
      if (window.rejectStyle) return {ok:false,error:'执行偏好未保存。'};
      state.execution_style=style; return {ok:true,state:snapshot()};
    },
    script_list:() => ({ok:true,scripts:window.rows || [{id:preview.id,name:preview.name,steps:preview.steps}]}),
    script_preview:() => structuredClone(preview),
    script_replay:() => {
      window.restored = !window.__agentTest.state().settingsOpen && !!document.querySelector('#mainView').clientHeight &&
        !document.querySelector('#settingsView').clientHeight && window.requestedHeight === window.__agentTest.measure();
      return {ok:false,error:'未启动：仅检查回放请求。'};
    },
    script_record_start:() => ({ok:false,error:'测试中不实际录制。'}),
    script_record_stop:() => ({ok:false,error:'测试中不生成脚本。'}),
    script_record_discard:() => ({ok:false,error:'测试中不修改脚本。'}),
    script_save_result:() => ({ok:false,error:'只检查请求，不在此测试中保存。'}),
    set_voice_preferences:(review,pause,adaptive,queue) => {
      state.voice_review_before_send=review; state.voice_silence_ms=pause;
      state.voice_endpoint_adaptive=adaptive;
      if (queue !== undefined) state.voice_queue_enabled=queue;
      return {ok:true,state:snapshot()};
    },
    voice_start:() => ({ok:false,error:'测试中不打开麦克风。'}),
    voice_stop:() => ({ok:false,error:'测试中不结束录音。'}),
    voice_cancel:() => ({ok:true}),
    voice_queue_cancel:() => ({ok:true,cancelled:false}),
    list_voice_input_devices:() => ({ok:true,devices:[]}),
    stop:() => ({ok:true}),
  };
  window.apiMethods = methods;
  window.pywebview = {api:new Proxy(methods,{get(obj,key){
    return async (...args) => {
      if (!['get_state','ready','resize_height'].includes(key)) calls.push([key,...args]);
      if (!obj[key]) throw Error('Unexpected method: '+key);
      return obj[key](...args);
    };
  }})};
});
const el = id => page.locator('#'+id);
const section = id => page.locator(`[data-section="${id}"]`).click();
const calls = key => page.evaluate(k => window.calls.filter(([name])=> !k || name===k), key);
async function poll(patch = {}) {
  const n = await page.evaluate(p => {Object.assign(window.fixture,p);return window.polls;}, patch);
  await page.waitForFunction(n => window.polls > n + 1, n);
}
async function shot(name) {
  if (!out) return;
  const clip = await el('panel').boundingBox();
  await page.screenshot({clip,path:join(out,name+'.png'),animations:'disabled'});
}
async function assertWithin(ids) {
  for (const id of ids) {
    const box = await el(id).boundingBox();
    assert.ok(box && box.width>10 && box.x>=0 && box.x+box.width<=page.viewportSize().width+1,
      `${id} outside ${page.viewportSize().width}px view: ${JSON.stringify(box)}`);
  }
}
async function noStorage() {
  assert.deepEqual(await page.evaluate(()=>[localStorage.length, sessionStorage.length]),[0,0]);
}
let count = 0, failures = 0;
async function test(name, fn) {
  count++;
  await page.setViewportSize({width:632,height:590});
  await page.goto(html);
  await page.waitForFunction(()=>window.__agentTest?.state().model?.ok===false);
  try {
    await fn();
    await noStorage();
    console.log('PASS',name);
  } catch(e) { failures++; console.error('FAIL',name,e.message.slice(0,500)); }
}

try {
  await test('home and model page fit narrow windows; no automatic service calls', async()=>{
    assert.equal(await el('routeLabel').innerText(),'配置模型');
    assert.equal(await el('voiceHint').innerText(),'Ctrl+Alt+D');
    assert.doesNotMatch(await page.locator('body').textContent(),/主平台|共享配置|共享的 AI|主 AI 配置/);
    for (const width of [632,510,421,360,320]) {
      await page.setViewportSize({width,height:590});
      await assertWithin(['routeChip','libraryBtn','scriptRecBtn','closeBtn','cmdInput']);
      assert.ok(await page.locator('.brand-name').evaluate(e=>e.offsetWidth>0 && e.offsetWidth<=e.parentElement.clientWidth+1), `brand clipped at ${width}`);
      if (width===632 || width===360) await shot('home-'+width);
      await el('routeChip').click();
      await assertWithin(['routeCloud','routeLocal','routeOllama','profileUrl','profileTimeout','profileKey','profileLoad','profileTest','profileSave','settingsDone']);
      assert.ok(await el('settingsView').evaluate(e => e.scrollWidth<=e.clientWidth+1));
      if (width===632 || width===360) await shot('setup-'+width);
      await el('routeOllama').click();
      assert.equal(await el('profileUrl').inputValue(),'http://127.0.0.1:11434');
      await el('routeLocal').click();
      await el('settingsDone').click();
    }
    await poll();
    assert.deepEqual(await calls(),[]);
  });

  await test('manual profile: polling, list, test, redaction, save, changed endpoint and key removal',async()=>{
    await el('routeChip').click();
    assert.equal(await el('profileKey').getAttribute('type'),'password');
    await el('profileUrl').fill('https://fixture.invalid/v1');
    await el('profileKey').fill('test-secret-do-not-display');
    await el('profileModel').fill('manual-id');
    await el('profileTimeout').fill('73');
    await el('profileTimeout').blur();
    await poll({status:'轮询更新'});
    assert.deepEqual(await calls(),[]);
    await el('profileLoad').click();
    const data = {route:'cloud',provider:'openai_compatible',base_url:'https://fixture.invalid/v1',model:'manual-id',
      api_key:'test-secret-do-not-display',clear_key:false,timeout_sec:73};
    assert.deepEqual(await calls(),[['list_profile_models',data]]);
    assert.equal(await el('profileModel').inputValue(),'manual-id');
    assert.equal(await el('profileModels').locator('option').count(),3);
    assert.equal(await el('modelPrefs').locator('img').count(),0);
    await el('profileModels').selectOption('fixture-id');
    assert.equal(await el('profileModel').inputValue(),'fixture-id');
    assert.equal((await calls()).length,1);
    await el('profileTest').click();
    const selected = {...data,model:'fixture-id'};
    assert.deepEqual(await calls('test_model_profile'),[['test_model_profile',selected]]);
    assert.match(await el('profileNote').textContent(),/未连接/);
    assert.doesNotMatch(await el('settingsView').textContent(),/test-secret-do-not-display/);
    assert.deepEqual(await calls('save_model_profile'),[]);
    await el('profileSave').click();
    assert.deepEqual(await calls('save_model_profile'),[['save_model_profile',selected]]);
    assert.equal(await el('profileKey').inputValue(),'');
    assert.match(await el('profileKey').getAttribute('placeholder'),/留空保留/);
    assert.equal(await el('routeLabel').textContent(),'云端');
    await el('profileKey').fill('clear-on-url-change');
    await el('profileUrl').fill('https://another.invalid/v1');
    assert.equal(await el('profileKey').inputValue(),'');
    assert.match(await el('profileKeyWarning').textContent(),/地址或协议已变更/);
    await el('profileTest').click();
    await el('profileSave').click();
    assert.equal((await calls('test_model_profile')).length,1);
    assert.equal((await calls('save_model_profile')).length,1);
    await el('profileClearKey').check();
    await el('profileSave').click();
    assert.deepEqual((await calls('save_model_profile')).at(-1)[1],{...selected,api_key:'',clear_key:true,base_url:'https://another.invalid/v1'});
    assert.equal(await el('routeLabel').textContent(),'配置模型');
  });

  await test('local protocols keep non-secret drafts separate; late list responses cannot change edited fields',async()=>{
    await el('settingsBtn').click();
    await el('routeOllama').click();
    await shot('ollama');
    await el('profileModel').fill('draft-a');
    await el('profileKey').fill('private');
    await page.evaluate(()=>window.apiMethods.list_profile_models=()=>new Promise(resolve=>window.finishList=resolve));
    await el('profileLoad').click();
    await el('routeLocal').click();
    assert.equal(await el('profileKey').inputValue(),'');
    await el('profileModel').fill('draft-b');
    await page.evaluate(()=>window.finishList({ok:true,models:['stale']}));
    await poll({status:'still here'});
    assert.ok(await el('profileModels').isHidden());
    assert.equal(await el('profileModel').inputValue(),'draft-b');
    await el('profileSave').click();
    assert.deepEqual((await calls('save_model_profile'))[0][1],{route:'local',provider:'openai_compatible',base_url:'http://127.0.0.1:1234/v1',model:'draft-b',api_key:'',clear_key:false,timeout_sec:60});
    await el('routeOllama').click();
    assert.equal(await el('profileModel').inputValue(),'draft-a');
    assert.equal(await el('profileKey').inputValue(),'');
    assert.equal((await calls('list_profile_models'))[0][1].provider,'ollama');
    await el('netIntranet').click();
    await el('routeCloud').click();
    for (const id of ['profileSave','profileTest','profileLoad']) assert.ok(await el(id).isDisabled());
    await el('routeOllama').click();
    await el('profileKey').fill('discard-on-escape');
    await page.keyboard.press('Escape');
    assert.equal(await el('profileKey').inputValue(),'');
    await el('settingsBtn').click();
    await el('routeOllama').click();
    assert.equal(await el('profileKey').inputValue(),'');
  });

  await test('validation and failed writes keep the old profile; stale saves never erase new edits',async()=>{
    await el('routeChip').click();
    await el('profileUrl').fill('https://bad:secret@fixture.invalid');
    await el('profileSave').click();
    assert.deepEqual(await calls(),[]);
    await el('routeLocal').click();
    await el('profileModel').fill('draft');
    await page.evaluate(()=>window.rejectSave=true);
    await el('profileSave').click();
    assert.match(await el('profileNote').textContent(),/未能写入/);
    assert.equal(await el('profileModel').inputValue(),'draft');
    assert.equal(await el('routeLabel').textContent(),'配置模型');
    await page.evaluate(()=>window.apiMethods.save_model_profile=()=>new Promise(resolve=>window.finishSave=resolve));
    await el('profileSave').click();
    await el('profileModel').fill('different');
    await el('profileKey').fill('newer-value');
    await page.evaluate(()=>window.finishSave({ok:true}));
    await poll({status:'fresh'});
    assert.equal(await el('profileModel').inputValue(),'different');
    assert.equal(await el('profileKey').inputValue(),'newer-value');
  });

  await test('style selection is explicit; failed writes revert and leave pointer/grants untouched',async()=>{
    await el('settingsBtn').click();
    await section('safetyPrefs');
    assert.equal(await el('styleFluid').getAttribute('aria-pressed'),'true');
    assert.match(await el('styleNote').innerText(),/敏感操作仍需确认/);
    await shot('safety');
    await el('styleReview').click();
    await poll({status:'refresh'});
    assert.equal(await el('styleReview').getAttribute('aria-pressed'),'true');
    await page.evaluate(()=>window.rejectStyle=true);
    await el('styleFluid').click();
    assert.equal(await el('styleReview').getAttribute('aria-pressed'),'true');
    assert.match(await el('settingsMsg').innerText(),/未保存/);
    assert.deepEqual(await calls(),[['set_execution_style','review'],['set_execution_style','fluid']]);
    assert.equal(await el('pointerMode').inputValue(),'independent');
    assert.ok(!await el('grantEnabled').isChecked());
  });

  await test('bulk grants cannot reactivate disabled payment or credential permissions', async()=>{
    await poll({permanent_grant:{enabled:false,categories:['payment','credential'],grantable:['send','payment','credential']}});
    await page.evaluate(()=>window.apiMethods.set_permanent_grant=()=>({ok:false,error:'仅检查本次请求'}));
    await el('settingsBtn').click();
    await section('safetyPrefs');
    await el('grantNormalAll').click();
    assert.deepEqual(await calls('set_permanent_grant'),[['set_permanent_grant',true,['send']]]);
    await el('settingsMsg').waitFor();
    assert.ok(!await el('grantEnabled').isChecked());
    await poll({permanent_grant:{enabled:true,categories:['payment','credential'],grantable:['send','payment','credential']}});
    assert.match(await el('safetyPrefs').innerText(),/支付和凭据每次核对/);
    assert.doesNotMatch(await el('grantNote').innerText(),/payment|凭据|credential/);
    assert.deepEqual(await el('grantCategoryList').locator('input').evaluateAll(boxes=>boxes.map(b=>b.dataset.grantcat)),['send']);
    await el('grantNormalAll').click();
    assert.deepEqual((await calls('set_permanent_grant')).at(-1),['set_permanent_grant',true,['send']]);
    await el('settingsDone').click();
    assert.ok(await el('grantBadge').isHidden());
  });

  await test('a delayed submit can be stopped before its receipt without retrying or erasing a newer result', async()=>{
    await page.evaluate(()=>window.apiMethods.submit=()=>new Promise(resolve=>window.finishSubmit=resolve));
    await el('cmdInput').fill('等待 200 毫秒');
    await el('sendBtn').click();
    await page.waitForFunction(()=>!!window.finishSubmit);
    assert.ok(await el('stopBtn').isVisible());
    assert.ok(await el('micBtn').isDisabled());
    await el('cmdInput').press('Enter');
    await page.keyboard.press('Escape');
    assert.deepEqual(await calls('stop'),[['stop']]);
    await poll({phase:'cancelled',result:{ok:false,cancelled:true,say:'操作已停止'}});
    await el('cmdInput').fill('下一条指令');
    await page.evaluate(()=>{
      window.apiMethods.get_state=()=>new Promise(resolve=>window.finishPoll=resolve);
      window.finishSubmit({ok:true,state:{...window.fixture,busy:true,phase:'thinking',result:null}});
    });
    await page.waitForFunction(()=>!!window.finishPoll);
    assert.equal(await page.evaluate(()=>window.__agentTest.phase()),'cancelled');
    assert.equal(await el('readerText').innerText(),'操作已停止');
    assert.equal(await el('cmdInput').inputValue(),'下一条指令');
    assert.deepEqual(await calls('submit'),[['submit','等待 200 毫秒']]);
    await page.evaluate(()=>window.finishPoll(structuredClone(window.fixture)));
    await page.waitForFunction(()=>!document.querySelector('#sendBtn').disabled);
  });

  await test('sensitive confirmation is explicit, bound to its displayed ID, single-use, and interruptible', async()=>{
    await page.evaluate(()=>window.apiMethods.confirm=()=>new Promise(resolve=>window.finishDecision=resolve));
    const plan={descriptions:['提交表单'],gate:{categories:['send'],requires_confirmation:true},review_id:'card-1'};
    await poll({phase:'confirm',busy:true,plan});
    await page.keyboard.press('Enter');
    assert.deepEqual(await calls('confirm'),[]);
    await el('planGrant').click();
    await el('planApprove').dispatchEvent('click');
    await page.keyboard.press('Escape');
    assert.deepEqual(await calls('confirm'),[['confirm',true,true,'card-1']]);
    assert.deepEqual(await calls('stop'),[['stop']]);
    await page.evaluate(()=>window.finishDecision({ok:true}));
    await poll();
    await el('planApprove').dispatchEvent('click');
    assert.equal((await calls('confirm')).length,1);
    await poll({plan:{...plan,review_id:'card-2'}});
    await el('planApprove').focus();
    await page.keyboard.press('Enter');
    assert.deepEqual((await calls('confirm')).at(-1),['confirm',true,false,'card-2']);
    await page.evaluate(()=>window.finishDecision({ok:true}));
    await poll({plan:{descriptions:['等待'],gate:{categories:[]},review_id:'card-3'}});
    await page.keyboard.press('Enter');
    assert.deepEqual((await calls('confirm')).at(-1),['confirm',true,false,'card-3']);
    await page.evaluate(()=>window.finishDecision({ok:true}));
    await poll({plan:{...plan,review_id:'card-4'}});
    await page.keyboard.press('Escape');
    assert.deepEqual((await calls('confirm')).at(-1),['confirm',false,false,'card-4']);
    await page.evaluate(()=>window.finishDecision({ok:true}));
  });

  await test('the confirmation shows the full non-secret write, escapes controls and hides credentials', async()=>{
    const text='内容'.repeat(100)+'\n<img src=no>\u202e末尾';
    const plan={route:'vision',descriptions:['输入文字「内容…」'],actions:[{action:'type',text}],
      say:'这段内容已成功发送',review_id:'first',gate:{categories:['send'],requires_confirmation:true}};
    await poll({phase:'confirm',busy:true,plan});
    const card=el('planHost');
    assert.match(await card.innerText(), /\\n<img src=no>\\u\{202e\}末尾/);
    assert.doesNotMatch(await card.innerText(),/已成功发送/);
    assert.equal(await card.locator('img').count(),0);
    await poll({plan:{...plan,review_id:'second',gate:{categories:['credential'],requires_confirmation:true},
      descriptions:['示例密文'],say:'示例密文',actions:[{action:'settext',text:'示例密文',sensitive:true}]}});
    assert.doesNotMatch(await card.textContent(),/示例密文/);
    assert.match(await card.innerText(),/已隐藏/);
    assert.equal(await card.locator('#planGrant').count(),0);
    assert.deepEqual(await calls('confirm'),[]);
  });

  await test('the stop button stays reachable without scrolling through a long task', async()=>{
    await page.setViewportSize({width:360,height:300});
    const steps = Array.from({length:12},(_,index)=>({title:'步骤'+index+'很长的操作说明'.repeat(12),status:'running'}));
    await poll({busy:true,phase:'executing',mode:'task',task:{steps,status:'running',goal:'测试长任务'}});
    assert.ok(await el('mainView').evaluate(e=>e.scrollHeight>e.clientHeight && e.scrollTop===0));
    assert.ok(await el('stopBtn').evaluate(e=>{
      const r=e.getBoundingClientRect();
      return r.y>=0 && r.bottom<=innerHeight && e.contains(document.elementFromPoint(r.x+r.width/2,r.y+r.height/2));
    }));
    await el('stopBtn').click();
    assert.deepEqual(await calls('stop'),[['stop']]);
  });

  await test('unsaved ASR address or key cannot query the previous service; stale lists are discarded',async()=>{
    await page.evaluate(()=>{
      Object.assign(window.fixture,{voice_cloud_base_url:'https://saved.invalid/v1',voice_cloud_key_set:true});
      window.apiMethods.list_voice_input_devices=()=>({ok:true,devices:[]});
      window.apiMethods.list_voice_models=()=>new Promise(resolve=>window.finishVoiceList=resolve);
    });
    await poll();
    await el('settingsBtn').click();
    await section('voicePrefs');
    await el('voiceCloudDetails').locator('summary').click();
    await el('voiceCloudModelsRefresh').click();
    await el('voiceCloudBaseUrl').fill('https://different.invalid/v1');
    await page.evaluate(()=>window.finishVoiceList({ok:true,models:['stale-asr']}));
    await poll();
    assert.equal(await el('voiceCloudModelSelect').locator('option').count(),0);
    assert.ok(await el('voiceCloudModelsRefresh').isDisabled());
    await el('voiceCloudModelsRefresh').dispatchEvent('click');
    await el('voiceCloudBaseUrl').fill('https://saved.invalid/v1');
    await el('voiceCloudApiKey').fill('private-draft');
    assert.ok(await el('voiceCloudModelsRefresh').isDisabled());
    await el('voiceCloudModelsRefresh').dispatchEvent('click');
    assert.deepEqual(await calls('list_voice_models'),[['list_voice_models']]);
    assert.doesNotMatch(await el('settingsView').innerText(),/private-draft|stale-asr/);
  });

  await test('preview required; no keyboard auto-run; one deliberate click consumes review, preserves draft, stops via Esc',async()=>{
    await el('cmdInput').fill('保留这条指令');
    await el('libraryBtn').click();
    await shot('library');
    await el('scriptReplay').dispatchEvent('click');
    assert.deepEqual(await calls(),[['script_list']]);
    await page.locator('.script-item').click();
    assert.equal(await el('scriptName').innerText(),'整理本周订单');
    assert.equal(await el('scriptSteps').locator('li').count(),2);
    assert.match(await el('scriptWarnings').innerText(),/工作表/);
    assert.ok(await el('scriptReplay').isDisabled());
    await shot('preview');
    const secret = page.locator('[data-param="批次编号"]');
    assert.equal(await secret.getAttribute('type'),'password');
    await secret.fill('temporary');
    await secret.press('Enter');
    await poll({status:'waiting'});
    assert.ok(await el('scriptReplay').isEnabled());
    assert.deepEqual(await calls('script_replay'),[]);
    await el('scriptReplay').click();
    await el('scriptReplay').dispatchEvent('click');
    await el('inputError').waitFor();
    assert.ok(await page.evaluate(()=>window.restored));
    assert.equal(await el('scriptParams').locator('input').count(),0);
    assert.equal(await el('cmdInput').inputValue(),'保留这条指令');
    assert.deepEqual(await calls(),[['script_list'],['script_preview','saved-01'],['script_replay','saved-01',{'批次编号':'temporary'},'review-a']]);
    await poll({busy:true,phase:'executing',status:'回放中'});
    assert.ok(await el('stopBtn').isVisible());
    await page.keyboard.press('Escape');
    assert.deepEqual(await calls('stop'),[['stop']]);
    await poll({busy:false,phase:'cancelled',status:'已停止',result:{ok:false,cancelled:true,say:'回放已停止'}});
    assert.match(await el('readerText').textContent(),/回放已停止/);
  });

  await test('read-only, missing review, mismatched ID, inactive preview and stale responses cannot replay',async()=>{
    await page.evaluate(()=>Object.assign(window.preview,{runnable:false,name:'<img src=no>',actions:['<b>步骤</b>','后续步骤'],warnings:['<button>危险</button>']}));
    await el('libraryBtn').click();
    await page.locator('.script-item').click();
    assert.ok(await el('scriptReplay').isDisabled());
    assert.equal(await page.locator('#scriptLibrary img,#scriptWarnings button,#scriptSteps b').count(),0);
    assert.match(await el('scriptSummary').innerText(),/仅供查看/);
    await el('scriptReplay').dispatchEvent('click');
    await el('scriptBack').click();
    await page.evaluate(()=>{ delete window.preview.runnable; window.preview.parameters=[]; });
    await page.locator('.script-item').click();
    assert.ok(await el('scriptReplay').isDisabled());
    await el('scriptBack').click();
    await page.evaluate(()=>Object.assign(window.preview,{runnable:true,review_id:'',parameters:[]}));
    await page.locator('.script-item').click();
    assert.ok(await el('scriptReplay').isDisabled());
    await el('scriptBack').click();
    await page.evaluate(()=>Object.assign(window.preview,{id:'changed',review_id:'new'}));
    await page.locator('.script-item').click();
    assert.match(await el('libraryStatus').textContent(),/失败/);
    await el('libraryRefresh').click();
    await page.evaluate(()=>window.apiMethods.script_preview=()=>new Promise(resolve=>window.finishPreview=resolve));
    await page.locator('.script-item').click();
    await section('modelPrefs');
    await page.evaluate(()=>window.finishPreview(window.preview));
    await poll();
    assert.ok(await el('scriptPreview').isHidden());
    await el('scriptReplay').dispatchEvent('click');
    assert.deepEqual(await calls('script_replay'),[]);
  });

  await test('record a named script only after click; failed receipt retains name and prevents duplicates',async()=>{
    await el('libraryBtn').click();
    await el('scriptTitle').fill('  月底对账  ');
    await el('scriptTitle').press('Enter');
    await poll({status:'正在编辑名称'});
    assert.deepEqual(await calls('script_record_start'),[]);
    await page.evaluate(()=>window.apiMethods.script_record_start=()=>new Promise(resolve=>window.finishStart=resolve));
    await el('scriptStart').click();
    await el('scriptStart').dispatchEvent('click');
    await page.evaluate(()=>window.finishStart({ok:false,error:'测试中不实际录制。'}));
    await el('settingsMsg').waitFor();
    assert.equal(await el('scriptTitle').inputValue(),'  月底对账  ');
    assert.deepEqual(await calls('script_record_start'),[['script_record_start','月底对账']]);
    assert.ok(await el('scriptStart').isEnabled());
  });

  await test('Esc can cancel window restoration before replay dispatch', async()=>{
    await page.evaluate(()=>{window.preview.parameters=[];});
    await el('libraryBtn').click();
    await page.locator('.script-item').click();
    await page.waitForFunction(()=>window.requestedHeight===590);
    await page.evaluate(()=>{ window.apiMethods.resize_height=()=>window.finishResize ? {ok:true} : new Promise(resolve=>window.finishResize=resolve); });
    await el('scriptReplay').click();
    await page.waitForFunction(()=>!!window.finishResize);
    assert.ok(await el('stopBtn').isVisible());
    await page.keyboard.press('Escape');
    await page.evaluate(()=>window.finishResize({ok:true}));
    await poll();
    assert.deepEqual(await calls('script_replay'),[]);
    assert.ok(await el('stopBtn').isHidden());
    assert.equal(await el('scriptParams').locator('input').count(),0);
  });

  await test('stop is available before a delayed replay receipt; intervening state is authoritative', async()=>{
    await page.evaluate(()=>{
      window.preview.parameters=[];
      window.apiMethods.script_replay=()=>new Promise(resolve=>window.finishReplay=resolve);
    });
    await el('libraryBtn').click();
    await page.locator('.script-item').click();
    await el('scriptReplay').click();
    await page.waitForFunction(()=>!!window.finishReplay);
    await el('stopBtn').click();
    assert.deepEqual(await calls('stop'),[['stop']]);
    await poll({phase:'cancelled',status:'已停止',result:{ok:false,cancelled:true,say:'脚本已取消'}});
    assert.equal(await el('readerText').innerText(),'脚本已取消');
    await page.evaluate(()=>window.finishReplay({ok:false,error:'已取消'}));
    await poll();
    assert.equal(await el('readerText').innerText(),'脚本已取消');
    assert.equal((await calls('script_replay')).length,1);
  });

  await test('save just the displayed run once, with no action or model resubmission',async()=>{
    assert.ok(await el('saveResultScript').isHidden());
    await poll({phase:'done',status:'已完成 1 个动作',result:{ok:true,route:'fast',run_id:'run-02',executed:1,
      say:'本地快捷指令：等待 200 ms（未调用模型/截图）',can_save_script:true}});
    await assertWithin(['saveResultScript']);
    await shot('save-result');
    await page.evaluate(()=>window.apiMethods.script_save_result=()=>new Promise(resolve=>window.finishSave=resolve));
    await el('saveResultScript').click();
    await el('saveResultScript').dispatchEvent('click');
    assert.deepEqual(await calls('script_save_result'),[['script_save_result','run-02']]);
    assert.deepEqual(await calls('submit'),[]);
    assert.deepEqual(await calls('script_replay'),[]);
    await page.evaluate(()=>window.finishSave({ok:false,error:'检查完成'}));
    await poll({phase:'done',result:{ok:true,run_id:'run-03',executed:0,say:'已回复'}});
    assert.ok(await el('saveResultScript').isHidden());
  });

  await test('record controls, empty library, generated script preview and narrow layouts',async()=>{
    await page.setViewportSize({width:360,height:440});
    await page.evaluate(()=>window.rows=[]);
    await el('libraryBtn').click();
    assert.match(await el('libraryStatus').innerText(),/录制脚本/);
    await shot('empty-library');
    await el('settingsDone').click();
    await el('scriptRecBtn').click();
    assert.deepEqual(await calls('script_record_start'),[['script_record_start','']]);
    await poll({script_recording:{active:true,steps:2,name:'周报'}});
    assert.match(await el('scriptRecStatus').innerText(),/2 步/);
    await el('scriptRecBtn').click();
    assert.deepEqual(await calls('script_record_stop'),[['script_record_stop']]);
    await poll({script_recording:{active:false},script_last:{id:'saved-01',name:'周报',steps:2}});
    await el('scriptLatest').click();
    await assertWithin(['scriptName','scriptReplay','scriptBack','settingsDone']);
    assert.ok(await el('settingsView').evaluate(e=>e.scrollWidth<=e.clientWidth+1));
    assert.deepEqual(await calls('script_preview'),[['script_preview','saved-01']]);
    await page.keyboard.press('Escape');
    await el('scriptReplay').dispatchEvent('click');
    assert.deepEqual(await calls('script_replay'),[]);
  });

  await test('opt-in task-time voice queue: busy mic, queued chip and cancel without stopping task',async()=>{
    await page.evaluate(()=>{
      Object.assign(window.fixture,{voice_queue_enabled:true,voice_followup_allowed:true,
        busy:true,phase:'executing',status:'正在执行当前任务…',status_kind:'executing'});
      window.apiMethods.voice_start=()=>{
        Object.assign(window.fixture,{voice_recording:true,voice_followup_recording:true,voice_followup_allowed:false,
          status:'任务执行中 · 正在听下一句（说完加入队列，不打断当前任务）',status_kind:'thinking'});
        return {ok:true,state:structuredClone(window.fixture)};
      };
      window.apiMethods.voice_queue_cancel=()=>{
        Object.assign(window.fixture,{voice_queue_pending:false,voice_queue_text:'',voice_followup_allowed:true,
          status:'已取消排队语音 · 当前任务继续',status_kind:'info'});
        return {ok:true,cancelled:true,state:structuredClone(window.fixture)};
      };
    });
    await poll();
    assert.equal(await el('micText').innerText(),'排队说');
    assert.equal(await el('micBtn').isDisabled(),false);
    assert.match(await el('voiceHint').innerText(),/排队下一句/);
    assert.ok(await el('voiceQueueChip').isHidden());
    await el('micBtn').click();
    await page.waitForFunction(()=>window.calls.some(c=>c[0]==='voice_start'));
    assert.equal(await el('micText').innerText(),'说完了');
    assert.match(await el('voiceQueueChipText').innerText(),/正在录下一句/);
    await poll({voice_recording:false,voice_followup_recording:false,voice_followup_allowed:false,
      voice_queue_pending:true,voice_queue_text:'关闭标签页',status:'下一句已排队：关闭标签页（当前任务结束后自动执行，可点排队条取消）',
      status_kind:'thinking'});
    assert.ok(await el('micBtn').isDisabled());
    assert.match(await el('voiceQueueChipText').innerText(),/已排队：关闭标签页/);
    assert.ok(await el('voiceQueueCancelBtn').isVisible());
    await assertWithin(['voiceQueueChip','voiceQueueCancelBtn']);
    for (const width of [360, 320]) {
      await page.setViewportSize({width,height:590});
      await assertWithin(['voiceQueueChip','voiceQueueCancelBtn','statusText','stopBtn']);
    }
    await page.setViewportSize({width:632,height:590});
    await el('voiceQueueCancelBtn').click();
    await page.waitForFunction(()=>window.calls.some(c=>c[0]==='voice_queue_cancel'));
    assert.ok(await el('voiceQueueChip').isHidden());
    assert.equal(await el('micText').innerText(),'排队说');
    assert.equal(await el('micBtn').isDisabled(),false);
  });

  await test('voice queue experiment defaults off and persists through set_voice_preferences',async()=>{
    await poll();
    await el('settingsBtn').click();
    await section('voicePrefs');
    assert.equal(await el('voiceQueueBusy').isChecked(),false);
    assert.match(await el('voiceQueueNote').innerText(),/默认关闭/);
    await el('voiceQueueBusy').check();
    await page.waitForFunction(()=>window.calls.some(c=>c[0]==='set_voice_preferences'));
    assert.deepEqual(await calls('set_voice_preferences'),[['set_voice_preferences',false,500,true,true]]);
    assert.ok(await el('voiceQueueBusy').isChecked());
    assert.match(await el('voiceQueueNote').innerText(),/实验已开启/);
  });
  console.log(`${count-failures}/${count} passed; JS/network errors: ${JSON.stringify(errors)}`);
  if (failures || errors.length) process.exitCode = 1;
} finally { await browser.close(); }
