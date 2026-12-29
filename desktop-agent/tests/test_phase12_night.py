"""Phase 12 night fixes: real files and event behaviour, no simulated desktop UI."""
import csv
import functools
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT.parent / 'src-python')]

import actions
import agent
import agent_planner
import app_launch
import config
import model_client
import task_context
import tool_registry
import tools_data
import wechat_command


class TableFixes(unittest.TestCase):
    def setUp(self):
        self.reg = tool_registry.ToolRegistry()
        self.reg.register_many(tools_data.get_tool_specs())
        self.ctx = task_context.TaskContext()
        self.tctx = tool_registry.ToolContext(task_ctx=self.ctx)
        self.tmp = self.enterContext(tempfile.TemporaryDirectory(prefix='ds-p12-'))

    def tearDown(self):
        self.reg.shutdown()

    def _csv(self, rows):
        p = Path(self.tmp) / 'input.csv'
        with p.open('w', encoding='utf-8-sig', newline='') as f:
            csv.writer(f).writerows(rows)
        return str(p)

    def test_operations_resolve_whole_request_and_refuse_unknown_column(self):
        cols = ['序号', '名称', '金额']
        ops = agent_planner._table_operations(
            '读取 D:\\data\\input.csv，筛选金额大于100，按金额降序排序，求金额平均值，导出到 D:\\data\\out.csv', cols)
        self.assertEqual([op[0] for op in ops], ['data_filter', 'data_sort', 'data_aggregate'])
        self.assertEqual(ops[0][1]['conditions'], [{'column': '金额', 'op': 'gt', 'value': 100}])
        self.assertEqual(ops[1][1]['keys'], [{'column': '金额', 'descending': True}])
        self.assertEqual(ops[2][1]['metrics'][0]['op'], 'avg')
        self.assertEqual(ops[2][1]['metrics'][0]['column'], '金额')
        with self.assertRaises(ValueError):
            agent_planner._table_operations('按价格降序排序', cols)
        with self.assertRaises(ValueError):
            agent_planner._table_operations('筛选不存在的列>40', cols)

    def test_descending_sort_matches_reference_comparator_with_mixed_values(self):
        cols = ['k', 'v']
        rows = [['b', 2], ['a', None], ['c', 1], [1, 'z'], ['a', 1], [None, 5], ['a', 2]]
        path = self._csv([cols] + rows)
        loaded = self.reg.execute('data_from_csv', {'path': path}, self.tctx)
        self.assertTrue(loaded['verified'])
        expected = sorted([list(r) for r in loaded['data']['rows']], key=functools.cmp_to_key(
            tools_data._cmp_rows([{'_idx': 0, 'descending': True}, {'_idx': 1, 'descending': False}])))
        result = self.reg.execute('data_sort', {'keys': [{'column': 'k', 'descending': True},
                                                         {'column': 'v', 'descending': False}]}, self.tctx)
        self.assertTrue(result['verified'], result)
        self.assertEqual(result['data']['rows'], expected)

    def test_aggregate_verification_uses_each_invocations_input(self):
        a = self.reg.execute('data_aggregate', {'metrics': [{'op': 'sum', 'column': '金额'}], 'input': {
            'columns': ['金额'], 'rows': [[1], [2]]}}, tool_registry.ToolContext())
        b = self.reg.execute('data_aggregate', {'metrics': [{'op': 'sum', 'column': '金额'}], 'input': {
            'columns': ['金额'], 'rows': [[10], [20], [30]]}}, tool_registry.ToolContext())
        self.assertTrue(a['verified'] and b['verified'])
        self.assertEqual(a['data']['rows'], [[3]])
        self.assertEqual(b['data']['rows'], [[60]])
        self.assertNotIn('_aggregate_source', b)

    def test_csv_over_limit_is_refused_without_partial_table(self):
        p = Path(self.tmp) / 'too_big.csv'
        p.write_text('name,value\n' + 'foo,2\n' * 50001, encoding='utf-8')
        env = self.reg.execute('data_from_csv', {'path': str(p)}, self.tctx)
        self.assertFalse(env['ok'])
        self.assertEqual(env['error_code'], 'E_CSV_LIMIT')
        self.assertIsNone(self.ctx.get_slot('last_table'))

    def test_csv_write_verification_detects_later_tampering(self):
        out = str(Path(self.tmp) / 'out.csv')
        args = {'path': out, 'input': {'columns': ['金额'], 'rows': [[1], [2]]}}
        env = self.reg.execute('data_to_csv', args, tool_registry.ToolContext())
        self.assertTrue(env['verified'])
        Path(out).write_text('金额\r\n9\r\n2\r\n', encoding='utf-8-sig')
        check = tools_data._verify_to_csv(args, env, tool_registry.ToolContext())
        self.assertFalse(check['verified'])

    def test_json_array_fast_path_still_rejects_non_array_rows(self):
        schema = {'type': 'array', 'items': {'type': 'array'}}
        tool_registry.validate_json([[1], ['x']], schema)
        with self.assertRaises(tool_registry.SchemaError):
            tool_registry.validate_json([[1], 'not-a-list'], schema)

    def test_extract_paths_preserves_order_and_spaces(self):
        got = agent_planner.extract_paths('读取 D:\\x\\in.csv，导出到 “D:\\x\\out file.csv”')
        self.assertEqual(got, ['D:\\x\\in.csv', 'D:\\x\\out file.csv'])


