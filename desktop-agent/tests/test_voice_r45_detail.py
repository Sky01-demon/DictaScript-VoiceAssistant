"""Synthetic in-memory HTML only. No application, network or fixtures."""
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import product_detail as detail


CONTEXT = 'https://schema.org'
STATIC = '<p>商品名称：白杯</p><p>价格：￥19.90</p>'
ROW = ('白杯', '￥19.90', '', '', '', '')
ITEM = {'@type': 'Product', 'name': '蓝杯', 'sku': 'A-01'}


def script(obj):
    return '<script type="application/ld+json">' + json.dumps(obj) + '</script>'


def product(**fields):
    return script({'@context': CONTEXT, **ITEM, **fields})


class Structured(unittest.TestCase):
    def test_strict_columns_precedence_and_preserved_precision(self):
        html = product(brand={'@type': 'Brand', 'name': '甲厂'}, model='M-1', size='500 ml',
                       offers={'@type': 'Offer', 'price': '18.90', 'priceCurrency': 'CNY',
                               'seller': {'name': '无关'}}, review={'author': {'name': '无关'}})
        self.assertEqual(detail.extract('<html><head>' + html + '</head>' + STATIC + '</html>'),
                         ('蓝杯', 'CNY 18.90', '500 ml', 'M-1', '甲厂', 'A-01'))

    def test_graph_offer_array_and_no_invented_fields(self):
        item = {'@type': 'Product', 'name': '杯子', 'brand': '乙厂',
                'offers': [{'@type': 'Offer', 'price': 12.5, 'priceCurrency': 'USD'}]}
        html = script({'@context': CONTEXT, '@graph': [{'@type': 'WebPage'}, item]})
        self.assertEqual(detail.extract(html), ('杯子', 'USD 12.5', '', '', '乙厂', ''))
        self.assertEqual(detail.extract(product()), ('蓝杯', '', '', '', '', 'A-01'))

    def test_fail_closed_on_ambiguity_or_nested_product(self):
        for html in (script(ITEM), script([ITEM]), product() * 2,
                     script({'@context': CONTEXT, '@graph': [ITEM, ITEM]}),
                     script({'@context': CONTEXT, '@type': 'Review', 'itemReviewed': ITEM}),
                     product(**{'@context': 'https://schema.org.invalid'}),
                     product(brand={'@type': 'Person', 'name': '甲'}),
                     product(offers=[{'@type': 'Offer', 'price': '1'}] * 2),
                     product(offers={'@type': 'AggregateOffer', 'lowPrice': 1}),
                     product(offers={'@type': 'Offer', 'price': '1e5'}),
                     product(offers={'@type': 'Offer', 'price': 4, 'priceCurrency': '=X'}),
                     product().replace('"Product"', '"Product", "@type":"Product"'),
                     product().replace('"Product"', 'NaN'), product(sku='')):
            with self.subTest(html=html):
                self.assertIsNone(detail.extract(html + STATIC))

    def test_untrusted_values_cannot_add_labels_or_formulas(self):
        for value in ('=1+1', '+123', '-1', '@x', '付款密码', '123-4567-8901', '用户订单',
                      'https://example.invalid', '甲；价格：2', '甲\n品牌：乙', '张三@example.invalid'):
            self.assertIsNone(detail.extract(product(name=value)))
            self.assertIsNone(detail.extract(product(sku=value)))

    def test_hidden_jsonld_and_conflicting_prices(self):
        self.assertIsNone(detail.extract(product().replace('<script ', '<script hidden ')))
        self.assertIsNone(detail.extract('<section class="review">' + product() + '</section>'))
        self.assertIsNone(detail.extract('<h2>猜你喜欢</h2>' + product()))
        self.assertIsNone(detail.extract(product(offers={'@type': 'Offer', 'price': 1, 'highPrice': 5})))


class Static(unittest.TestCase):
    def test_visible_explicit_labels_only(self):
        self.assertEqual(detail.extract(STATIC), ROW)
        self.assertEqual(detail.extract(script({'@context': CONTEXT, '@type': 'WebSite'}) + STATIC), ROW)
        self.assertEqual(detail.extract('<dl><dt>品名</dt><dd>甲</dd><dt>型号</dt><dd>A-9</dd></dl>'),
                         ('甲', '', '', 'A-9', '', ''))
        for html in ('<h1>茶杯</h1>￥2', STATIC * 2, '<div>品名：杯</div>',
                     '<p>品名：杯</p><form>私密</form>价格：3', '品名：杯<br>价格：=2'):
            self.assertIsNone(detail.extract(html))

    def test_ignore_private_and_nonvisible_subtrees(self):
        for tag in ('form', 'script', 'style', 'noscript', 'template', 'textarea', 'button',
                    'nav', 'aside', 'iframe', 'div hidden', 'div aria-hidden="true"',
                    'div style="display: none"', 'section class="recommendations"',
                    'div id="user-panel"', 'ul class="reviews"', 'section class="seller"'):
            with self.subTest(tag=tag):
                hidden = f'<{tag}>{STATIC}</{tag.split()[0]}>'
                self.assertIsNone(detail.extract(hidden))
                self.assertEqual(detail.extract(hidden + STATIC), ROW)

    def test_gate_detection_precedes_product(self):
        for gate in ('<title>请登录</title>', '<h1>Access Denied</h1>', '<form><input type=password></form>', '登录',
                     '请先登录后再访问', '<div id="captcha"></div>', '请完成安全验证', 'Too many requests'):
            self.assertTrue(detail.restricted(gate))
            self.assertIsNone(detail.extract(product() + gate))
        self.assertFalse(detail.restricted('<nav><a>登录</a></nav>' + STATIC))

    def test_sections_without_css_markers_and_hidden_stylesheet(self):
        for heading in ('相关推荐', '猜你喜欢', '用户评价', '买家秀', '个人信息', 'Related Products'):
            section = '<h2>' + heading + '</h2>' + STATIC
            self.assertIsNone(detail.extract(section))
            self.assertEqual(detail.extract(STATIC + section), ROW)
        self.assertIsNone(detail.extract('<style>p { display: none; }</style>' + STATIC))
        self.assertIsNone(detail.extract('<head><title>' + STATIC + '</title></head>'))

    def test_resource_limits_and_malformed_data(self):
        for html in (None, 1, '', '\0', STATIC + ' ' * 1048576, '<div>' * 80 + STATIC,
                     '<b></b>' * 20000 + STATIC, '<p title="' + 'x' * 9000 + STATIC,
                     product(extra=[[[[]]]]).replace('[[[[]]]]', '[' * 1000 + ']' * 1000),
                     product(extra='x' * 140000), '<script type="application/ld+json">{</script>' + STATIC):
            self.assertIsNone(detail.extract(html))
        with patch.object(detail, 'monotonic', side_effect=[0, 1]):
            self.assertIsNone(detail.extract(STATIC))


if __name__ == '__main__':
    unittest.main()
