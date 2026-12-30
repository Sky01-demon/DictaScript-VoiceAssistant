"""Local settings and reviewed script execution for the standalone WebView.

Only methods explicitly listed by DesktopWebApi are exposed to the page.
The model catalogue and connection test are user requests, never startup work.
"""
from __future__ import annotations

import copy
import secrets
import threading
import time

import config
import model_settings
import script_recorder


def _failure(message):
    return {'ok':False, 'error':message}


class AssistantBridge:
    def _settings_locked(self):
        return bool(self._interacting() or self.state.get('voice_review') or self._checking_model)

    def _commit_trial(self, trial):
        # Keep references held by the running agent and its stop controller.
        path = config.save_config(trial,self.config_path)
        self.cfg.update(trial)
        self.config_path = str(path or self.config_path or config.config_path_for())
        self.cfg['config_path'] = self.config_path
        self._script_review = None

    def save_model_profile(self, data):
        with self.lock:
            if self._settings_locked():
                return _failure('请先结束录音、检测或当前操作。')
            try:
                trial = model_settings.prepare(self.cfg,data)
                self._commit_trial(trial)
            except (config.ConfigError,config.LocalOnlyViolation) as exc:
                return _failure(str(exc))
            except Exception:
                return _failure('无法保存模型设置，原配置未改动。请检查地址和本机配置目录。')
            self.agent._recent_context = ''
            self.state.update(status='模型设置已保存，下一条指令使用新配置。',status_kind='ok')
            return {'ok':True,'state':self.get_state()}

    def _check_model(self, data, operation):
        with self.lock:
            if self._settings_locked():
                return _failure('请先结束录音、检测或当前操作。')
            if not isinstance(data,dict) or data.get('route') not in ('local','cloud'):
                return _failure('请选择模型服务。')
            route=data['route']
            draft=dict(data)
            if operation=='models' and not str(draft.get('model') or '').strip():
                draft['model']='catalogue'
            try:
                trial=model_settings.prepare(self.cfg,draft)
            except (config.ConfigError,config.LocalOnlyViolation) as exc:
                return _failure(str(exc))
            except Exception:
                return _failure('请检查模型和服务地址。')
            self._checking_model=True
        # Do not hold the WebView mutex during slow I/O. Never echo a server
        # error body, a model-supplied answer or the draft credentials.
        try:
            if operation=='models':
                models=model_settings.list_models(trial,route)
                return {'ok':True,'models':models,'count':len(models)}
            message=model_settings.test_connection(trial,route)
            return {'ok':True,'message':message}
        except config.ConfigError as exc:
            return _failure(str(exc))
        except Exception as exc:
            status=getattr(exc,'status_code',None)
            if status in (401,403):
                return _failure('服务拒绝访问，请检查 API Key 和模型权限。')
            if status==404:
                return _failure('接口或模型不存在，请检查 URL 和模型 ID。')
            if status==429:
                return _failure('服务限流或额度不足，请稍后再试。')
            return _failure('未能读取列表，可手动填写模型 ID。' if operation=='models' else '连接测试未通过，请检查服务地址、模型 ID 和网络。')
        finally:
            with self.lock:
                self._checking_model=False

    def list_profile_models(self,data):
        return self._check_model(data,'models')

    def test_model_profile(self,data):
        return self._check_model(data,'test')

    def set_execution_style(self,style):
        if style not in ('fluid','review'):
            return _failure('未知的执行偏好。')
        with self.lock:
            if self._settings_locked():
                return _failure('请先结束当前操作。')
            trial=copy.deepcopy(self.cfg)
            trial.setdefault('safety',{})['execution_style']=style
            trial.update(confirm_vision=style=='review',auto_execute_fast=style=='fluid')
            try:
                self._commit_trial(trial)
            except Exception:
                return _failure('未能保存执行偏好，原设置保持不变。')
            self.state.update(status='已开启逐步确认。' if style=='review' else '常规操作直接执行，敏感操作仍核对。',status_kind='info')
            return {'ok':True,'state':self.get_state()}

    def script_list(self):
        import script_library
        try:
            return {'ok':True,'scripts':script_library.list_scripts(self.agent.paths)}
        except Exception:
            return _failure('无法读取本机脚本库。')

    def script_preview(self,script_id):
        import script_library
        with self.lock:
            self._script_review=None
            if self._settings_locked() or self.state.get('script_generating'):
                return _failure('请先等当前操作或脚本编译结束。')
            # A new preview starts a new consent window, not a replay. A stop
            # arriving during or after review must outlive the Play request.
            self.agent.stop.reset()
            try:
                result=script_library.preview(self.agent.paths,script_id)
            except Exception:
                return _failure('无法查看脚本，请重新选择。')
            if self.agent.stop.event.is_set():
                return _failure('预览已取消，请重新核对脚本。')
            if not result.get('ok'):
                return result
            result=dict(result)
            revision=result.pop('revision',None)
            if result.get('runnable') and revision:
                ticket=secrets.token_hex(16)
                self._script_review=(ticket,script_id,revision,time.monotonic()+300)
                result['review_id']=ticket
            return result

    def script_replay(self,script_id,params,review_id):
        import script_library
        from script_runtime import MAX_STEPS
        with self.lock:
            if (getattr(self, "_voice_queue", None) is not None
                    or getattr(self, "_voice_queue_drain_pending", False)):
                return _failure('有一条语音正在排队，请先取消排队或等它执行。')
            review=self._script_review
            if (self.agent.stop.event.is_set() or not review or not isinstance(review_id,str) or review[:2]!=(review_id,script_id)
                    or time.monotonic()>=review[3]):
                return _failure('预览已变化或过期，请重新核对脚本。')
            if (self._settings_locked() or self.state.get('continuous') or self.state.get('script_generating')
                    or script_recorder.has_session(self.agent.paths)):
                return _failure('回放前请停止录音、持续对话和脚本录制。')
            if not isinstance(params,dict) or len(params)>MAX_STEPS or any(
                    type(k) is not str or type(v) is not str or len(k)>128 or len(v)>2000 for k,v in params.items()):
                return _failure('脚本参数格式或长度不符合要求。')
            self._script_review=None
            self._last_reusable=None
            self._last_reusable_id=None
            self._run_started=time.time()
            self.agent._recent_context=''
            self._clear_caption()
            self.state.update(busy=True,phase='executing',status='正在回放本机脚本…',status_kind='executing',
                              plan=None,result=None,task=None,notice=None)
            args=dict(params)
            def work():
                try:
                    if self._closing or self.agent.stop.event.is_set():
                        result={'ok':False, 'cancelled':True, 'say':'回放已停止。'}
                    else:
                        result=script_library.replay(self.agent,script_id,args,revision=review[2])
                except Exception:
                    result=_failure('脚本未能完成，未自动重试。')
                finally:
                    args.clear()
                with self.lock:
                    stopped=bool(result.get('cancelled'))
                    ok=bool(result.get('ok')) and not stopped
                    count=int(result.get('executed') or 0)
                    msg=str(result.get('say') or result.get('error') or '脚本已停止。')
                    failed_step=result.get('failed_step')
                    if not ok and type(failed_step) is int and 0 < failed_step <= MAX_STEPS:
                        msg=f'第 {failed_step} 步：{msg}'
                    # No arguments, runtime objects or captured text enter status/audit.
                    summary={'ok':ok,'route':'fast','executed':count,'say':msg,'cancelled':stopped,
                             'unverified':bool(result.get('unverified')),
                             'error':'' if ok or stopped else msg,'error_code':'' if ok or stopped else 'E_REPLAY',
                             'run_id':'replay-'+secrets.token_hex(6)}
                    self.state.update(busy=False,phase='cancelled' if stopped else 'done' if ok else 'error',
                                      status_kind='info' if stopped else 'ok' if ok else 'error',status=msg,
                                      result=self._result_summary(summary))
                    self._reader.remember(self.state['result'])
                    self.agent._audit({'phase':'script_replay','route':'fast','executed':count,'ok':ok,
                                       'cancelled':stopped,'model_called':False})
            self.worker=threading.Thread(target=work,name='dictascript-replay',daemon=True)
            self.worker.start()
            return {'ok':True}