class ControlFixes(unittest.TestCase):
    def test_wechat_front_and_find_group_phrases(self):
        for text, activate_only in [('打开微信，把应用调到前台', False), ('把微信调到前台', True),
                                    ('微信切到前台', True), ('打开微信', False)]:
            with self.subTest(text=text):
                self.assertEqual(app_launch.parse_command(text),
                                 {'action': 'app_launch', 'app': 'wechat', 'activate_only': activate_only})
                self.assertIsNone(wechat_command.parse_active_session(text))
        for text, explicit in [('打开微信里的示例-工作群', True), ('找到示例-工作群聊天群', False),
                               ('在微信找到群聊「示例-工作群」', True)]:
            s = wechat_command.parse_active_session(text)
            self.assertEqual(s, {'action': 'wechat_session', 'name': '示例-工作群'})
            self.assertIs(wechat_command.names_wechat(text, s), explicit)
        for text in ('打开微信然后把记事本切到前台', '找到项目群聊并发送消息'):
            self.assertIsNone(app_launch.parse_command(text))

    def test_implicit_session_request_does_not_activate_background_wechat(self):
        cfg = config.default_config()
        control = SimpleNamespace(wechat_target=None, wechat_reason='', wechat_visual=False)
        with patch.object(agent.wechat_session, 'bind_target', return_value=('pin', '')) as bind:
            r = agent._wechat_plan('点击项目', {'action': 'wechat_session', 'name': '项目'}, None, {}, cfg, control, False)
            self.assertEqual(r['actions'], [{'action': 'wechat_session', 'name': '项目'}])
            bind.assert_called_once_with(activate=False)
            bind.reset_mock()
            agent._wechat_plan('打开微信里的项目讨论组', {'action': 'wechat_session', 'name': '项目讨论组'},
                               None, {}, cfg, control, False)
            bind.assert_called_once_with(activate=True)

    def test_stop_event_wakes_wait_and_never_leaks_into_next_run(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = config.default_config()
            cfg.update(data_dir=td, double_esc=False, stop_hotkey='disabled')
            ag = agent.DesktopAgent(cfg)
            first = ag._begin_run()
            second = ag._begin_run()
            self.assertTrue(first['cancel'].is_set())
            self.assertIs(ag._active_run, second)
            result = []
            worker = threading.Thread(target=lambda: result.append(
                actions._sleep_stop(4000, SimpleNamespace(should_stop=ag.stop.should_stop, event=ag.stop.event))))
            worker.start()
            time.sleep(0.05)
            start = time.perf_counter()
            ag.stop.request_stop('test_stop')
            worker.join(1.5)
            self.assertFalse(worker.is_alive())
            self.assertEqual(result, [False])
            self.assertLess(time.perf_counter() - start, 1.0)
            self.assertTrue(second['cancel'].is_set())

    def test_asr_elapsed_includes_model_load(self):
        with tempfile.TemporaryDirectory() as td:
            wav = Path(td) / 't.wav'
            wav.write_bytes(b'RIFF')

            def slow(_path, cfg=None):
                time.sleep(0.04)
                return {'text': '测试', 'route': 'sensevoice', 'elapsed_ms': 1}

            cfg = {'voice': {'enabled': True, 'route': 'sensevoice'}}
            with patch('sensevoice_asr.transcribe_wav_sensevoice', side_effect=slow):
                r = model_client.transcribe_wav(cfg, wav)
            self.assertEqual(r['text'], '测试')
            self.assertGreaterEqual(r['elapsed_ms'], 35)


if __name__ == '__main__':
    unittest.main()
