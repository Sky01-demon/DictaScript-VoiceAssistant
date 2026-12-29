"""Offline end-to-end dispatch: no native applications, network, or desktop input."""
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace
import xml.etree.ElementTree as ET
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import actions
import agent
import assistant_motion as motion
import browser_tab
import browser_reviews
import browser_scroll
import page_export as page
import product_rows
import router
import safety_gate
import screen_overlay
import uia_snapshot
import webui
import wechat_session
import test_voice_r42_routes as routes
import test_voice_r42_mini as mini
import test_voice_r33_export as export


PRODUCTS = '提取当前网页商品信息到桌面表格'
RECEIPT = dict(ok=True, verified=True, attempted=True, detail='模拟控件已核对。')


class Motion(unittest.TestCase):
    def setUp(self):
        f = self.fixture = mini.MiniTests('test_voice_examples_are_local_and_rearm_once')
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.addCleanup(f.tearDown)
        self.api = f.api
        self.pid = os.getpid()
        def owner(hwnd, ptr):
            self.assertEqual(hwnd,42)
            ptr._obj.value = self.pid
            return 1
        f.user.GetWindowThreadProcessId.side_effect = owner

    def test_spoken_movement_only_changes_own_window_and_rearms_once(self):
        f, api = self.fixture, self.api
        answer = {'ok': True, 'say':'合成回答'}
        api.state.update(continuous=True, mode='continuous', result=answer)
        api.set_mini(True)
        for cmd in ('请你拖动你的这个悬浮球往下移', '请你拖到你这个悬浮球往下移',
                    '现在请你把你这个弹窗往下移，不要挡住我的视线了', '把悬浮球往下挪一点'):
            with self.subTest(cmd=cmd):
                x, y = f.rect[:2]
                api._schedule_continuous_relisten.reset_mock()
                f.say(cmd)
                self.assertEqual(f.rect,[x,y+125,70,70])
                self.assertTrue(api.state['mini'])
                self.assertIs(api.state['result'],answer)
                api._schedule_continuous_relisten.assert_called_once_with(api._continuous_epoch)
                flags = f.user.SetWindowPos.call_args.args[-1]
                for bit in (webui.SWP_NOSIZE,webui.SWP_NOACTIVATE,webui.SWP_NOZORDER):
                    self.assertTrue(flags & bit)
        f.cursor.assert_not_called()

    def test_corner_clamp_reexpand_and_negative_monitor_origin(self):
        api, f = self.api, self.fixture
        api.state['mode'] = 'task'
        api.set_mini(True)
        self.assertEqual(api.submit('把悬浮球移到右下角')['ui_command'],'move_panel')
        self.assertEqual(f.rect,[1835,935,70,70])
        api.submit('悬浮球下移')
        self.assertEqual(f.rect,[1835,950,70,70])
        api.set_mini(False)
        self.assertEqual(f.rect,[1320,780,600,240])
        self.assertEqual(motion.position('左上',(-900,0,70,70),(-1600,-100,0,800),1.5),(-1582,-82))
        self.assertEqual(motion.position('中间',(0,0,80,80),(-1600,-100,0,800),1),(-840,310))
        with self.assertRaises(ValueError):
            motion.position('下',(0,0,700,700),(0,0,600,800),1)

    def test_conflicts_or_no_receipt_do_not_claim_a_move(self):
        api, f = self.api, self.fixture
        self.pid += 1
        self.assertFalse(api.submit('悬浮球往左移')['ok'])
        self.pid -= 1
        api._drag_state = (1,)*8
        self.assertFalse(api.submit('悬浮球往下移')['ok'])
        api._drag_state = None
        f.user.SetWindowPos.assert_not_called()
        f.user.SetWindowPos.side_effect = lambda *a: True
        self.assertFalse(api.submit('悬浮球往下移')['ok'])
        self.assertEqual(f.rect, [400,200,600,240])

    def test_review_and_ambiguous_speech_never_moves_the_ball(self):
        for text in ('不要把悬浮球移到左上角','把悬浮球移到右边再打开网页','悬浮球往上移？','把悬浮球移开'):
            self.assertEqual(motion.parse(text),'clarify')
            self.assertEqual(self.api.submit(text)['ui_command'],'reader')
        for text in ('输入把悬浮球移到右下角','把浏览器窗口往下移','鼠标往右移动','把弹窗拖动一下'):
            self.assertIsNone(motion.parse(text))
        self.fixture.say('悬浮球往下移',review=True)
        self.assertTrue(self.api.state['voice_review'])
        self.fixture.user.SetWindowPos.assert_not_called()

    def test_deliberately_sent_review_moves_the_original_ball_not_the_review_panel(self):
        api, f = self.api, self.fixture
        api.state.update(continuous=True,mode='continuous')
        api.set_mini(True)
        original = list(f.rect)
        f.say('悬浮球往下移',review=True)
        self.assertFalse(api.state['mini'])
        self.assertTrue(api.send_review('悬浮球往下移',api._voice_generation)['ok'])
        self.assertTrue(api.state['mini'])
        self.assertEqual(f.rect,[original[0],original[1]+125,70,70])
        self.assertIsNone(api._resume_mini_epoch)


