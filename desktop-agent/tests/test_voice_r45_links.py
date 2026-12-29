"""Synthetic strings only: URL policy performs no DNS, HTTP, or OS queries."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from product_links import normalize


class Links(unittest.TestCase):
    def test_allow_only_catalogue_and_product_pairs(self):
        for origin, url, expected in (
            ('search.jd.com','item.jd.com/123.html?utm_source=discard#x','item.jd.com/123.html'),
            ('www.taobao.com','item.taobao.com/item.htm?spm=hidden&id=42&skuId=103','item.taobao.com/item.htm?id=42'),
            ('s.taobao.com','detail.tmall.com/item.htm?id=21#details','detail.tmall.com/item.htm?id=21'),
            ('s.1688.com','detail.1688.com/offer/32.html','detail.1688.com/offer/32.html'),
            ('mobile.yangkeduo.com','mobile.yangkeduo.com/goods.html?goods_id=8','mobile.yangkeduo.com/goods.html?goods_id=8'),
            ('shop.example.com','SHOP.example.com:443/products/tea-cup?ref=ignored','shop.example.com/products/tea-cup'),
            ('shop.example.com','shop.example.com/product/B_2.html','shop.example.com/product/B_2.html')):
            source='https://'+origin+'/search?q=not-forwarded'
            clean=normalize(source,'https://'+url)
            self.assertEqual(clean,'https://'+expected)
            self.assertEqual(normalize(clean,clean),clean)

    def test_no_origin_confusion_and_no_opaque_values_or_side_effect_paths(self):
        source='https://shop.example.com/catalog'
        for url in ('http://shop.example.com/products/tea','//shop.example.com/products/tea',
                    'https://shop.example.com.attacker.com/products/tea','https://other.example.com/products/tea',
                    'https://user@shop.example.com/products/tea','https://shop.example.com:8443/products/tea',
                    'https://item.jd.com/123.html','https://SHOP.example.com\\@another.com/products/x',None,[],1):
            self.assertIsNone(normalize(source,url))
        for path in ('products/../account','products/%2Fpay','products/remove','products/delete-item',
                     'products/add-to-cart','products/tea?token=hidden','products/tea?next=https://example.com',
                     'products/tea?buy=1','products/tea\n','cart/checkout','products/'+'a'*40,'orders/42'):
            self.assertIsNone(normalize(source,'https://shop.example.com/'+path),path)
        for host in ('localhost','127.0.0.1','[::1]','a.home.arpa','host.local','host.internal','xn--test.example.com'):
            self.assertIsNone(normalize('https://'+host,'https://'+host+'/product/12'))

    def test_ambiguous_or_conflicting_identity_is_never_a_link(self):
        prefix='https://item.taobao.com/item.htm?'
        for query in ('','id=1&id=2','id=02','ID=1','id=5;buy=1','id=5&login=true','id=1&password=1','id=abc'):
            self.assertIsNone(normalize('https://s.taobao.com',prefix+query),query)
        self.assertIsNone(normalize('https://s.taobao.com.example.com',prefix+'id=33'))
        self.assertIsNone(normalize('http://s.taobao.com',prefix+'id=33'))
