"""Interaction-level regressions with synthetic utterances and mock dispatch only."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import actions
import agent
import app_launch
import config
import page_export
import router
import safety_gate
import uia_snapshot
import webui
import wechat_command
import wechat_entry
import wechat_session as wx
import wechat_window


class Speech(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cfg = config.default_config()
        self.cfg.update(data_dir=str(self.root), uia_snapshot=False, confirm_vision=False)
        self.cfg['safety'].update(pointer_mode='physical_direct', permanent_grant_enabled=True,
                                  permanent_grant_categories=list(safety_gate.GRANTABLE_CATEGORIES))
        self.confirm = Mock(return_value=True)
        self.ag = agent.DesktopAgent(self.cfg, agent.RunHooks(confirm=self.confirm))
        self.ag.stop.check = Mock(return_value=False)
        for module in (agent, actions):
            self.enterContext(patch.object(module, 'screen_size', return_value=(1920, 1080)))
        self.ops = Mock()
        self.enterContext(patch.object(actions, '_backend', return_value=(self.ops, None, None)))
        self.monitor = self.enterContext(patch.object(agent, 'PointerGuard'))
        self.monitor.return_value.__enter__.return_value.taken_over.return_value = False
        self.bind = self.enterContext(patch.object(wx, 'bind_target', return_value=('fixture', '')))
        self.select = self.enterContext(patch.object(wx, 'run', return_value={
            'ok':True, 'verified':True, 'attempted':True, 'detail':'已核对标题。'}))
        self.resize = self.enterContext(patch.object(wechat_window, 'run', return_value={
            'ok':True, 'verified':True, 'detail':'已核对窗口。'}))
        self.launch = self.enterContext(patch.object(app_launch, 'run', return_value={
            'ok':True, 'verified':True, 'detail':'已切回微信。'}))
        self.dialog = self.enterContext(patch.object(wechat_entry, 'bind', return_value=('pinned', '')))
        self.entry = self.enterContext(patch.object(wechat_entry, 'run', return_value={
            'ok':True, 'verified':True, 'attempted':True, 'detail':'已经核对会话列表。'}))
        for obj, attr in ((self.ag,'capture_screen'), (agent,'ask_vision'), (agent,'correct_transcript'),
                          (agent.model_client,'answer_text')):
            deny = self.enterContext(patch.object(obj, attr, side_effect=AssertionError('unexpected '+attr)))
            self.addCleanup(deny.assert_not_called)

    def test_window_orders_do_not_resize_a_guessed_rectangle(self):
        for phrase in ('帮我把微信这个窗口放到全屏', '现在帮我把微信这个窗口放到最大',
                       '在这个图中，你现在帮我把微信这个窗口放到最大', '放大卫信窗口',
                       '现在你把我呃放大这个微信窗口', '先把我把这个呃窗口放到最大吧微信'):
            with self.subTest(phrase=phrase):
                self.ag._batch_history.clear()
                self.resize.reset_mock()
                r = self.ag.run(phrase)
                self.assertTrue(r['ok'],r)
                self.assertEqual(r['actions'], [{'action':'wechat_window','operation':'maximize'}])
                self.resize.assert_called_once()
                self.assertEqual(self.resize.call_args.args[1], 'fixture')
        self.assertFalse(self.ops.mock_calls)
        self.select.assert_not_called()
        self.launch.assert_not_called()

    def test_decline_ambiguous_or_negated_resize_instead_of_using_active_window(self):
        for phrase in ('不要把微信这个窗口放大', '微信窗口能放大吗', '你刚才把微信窗口放到最大了',
                       '先别放大卫信窗口', '把微信这个窗口放到最大？', '不要把微信窗口拉大一点', '微信窗口小一点？'):
            with self.subTest(phrase=phrase):
                self.assertEqual(self.ag.run(phrase)['actions'], [])
        self.bind.assert_not_called()
        self.resize.assert_not_called()
        self.assertFalse(self.ops.mock_calls)
        self.assertEqual(router.route_fast('输入最大化微信窗口',self.cfg)['actions'],
                         [{'action':'type','text':'最大化微信窗口'}])

    def test_launch_restarts_only_for_complete_wechat_requests(self):
        for phrase in ('就这样吧，你现在帮我运行微信', '帮我进打开微信', '现在把我打开微信'):
            self.ag._batch_history.clear()
            self.assertEqual(self.ag.run(phrase)['actions'], [{'action':'app_launch','app':'wechat','activate_only':False}])
        for phrase in ('帮我进打开微信再付款','帮我进打开浏览器','不要进打开微信','不要现在把我打开微信',
                       '请你打开信','微信','进入微信','点击进入微信','输入就这样吧，你现在帮我运行微信'):
            self.assertIsNone(app_launch.parse_command(phrase))

    def test_clarification_does_not_dispatch_again_or_delete_a_whole_document(self):
        for phrase in ('点错了，换一个', '你又点错了', '请你打开信', '想请你打开信', '微信', '几乎微信',
                       '帮我删掉这些内容', '帮我删掉这些抓取的内容', '删掉记事本这段文字',
                       '你这个抓的是一个吗？大哥', '帮我抓取所有的标题', '别点击进入微信', '进入微信？', '如何登录微信',
                       '不要点击绿色的“进入微信”按钮', '点击“进入微信”？', '按下进入微信', '点击进入微信.',
                       '我再说一次，不要点击进入微信，然后发消息'):
            with self.subTest(phrase=phrase):
                r = self.ag.run(phrase)
                self.assertEqual((r['route'],r['actions'],r['executed']), ('fast',[],0))
                self.assertTrue(r['say'])
        self.assertEqual(router.route_fast('按删除键', self.cfg)['actions'], [{'action':'key','keys':'delete'}])
        self.assertFalse(self.ops.mock_calls)
        self.monitor.assert_not_called()
        self.confirm.assert_not_called()
        self.bind.assert_not_called()

    def test_generic_uia_or_model_actions_cannot_press_login_even_with_grants(self):
        for name in ('press', 'click', 'drag'):
            for cfg in (self.cfg, {'safety':{'enabled':False}}):
                d = safety_gate.assess('单击目标',[{'action':name,'target_label':'Button「进\u200b入 微 信」'}],cfg)
                self.assertTrue(d.blocked)
                self.assertEqual(d.block_code,'E_WECHAT_ENTRY_REQUIRED')
        self.assertFalse(wechat_entry.mentions_entry('输入进入微信'))
        self.assertFalse(wechat_entry.mentions_entry('进入微信群聊「合成项目组」'))
        for phrase in ('进入微信的合成项目群','进入微信「合成项目组」'):
            self.assertFalse(wechat_entry.mentions_entry(phrase))
            self.assertEqual(self.ag.run(phrase,dry_run=True)['actions'][0]['action'],'wechat_session')

    def test_ambiguous_login_is_not_passed_to_model_history_or_uia(self):
        api=webui.DesktopWebApi(self.cfg, str(self.root/'test.json'))
        api.agent=self.ag
        api._bubble=api._maybe_tts=api._win_show=api._schedule_continuous_relisten=Mock()
        api.state['mode']='task'
        self.ag.run_task=Mock(side_effect=AssertionError('task'))
        with patch.object(uia_snapshot,'capture',side_effect=AssertionError('no UIA')) as read:
            api._run_worker('登录微信验证码123456')
            api._run_worker('请点击“进入微信”吗？')
            read.assert_not_called()
        self.assertNotIn('123456',Path(self.ag.paths['audit']).read_text('utf8'))
        self.assertEqual(self.ag._recent_context,'')
        self.ag.run_task.assert_not_called()
        self.entry.assert_not_called()

    def test_unknown_visual_target_in_entry_dialog_is_not_sent_to_vision(self):
        scene=(12,14,16,20,'weixin.exe',(12,'qt51514qwindowicon',0),(0,0,380,550,120))
        with patch.object(agent.physical_target, 'scene', return_value=scene), \
                patch.object(agent,'correct_transcript',return_value={}), patch.object(uia_snapshot,'capture',return_value=None):
            r=self.ag.run('点击绿色按钮')
        self.assertEqual(r['error_code'],'E_WECHAT_ENTRY_REQUIRED')
        self.assertFalse(r['screenshot_taken'])
        self.assertFalse(self.ops.mock_calls)
        self.assertFalse(wechat_entry.protected_scene(scene[:6]+((0,0,1200,800,120),)))

    def test_correction_cannot_grant_login_or_go_to_vision(self):
        with patch.object(agent,'correct_transcript',return_value={'ok':True,'changed':True,'text':'点击进入微信'}):
            r=self.ag.run('选择蓝色区域')
        self.assertEqual((r['route'], r['actions'], r['executed']), ('fast', [], 0))
        self.dialog.assert_not_called()
        self.entry.assert_not_called()
        self.confirm.assert_not_called()

    def test_spoken_group_frames_require_one_literal_name_and_no_model(self):
        name = '合成计划组'
        for phrase in ('帮我点合成计划组那个群聊', '现在帮我点嗯合成计划组那个群聊',
                       '现在再帮我切换到合成计划组那个群聊啊', '现在把我点到左侧的最上面的合成计划组这个群里啊',
                       '开左侧的合成计划组这个群聊', '现在点击左侧的合成计划组最上面那个群聊，现在点击合成计划组最上面那个群聊'):
            with self.subTest(phrase=phrase):
                self.ag._batch_history.clear()
                self.select.reset_mock()
                r = self.ag.run(phrase)
                self.assertTrue(r['ok'],r)
                self.select.assert_called_once()
                self.assertEqual(self.select.call_args.args[0],name)
                self.assertNotIn(name,Path(self.ag.paths['audit']).read_text('utf8'))
        self.assertEqual(self.ag.run('点击甲班那个群聊，点击乙班那个群聊')['actions'],[])
        for phrase in ('不要点合成计划组那个群聊','输入点合成计划组那个群聊','点合成计划组那个群聊然后发消息',
                       '点那个群聊','点合成计划组那个群聊？', '点开左侧的第一个群聊'):
            self.assertNotEqual((wechat_command.parse_active_session(phrase) or {}).get('action'),'wechat_session')

    def test_missing_foreground_does_not_retry_or_save_names_in_model_context(self):
        self.bind.return_value = (None, '请切回微信。')
        api = webui.DesktopWebApi(self.cfg, str(self.root/'isolated.json'))
        api.agent = self.ag
        api._bubble = api._maybe_tts = api._win_show = api._schedule_continuous_relisten = Mock()
        api._run_worker('帮我点合成计划组那个群聊')
        self.assertNotIn('合成计划组', self.ag._recent_context)
        self.assertEqual(api.state['result']['error_code'],'E_WECHAT_FOREGROUND')
        self.assertEqual(api.state['phase'],'error')
        self.launch.assert_not_called()
        self.select.assert_not_called()
        api.state['mode'] = 'task'
        api.agent.run_task = Mock(side_effect=AssertionError('no automatic plan'))
        api._run_worker('激活微信')
        self.assertTrue(api.state['result']['ok'])
        self.launch.assert_called_once()
        self.assertTrue(self.launch.call_args.args[0]['activate_only'])
        self.select.assert_not_called()
        api._run_worker('打开微信')
        self.assertFalse(self.launch.call_args.args[0]['activate_only'])
        self.bind.return_value=('fixture','')
        api._run_worker('帮我把微信这个窗口放到最大')
        self.resize.assert_called_once()
        api._run_worker('不要点击绿色的“进入微信”按钮')
        self.entry.assert_not_called()
        api.agent.run_task.assert_not_called()

    def test_entry_direct_mode_does_not_need_a_grant_or_an_extra_confirmation(self):
        self.cfg.update(auto_execute_fast=False, confirm_vision=True)
        self.cfg['safety'].update(permanent_grant_enabled=False, permanent_grant_categories=[])
        phrase = '帮我点击进入微信'
        dry = self.ag.run(phrase,dry_run=True)
        self.assertEqual(dry['actions'],[{'action':'wechat_entry'}])
        self.assertTrue(dry['gate']['direct'] and dry['gate']['pointer'])
        self.assertFalse(dry['gate']['once'] or dry['gate']['requires_confirmation'])
        self.dialog.assert_not_called()
        self.entry.assert_not_called()
        self.monitor.assert_not_called()
        r = self.ag.run('进入微信')
        self.assertTrue(r['ok'] and r['gate']['direct'])
        self.assertFalse(r['gate']['once'] or r['gate']['requires_confirmation'] or r['gate']['categories'])
        self.assertEqual(r['confirm_wait_ms'],0)
        self.confirm.assert_not_called()
        self.monitor.assert_called_once()
        self.assertEqual(self.entry.call_args.args[0],'pinned')
        self.entry.assert_called_once()
        self.bind.assert_not_called()
        self.assertFalse(self.ops.mock_calls)
        self.assertNotIn('pinned',Path(self.ag.paths['audit']).read_text('utf8'))

    def test_entry_does_not_open_desktop_or_other_windows(self):
        self.dialog.return_value = (None,'请先打开微信。')
        r = self.ag.run('点击进入微信')
        self.assertEqual((r['error_code'],r['actions']),('E_WECHAT_ENTRY_WINDOW',[]))
        self.dialog.reset_mock()
        for setting in ({'pointer_mode':'independent'}, {'pointer_mode':'physical'}, {'block_pointer':True},
                        {'allowed_actions':['click']}, {'allowed_actions':[]}, {'allow_wechat_entry':False}):
            with patch.dict(self.cfg['safety'],setting):
                self.assertEqual(self.ag.run('点击进入微信')['error_code'],'E_WECHAT_ENTRY_DISABLED')
        for opts in ({'task_step':True},{'source':'model'},{'position_only':True}):
            self.assertEqual(self.ag.run('进入微信',**opts)['error_code'],'E_WECHAT_ENTRY_USER')
        with self.assertRaises(actions.ActionPlanError):
            actions.validate_action({'action':'wechat_entry'}, self.cfg)
        self.dialog.assert_not_called()
        self.entry.assert_not_called()
        self.launch.assert_not_called()
        self.monitor.assert_not_called()

    def test_no_confirm_channel_needed_but_mode_must_remain_enabled(self):
        self.ag.hooks.confirm = None
        r = self.ag.run('点击进入微信')
        self.assertTrue(r['ok'])
        self.assertEqual(r['executed'],1)
        self.entry.assert_called_once()
        self.entry.reset_mock()
        self.monitor.reset_mock()
        def revoke(_):
            self.cfg['safety']['pointer_mode'] = 'independent'
        self.ag.hooks.plan = revoke
        self.assertFalse(self.ag.run('进入微信')['ok'])
        self.entry.assert_not_called()
        self.monitor.assert_not_called()

    def test_revocation_before_dispatch_and_takeover_still_stop_entry(self):
        def revoke():
            self.cfg['safety']['allow_wechat_entry']=False
            return False
        self.ag.hooks.before_execute=revoke
        self.assertFalse(self.ag.run('进入微信')['ok'])
        self.cfg['safety']['allow_wechat_entry']=True
        self.ag.hooks.before_execute=None
        self.monitor.return_value.__enter__.return_value.taken_over.return_value=True
        self.assertEqual(self.ag.run('进入微信')['stop_reason'],'takeover')
        self.confirm.assert_not_called()
        self.entry.assert_not_called()

    def test_only_explicit_entry_qualifies_not_generic_actions_or_other_risks(self):
        entry = {'action':'wechat_entry'}
        for phrase in ('点一下','不要进入微信','进入微信？','登录微信','进入微信再发消息'):
            self.assertTrue(safety_gate.assess(phrase,[entry],self.cfg).blocked)
        for batch in ([entry, {'action':'key','keys':'enter'}], [dict(entry, x=10)]):
            self.assertTrue(safety_gate.assess('进入微信',batch,self.cfg).blocked)
        for label in ('支付','转账','删除','密码','发送'):
            gate = safety_gate.assess('点击按钮',[{'action':'click','target_label':f'Button「{label}」'}],self.cfg)
            self.assertTrue(gate.once and gate.requires_confirmation,label)

    def test_wrong_source_cannot_reuse_the_bound_turn_or_skip_the_repeat_guard(self):
        self.cfg['safety']['max_repeat_batches']=1
        self.assertTrue(self.ag.run('进入微信')['ok'])
        self.assertEqual(self.ag.run('帮我点击进入微信')['error_code'],'E_REPEAT_LOOP')
        self.entry.assert_called_once()
        self.confirm.assert_not_called()
        self.assertIn('direct_pointer',Path(self.ag.paths['audit']).read_text('utf8'))

    def test_no_notepad_until_confirmed_page_binding_and_verified_file(self):
        cmd='帮我抓取当前页面的所有的标题，并帮我记录在记事本里'
        receipt=dict(ok=True, verified=True, file_verified=True, notepad_dispatched=True,
                     display_verified=False, detail='已核验文件，记事本显示尚未核实。')
        with patch.object(page_export,'bind_target', return_value={'ok':True,'target':'fixed-tab'}) as pin, \
                patch.object(page_export,'run',return_value=receipt) as save:
            dry=self.ag.run(cmd,dry_run=True)
            self.assertTrue(dry['gate']['once'])
            self.assertIn('记事本',dry['descriptions'][0])
            pin.assert_not_called()
            self.confirm.return_value=False
            self.assertTrue(self.ag.run(cmd)['cancelled'])
            save.assert_not_called()
            self.confirm.return_value=True
            r=self.ag.run(cmd)
            self.assertTrue(r['ok'] and r['execution']['unverified'])
            self.assertEqual(r['say'],receipt['detail'])
            self.assertEqual(save.call_args.kwargs['target'],'fixed-tab')
            self.assertEqual(save.call_args.args[0],{'action':'page_export','format':'notepad_headings'})
            save.assert_called_once()
            for key, value in [('allowed_actions',['screenshot']), ('allowed_open_apps',['calc'])]:
                with patch.dict(self.cfg['safety'],{key:value}):
                    self.assertEqual(self.ag.run(cmd)['actions'],[])
            self.assertEqual(pin.call_count,2)
            self.assertFalse(self.ops.mock_calls)

    def test_negative_heading_request_and_revocation_during_confirmation(self):
        cmd='提取当前页面的所有标题记录在记事本里'
        def revoke(_):
            self.cfg['safety']['allowed_open_apps']=[]
            return True
        self.confirm.side_effect=revoke
        with patch.object(page_export,'bind_target',return_value={'ok':True,'target':'pinned'}) as pin, \
                patch.object(page_export,'run') as run:
            for s in ('不要'+cmd,cmd+'？',cmd+'并发给同事'):
                with self.subTest(s=s):
                    self.assertFalse(self.ag.run(s)['actions'])
            pin.assert_not_called()
            self.assertFalse(self.ag.run(cmd)['ok'])
            self.confirm.assert_called_once()
            run.assert_not_called()

    def test_stop_after_save_still_explains_the_file_exists(self):
        def save(*args,**kwargs):
            self.ag.stop.check.return_value=True
            return dict(ok=False, verified=False, file_verified=True, detail='标题已保存，不再打开记事本。',
                        error_code='E_STOPPED', notepad_dispatched=False, display_verified=False)
        with patch.object(page_export,'bind_target',return_value={'ok':True,'target':'pinned'}), \
                patch.object(page_export,'run',side_effect=save):
            r=self.ag.run('提取当前页面的所有标题记录在记事本里')
        self.assertTrue(r['cancelled'])
        self.assertIn('标题已保存', r['say'])

    def test_failed_generic_window_move_never_uses_success_sounding_detail(self):
        self.ops.window_transform.return_value = dict(success=False, detail='窗口移到原处', error='尺寸未达到目标')
        r = self.ag.run('把普通窗口拉大一点')
        self.assertFalse(r['ok'])
        self.assertEqual(r['error_code'],'E_WINDOW_TRANSFORM')
        self.assertEqual(r['say'],'尺寸未达到目标')
        self.assertNotIn('移到',r['say'])


if __name__ == '__main__':
    unittest.main()
