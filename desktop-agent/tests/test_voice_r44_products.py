"""Synthetic commands and text only; no browser, configuration or files."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import product_rows as products


class Commands(unittest.TestCase):
    def test_explicit_current_page_and_desktop_workbook(self):
        for text in ('提取当前网页商品信息到桌面表格', '采集当前页面商品详情到桌面Excel',
                     '把这个页面的商品信息导出到桌面表格', '请帮我提取本页商品信息，保存到桌面的 Ｅｘｃｅｌ 表格！',
                     '将当前网页上的所有商品详情采集下来，整理成xlsx并保存至桌面。'):
            with self.subTest(text=text):
                self.assertEqual(products.parse_command(text), {'action': 'page_export', 'format': 'products'})

    def test_no_implicit_scope_destination_or_additional_actions(self):
        cmd = '提取当前网页商品信息到桌面表格'
        for text in (None, [], ' ' * 181 + cmd, '不要' + cmd, '如果' + cmd, '输入' + cmd,
                     cmd + '吗？', cmd + '并发送', cmd + '然后翻页', '提取当前网页商品信息',
                     '提取当前网页商品信息到Excel', '提取当前网页商品信息到桌面', '把这个页面商品信息到桌面表格',
                     '提取当前网页商品信息到桌面表格.xlsx', '提取当前网页商品信息到桌面文本',
                     '把当前页面的商品每个点进去采集商品详情到桌面Excel',
                     '提取所有页面商品信息到桌面表格', '提取当前网页及下一页商品信息到桌面表格',
                     '采集某站商品信息到桌面表格', '提取当前网页内容到桌面表格'):
            with self.subTest(text=text):
                self.assertIsNone(products.parse_command(text))


def parse(*lines):
    return products.rows(list(lines), lambda: False)


class Records(unittest.TestCase):
    def test_explicit_fields_and_empty_cells_in_source_order(self):
        self.assertEqual(products.COLUMNS, ('商品名称', '价格', '规格', '型号', '品牌', '货号'))
        self.assertEqual(parse('导航', '商品名称：水杯', '价格', '￥19.80', '规格: 500 ml', '型号', 'A-1',
                               '品牌：示例', '货号: 0012', '品名', '茶杯', '品牌', '样例', '页脚'),
                         [('水杯', '￥19.80', '500 ml', 'A-1', '示例', '0012'),
                          ('茶杯', '', '', '', '样例', '')])

    def test_multiple_labeled_fields_and_repeated_records_are_not_merged(self):
        line = '商品标题：甲杯 | 价格：12.00元 规格：2只装；品牌：甲厂'
        row = ('甲杯', '12.00元', '2只装', '', '甲厂', '')
        self.assertEqual(parse(line, line), [row, row])
        self.assertEqual(parse('商品名: 甲', '货号 A-2'), [('甲', '', '', '', '', 'A-2')])

    def test_never_bridge_unrelated_text_between_fields(self):
        for divider in ('', '广告', '其他商品', '收货人：示例', '按钮', '---'):
            self.assertEqual(parse('品名：甲', divider, '价格：3'), [])
            self.assertEqual(parse('品名：甲', '售价: 5', divider, '品牌：无关'),
                             [('甲', '5', '', '', '', '')])

    def test_incomplete_ambiguous_or_unlabeled_data(self):
        for lines in ([], ['水杯', '￥1'], ['商品名：甲'], ['品牌：甲', '价格：1'],
                      ['商品名', '价格', '测试', '2'], ['商品名：甲', '品名：乙', '价格：1'],
                      ['商品名：甲', '价格：1', '售价：2'], ['品牌：甲', '商品名：乙', '价格：1'],
                      ['品名：甲', '价格：2', '品名：乙'], ['品名：甲', '价格：2', '规格'],
                      ['商品名：甲', '价格：面议'], ['商品名称：甲', '型号：', '价格：2']):
            with self.subTest(lines=lines):
                self.assertEqual(parse(*lines), [])

    def test_private_payment_and_unrelated_values_are_never_emitted(self):
        for value in ('收货地址示例', '支 付密码', '订单号1234', '验证码123456', '收件人甲', '付款信息',
                      '123-4567-8901', '１２３４５６７８９０１２３４５６', 'test@example.invalid', '立即购买',
                      '首页', '付款', '示例\n价格：4', '示例\x00', '=1+1', '样品 备注:无关', 'www.example.invalid'):
            with self.subTest(value=value):
                self.assertEqual(parse('商品名', value, '价格: 10'), [])
                self.assertEqual(parse('商品名：甲', '规格：' + value), [])

    def test_bounded_batches_do_not_return_prefixes(self):
        for extra in ([None], ['品名：' + '长' * 97, '价格：1'], ['长' * 513], [''] * 50001,
                      ['品名：甲', '价格：1'] * 1000):
            self.assertEqual(parse('品名：乙', '价格：2', *extra), [])

    def test_cancel_and_propagate_stop_callback_errors(self):
        lines = ['商品名：甲', '价格：1', '商品名：乙', '价格：2']
        checks = iter((False, False, False, True))
        self.assertEqual(products.rows(lines, lambda: next(checks)), [])
        with self.assertRaises(StopIteration):
            products.rows(lines, lambda: next(checks))


if __name__ == '__main__':
    unittest.main()
