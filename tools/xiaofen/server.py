"""Small same-origin Amap proxy. Credentials never enter HTML or API responses."""
from collections import OrderedDict
import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import re
import threading
import time
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parent
CONFIG = Path(os.environ.get('AMAP_CONFIG_FILE', '/run/xiaofen/amap.env'))
CATEGORIES = {'all': '', 'snack': '小吃', 'noodle': '米线',
              'hotpot': '火锅', 'bbq': '烧烤', 'other': '中餐厅'}
LOCK = threading.Lock()
CACHE = OrderedDict()
CENTER = None
LAST_CALL = 0.0
CALL_DAY, CALL_COUNT = '', 0


class ServiceError(Exception):
    def __init__(self, code, message, status=503):
        self.code, self.message, self.status = code, message, status


def settings():
    config = {}
    if CONFIG.is_file():
        for line in CONFIG.read_text().splitlines():
            if '=' in line and not line.lstrip().startswith('#'):
                key, value = line.split('=', 1)
                config[key.strip()] = value.strip().strip('\"\'')
    for key in ('AMAP_WEB_SERVICE_KEY', 'AMAP_CENTER_LOCATION', 'AMAP_DAILY_LIMIT'):
        if os.environ.get(key):
            config[key] = os.environ[key]
    return config


def amap_request(path, parameters, config):
    global LAST_CALL, CALL_DAY, CALL_COUNT
    key = config.get('AMAP_WEB_SERVICE_KEY', '')
    if not key:
        raise ServiceError('not_configured', '附近新店正在准备中，先从已收录的小店里挑一家。')
    today = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).date().isoformat()
    if CALL_DAY != today:
        CALL_DAY, CALL_COUNT = today, 0
    limit = min(max(int(config.get('AMAP_DAILY_LIMIT', '120')), 1), 1000)
    if CALL_COUNT >= limit:
        raise ServiceError('daily_limit', '今天的地图查询次数已用完，稍后再试。', 429)
    time.sleep(max(0, 0.36 - (time.monotonic() - LAST_CALL)))
    CALL_COUNT += 1
    LAST_CALL = time.monotonic()
    query = urlencode({**parameters, 'key': key, 'output': 'JSON'})
    try:
        with urlopen('https://restapi.amap.com' + path + '?' + query, timeout=8) as response:
            data = json.loads(response.read(3_000_000))
    except Exception:
        # Never expose exception URLs: they contain the API key.
        raise ServiceError('upstream_unavailable', '暂时连不上高德，请稍后重试。') from None
    if data.get('status') != '1':
        code = str(data.get('infocode', ''))
        if code in ('10003', '10004', '10010', '10019', '10020', '10021', '10044', '10045'):
            raise ServiceError('quota_or_rate_limit', '地图查询繁忙或额度暂时用完，请稍后再试。', 429)
        raise ServiceError('amap_rejected', '高德服务暂不可用，请稍后重试。')
    return data


def location(value):
    if not isinstance(value, str) or not re.fullmatch(r'\d{1,3}(?:\.\d{1,6})?,\d{1,2}(?:\.\d{1,6})?', value):
        return None
    lon, lat = map(float, value.split(','))
    return value if 73 < lon < 136 and 18 < lat < 54 else None


def center(config):
    global CENTER
    configured = location(config.get('AMAP_CENTER_LOCATION', ''))
    if configured:
        return configured
    if CENTER:
        return CENTER
    data = amap_request('/v3/place/text', {
        'keywords': '中交金地中央公园18号院', 'city': '昆明', 'citylimit': 'true',
        'offset': 25, 'page': 1, 'extensions': 'base',
    }, config)
    for poi in data.get('pois', []):
        name = text(poi.get('name'))
        if ('中央公园' in name or '中交尚城' in name) and re.search('18|十八', name):
            coordinates = location(poi.get('location'))
            if coordinates:
                CENTER = coordinates
                return CENTER
    raise ServiceError('center_unconfirmed', '中心位置还在核对中，暂时保留已收录的小店。')


def text(value):
    return value if isinstance(value, str) else ''


def number(value):
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (ValueError, TypeError):
        return None


def category(poi):
    name = text(poi.get('name')) + ' ' + text(poi.get('type'))
    if '火锅' in name:
        return 'hotpot'
    if re.search('烧烤|烤串|烤肉|小串', name):
        return 'bbq'
    if re.search('米线|面馆|面食|粉面|面条|螺蛳粉|拉面|过桥|酸辣粉|饵丝', name):
        return 'noodle'
    if re.search('小吃|饺子|馄饨|包子|烧饵块|煎饼|炸鸡|汉堡|快餐', name):
        return 'snack'
    return 'other'


