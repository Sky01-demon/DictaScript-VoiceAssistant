"""Synthetic chat lists and real local OCR only. No live contacts or desktop I/O."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from types import SimpleNamespace

from PIL import Image,ImageDraw,ImageFont

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import actions
import agent
import config
import wechat_session as wx
import wechat_uia
import window_pointer as wp
from test_voice_r35_window_pointer import FakeWindows


def fixture(scale=1.25, dark=False):
    px=lambda n:round(n*scale)
    font=ImageFont.truetype(str(Path(os.environ['WINDIR'])/'Fonts/msyh.ttc'),px(15))
    bg,body,ink=('#292929','#191919','#eeeeee') if dark else ('#f5f5f5','#ffffff','#151515')
    image=Image.new('RGB',(px(1000),px(700)),bg)
    d=ImageDraw.Draw(image)
    d.rectangle((px(315),0,*image.size),fill=body)
    d.line((px(315),0,px(315),image.height),fill='#424242' if dark else '#d8d8d8')
    def title(text):
        d.rectangle((px(317),0,px(880),px(58)),fill=body)
        d.text((px(337),px(18)),text,fill=ink,font=font)
    title('项目讨论组')
    for i,name in enumerate(['周末项目群','软件测试群','项目讨论组','文件传输助手']):
        y=px(68+i*66)
        d.rounded_rectangle((px(74),y,px(114),y+px(40)),radius=px(4),fill='#269BD3')
        d.text((px(126),y),name,fill=ink,font=font)
        d.text((px(255),y),'13:45',fill='#999999',font=font)
        d.text((px(126),y+px(23)),'不匹配此行',fill=ink,font=font)
    return image,title,wx.Target(71,81,91,101,'mock','qt51514qwindowicon',(0,0,*image.size),px(96))


class LocalAdapter(unittest.TestCase):
    def setUp(self):
        patch=self.enterContext
        self.target=wx.Target(7,8,9,10,'mock','qt51514qwindowicon',(50,40,1000,700),120)
        self.valid=patch(mock.patch.object(wx,'_valid',return_value=True))
        self.crop=patch(mock.patch.object(wx,'_crop',return_value=Image.new('RGB',(220,32),'white')))
        self.uia=patch(mock.patch.object(wechat_uia,'select_session',return_value={
            'ok':False,'verified':False,'attempted':False,'fallback_safe':True,'error_code':'E_WECHAT_UIA_EMPTY'}))
        self.hit=patch(mock.patch.object(wx,'_hit',return_value=(object(),(150,235))))
        self.send=patch(mock.patch.object(wx,'_deliver'))
        self.stop=mock.Mock(return_value=False)
        patch(mock.patch.object(wx,'time',monotonic=lambda:3.0, sleep=lambda _:None))

    def test_unavailable_tree_real_chinese_ocr_and_title_verification(self):
        for scale,dark in ((1.,False),(1.25,False),(1.5,False),(1.25,True)):
            with self.subTest(scale=scale,dark=dark):
                image,title,target=fixture(scale,dark)
                self.crop.side_effect=lambda _,box:image.crop(box)
                self.send.reset_mock()
                def select(_,pt,*a):
                    self.assertTrue(120<pt[0]/scale<218 and 132<pt[1]/scale<158)
                    title('软件测试群')
                self.send.side_effect=select
                r=wx.run('软件测试群',target,self.stop)
                self.assertTrue(r['ok'] and r['verified'],r)
                self.assertEqual(r['method'],'wechat_local_ocr')
                self.assertNotIn('软件测试群',str(r))
                self.send.assert_called_once()

    def test_no_fallback_on_provider_failure_already_dispatched_or_deactivated(self):
        for err in ({'attempted':True,'fallback_safe':True},{'cancelled':True},{'error_code':'E_WECHAT_AMBIGUOUS'}):
            self.uia.return_value={'ok':False,'verified':False,**err}
            self.assertFalse(wx.run('软件测试群',self.target,self.stop)['ok'])
        self.valid.return_value=False
        self.assertEqual(wx.run('软件测试群',self.target,self.stop)['error_code'],'E_WECHAT_CHANGED')
        self.crop.assert_not_called();self.send.assert_not_called()

    def test_blocked_visual_fallback_and_stop_never_observe(self):
        self.assertEqual(wx.run('软件测试群',self.target,self.stop,allow_visual=False)['error_code'],'E_WECHAT_VISUAL_DISABLED')
        self.stop.return_value=True
        self.assertTrue(wx.run('软件测试群',self.target,self.stop)['cancelled'])
        self.crop.assert_not_called();self.send.assert_not_called()

    def test_duplicate_preview_substring_or_partial_title_never_selected(self):
        boxes=[(110,100,330,132),(110,156,330,188)]
        with mock.patch.object(wx,'_name_bands',return_value=boxes), mock.patch.object(wx,'_layout',return_value=350):
            for rows in [[('项目讨论组',8,7,120,24)],[('项目讨论组长名称',8,7,140,24)],
                         [('项目讨论组',8,7,218,24)],[('项目讨论组',8,7,120,24),('副本',128,7,166,24)]]:
                with mock.patch.object(wx,'_scan',return_value=rows):
                    r=wx.run('项目讨论组',self.target,self.stop)
                    self.assertFalse(r['ok']);self.assertFalse(r['attempted'])
        self.send.assert_not_called()

    def test_changed_row_already_open_and_unconfirmed_click(self):
        box=(120,116,340,148)
        with mock.patch.object(wx,'_layout',return_value=356),mock.patch.object(wx,'_title') as title, \
                mock.patch.object(wx,'_find',return_value=((167,126),box,self.crop.return_value.tobytes())):
            title.return_value=True
            result=wx.run('项目讨论组',self.target,self.stop)
            self.assertTrue(result['verified']);self.assertFalse(result['attempted']);self.send.assert_not_called()
            title.return_value=False
            self.assertEqual(wx.run('项目讨论组',self.target,self.stop)['error_code'],'E_WECHAT_UNVERIFIED')
            self.send.assert_called_once();self.send.reset_mock()
            self.crop.return_value=Image.new('RGB',(220,32),'red')
            self.assertEqual(wx.run('项目讨论组',self.target,self.stop)['error_code'],'E_WECHAT_CHANGED')
            self.send.assert_not_called()

    def test_trusted_qt_popup_only(self):
        w=FakeWindows();w.image='weixin.exe';w.names={w.root:'Qt51514QWindowIcon',w.leaf:'MMUIRenderSubWindowHW'}
        w.styles[w.root]=0x90000000;w.active=w.root
        api=mock.Mock();api.foreground.return_value=w.root
        image=r'c:\program files\tencent\weixin\weixin.exe'
        api.window.return_value=SimpleNamespace(pid=w.pid,image=image,minimized=False)
        with mock.patch.object(wp,'_native',return_value=(w,w,w)), mock.patch.object(wx.app_launch,'_Windows',return_value=api), \
                mock.patch.object(wx.app_launch,'_installations',return_value={image:'wechat'}):
            target,error=wx.bind_target();self.assertIsNotNone(target,error)
            self.assertIsNone(wp.scene_window())  # ordinary coordinate operations stay blocked
            self.assertEqual(target.cls,'qt51514qwindowicon')
            w.names[w.root]='OtherClient'
            self.assertIsNone(wx.bind_target()[0]);api.activate.assert_not_called()

    def test_single_pair_only_to_same_client_never_the_system(self):
        w=FakeWindows()
        with mock.patch.object(wp,'_native',return_value=(w,w,w)):
            token=wp.bind(120,160,kind='click')
            self.hit.return_value=(token,(20,10))
            target=wx.Target(w.root,w.pid,w.tid,token.created,'test','qt51514qwindowicon',(40,50,1000,900),144)
            deliver_once(target,(80,110),token,(20,10),self.stop)
            self.assertEqual([(h,msg) for h,msg,_,_ in w.sent],[(w.leaf,0x201),(w.leaf,0x202)])
            self.assertEqual((w.active,w.focus),(w.root,w.leaf))


deliver_once=wx._deliver


class SessionRouting(unittest.TestCase):
    def setUp(self):
        self.root=Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cfg=config.default_config();self.cfg['data_dir']=str(self.root)
        self.ag=agent.DesktopAgent(self.cfg)
        self.ag.stop.check=mock.Mock(return_value=False)
        self.ag.capture_screen=mock.Mock(side_effect=AssertionError('no vision'))
        self.legacy=mock.Mock()
        self.enterContext(mock.patch.object(actions,'_backend',return_value=(self.legacy,None,None)))
        self.enterContext(mock.patch.object(agent,'correct_transcript',side_effect=AssertionError('no cloud')))
        self.enterContext(mock.patch.object(agent,'ask_vision',side_effect=AssertionError('no model')))
        self.bind=self.enterContext(mock.patch.object(wx,'bind_target',return_value=('pin','')))
        self.open=self.enterContext(mock.patch.object(wx,'run',return_value={'ok':True,'verified':True,'detail':'已核验标题。'}))

    def test_literally_named_action_is_local_and_does_not_leak_to_audit(self):
        cmd='帮我点开左侧的有个软件测试群'
        r=self.ag.run(cmd)
        self.assertTrue(r['ok']);self.assertEqual(r['route'],'fast');self.assertEqual(r['say'],'已核验标题。')
        self.assertEqual(self.open.call_args.args[:2],('软件测试群','pin'))
        self.assertNotIn('软件测试群',Path(self.ag.paths['audit']).read_text('utf8'))
        self.assertFalse(self.legacy.mock_calls);self.ag.capture_screen.assert_not_called()

    def test_no_live_probing_for_explicit_dry_run_or_invalid_plan(self):
        r=self.ag.run('打开微信群聊「软件测试群」',dry_run=True)
        self.assertEqual(r['actions'],[{'action':'wechat_session','name':'软件测试群'}])
        self.assertTrue(r['dry_run']);self.bind.assert_not_called();self.open.assert_not_called()
        with self.assertRaises(actions.ActionPlanError):
            actions.validate_action(r['actions'][0],self.cfg)

    def test_no_window_never_requests_vision_fallback(self):
        self.bind.return_value=(None,'请把微信主窗口放在前台。')
        r=self.ag.run('打开微信群聊「软件测试群」')
        self.assertFalse(r['ok']);self.assertEqual(r['error_code'],'E_WECHAT_FOREGROUND')
        self.open.assert_not_called();self.ag.capture_screen.assert_not_called()

    def test_no_unverified_success_or_physical_fallback(self):
        self.cfg['safety']['block_pointer']=True
        self.open.return_value={'ok':True,'verified':False,'detail':'未经核对'}
        r=self.ag.run('点开微信左侧的项目讨论组')
        self.assertFalse(r['ok']);self.assertFalse(self.open.call_args.kwargs['allow_visual'])
        self.assertEqual(r['executed'],0);self.assertFalse(self.legacy.mock_calls)
