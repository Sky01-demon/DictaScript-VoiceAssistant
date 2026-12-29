// Offline, windowless renderer -> actual Rust ds_call dispatch -> SDK -> packaged engine.
// Only the WebView transport and window size receipt are substituted. No model or mic.
import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import {createInterface} from 'node:readline';
import {existsSync, mkdirSync} from 'node:fs';
import {join, resolve} from 'node:path';
import {pathToFileURL} from 'node:url';
import {chromium} from 'playwright';

const [probePath, enginePath, output = '.qa/native-ux'] = process.argv.slice(2);
assert.ok(probePath && enginePath && existsSync(probePath) && existsSync(enginePath));
const out = resolve(output);
mkdirSync(out, {recursive:true});
const bin = [process.env.CHROME_PATH,chromium.executablePath(),
  'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe'].find(p=>p && existsSync(p));
const browser = await chromium.launch({headless:true,executablePath:bin});
const page = await browser.newPage({viewport:{width:632,height:610},offline:true,serviceWorkers:'block',reducedMotion:'reduce'});
const child = spawn(resolve(probePath),[resolve(enginePath)],{windowsHide:true,stdio:['pipe','pipe','inherit'],
  env:{...process.env, DICTASCRIPT_RENDER_TEST:'1'}});
const done = new Promise((resolve,reject)=>{
  child.once('error',reject);
  child.once('exit',code=>resolve(code));
});
const replies = createInterface({input:child.stdout})[Symbol.asyncIterator]();
const calls = [], failures = [];
let channel = Promise.resolve();
const el = id=>page.locator('#'+id);
const shot = async name=>{
  const clip = await el('panel').boundingBox();
  await page.screenshot({clip,animations:'disabled',path:join(out,name+'.png')});
};
page.setDefaultTimeout(16000);
page.on('pageerror',()=>failures.push('JS error'));
await page.route(/^https?:/,route=>{failures.push('external request');return route.abort();});
try {
  await page.exposeFunction('sendNative', async (cmd,payload)=>{
    assert.equal(cmd,'ds_call');
    assert.deepEqual(Object.keys(payload).sort(),['args','method']);
    assert.ok(Array.isArray(payload.args));
    calls.push(payload.method);
    if (payload.method==='resize_height') return {result:{ok:true}}; // no HWND exists in headless mode
    const run = async ()=>{
      child.stdin.write(JSON.stringify(payload)+'\n');
      const reply = await replies.next();
      assert.equal(reply.done,false);
      const data = JSON.parse(reply.value);
      if (data.error) failures.push(payload.method+':'+data.error);
      return data;
    };
    const reply = channel.then(run);
    channel = reply.catch(()=>{});
    return reply;
  });
  await page.addInitScript(()=>{
    window.__TAURI__ = {core:{invoke:async(cmd,payload)=>{
      const response = await window.sendNative(cmd,payload);
      if (response.error) throw response.error;
      // Drop a legitimate receipt once to verify commands are not resubmitted.
      if (window.dropReceipt && payload.method==='submit') {
        window.dropReceipt=false;
        throw Error('rejected-test-payload-must-not-be-displayed');
      }
      // Only pause delivery to JS. The real worker and status polls continue.
      if (window.delayReceipt && payload.method==='submit') {
        window.delayReceipt=false;
        await new Promise(resolve=>{window.releaseReceipt=resolve;});
      }
      return response.result;
    }}};
  });
  await page.goto(pathToFileURL(resolve('desktop-agent/web/index.html')).href);
  await page.waitForFunction(()=>window.__agentTest?.ready());
  assert.equal(await el('runtimeLabel').textContent(),'Tauri · 原生版');
  assert.ok(await el('servicePanel').isHidden());
  assert.equal(calls.filter(m=>m==='ready').length,1);
  console.log('PASS ready over real Rust bridge with windowless engine');
  await el('settingsBtn').click();
  await el('routeLocal').click();
  await el('profileUrl').fill('http://127.0.0.1:1234/v1');
  await el('profileModel').fill('offline-check-id');
  await el('profileSave').click();
  await page.waitForFunction(()=>window.__agentTest.state().model?.model==='offline-check-id');
  await el('settingsDone').click();
  assert.equal(calls.filter(m=>m==='save_model_profile').length,1);
  assert.ok(!calls.includes('test_model_profile') && !calls.includes('list_profile_models'));
  console.log('PASS selected local profile saved without discovery or provider requests');
  const submit = async ms=>{
    await el('cmdInput').fill(`等待 ${ms} 毫秒`);
    await el('sendBtn').click();
  };
  await submit(200);
  await el('saveResultScript').waitFor();
  await shot('completed');
  await el('saveResultScript').click();
  await el('scriptLatest').waitFor();
  await el('scriptLatest').click();
  await el('scriptReplay').waitFor();
  assert.match(await el('scriptSteps').innerText(),/等待 200 毫秒/);
  assert.equal(await el('scriptReplay').isEnabled(),true);
  await shot('preview');
  await el('scriptReplay').click();
  await page.waitForFunction(()=>window.__agentTest.state().result?.run_id?.startsWith('replay-'));
  assert.equal(await page.evaluate(()=>window.__agentTest.state().result.ok),true);
  assert.equal(calls.filter(m=>m==='script_replay').length,1);
  assert.equal(calls.filter(m=>m==='script_save_result').length,1);
  await shot('replayed');
  console.log('PASS completed action -> quick save -> preview -> single real replay');
  await submit(4000);
  await page.waitForFunction(()=>window.__agentTest.phase()==='executing');
  await el('stopBtn').click();
  await page.waitForFunction(()=>window.__agentTest.phase()==='cancelled');
  assert.ok(await el('saveResultScript').isHidden());
  console.log('PASS stop interrupted a running action');
  await page.evaluate(()=>{window.dropReceipt=true;});
  await submit(300);
  await el('servicePanel').waitFor();
  assert.doesNotMatch(await el('serviceMsg').innerText(),/rejected-test-payload/);
  await el('serviceRetry').click();
  await page.waitForFunction(()=>window.__agentTest?.phase()==='done' && window.__agentTest.ready());
  assert.equal(calls.filter(m=>m==='submit').length,3);
  assert.equal(calls.filter(m=>m==='ready').length,2);
  assert.deepEqual(failures,[]);
  console.log('PASS lost receipt -> reconnect without re-dispatch; no JS or network errors');
  await page.evaluate(()=>{window.delayReceipt=true;});
  await submit(4500);
  await page.waitForFunction(()=>!!window.releaseReceipt && window.__agentTest.phase()==='executing');
  await page.keyboard.press('Escape');
  await page.waitForFunction(()=>window.__agentTest.phase()==='cancelled');
  const cancelledId = await page.evaluate(()=>window.__agentTest.state().result?.run_id);
  assert.ok(cancelledId);
  await page.evaluate(()=>window.releaseReceipt());
  await page.waitForFunction(()=>!document.querySelector('#settingsBtn').disabled);
  assert.equal(await page.evaluate(()=>window.__agentTest.phase()),'cancelled');
  assert.equal(await page.evaluate(()=>window.__agentTest.state().result?.run_id),cancelledId);
  assert.equal(calls.filter(m=>m==='submit').length,4);
  assert.equal(calls.filter(m=>m==='stop').length,2);
  assert.ok(await el('saveResultScript').isHidden());
  assert.deepEqual(failures,[]);
  console.log('PASS delayed submit acknowledgement cannot undo a real cancellation or repeat a command');
} catch (error) {
  console.error('Last methods:', calls.slice(-12), 'errors:',failures);
  await page.screenshot({path:join(out,'check-failed.png')}).catch(()=>{});
  throw error;
} finally {
  await browser.close();
  await channel;
  child.stdin.end();
  const watchdog = setTimeout(()=>child.kill(),15000);
  try { assert.equal(await done,0); } finally {clearTimeout(watchdog);}
}