def normalize(poi, radius):
    poi_id, name = text(poi.get('id')), text(poi.get('name'))
    distance = number(poi.get('distance'))
    coordinates = location(poi.get('location'))
    if not re.fullmatch(r'[A-Za-z0-9]{5,40}', poi_id) or not name or distance is None or not 0 <= distance <= radius or not coordinates:
        return None
    if not text(poi.get('typecode')).startswith('05'):
        return None
    biz = poi.get('biz_ext') if isinstance(poi.get('biz_ext'), dict) else {}
    price = number(biz.get('cost'))
    return {'id': 'amap-' + poi_id, 'name': name[:120], 'category': category(poi),
            'distance': distance / 1000, 'price': price if price and 0 < price <= 9999 else None,
            'address': (text(poi.get('adname')) + text(poi.get('address')))[:240],
            'location': coordinates, 'source': '高德地图',
            'date': datetime.date.today().isoformat()}


def restaurants(radius, selected):
    config = settings()
    cache_key = (radius, selected)
    # Serialize misses to avoid a burst of identical upstream queries.
    with LOCK:
        cached = CACHE.get(cache_key)
        if cached and time.monotonic() - cached[0] < 1800:
            CACHE.move_to_end(cache_key)
            return {**cached[1], 'cached': True}
        coordinates = center(config)
        rows, seen, total, partial = [], set(), 0, False
        for page in range(1, 9):
            params = {'location': coordinates, 'types': '050000', 'radius': radius,
                      'sortrule': 'weight', 'offset': 25, 'page': page, 'extensions': 'all'}
            if CATEGORIES[selected]:
                params['keywords'] = CATEGORIES[selected]
            try:
                data = amap_request('/v3/place/around', params, config)
            except ServiceError:
                if not rows:
                    raise
                partial = True
                break
            total = max(total, int(data.get('count', 0)))
            raw = data.get('pois') or []
            for poi in raw:
                item = normalize(poi, radius)
                if item and item['id'] not in seen:
                    seen.add(item['id'])
                    rows.append(item)
            if len(raw) < 25 or page * 25 >= min(total, 200):
                break
        payload = {'restaurants': rows, 'source': '高德地图', 'radius': radius,
                   'center': coordinates, 'reportedTotal': total, 'loaded': len(rows),
                   'limited': total > len(rows), 'partial': partial,
                   'fetchedAt': datetime.datetime.now(datetime.timezone.utc).isoformat(), 'cached': False}
        CACHE[cache_key] = (time.monotonic(), payload)
        while len(CACHE) > 24:
            CACHE.popitem(last=False)
        return payload


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # No query strings or credentials in access logs.

    def reply(self, code, payload, content_type='application/json; charset=utf-8'):
        body = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store' if content_type.startswith('application/json') else 'no-cache')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'strict-origin-when-cross-origin')
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == '/api/health':
            return self.reply(200, {'ok': True, 'amapConfigured': bool(settings().get('AMAP_WEB_SERVICE_KEY'))})
        if url.path == '/api/restaurants':
            try:
                args = parse_qs(url.query, keep_blank_values=True)
                if set(args) - {'radius', 'category'} or any(len(v) != 1 for v in args.values()):
                    raise ValueError()
                radius = int(args.get('radius', ['3000'])[0])
                selected = args.get('category', ['all'])[0]
                if radius not in (1000, 2000, 3000, 5000) or selected not in CATEGORIES:
                    raise ValueError()
                return self.reply(200, restaurants(radius, selected))
            except ValueError:
                return self.reply(400, {'code': 'invalid_query', 'message': '请选择有效的距离和风味。'})
            except ServiceError as error:
                return self.reply(error.status, {'code': error.code, 'message': error.message})
            except Exception:
                return self.reply(503, {'code': 'unavailable', 'message': '附近新店暂时未能加载，请稍后重试。'})
        if url.path in ('/', '/index.html'):
            return self.reply(200, (ROOT / 'index.html').read_bytes(), 'text/html; charset=utf-8')
        if url.path == '/REVISION' and (ROOT / 'REVISION').is_file():
            return self.reply(200, (ROOT / 'REVISION').read_bytes(), 'text/plain; charset=utf-8')
        return self.reply(404, {'message': '页面不存在'})


if __name__ == '__main__':
    ThreadingHTTPServer(('0.0.0.0', int(os.environ.get('PORT', '8080'))), Handler).serve_forever()