class Routing(unittest.TestCase):
    def setUp(self):
        routes.Speech.setUp(self)
        self.pin = self.enterContext(patch.object(browser_tab,'bind_target',return_value={
            'ok':True,'target':'private-tab-id','signature':'private-fingerprint'}))
        self.close = self.enterContext(patch.object(browser_tab,'run', return_value=RECEIPT))
        self.scroll = self.enterContext(patch.object(browser_scroll,'run',return_value=RECEIPT))
        self.review = self.enterContext(patch.object(browser_reviews,'run',return_value=RECEIPT))
        self.save = self.enterContext(patch.object(page,'run',return_value=RECEIPT))
        self.page_pin = self.enterContext(patch.object(page,'bind_target',return_value={'ok':True,'target':'private-page'}))
        self.draw = self.enterContext(patch.object(screen_overlay,'draw',return_value=True))
        self.clear = self.enterContext(patch.object(screen_overlay,'clear_draw'))
        self.capture = self.enterContext(patch.object(uia_snapshot,'capture',side_effect=AssertionError('UIA fallback')))
        self.enterContext(patch.object(agent.physical_target,'scene',return_value=None))
        self.enterContext(patch.object(agent.window_pointer,'scene_window',return_value=None))
        self.addCleanup(self.capture.assert_not_called)
        self.addCleanup(self.ops.click.assert_not_called)
        self.addCleanup(self.ops.hotkey.assert_not_called)
        self.addCleanup(self.ops.drag.assert_not_called)

    def test_same_phrase_distinct_tabs_and_same_tab_different_phrases(self):
        for index in range(5):
            self.pin.return_value['signature'] = 'private-fingerprint-' + str(index)
            r = self.ag.run('关掉标签页')
            self.assertTrue(r['ok'],r)
            self.assertEqual(self.close.call_args.kwargs['target'],'private-tab-id')
            self.assertIn('close',r['gate']['categories'])
            self.assertNotIn('private-',str(r))
        self.assertTrue(self.ag.run('关掉这个页面')['ok'])
        self.assertEqual(self.ag.run('关掉百度的页面')['error_code'],'E_REPEAT_LOOP')
        self.assertEqual(self.close.call_count,6)
        self.assertNotIn('private-',Path(self.ag.paths['audit']).read_text('utf8'))

    def test_missing_target_last_tab_and_never_fallback(self):
        self.pin.return_value = dict(ok=False, error_code='E_TAB_LAST',detail='最后一个标签页')
        self.assertEqual(self.ag.run('你帮我关掉标签页')['error_code'],'E_TAB_LAST')
        self.confirm.assert_not_called()
        self.close.assert_not_called()
        self.assertFalse(self.ag._batch_history)

    def test_close_requires_consent_or_grant_and_respects_revocation(self):
        self.cfg['safety']['permanent_grant_enabled'] = False
        self.confirm.return_value = False
        self.assertTrue(self.ag.run('关闭当前网页')['cancelled'])
        self.assertNotIn('private-',str(self.confirm.call_args))
        self.confirm.side_effect = lambda _: self.cfg['safety'].update(allow_browser_tab_close=False) or True
        self.assertFalse(self.ag.run('关闭当前网页')['ok'])
        self.close.assert_not_called()
        self.pin.reset_mock()
        self.cfg['safety'].update(allow_browser_tab_close=True, blocked_hotkeys=['Ctrl + W'])
        self.assertEqual(self.ag.run('关掉这个标签页')['actions'],[])
        self.pin.assert_not_called()

    def test_literal_only_and_no_live_probe_in_preview(self):
        for phrase, kind in (('关掉这个标签页','browser_tab_close'), ('网页滚到底部','browser_scroll_end'),
                             ('点击差评','browser_review'), (PRODUCTS,'page_export')):
            r = self.ag.run(phrase,dry_run=True)
            self.assertEqual(r['actions'][0]['action'],kind,phrase)
            self.assertEqual(r['executed'],0)
            for kw in ({'source':'model'},{'task_step':True},{'position_only':True}):
                self.assertFalse(self.ag.run(phrase,**kw)['actions'],(phrase,kw))
            with self.assertRaises(actions.ActionPlanError):
                actions.validate_action(r['actions'][0],self.cfg)
        for op in (self.pin,self.close,self.page_pin,self.save,self.scroll,self.review,self.confirm):
            op.assert_not_called()

    def test_site_reviews_are_not_contacts_and_no_guessing_on_feedback(self):
        for phrase, key in (('你现在请你点开查看全部评价','all'),('现在请你点开查看所有的评论','all'),
                            ('点击差评','negative'),('点一下好评','positive'),('选择中评','neutral'),
                            ('切换到有图','photos'),('选择追评','followup')):
            r = self.ag.run(phrase)
            self.assertTrue(r['ok'],r)
            self.assertEqual(r['actions'],[{'action':'browser_review','filter':key}])
            self.assertFalse(r['gate']['pointer'])
        self.assertEqual(self.review.call_count,7)
        for phrase in ('不要点击差评','点击差评？','你还是没有点到差评','帮我点到差评，你还是没有点到'):
            self.assertFalse(self.ag.run(phrase)['actions'],phrase)
        self.bind.assert_not_called()
        self.select.assert_not_called()
        self.assertEqual(self.review.call_count,7)

    def test_no_scroll_fallback_or_optimistic_claim(self):
        for mode in ('independent','physical','physical_direct'):
            self.cfg['safety']['pointer_mode']=mode
            for _ in range(3):
                r=self.ag.run('我让你继续滚，把这个评论滚到底部')
                self.assertEqual(r['say'],RECEIPT['detail'])
                self.assertEqual(r['actions'],[dict(action='browser_scroll_end',scope='comments',edge='bottom')])
        self.assertEqual(self.scroll.call_count,9)
        self.scroll.return_value=dict(RECEIPT,verified=False)
        self.assertEqual(self.ag.run('滚到顶部')['error_code'],'E_BROWSER_UNVERIFIED')
        self.ops.scroll.assert_not_called()
        self.monitor.assert_not_called()

    def test_disabled_browser_adapters_cannot_look_up_or_invoke(self):
        self.cfg['safety']['allowed_actions']=['click']
        for phrase in ('请关闭当前标签页','点击差评','网页滚到顶部',PRODUCTS):
            self.assertFalse(self.ag.run(phrase)['actions'])
        for op in (self.pin,self.bind,self.scroll,self.review,self.page_pin):
            op.assert_not_called()

    def test_explicit_app_switch_and_office_labels(self):
        for text,app,only in (('我现在需要你把浏览器前置到前台','browser',True),('浏览器前置到前台','browser',True),
                              ('打开一个excel表格','excel',False),('打开WPS','wps',False),
                              ('打开 WPS 表格','wps_sheets',False),('帮我调出画布','mspaint',False)):
            r=self.ag.run(text)
            self.assertTrue(r['ok'],r)
            self.assertEqual(r['actions'],[dict(action='app_launch',app=app,activate_only=only)])
        self.assertEqual(self.launch.call_count,6)
        self.bind.assert_not_called()

    def test_product_sheet_requires_one_shot_consent_and_provenance(self):
        self.confirm.return_value=False
        self.assertTrue(self.ag.run(PRODUCTS,auto_confirm=True,allow_high_risk=True)['cancelled'])
        self.save.assert_not_called()
        self.confirm.return_value=True
        r=self.ag.run(PRODUCTS)
        self.assertTrue(r['ok'] and r['gate']['once'])
        self.assertIn('商品名称',r['descriptions'][0])
        self.assertEqual(self.save.call_args.kwargs['target'],'private-page')
        self.assertNotIn('private-page',str(r))
        self.confirm.side_effect=lambda _: self.cfg['safety'].update(allow_page_export=False) or True
        self.assertFalse(self.ag.run(PRODUCTS)['ok'])
        self.save.assert_called_once()

    def test_takeover_permission_and_multi_page_requests_clear_history_in_task_mode(self):
        api=webui.DesktopWebApi(self.cfg,str(self.root/'test.json'))
        api.agent=self.ag
        api._bubble=api._maybe_tts=api._win_show=api._schedule_continuous_relisten=Mock()
        self.ag.run_task=Mock(side_effect=AssertionError('long task'))
        api.state['mode']='task'
        for phrase in ('我自己点吧，你知道一下','那我自己关吧','我自己来','请你点允许','点击允许',
                       '帮我把这个弹窗关了','你这个又做不到，记得继续优化','记住一下你这个又没有实现',
                       '没有点到','不是复制','现在我让你把这个网页的所有信息都抓到',
                       '把每一个商品都点进去，写一个脚本给我抓到详细信息'):
            self.ag._recent_context='old search'
            api._run_worker(phrase)
            self.assertEqual(self.ag._recent_context,'',phrase)
            self.assertFalse(api.state['result'].get('actions'),phrase)
            self.assertFalse(api.state['result'].get('error_code'),phrase)
        self.ag.run_task.assert_not_called()
        for op in (self.bind,self.launch,self.save,self.page_pin,self.review,self.confirm):
            op.assert_not_called()
        self.assertFalse(self.ops.mock_calls)

    def test_overlay_duck_and_clear_never_drag_or_press_escape(self):
        for phrase in ('帮我在这个页面画一只鸭子','你帮我画一只鸭子','，帮我画一只鸭子'):
            r=self.ag.run(phrase)
            self.assertEqual(r['actions'][0]['kind'],'duck',phrase)
            self.assertTrue(r['ok'],r)
        for phrase in ('去掉这朵花','去掉这只鸭子'):
            self.assertEqual(self.ag.run(phrase)['actions'][0]['kind'],'clear')
        self.assertEqual((self.draw.call_count,self.clear.call_count),(3,2))
        self.assertFalse(self.ops.mock_calls)
        self.monitor.assert_not_called()

    def test_manual_permission_guard_is_separate_from_direct_wechat(self):
        for kind in ('click','press','drag'):
            for label in ('允\u200b 许','本次允许','允许访问麦克风','Allow','同意授权'):
                gate=safety_gate.assess('点这个按钮',[{'action':kind,'target_label':'Button「'+label+'」'}],
                                        {'safety':{'enabled':False}})
                self.assertEqual(gate.block_code,'E_MANUAL_PERMISSION')
        for name in ('普通字样' * 18 + '允许', 'Allow this time'):
            action = {'action':'click'}
            safety_gate.annotate_uia_target(action, {'controlType':'Button','name':name})
            self.assertTrue(safety_gate.assess('点这里',[action],self.cfg).blocked)
        self.assertTrue(self.ag.run('进入微信')['ok'])
        self.entry.assert_called_once()
        self.confirm.assert_not_called()

    def test_explicit_wechat_close_cannot_choose_a_window_by_title(self):
        windows=Mock()
        windows.close_window.return_value={'closed':True}
        self.bind.return_value=(SimpleNamespace(hwnd=900),'')
        with patch.object(actions,'_backend',return_value=(self.ops,None,windows)),\
                patch.object(wechat_session,'_valid',side_effect=[False,True]):
            self.assertFalse(self.ag.run('关掉微信')['actions'])
            self.assertFalse(self.ag.run('关闭微信窗口')['ok'])
            windows.close_window.assert_not_called()
            self.assertTrue(self.ag.run('把微信窗口关掉')['ok'])
        windows.close_window.assert_called_once_with(900,wait_ms=350)
        windows.list_windows.assert_not_called()

    def test_never_reinterpret_dictation_and_help(self):
        for content in ('点击差评','我自己点吧','关掉这个页面','提取当前网页商品信息到桌面表格','把悬浮球移到右下角','请核对  后再发，谢谢！'):
            self.assertEqual(router.route_fast('输入'+content,self.cfg)['actions'],[{'action':'type','text':content}])
        self.assertEqual(self.ag.run('请帮我输入文字：我自己点吧！',dry_run=True)['actions'][0]['text'],'我自己点吧！')
        self.assertNotIn('我自己点吧',Path(self.ag.paths['audit']).read_text('utf8'))
        r=self.ag.run('你会什么？')
        self.assertFalse(r['actions'])
        self.assertIn(PRODUCTS,r['say'])


