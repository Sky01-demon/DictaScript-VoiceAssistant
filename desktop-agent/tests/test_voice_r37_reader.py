"""Reader state, voice command isolation, paging and full results; no desktop input."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import actions
import config
import model_client
import voice_reader
import webui


class AnswerReaderTests(unittest.TestCase):
    def setUp(self):
        self.root=Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.file=self.root/'test.json'
        cfg=config.default_config();cfg['data_dir']=str(self.root)
        cfg['model']['cloud']['ai_config_path']=str(self.root/'absent.json')
        self.api=api=webui.DesktopWebApi(cfg,str(self.file))
        self.text='不同字号也必须保留全文。\n    缩进与代码 <b>纯文本</b>\n'*190+'最后一行。'
        api._sync_overlay_anchor=mock.Mock();api._win_show=mock.Mock();api._bubble=mock.Mock()
        api._schedule_continuous_relisten=mock.Mock()
        api._maybe_tts=mock.Mock()
        api.agent.stop.check=mock.Mock(return_value=False)
        api.agent.run=mock.Mock(return_value={'ok':True,'route':'vision','executed':0,'say':self.text,'run_id':'answer'})
        api._run_worker('演示一个长回答')
        api.agent.run.reset_mock();api._schedule_continuous_relisten.reset_mock()
        self.api.agent.run.side_effect=AssertionError('must not submit reader command to model')

    def test_full_reply_roundtrip_preserves_whitespace_and_tail(self):
        text,plan=actions.parse_plan_text(json.dumps({'say':self.text,'actions':[]}))
        self.assertEqual(text,self.text);self.assertFalse(plan)
        self.assertEqual(self.api.get_state()['result']['say'],self.text)
        with self.assertRaises(actions.ActionPlanError):
            actions.validate_plan({'say':'a'*65537,'actions':[{'action':'key','keys':'enter'}]})

    def test_local_commands_only_inside_reading_context(self):
        for command in ('下一屏','上一页','往下翻','回到顶部'):
            self.assertIsNone(voice_reader.parse(command))
            self.assertIsNotNone(voice_reader.parse(command,reading=True))
        for command in ('往下滚动网页','打开微信左侧的项目讨论组','打开计算器','输入文字展开全文',
                        '不要把回答收起','下一页然后点击确定','为什么字体变大了','发送','打开回答并转发'):
            self.assertIsNone(voice_reader.parse(command,reading=True),command)
        for command,expected in [('展开全文','expand'),('帮我把上条回答展开','expand'),
                                 ('显示完整回答','expand'),('回答往下翻','next'),('回答上一屏','prev'),
                                 ('回答回到开头','top'),('回答翻到最后一页','bottom'),
                                 ('收起回答','collapse'),('字号调小一点','smaller'),('把字放大','larger')]:
            self.assertEqual(voice_reader.parse(command)[0],expected,command)

    def test_standalone_asr_homophones_never_rewrite_other_instructions(self):
        for s,expected in [('上一瓶',('prev',None)),('下一平。',('next',None)),
                           ('4号掉到18',('size',18)),('四号调到16号',('size',16))]:
            self.assertEqual(voice_reader.parse(s,reading=True),expected)
            self.assertIsNone(voice_reader.parse(s))
        for s in ('请发上一瓶水','4号调到18号开会','把上一瓶放回去','不要上一瓶','帮我输入4号掉到18'):
            self.assertIsNone(voice_reader.parse(s,reading=True))

    def test_continuous_voice_roundtrip_preserves_original_answer_and_rearms(self):
        api=self.api
        api.state.update(continuous=True,mode='continuous',voice_transcript='原始问题')
        initial=api.get_state()['reader']['key']
        for i,(command,action) in enumerate([('展开全文','expand'),('下一屏','next'),('上一屏','prev'),
                       ('字大一点','larger'),('字号调到十八','size'),('翻到最后一页','bottom'),
                       ('回到开头','top'),('收起回答','collapse')],1):
            api.state.update(phase='thinking',voice_busy=True)
            with api.lock:
                api._accept_transcript({'route':'sensevoice'},.8,False,command,{},api._voice_generation)
            state=api.get_state();view=state['reader']
            self.assertEqual((view['key'],view['seq'],view['command']),(initial,i,action),command)
            self.assertEqual(view['expanded'],action!='collapse')
            self.assertEqual(state['result']['say'],self.text)
            self.assertEqual(state['voice_transcript'],'原始问题')
            self.assertTrue(state['continuous']);self.assertFalse(state['busy'])
            self.assertEqual(api._schedule_continuous_relisten.call_count,i)
        api.agent.run.assert_not_called()
        self.assertEqual(config.load_config(self.file)['ui']['answer_font_size'],18)
        self.assertNotIn('最后一行',self.file.read_text('utf8'))

    def test_stale_click_during_new_reply_or_confirmation_does_not_mutate(self):
        api=self.api; key=api.get_state()['reader']['key']
        self.assertFalse(api.reader_control('next','stale')['ok'])
        for state in [dict(phase='confirm'),dict(voice_review=True),dict(busy=True)]:
            with mock.patch.dict(api.state,state):
                self.assertFalse(api.reader_control('expand',key)['ok'])
                self.assertFalse(api.get_state()['reader']['key'])
        self.assertFalse(api.reader_control('delete',key)['ok'])
        self.assertEqual(api.get_state()['reader']['seq'],0)

    def test_button_during_recording_does_not_cancel_or_move_recording_epoch(self):
        api=self.api;api.state.update(voice_recording=True,continuous=True,mode='continuous',phase='recording')
        api._recorder=mock.Mock(level=.78,vad_phase='listening');api._voice_generation=33
        r=api.reader_control('expand',api._reader.key)
        self.assertTrue(r['ok'] and r['state']['reader']['expanded'])
        self.assertEqual((r['state']['phase'],r['state']['voice_generation']),('recording',33))
        api._recorder.stop.assert_not_called();api._recorder.cancel.assert_not_called()
        api._schedule_continuous_relisten.assert_not_called()

    def test_cached_answer_and_restore_from_mini_without_restart(self):
        api=self.api;api.state.update(mini=True,compact=True,result=None,continuous=True,mode='continuous')
        api._mini_restore={'rect':[10,20,790,260],'compact':True}
        api._set_geometry=mock.Mock(return_value=True)
        r=api.submit('展开回答')
        self.assertTrue(r['ok']);s=r['state']
        self.assertFalse(s['mini'] or s['compact'])
        self.assertTrue(s['reader']['expanded']);self.assertEqual(s['reader']['text'],self.text)
        api._schedule_continuous_relisten.assert_called_once();api.agent.run.assert_not_called()

    def test_size_persists_limits_and_failed_save_never_changes_state(self):
        api=self.api
        for t,n in [('字号调到24号',24),('字号放大',24),('字体改为十二',12),('字再小一点',12),('恢复默认字号',14)]:
            r=api.submit(t);self.assertTrue(r['ok'],t)
            self.assertEqual(api.get_state()['reader']['font_size'],n)
        self.assertFalse(api.submit('字号调到80')['ok'])
        with mock.patch.object(webui,'save_config',side_effect=OSError('read only')):
            self.assertFalse(api.submit('字体调大')['ok'])
        self.assertEqual(api.get_state()['reader']['font_size'],14)
        api.agent.run.assert_not_called()

    def test_voice_review_cannot_bypass_user_confirmation(self):
        api=self.api;api.state.update(voice_busy=True,phase='thinking')
        with api.lock:
            api._accept_transcript({'route':'sensevoice'},.8,True,'展开全文',{},api._voice_generation)
        self.assertTrue(api.state['voice_review']);self.assertFalse(api._reader.expanded)
        self.assertTrue(api.send_review('展开全文',api._voice_generation)['ok'])
        self.assertTrue(api._reader.expanded);api.agent.run.assert_not_called()

    def test_task_answers_are_not_silently_cut_at_4000_or_8000(self):
        self.api.agent.run.side_effect=None
        plan={'steps':[{'title':'分析一段文字','kind':'observe'},{'title':'回复总结','kind':'reply'}]}
        with mock.patch.object(model_client,'plan_task_steps',return_value=plan):
            r=self.api.agent.run_task('查看再总结')
        self.assertTrue(r['ok']);self.assertEqual(r['say'],self.text+'\n\n'+self.text)

    def test_truncated_model_output_is_not_executed(self):
        self.cfg=self.api.cfg
        self.cfg['model'].update(route='local',provider='openai_compatible',model='fixture',base_url='http://127.0.0.1:9')
        data={'choices':[{'finish_reason':'length','message':{'content':'{"actions":[]}'}}]}
        with mock.patch.object(model_client,'_local_post',return_value=(200,json.dumps(data).encode(),'http://127.0.0.1:9')):
            with self.assertRaisesRegex(model_client.ModelResponseError,'未收到完整回答'):
                model_client.ask_vision(self.cfg,'模拟回答',b'synthetic',100,100)


if __name__ == '__main__': unittest.main()
