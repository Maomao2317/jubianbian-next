import io
import json
from pathlib import Path
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import urlopen

import server


def poi(index=1, **changes):
    return {'id': f'B{index:09}', 'name': '测试米线', 'type': '餐饮服务;快餐厅',
            'typecode': '050300', 'distance': '500', 'location': '102.73,24.98',
            'address': '测试路', 'biz_ext': {'cost': []}, **changes}


class ProviderTests(unittest.TestCase):
    def setUp(self):
        server.CACHE.clear()
        server.CENTER = None

    def test_normalization_and_radius(self):
        value = server.normalize(poi(), 5000)
        self.assertEqual(value['category'], 'noodle')
        self.assertIsNone(value['price'])
        self.assertIsNone(server.normalize(poi(distance='5001'), 5000))
        self.assertIsNone(server.normalize(poi(distance=[]), 5000))
        self.assertIsNone(server.normalize(poi(typecode='120000'), 5000))
        self.assertIsNone(server.normalize(poi(location='nan,24'), 5000))
        self.assertEqual(server.normalize(poi(distance='5000'), 5000)['distance'], 5)

    def test_no_key_and_safe_errors(self):
        with self.assertRaises(server.ServiceError) as result:
            server.amap_request('/v3/place/around', {}, {})
        self.assertEqual(result.exception.code, 'not_configured')
        with patch.object(server, 'urlopen', side_effect=RuntimeError('secret-key-in-url')):
            with self.assertRaises(server.ServiceError) as result:
                server.amap_request('/v3/place/around', {}, {'AMAP_WEB_SERVICE_KEY': 'secret-key'})
        self.assertNotIn('secret', result.exception.message)

    def test_pagination_cap_cache_and_deduplication(self):
        calls = []
        def request(path, params, config):
            calls.append(params)
            page = params['page']
            rows = [poi(page * 25 + i) for i in range(25)]
            if page == 2:
                rows[0] = poi(25)
            return {'count': '1000', 'pois': rows}
        config = {'AMAP_CENTER_LOCATION': '102.73,24.98'}
        with patch.object(server, 'settings', return_value=config), patch.object(server, 'amap_request', side_effect=request):
            data = server.restaurants(5000, 'all')
            cached = server.restaurants(5000, 'all')
        self.assertEqual(len(calls), 8)
        self.assertEqual(data['loaded'], 199)
        self.assertTrue(data['limited'])
        self.assertTrue(cached['cached'])
        self.assertTrue(all(c['radius'] == 5000 for c in calls))

    def test_partial_result_is_marked(self):
        with patch.object(server, 'settings', return_value={'AMAP_CENTER_LOCATION': '102.73,24.98'}), patch.object(server, 'amap_request', side_effect=[{'count': '90', 'pois': [poi(i) for i in range(25)]}, server.ServiceError('quota', 'busy')]):
            data = server.restaurants(3000, 'hotpot')
        self.assertTrue(data['partial'])
        self.assertEqual(data['loaded'], 25)

    def test_center_requires_matching_18th_compound(self):
        with patch.object(server, 'amap_request', return_value={'pois': [poi(name='中央公园1号院')]}):
            with self.assertRaises(server.ServiceError):
                server.center({})


class HttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.http = server.ThreadingHTTPServer(('127.0.0.1', 0), server.Handler)
        cls.thread = threading.Thread(target=cls.http.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = f'http://127.0.0.1:{cls.http.server_port}'

    @classmethod
    def tearDownClass(cls):
        cls.http.shutdown()
        cls.http.server_close()

    def test_invalid_queries_and_private_files(self):
        for path, code in [('/api/restaurants?radius=5001', 400),
                           ('/api/restaurants?key=secret', 400),
                           ('/api/restaurants?category=bad', 400),
                           ('/api/restaurants?radius=1000&radius=5000', 400),
                           ('/server.py', 404), ('/amap.env', 404), ('/../server.py', 404)]:
            with self.assertRaises(HTTPError) as result:
                urlopen(self.url + path)
            self.assertEqual(result.exception.code, code)

    def test_no_key_has_explicit_failure_and_no_false_restaurants(self):
        with patch.object(server, 'settings', return_value={}):
            with self.assertRaises(HTTPError) as result:
                urlopen(self.url + '/api/restaurants?radius=5000')
            body = json.load(result.exception)
        self.assertEqual(body['code'], 'not_configured')
        self.assertNotIn('restaurants', body)


if __name__ == '__main__':
    unittest.main()