class Sheet(unittest.TestCase):
    def setUp(self):
        export.Export.setUp(self)
        self.action=page.parse_command(PRODUCTS)
        self.pin=page.bind_target(lambda:False)['target']

    def test_current_page_only_product_columns_no_formulas_or_links(self):
        self.doc.replace(export.Node('Edit',forbidden=True),export.Node('Text',name='商品名称：陶杯'),
                         export.Node('Text',name='价格：￥19.80'),export.Node('Text',name='规格：320 ml'),
                         export.Node('Text',name='品名：竹篮'),export.Node('Text',name='品牌：样例'),
                         export.Node('Document',forbidden=True),export.Node('Text',name='未标注的无关文字'))
        r=page.run(self.action,lambda:False,target=self.pin)
        self.assertTrue(r['ok'] and r['verified'],r)
        self.assertIn('2 条',r['detail'])
        self.assertNotIn('陶杯',repr(r))
        with zipfile.ZipFile(r['path']) as book:
            self.assertIsNone(book.testzip())
            for name in book.namelist():
                self.assertNotIn(b'TargetMode="External"',book.read(name))
                ET.fromstring(book.read(name))
            xml=ET.fromstring(book.read('xl/worksheets/sheet1.xml'))
        ns={'x':page._MAIN}
        self.assertFalse(xml.findall('.//x:f',ns))
        cells=[[c.findtext('x:is/x:t',namespaces=ns) for c in row.findall('x:c',ns)[1:]]
               for row in xml.findall('x:sheetData/x:row',ns)]
        self.assertEqual(cells,[list(product_rows.COLUMNS), ['陶杯','￥19.80','320 ml','','',''],['竹篮','','','','样例','']])

    def test_no_implicit_target_no_partial_records_and_no_crossing_form_boundaries(self):
        self.assertEqual(page.run(self.action,lambda:False)['error_code'],'E_PAGE_ACTION')
        self.doc.replace(export.Node('Text',name='商品名称：甲'),export.Node('Edit',forbidden=True),export.Node('Text',name='价格：1'))
        self.assertEqual(page.run(self.action,lambda:False,target=self.pin)['error_code'],'E_PAGE_PRODUCTS')
        self.tab.rid=(999,2)
        self.assertEqual(page.run(self.action,lambda:False,target=self.pin)['error_code'],'E_PAGE_CHANGED')
        self.assertEqual(list(self.tmp.iterdir()),[])


if __name__=='__main__':
    unittest.main()
