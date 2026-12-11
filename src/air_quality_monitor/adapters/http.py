"""Local HTTP request parsing, validation and response serialization."""

import gzip
import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler
from typing import Any
from urllib.parse import parse_qs, urlsplit

from ..domain.geo import DEFAULT_CENTER
from ..settings import HOST, MAX_BYTES
from .web_assets import DEV_CHILD, DEV_VERSION, HISTORY_CACHE_WORKER, page_html

JsonObject = dict[str, Any]


@dataclass(frozen=True)
class HttpOperations:
    """Application operations required by the public HTTP routes."""

    backtest_status: Callable[[str], JsonObject]
    rc11_status: Callable[[], JsonObject]
    regional_status: Callable[[], JsonObject]
    weather_live_status: Callable[[], JsonObject]
    registry_reliability: Callable[[str], JsonObject]
    registry_summary: Callable[[], JsonObject]
    model_run: Callable[[str], JsonObject]
    local_forecast: Callable[[int, str, float, int, int, str], JsonObject]
    wind_snapshot: Callable[[int], JsonObject]
    history_city_landmarks: Callable[[], JsonObject]
    history_raw_cache_hour: Callable[[int], JsonObject]
    history_cache_hour: Callable[[int, str, float], JsonObject]
    history_status: Callable[[int, int | None, int | None], JsonObject]
    history_trend: Callable[[int, int, float, float, float, str], JsonObject]
    history_search: Callable[[int, str, float, bool], JsonObject]
    get_status: Callable[[], JsonObject]
    search_observations: Callable[[str, float, bool], JsonObject]
    deployed_forecast: Callable[[int, str, float, int, str], JsonObject]
    registry_change: Callable[[JsonObject], JsonObject]
    registry_score: Callable[[JsonObject], JsonObject]
    start_backtest: Callable[[JsonObject], JsonObject]
    cancel_backtest: Callable[[str], JsonObject]
    ensure_range: Callable[[int], JsonObject]
    load: Callable[[object, str], JsonObject]
    fetch_official: Callable[[], JsonObject]
    wind_timeline: Callable[[int, int], JsonObject] | None = None


def bind_handler(operations: HttpOperations) -> type[BaseHTTPRequestHandler]:
    class BoundHandler(Handler):
        pass

    BoundHandler.operations = operations
    return BoundHandler


