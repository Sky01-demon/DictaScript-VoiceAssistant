"""Offline checks for local, single-call text and desktop processing lanes."""
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import agent
import config
import model_client
import quick_intents
import webui


class MessageLanes(unittest.TestCase):
    def setUp(self):
        self.cfg=config.default_config(); self.cfg['data_dir']=self.enterContext(tempfile.TemporaryDirectory())
        self.cfg['model']['route']='cloud'
        self.ag=agent.DesktopAgent(self.cfg)
        self.ag.stop.check=Mock(return_value=False)
        self.ag._recent_context='private history'
        self.ag.capture_screen=Mock(side_effect=AssertionError('no screen'))
        self.mocks=[self.enterContext(patch.object(agent,name,side_effect=AssertionError('no desktop: '+name)))
                    for name in ('screen_size','correct_transcript','ask_vision','execute_actions')]
        self.target=self.enterContext(patch.object(model_client,'_cloud_target',return_value=('https://example.invalid','fixture','',60.,'')))
        self.post=self.enterContext(patch.object(model_client,'_post_cloud'))
        self.post.return_value=self.response({'answer':'这是模拟的纯文字回答。'})
        self.local=self.enterContext(patch.object(model_client,'_local_post',side_effect=AssertionError('no local network')))

    def response(self,message):
        return 200,json.dumps({'choices':[{'message':{'content':json.dumps(message,ensure_ascii=False)}}]}).encode(),'test'

    def tearDown(self):
        for p in self.mocks+[self.ag.capture_screen,self.local]:p.assert_not_called()

    def test_local_greeting_has_zero_model_or_display_dependencies(self):
        for phrase in ['你好','小蓝，你好','你是谁','能听到吗','放大这个文字太小了']:
            result=self.ag.run(phrase);self.assertEqual(result['route'],'fast')
            self.assertFalse(result['screenshot_taken'] or result['model_called'])
        self.target.assert_not_called();self.post.assert_not_called()

    def test_plain_question_sends_one_text_only_request_and_no_old_turn(self):
        for question in ['什么是现金流','请介绍一下海洋','你能解释一下复利吗？','写一首关于春天的诗','人工智能是什么']:
            self.post.reset_mock();result=self.ag.run(question)
            self.assertEqual(result['route'],'text');self.assertTrue(result['ok']);self.assertFalse(result['actions'])
            self.assertEqual(result['say'],'这是模拟的纯文字回答。');self.post.assert_called_once()
            body=json.loads(self.post.call_args.args[1]);self.assertEqual(body['messages'][-1],{'role':'user','content':question})
            self.assertFalse(any(x in str(body) for x in ['image_url','private history','data:image','base64']))
            self.assertNotIn(question,Path(self.ag.paths['audit']).read_text('utf8'))

    def test_bad_response_is_terminal_no_repair_screenshot_or_action(self):
        for bad in ({'answer':'不执行','actions':[{'action':'key','keys':'enter'}]},{'actions':[]},{'answer':15},{'answer':''}):
            self.post.return_value=self.response(bad)
            r=self.ag.run('什么是降雨量');self.assertEqual(r['error_code'],'E_TEXT_RESPONSE');self.assertFalse(r['ok'])
        self.post.side_effect=TimeoutError('private endpoint')
        r=self.ag.run('什么是降雨量');self.assertNotIn('private endpoint',str(r));self.assertFalse(r['ok'])

    def test_scope_does_not_steal_desktop_or_dictation_commands(self):
        for text in ('写一句明天见','告诉我屏幕上是什么','帮我发送一句你好','为什么这个按钮点不了','打开微信窗口',
                     '写一段回复然后发送','请问当前页面是什么意思','微信左边的会话怎么用','帮我点开周末计划','输入什么是现金流'):
            self.assertFalse(quick_intents.text_question(text),text)

    def test_no_request_in_dry_run_or_after_stop(self):
        self.assertTrue(self.ag.run('什么是复利',dry_run=True)['dry_run']);self.post.assert_not_called()
        self.ag.stop.check.return_value=True
        self.assertTrue(self.ag.run('什么是复利')['cancelled']);self.post.assert_not_called()

    def test_stopping_in_flight_drops_late_answer_without_follow_up(self):
        began=threading.Event();release=threading.Event();done=threading.Event()
        def waiting(*args,**kwargs):
            began.set();release.wait(2);done.set();return self.response({'answer':'late'})
        self.post.side_effect=waiting;out={}
        t=threading.Thread(target=lambda:out.update(self.ag.run('什么是复利')));t.start()
        try:
            self.assertTrue(began.wait(1));self.ag.stop.check.return_value=True;t.join(1)
            self.assertFalse(t.is_alive());self.assertTrue(out['cancelled']);self.assertNotIn('late',out['say'])
        finally:
            release.set();t.join(2);done.wait(2)
        self.post.assert_called_once()

    def test_intranet_cannot_contact_cloud(self):
        self.target.side_effect=model_client.LocalOnlyViolation('blocked')
        r=self.ag.run('解释一下复利');self.assertEqual(r['error_code'],'E_LOCAL_ONLY');self.post.assert_not_called()


class IdlePoll(unittest.TestCase):
    def setUp(self):
        cfg=config.default_config();cfg['data_dir']=self.enterContext(tempfile.TemporaryDirectory())
        api=self.api=webui.DesktopWebApi(cfg)
        api._routes_info=Mock(return_value={'local':{},'cloud':{}})
        api.state.update(phase='done',result={'say':'测试长回答'*1000,'ok':True})
        api._reader.remember(api.state['result'])

    def test_no_large_payload_or_settings_io_during_idle_and_forced_refresh(self):
        api=self.api;first=api.get_state('idle:');ticket=first['idle_ticket']
        for _ in range(5):
            self.assertEqual(api.get_state(ticket),{'idle_ticket':ticket,'unchanged':True})
        api._routes_info.assert_called_once();api._idle_deadline=0.
        self.assertEqual(api.get_state(ticket)['result']['say'],first['result']['say'])
        self.assertEqual(api._routes_info.call_count,2)

    def test_never_miss_confirmation_review_or_rearm(self):
        api=self.api
        for changes in [dict(phase='confirm'),dict(voice_review=True),dict(busy=True),dict(voice_recording=True),
                        dict(continuous=True),dict(voice_busy=True),dict(compact=True),dict(status='另一个状态')]:
            t=api.get_state('idle:')['idle_ticket']
            with patch.dict(api.state,changes):self.assertNotIn('unchanged',api.get_state(t),changes)
        t=api.get_state('idle:')['idle_ticket'];api._reader.seq+=1
        self.assertNotIn('unchanged',api.get_state(t));self.assertIn('reader',api.get_state())
