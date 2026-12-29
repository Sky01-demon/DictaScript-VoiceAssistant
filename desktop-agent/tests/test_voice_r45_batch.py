"""Product batch integration from spoken text to XLSX. All sites and windows are synthetic."""
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
import xml.etree.ElementTree as ET
import zipfile

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import actions
import agent
import config
import page_export
import product_batch as batch
import product_catalog
import product_links
import product_public
import router
import safety_gate
import uia_snapshot
import webui
import test_voice_r45_catalog as catalog_fixture
import test_voice_r45_detail as detail_fixture
import test_voice_r42_routes as routes


COMMAND = batch.EXAMPLE
SHORT = '提取当前页前两件商品详情到桌面表格'
ACTION = {'action':'product_batch','limit':10}
URLS = tuple('https://shop.example.com/products/'+slug for slug in ('black-cup','steel-flask','lamp','desk'))
ITEM = detail_fixture.product(name='合成茶杯',offers={'@type':'Offer','price':'39.90','priceCurrency':'CNY'})


class Commands(unittest.TestCase):
    def test_require_explicit_scope_and_destination(self):
        for phrase,n in ((COMMAND,10),(SHORT,2),('请你帮我逐个提取当前网页上每个商品的详情，保存到桌面表格！',10),
                         ('现在请你把这个页面的商品逐个点开，抓取详细信息，保存到桌面的 Excel 表格。',10),
                         ('批量采集这个列表前３个商品详情到桌面表格',3),
                         ('把本页前五款商品逐个打开，提取详情到桌面表格',5),
                         ('采集当前页每个商品的详细信息到桌面xlsx',10)):
            with self.subTest(phrase=phrase):
                self.assertEqual(batch.parse_command(phrase),dict(ACTION,limit=n))
                self.assertTrue(batch.mentions(phrase))
                self.assertEqual(router.route_fast(phrase)['actions'],[dict(ACTION,limit=n)])

    def test_never_upgrade_r44_single_page_request_to_network(self):
        for text in ('提取当前网页商品信息到桌面表格','将当前网页上的所有商品详情采集下来，整理成xlsx并保存至桌面。',
                     '采集当前页面商品详情到桌面Excel'):
            self.assertEqual(router.route_fast(text)['actions'],[{'action':'page_export','format':'products'}])
        self.assertEqual(router.route_fast('输入'+COMMAND)['actions'],[{'action':'type','text':COMMAND}])

    def test_reject_partial_mixed_and_rewritten_commands(self):
        for phrase in ('不要'+COMMAND,'如何'+COMMAND,COMMAND+'？',COMMAND+'然后下单',COMMAND+'并发送',
                       '把每个商品都点进去写一个脚本抓到详细信息','逐个采集这个页面的商品详情',
                       '逐个采集所有页面商品详情到桌面表格',SHORT.replace('两','11'),SHORT.replace('两','0'),
                       SHORT.replace('桌面','下载目录'),COMMAND+' https://example.invalid/product/123'):
            with self.subTest(phrase=phrase):
                self.assertIsNone(batch.parse_command(phrase))
                self.assertEqual(router.route_fast(phrase)['actions'],[])

    def test_gate_once_even_when_disabled_reject_extra_or_model_fields(self):
        cfg = config.default_config()
        cfg['safety']['enabled']=False
        decision=safety_gate.assess(COMMAND,[ACTION],cfg)
        self.assertTrue(decision.once and decision.requires_confirmation and not decision.blocked)
        for actions_ in ([ACTION,{'action':'done'}],[dict(ACTION,url=URLS[0])],[dict(ACTION,limit=True)],
                         [dict(ACTION,limit=11)],[dict(ACTION,limit=1)]):
            self.assertTrue(safety_gate.assess(COMMAND,actions_,cfg).blocked)
        with self.assertRaises(actions.ActionPlanError):
            actions.validate_action(ACTION,cfg)