class Handler(BaseHTTPRequestHandler):
    operations: HttpOperations

    def log_request(self, code='-', size='-'):
        if self.path == '/api/dev-version' and DEV_CHILD and code == 200:
            return
        super().log_request(code, size)

    def reply(self, status, content, kind, encoding=None):
        self.send_response(status)
        self.send_header('Content-Type', kind)
        self.send_header('Content-Length', str(len(content)))
        if encoding:self.send_header('Content-Encoding',encoding)
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.end_headers()
        try: self.wfile.write(content)
        except (BrokenPipeError,ConnectionResetError): pass  # superseded browser request

    def reply_json(self, status, data):
        self.reply(status, json.dumps(data, ensure_ascii=False, allow_nan=False).encode('utf-8'), 'application/json; charset=utf-8')

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == '/':
            self.reply(200, page_html().encode('utf-8'), 'text/html; charset=utf-8')
        elif url.path == '/api/dev-version' and DEV_CHILD:
            self.reply_json(200, {'version': DEV_VERSION})
        elif url.path == '/api/backtest/status':
            try:
                self.reply_json(200,self.operations.backtest_status(parse_qs(url.query)['id'][0]))
            except (KeyError,ValueError) as exc:
                self.reply_json(400,{'error':str(exc)})
        elif url.path == '/api/automation/status':
            try:self.reply_json(200,self.operations.rc11_status())
            except (ValueError,sqlite3.Error,OSError) as exc:self.reply_json(400,{'error':str(exc)})
        elif url.path == '/api/regional/status':
            try:self.reply_json(200,self.operations.regional_status())
            except (ValueError,sqlite3.Error,OSError) as exc:self.reply_json(400,{'error':str(exc)})
        elif url.path in ('/api/weather/live/status','/api/models/reliability'):
            try:
                self.reply_json(200,self.operations.weather_live_status() if url.path=='/api/weather/live/status' else self.operations.registry_reliability(parse_qs(url.query)['id'][0]))
            except (ValueError,KeyError,TypeError,sqlite3.Error,OSError,EOFError) as exc:self.reply_json(400,{'error':str(exc)})
        elif url.path in ('/api/models','/api/models/run'):
            try:
                if url.path=='/api/models':self.reply_json(200,self.operations.registry_summary())
                else:
                    self.reply_json(200,self.operations.model_run(parse_qs(url.query)['id'][0]))
            except (ValueError,KeyError,sqlite3.Error,OSError,EOFError) as exc:self.reply_json(400,{'error':str(exc)})
        elif url.path == '/api/forecast':
            try:
                q=parse_qs(url.query)
                self.reply_json(200,self.operations.local_forecast(int(q['slot'][0]),q.get('center',[DEFAULT_CENTER])[0],float(q.get('radius',['10'])[0]),int(q['minutes'][0]),int(q['diffusivity'][0]),q.get('assumption',[''])[0]))
            except (KeyError,ValueError,sqlite3.Error) as exc:
                self.reply_json(400,{'error':str(exc)})
        elif url.path == '/api/wind/snapshot':
            try:
                q=parse_qs(url.query)
                self.reply_json(200,self.operations.wind_snapshot(int(q['slot'][0])))
            except (KeyError,ValueError,sqlite3.Error) as exc:
                self.reply_json(400,{'error':str(exc)})
        elif url.path == '/api/wind/timeline' and self.operations.wind_timeline is not None:
            try:
                q = parse_qs(url.query)
                data = self.operations.wind_timeline(int(q['start'][0]), int(q['end'][0]))
                raw = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode('utf-8')
                if 'gzip' in self.headers.get('Accept-Encoding', ''):
                    self.reply(200, gzip.compress(raw, compresslevel=1), 'application/json; charset=utf-8', 'gzip')
                else:
                    self.reply(200, raw, 'application/json; charset=utf-8')
            except (KeyError, ValueError, sqlite3.Error) as exc:
                self.reply_json(400, {'error': str(exc)})
        elif url.path == '/assets/history-cache-worker.js':
            self.reply(200,HISTORY_CACHE_WORKER.encode('utf-8'),'text/javascript; charset=utf-8')
        elif url.path == '/api/history/city-landmarks':
            self.reply_json(200,self.operations.history_city_landmarks())
        elif url.path == '/api/history/raw-cache-hour':
            try:
                q=parse_qs(url.query)
                d=self.operations.history_raw_cache_hour(int(q['hour'][0]))
                raw=json.dumps(d,ensure_ascii=False,allow_nan=False,separators=(',',':')).encode('utf-8')
                if 'gzip' in self.headers.get('Accept-Encoding',''):
                    self.reply(200,gzip.compress(raw,compresslevel=1),'application/json; charset=utf-8','gzip')
                else:self.reply(200,raw,'application/json; charset=utf-8')
            except (KeyError,ValueError,sqlite3.Error) as exc:
                self.reply_json(400,{'error':str(exc)})
        elif url.path == '/api/history/cache-hour':
            try:
                q=parse_qs(url.query)
                d=self.operations.history_cache_hour(int(q['hour'][0]),q.get('center',[DEFAULT_CENTER])[0],float(q.get('radius',['10'])[0]))
                raw=json.dumps(d,ensure_ascii=False,allow_nan=False,separators=(',',':')).encode('utf-8')
                if 'gzip' in self.headers.get('Accept-Encoding',''):
                    self.reply(200,gzip.compress(raw,compresslevel=1),'application/json; charset=utf-8','gzip')
                else:self.reply(200,raw,'application/json; charset=utf-8')
            except (KeyError,ValueError,sqlite3.Error) as exc:
                self.reply_json(400,{'error':str(exc)})
        elif url.path == '/api/history/status':
            try:
                q=parse_qs(url.query)
                self.reply_json(200, self.operations.history_status(int(q.get('hours',['24'])[0]),int(q['selected'][0]) if 'selected' in q else None,int(q['cache_end'][0]) if 'cache_end' in q else None))
            except (ValueError, sqlite3.Error) as exc:
                self.reply_json(400, {'error':str(exc)})
        elif url.path == '/api/history/trend':
            try:
                q=parse_qs(url.query)
                self.reply_json(200,self.operations.history_trend(int(q['start'][0]),int(q['end'][0]),float(q['lat'][0]),float(q['lon'][0]),float(q['radius'][0]),q['hardware'][0]))
            except (KeyError,ValueError,sqlite3.Error) as exc:
                self.reply_json(400,{'error':str(exc)})
        elif url.path == '/api/history/search':
            try:
                q=parse_qs(url.query)
                self.reply_json(200,self.operations.history_search(int(q['slot'][0]),q.get('center',[DEFAULT_CENTER])[0],float(q.get('radius',['10'])[0]),q.get('map_all',['0'])[0]=='1'))
            except (KeyError,ValueError,sqlite3.Error) as exc:
                self.reply_json(400,{'error':str(exc)})
        elif url.path == '/api/status':
            self.reply_json(200, self.operations.get_status())
        elif url.path == '/favicon.ico':
            self.reply(204, b'', 'image/x-icon')
        elif url.path == '/api/search':
            try:
                params = parse_qs(url.query)
                center = params.get('center', [DEFAULT_CENTER])[0].strip()
                radius = float(params.get('radius', ['10'])[0])
                self.reply_json(200, self.operations.search_observations(center, radius, params.get('map_all',['0'])[0]=='1'))
            except ValueError as exc:
                self.reply_json(400, {'error': str(exc)})
        else:
            self.reply_json(404, {'error': '找不到路徑'})

    def do_POST(self):
        if self.path not in ('/api/load', '/api/import', '/api/history/range', '/api/backtest/start', '/api/backtest/cancel', '/api/models/change', '/api/models/score', '/api/forecast/deployed'):
            self.reply_json(404, {'error': '找不到路徑'})
            return
        # Restrict browser POSTs to this local origin; never fetch an arbitrary URL.
        origin = self.headers.get('Origin')
        expected = f'http://{HOST}:{self.server.server_port}'
        if origin and origin != expected:
            self.reply_json(403, {'error': '僅接受本機介面發出的請求'})
            return
        if self.headers.get_content_type() != 'application/json':
            self.reply_json(415, {'error': 'Content-Type 必須是 application/json'})
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= MAX_BYTES:
                raise ValueError('請求大小不符限制（最多 10 MB）。')
            raw = self.rfile.read(length)
            if self.path == '/api/forecast/deployed':
                q=json.loads(raw)
                self.reply_json(200,self.operations.deployed_forecast(int(q['slot']),q.get('center',DEFAULT_CENTER),float(q['radius']),int(q['minutes']),q.get('assumption','')));return
            if self.path == '/api/models/change':
                self.reply_json(200,self.operations.registry_change(json.loads(raw)));return
            if self.path == '/api/models/score':
                self.reply_json(200,self.operations.registry_score(json.loads(raw)));return
            if self.path == '/api/backtest/start':
                self.reply_json(200,self.operations.start_backtest(json.loads(raw)))
                return
            if self.path == '/api/backtest/cancel':
                self.reply_json(200,self.operations.cancel_backtest(json.loads(raw)['id']))
                return
            if self.path == '/api/history/range':
                self.reply_json(200,self.operations.ensure_range(int(json.loads(raw)['hours'])))
                return
            if self.path == '/api/import':
                state = self.operations.load(json.loads(raw.decode('utf-8-sig')), '手動匯入 JSON')
            else:
                try:
                    state = self.operations.fetch_official()
                except Exception as exc:
                    self.reply_json(502, {'error': f'官方資料擷取失敗：{exc}。程式將自動重試。'})
                    return
            self.reply_json(200, dict(total=len(state['rows']), **{k:v for k,v in state.items() if k!='rows'}))
        except (ValueError, UnicodeError, KeyError, TypeError, OverflowError, sqlite3.Error) as exc:
            self.reply_json(400, {'error': f'匯入失敗：{exc}'})