class Batch(unittest.TestCase):
    def setUp(self):
        routes.Speech.setUp(self)
        self.desktop=Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(page_export,'_desktop',return_value=self.desktop))
        self.enterContext(patch.object(batch,'_wait'))
        self.windows=self.enterContext(patch.object(product_catalog,'_backend',side_effect=AssertionError('real UIA')))
        self.scan=self.enterContext(patch.object(product_catalog,'scan',side_effect=self.scan_result))
        self.fetch=self.enterContext(patch.object(product_public,'fetch',return_value=(ITEM,'')))
        self.status=self.ag.hooks.status=Mock()
        self.token=object()
        self.urls=URLS
        self.enterContext(patch.object(agent.physical_target,'scene',return_value=None))
        for obj,method in ((uia_snapshot,'capture'),(socket,'getaddrinfo'),(socket,'socket')):
            deny=self.enterContext(patch.object(obj,method,side_effect=AssertionError('unexpected '+method)))
            self.addCleanup(deny.assert_not_called)

    def tearDown(self):
        self.assertFalse(self.ops.mock_calls)
        self.monitor.assert_not_called()
        self.bind.assert_not_called()
        self.windows.assert_not_called()

    def scan_result(self,limit,stop,*,expected=None):
        return dict(ok=True,target=self.token,urls=self.urls[:limit],more=len(self.urls)>limit)

    def sheet(self):
        path,=self.desktop.iterdir()
        self.assertEqual(path.suffix,'.xlsx')
        with zipfile.ZipFile(path) as book:
            self.assertIsNone(book.testzip())
            for part in book.namelist():
                self.assertNotIn(b'TargetMode="External"',book.read(part))
                ET.fromstring(book.read(part))
            sheet = ET.fromstring(book.read('xl/worksheets/sheet1.xml'))
        ns = {'x':page_export._MAIN}
        self.assertFalse(sheet.findall('.//x:f',ns))
        return [[c.findtext('x:is/x:t',namespaces=ns) for c in row.findall('x:c',ns)[1:]]
                for row in sheet.findall('x:sheetData/x:row',ns)]

    def empty(self):
        self.assertEqual(list(self.desktop.iterdir()),[])

    def test_preview_is_local_then_one_fetch_per_unique_link_and_one_verified_sheet(self):
        def approve(payload):
            self.assertEqual(payload['product_preview'],list(URLS[:2]))
            self.assertTrue(payload['gate']['once'])
            self.assertEqual(self.scan.call_count,1)
            self.fetch.assert_not_called()
            self.empty()
            return True
        self.confirm.side_effect=approve
        self.fetch.side_effect=[(ITEM,''),(detail_fixture.STATIC,'')]
        r=self.ag.run(SHORT,auto_confirm=True,allow_high_risk=True)
        self.assertTrue(r['ok'],r)
        self.assertEqual([c.args[0] for c in self.fetch.call_args_list],list(URLS[:2]))
        self.assertEqual(self.scan.call_count,3)
        for c in self.scan.call_args_list[1:]:
            self.assertIs(c.kwargs['expected'],self.token)
        self.assertIn('前 2 个链接',r['say'])
        self.assertIn('2/2',str(self.status.call_args_list))
        self.assertEqual(self.sheet(),[[*batch.product_rows.COLUMNS,'采集状态','公开商品地址'],
                         ['合成茶杯','CNY 39.90','','','','A-01','已提取',URLS[0]],
                         [*detail_fixture.ROW,'已提取',URLS[1]]])
        audit=Path(self.ag.paths['audit']).read_text('utf8')
        for item in ('合成茶杯','39.90',URLS[0],URLS[1],'<script','product_preview'):
            self.assertNotIn(item,audit+repr(r)+str(self.status.call_args_list))
        self.assertNotIn('approved_by_permanent_grant',audit)

    def test_agent_to_real_catalog_normalization_and_static_parser_with_synthetic_tree(self):
        f=catalog_fixture.Browser('test_normalize_dedupe_limit_and_legacy_without_body_or_input')
        f.setUp()
        self.addCleanup(f.doCleanups)
        f.policy.side_effect=product_links.normalize
        f.bar.pattern.Value='https://shop.example.com/search?q=synthetic-search'
        f.first.pattern.Value=URLS[0]+'?utm_content=discard'
        f.link(URLS[0]+'#see')
        f.link('https://shop.example.com/orders/submit')
        f.link(URLS[1],legacy=True)
        # The class patch is a mock. Explicitly enter the real in-memory scanner.
        self.scan.side_effect=REAL_SCAN
        result=self.ag.run(COMMAND)
        self.assertTrue(result['ok'],result)
        self.assertEqual(self.confirm.call_args.args[0]['product_preview'],list(URLS[:2]))
        self.assertEqual(self.fetch.call_count,2)
        self.assertNotIn('synthetic-search',str(self.confirm.call_args))
        self.assertEqual(len(self.sheet()),3)

    def test_no_probe_or_request_for_dry_wrong_source_or_unavailable_confirmation(self):
        r=self.ag.run(COMMAND,dry_run=True)
        self.assertTrue(r['ok'] and r['gate']['once'])
        for args in ({'source':'planner'},{'task_step':True},{'position_only':True}):
            self.assertFalse(self.ag.run(COMMAND,**args)['actions'])
        self.ag.hooks.confirm=None
        self.assertEqual(self.ag.run(COMMAND,auto_confirm=True,allow_high_risk=True)['error_code'],'E_CONFIRM_REQUIRED')
        self.scan.assert_not_called()
        self.fetch.assert_not_called()
        self.empty()

    def test_config_disable_and_local_only_reject_before_reading_browser(self):
        for normal,safety in (({'network':{'mode':'intranet'}},{}),({'local_only':True},{}),
                              ({},{'allow_product_batch':False}),({},{'allow_page_export':False}),
                              ({},{'allowed_actions':['screenshot']}),({},{'allowed_actions':['open_url']})):
            with patch.dict(self.cfg,normal),patch.dict(self.cfg['safety'],safety):
                self.assertFalse(self.ag.run(COMMAND)['actions'])
        self.scan.assert_not_called()
        self.confirm.assert_not_called()
        self.fetch.assert_not_called()

    def test_reject_or_revoke_cannot_fetch(self):
        self.confirm.return_value=False
        self.assertTrue(self.ag.run(COMMAND,auto_confirm=True,allow_high_risk=True)['cancelled'])
        self.confirm.side_effect=lambda _: self.cfg.update(local_only=True) or True
        self.assertTrue(self.ag.run(COMMAND)['cancelled'])
        self.fetch.assert_not_called()
        self.empty()

    def test_bound_target_or_list_replacement_during_confirmation_never_fetches(self):
        self.confirm.side_effect=lambda _: setattr(self,'urls',URLS[::-1]) or True
        self.assertEqual(self.ag.run(COMMAND)['error_code'],'E_CATALOG_CHANGED')
        self.fetch.assert_not_called()
        self.empty()

    def test_source_change_before_write_undoes_nothing_and_saves_nothing(self):
        def changed(*args,**kw):
            self.token=object()
            return ITEM,''
        self.fetch.side_effect=changed
        self.assertEqual(self.ag.run(SHORT)['error_code'],'E_CATALOG_CHANGED')
        self.empty()

    def test_first_access_challenge_halts_remaining_requests_and_saves_no_empty_sheet(self):
        for html,code in (('<title>需要登录</title>',''),('<div>请完成安全验证</div>',''),('','E_RATE_LIMIT'),('','E_TLS')):
            self.ag._batch_history.clear()
            self.fetch.reset_mock()
            self.fetch.return_value=(html,code)
            r=self.ag.run(COMMAND)
            self.assertFalse(r['ok'])
            self.assertEqual(r['error_code'],code or 'E_LOGIN')
            self.fetch.assert_called_once()
            self.empty()

    def test_partial_sheet_preserves_each_url_status_without_retry(self):
        self.fetch.side_effect=[(ITEM,''),('<html><div id="app"></div></html>',''),('','E_FORBIDDEN')]
        r=self.ag.run(COMMAND)
        self.assertTrue(r['ok'] and r['execution']['results'][0]['partial'])
        self.assertIn('已提取 1 件',r['say'])
        self.assertEqual(self.fetch.call_count,3)
        rows=self.sheet()[1:]
        self.assertEqual([r[-1] for r in rows],list(URLS))
        self.assertEqual([r[-2] for r in rows],['已提取','没有明确的公开商品字段，可能需要动态加载','网站拒绝访问','未请求：网站拒绝访问'])
        self.assertTrue(all(not any(r[:6]) for r in rows[1:]))

    def test_stop_or_revoke_mid_read_does_not_write_a_prefix(self):
        def revoke(url,stop,*,deadline):
            self.cfg['safety']['allow_product_batch']=False
            self.assertTrue(stop())
            return ITEM,''
        self.fetch.side_effect=revoke
        self.assertTrue(self.ag.run(COMMAND)['cancelled'])
        self.fetch.assert_called_once()
        self.empty()

    def test_invalid_preview_and_sensitive_provider_errors_stay_local(self):
        self.urls=('https://shop.example.com/products/tea?token=untrusted',)
        r=self.ag.run(COMMAND)
        self.assertEqual(r['error_code'],'E_BATCH_LINKS')
        self.confirm.assert_not_called()
        self.fetch.assert_not_called()
        self.urls=URLS
        self.fetch.side_effect=RuntimeError('never-log-fixture')
        self.assertNotIn('never-log-fixture',str(self.ag.run(COMMAND)))
        self.assertNotIn('never-log-fixture',Path(self.ag.paths['audit']).read_text('utf8'))
        self.empty()

    def test_expired_replayed_and_tampered_tickets_rejected(self):
        def verify(ticket,action=ACTION):
            result=batch.run(action,ticket,lambda:False,Mock())
            self.assertEqual(result['error_code'],'E_BATCH_SCOPE')
        ticket=batch.preview(ACTION,lambda:False)['ticket']
        verify(ticket,dict(ACTION,limit=3))
        verify(ticket)
        verify(object())
        ticket=batch.preview(ACTION,lambda:False)['ticket']
        with patch.object(batch.time,'monotonic',return_value=1.e14):
            verify(ticket)
        self.fetch.assert_not_called()

    def test_repeat_identity_is_the_reviewed_set_not_the_item_limit_or_order(self):
        self.cfg['safety']['max_repeat_batches']=1
        for i in range(3):
            self.urls=URLS[i:i+2]
            self.assertTrue(self.ag.run(SHORT)['ok'])
        self.urls=URLS[1::-1]
        self.assertEqual(self.ag.run(COMMAND)['error_code'],'E_REPEAT_LOOP')
        self.assertEqual(self.fetch.call_count,6)
        self.assertEqual(self.confirm.call_count,3)
        self.assertNotIn('shop.example',str(self.ag._batch_history))

    def test_web_review_binds_current_id_and_keeps_url_out_of_speech(self):
        api=webui.DesktopWebApi(self.cfg,str(self.root/'mock.json'))
        api.agent=self.ag
        api.state.update(busy=True,phase='thinking',mode='task')
        api._model_info=Mock(return_value={})
        api._bubble=api._maybe_tts=api._schedule_continuous_relisten=Mock()
        api._rect=Mock(return_value=None)
        self.enterContext(patch.object(webui,'_work_area_for_hwnd',return_value=None))
        events=[]
        def review(**kwargs):
            if api.state['phase']!='confirm':
                return
            plan=api.state['plan']
            events.append((plan['product_preview'],str(api._maybe_tts.call_args),
                           api.confirm(True)['ok'],api.confirm(True,False,'stale')['ok'],
                           api.confirm(True,True,plan['review_id'])['ok'],api.confirm(True,False,plan['review_id'])['ok']))
        api._win_show=Mock(side_effect=review)
        self.ag.hooks.confirm=api._hook_confirm
        self.ag.run_task=Mock(side_effect=AssertionError('must stay local'))
        api._run_worker(SHORT)
        self.ag.run_task.assert_not_called()
        self.assertEqual(len(events),1)
        self.assertEqual(events[0][0],list(URLS[:2]))
        self.assertNotIn('https',events[0][1])
        self.assertEqual(events[0][2:],(False,False,False,True))
        self.assertEqual(self.fetch.call_count,2)
        self.assertIsNone(api.state['plan'])
        self.assertNotIn('shop.example',repr(api.state['result']))
        self.assertEqual(self.ag._recent_context,'')


REAL_SCAN = product_catalog.scan

if __name__=='__main__':
    unittest.main()
