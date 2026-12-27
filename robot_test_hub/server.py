"""Loopback-only foreground hub; live source requires explicit opt-in configuration."""
from __future__ import annotations

import argparse
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import threading
from urllib.parse import parse_qs, urlsplit

from .config import Config, ConfigError
from .demo import DemoSource
from .notebook import MAX_BODY, Notebook, NotebookError
from .marker_delivery import MarkerError, strict_json as marker_json
from .marker_service import load_marker_config
from .rewind_service import load_rewind_config
from .queue_api import status_view, transfer_page
from . import run_api
from .runs import install_schema as install_run_schema
from .review import ReviewStore
from . import review_history
from . import processing_api
from .service import HubService
from .storage import OwnershipError, SchemaError
from .application_control import ApplicationControl, ControlError
from .recorder import RecordingError
from .recorder_service import load_video_config
from .video_investigation import VideoInvestigation, InvestigationError, strict_json
from .video_media import load_media_config, MediaError
from .incident_logs import IncidentLogs, LogError, byte_range


# main normally runs once in a foreground process. Keep an incomplete shutdown
# strongly rooted until that process exits: a native helper can own only its
# source, so service->control references alone are not a lifetime guarantee.
_pending_shutdown_services = []


def create_http_server(service: HubService, source: DemoSource, port: int, *, application_control=None) -> ThreadingHTTPServer:
    page = (Path(__file__).parent / "static/index.html").read_bytes()
    notebook_page = (Path(__file__).parent / "static/notebook.html").read_bytes()
    notebook = Notebook(service.root / "catalog.sqlite3")
    investigation = VideoInvestigation(service, notebook)
    incident_logs = IncidentLogs(service)
    with closing(sqlite3.connect(service.root / 'catalog.sqlite3',timeout=2)) as db:
        db.execute('BEGIN IMMEDIATE')
        with db:
            install_run_schema(db)

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(2)

        def log_message(self, *_):
            pass

        def send(self, status: int, body: bytes, content_type="application/json"):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'unsafe-inline'; script-src 'self' 'unsafe-inline'; worker-src 'self'; frame-ancestors 'none'")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        def allowed_host(self):
            bound_port = self.server.server_address[1]
            return len(self.headers.get_all("Host", [])) == 1 and self.headers.get("Host") in (f"127.0.0.1:{bound_port}", f"localhost:{bound_port}")

        def reject_unread(self, status, body):
            # Bounded drain gives ordinary rejected POSTs a reliable HTTP error
            # instead of a TCP reset on platforms that discard unread data.
            try:
                length=int(self.headers.get('Content-Length','0'))
                if 0 < length <= 65536:
                    self.rfile.read(length)
            except (ValueError,OSError):
                pass
            return self.send(status,body)

        def application_request(self, method):
            self.close_connection = True
            if not self.allowed_host():
                return self.send(403, b'{}')
            if application_control is None:
                return self.send(404, b'{}')
            status, result = application_control.request(method, self.path, self.headers)
            return self.send(status, json.dumps(result, allow_nan=False).encode())

        def do_GET(self):
            if urlsplit(self.path).path.startswith('/api/v1/application'):
                return self.application_request('GET')
            if not self.allowed_host():
                return self.send(403, b'{}')
            if urlsplit(self.path).path.startswith('/api/v1/markers'):
                return self.marker_request()
            if urlsplit(self.path).path.startswith('/api/v1/video/media/'):
                if '/logs' in urlsplit(self.path).path:return self.incident_log_request()
                return self.media_stream()
            if (urlsplit(self.path).path in ('/api/v1/video/media-tools','/api/v1/video/preservations')
                    or urlsplit(self.path).path.startswith('/api/v1/video/preservations/')):
                return self.media_get()
            if self.path == '/api/v1/import-folder':
                return self.send(200, json.dumps(service.folder_import_status()).encode())
            if self.path == '/api/v1/pull':
                return self.send(200, json.dumps(service.pull_state()).encode())
            if self.path == "/":
                return self.send(200, (Path(__file__).parent / "static/practice.html").read_bytes(), "text/html; charset=utf-8")
            if self.path == "/admin":
                return self.send(200, page, "text/html; charset=utf-8")
            if urlsplit(self.path).path == '/api/v1/usb':
                from .usb_detect import UsbWatcher
                if getattr(service, 'usb_watcher', None) is None:
                    service.usb_watcher = UsbWatcher(service.root)
                try:
                    return self.send(200, json.dumps(service.usb_watcher.status()).encode())
                except OSError:
                    return self.send(503, b'{"error_code":"usb_unavailable"}')
            if urlsplit(self.path).path == '/api/v1/practice':
                return self.practice_get()
            if urlsplit(self.path).path in ('/api/v1/roster', '/api/v1/crew', '/api/v1/practice-time'):
                return self.crew_get()
            if urlsplit(self.path).path in ('/api/v1/matches', '/api/v1/leaderboard'):
                return self.leaderboard_get()
            if urlsplit(self.path).path.startswith('/api/v1/bundles/'):
                return self.bundle_get()
            if urlsplit(self.path).path == '/api/v1/lan-notes':
                lan = getattr(service, 'lan_notes', None)
                if lan is None:
                    return self.send(200, b'{"enabled":false}')
                from . import qr
                urls = lan.urls()
                return self.send(200, json.dumps({'enabled': True, 'pin': lan.pin, 'port': lan.port, 'urls': urls,
                                                  'qr_svg': qr.svg(urls[0]) if urls else None}).encode())
            if urlsplit(self.path).path == '/admin/setup':
                return self.send(200, (Path(__file__).parent / "static/setup.html").read_bytes(), "text/html; charset=utf-8")
            if urlsplit(self.path).path == '/admin/connect':
                return self.send(200, (Path(__file__).parent / "static/connect.html").read_bytes(), "text/html; charset=utf-8")
            if urlsplit(self.path).path == '/api/v1/connect':
                from . import connect, setup_wizard
                return self.send(200, json.dumps({
                    'default_host': setup_wizard.default_host(), 'default_user': connect.DEFAULT_USER,
                    'default_log_root': setup_wizard.DEFAULT_LOG_ROOT, 'default_robot_id': connect.DEFAULT_ROBOT_ID,
                    'default_nt_port': connect.DEFAULT_NT_PORT,
                    'config_path_known': getattr(service, 'config_path', None) is not None,
                    'profile_known': getattr(service, 'profile_path', None) is not None,
                    'pull_configured': service.pull_configured()}).encode())
            if urlsplit(self.path).path == '/api/v1/setup':
                from . import setup_wizard
                path = getattr(service, 'config_path', None)
                return self.send(200, json.dumps({'default_host': setup_wizard.default_host(), 'default_log_root': setup_wizard.DEFAULT_LOG_ROOT,
                                                  'config_path_known': path is not None,
                                                  'pull_configured': service.pull_configured()}).encode())
            if urlsplit(self.path).path == '/trends':
                return self.send(200, (Path(__file__).parent / "static/trends.html").read_bytes(), "text/html; charset=utf-8")
            if urlsplit(self.path).path == '/api/v1/trends':
                from . import trends
                try:
                    query=parse_qs(urlsplit(self.path).query,max_num_fields=1)
                    if query.keys()-{'component'}:
                        return self.send(400,b'{"error_code":"invalid_trend_query"}')
                    return self.send(200,json.dumps(trends.series(service.root,component=query.get('component',[None])[0])).encode())
                except (sqlite3.Error,OSError):
                    return self.send(503,b'{"error_code":"trends_unavailable"}')
            if urlsplit(self.path).path == '/board':
                return self.send(200, (Path(__file__).parent / "static/board.html").read_bytes(), "text/html; charset=utf-8")
            if self.path == '/practice-time':
                return self.send(200, (Path(__file__).parent / "static/practice_time.html").read_bytes(), "text/html; charset=utf-8")
            if self.path == "/notebook":
                return self.send(200, notebook_page, "text/html; charset=utf-8")
            if self.path in ('/notebook.js','/notebook-sw.js','/review-history.js','/processing.js'):
                return self.send(200,(Path(__file__).parent/'static'/self.path[1:]).read_bytes(),'application/javascript; charset=utf-8')
            if self.path == '/runs':
                return self.send(200,(Path(__file__).parent/'static/runs.html').read_bytes(),'text/html; charset=utf-8')
            if self.path == '/review':
                return self.send(200,(Path(__file__).parent/'static/review.html').read_bytes(),'text/html; charset=utf-8')
            if self.path == '/video':
                return self.send(200,(Path(__file__).parent/'static/video.html').read_bytes(),'text/html; charset=utf-8')
            if self.path == '/alignment':
                return self.send(200,(Path(__file__).parent/'static/alignment.html').read_bytes(),'text/html; charset=utf-8')
            if (urlsplit(self.path).path in ('/api/v1/video/alignments','/api/v1/video/frames')
                    or urlsplit(self.path).path.startswith('/api/v1/video/alignments/')):
                return self.video_investigation_get()
            if urlsplit(self.path).path in ('/api/v1/video','/api/v1/video/segments'):
                try:
                    url=urlsplit(self.path)
                    query=parse_qs(url.query,keep_blank_values=True,max_num_fields=2)
                    if any(len(values)!=1 for values in query.values()):
                        raise ValueError('Repeated video query field')
                    if url.path=='/api/v1/video':
                        if query:
                            raise ValueError('Unexpected video health query')
                        result=service.video.snapshot()
                    else:
                        if query.keys()-{'limit','cursor'}:
                            raise ValueError('Unknown video query')
                        result=service.video.segment_page(limit=int(query.get('limit',['20'])[0]),
                            cursor=query.get('cursor',[None])[0])
                    return self.send(200,json.dumps(result,allow_nan=False).encode())
                except (ValueError,TypeError,OverflowError):
                    return self.send(400,b'{"schema_version":1,"error_code":"invalid_video_query"}')
            if (urlsplit(self.path).path == '/api/v1/processing'
                    or urlsplit(self.path).path.startswith('/api/v1/processing/')):
                if service.stop.is_set() or service.closed:
                    return self.send(503, b'{"schema_version":1,"error_code":"processing_unavailable"}')
                try:
                    url = urlsplit(self.path)
                    query = parse_qs(url.query, keep_blank_values=True, max_num_fields=4)
                    if url.fragment or any(len(values) != 1 for values in query.values()):
                        raise ValueError('invalid_processing_query')
                    with service.cache_lock:
                        indexer = dict(service.health.get('indexer', {}))
                    result = processing_api.get(service.root, url.path,
                        {key: values[0] for key, values in query.items()}, indexer=indexer)
                    return self.send(200, json.dumps(result, allow_nan=False).encode())
                except processing_api.ProcessingError as exc:
                    return self.send(exc.status, json.dumps({'schema_version': 1, 'error_code': exc.code}).encode())
                except (ValueError, TypeError, OverflowError):
                    return self.send(400, b'{"schema_version":1,"error_code":"invalid_processing_query"}')
            if urlsplit(self.path).path in ('/api/v1/review/history', '/api/v1/review/record', '/api/v1/review/chain'):
                if service.stop.is_set() or service.closed:
                    return self.send(503, b'{"schema_version":1,"error_code":"review_history_unavailable"}')
                try:
                    url = urlsplit(self.path)
                    query = parse_qs(url.query, keep_blank_values=True, max_num_fields=4)
                    if url.fragment or any(len(values) != 1 for values in query.values()):
                        raise ValueError('invalid_review_query')
                    result = review_history.get(service.root, url.path, {key: values[0] for key, values in query.items()})
                    return self.send(200, json.dumps(result, allow_nan=False).encode())
                except review_history.HistoryError as exc:
                    return self.send(exc.status, json.dumps({'schema_version': 1, 'error_code': exc.code}).encode())
                except (ValueError, TypeError, OverflowError):
                    return self.send(400, b'{"schema_version":1,"error_code":"invalid_review_history_request"}')
            if self.path == '/api/v1/review':
                try:
                    with closing(sqlite3.connect(service.root/'catalog.sqlite3',timeout=2)) as db:
                        return self.send(200,json.dumps(ReviewStore(db).snapshot(),allow_nan=False).encode())
                except sqlite3.Error:
                    return self.send(503,b'{"error_code":"review_storage_unavailable"}')
            if urlsplit(self.path).path.startswith(('/api/v1/runs','/api/v1/time/')):
                from .run_notes import RunNotesError
                from .run_lookup import LookupUnavailable, LookupMissing
                notes_route=urlsplit(self.path).path.endswith('/annotations')
                if service.stop.is_set() or service.closed:
                    code='run_notes_unavailable' if notes_route else 'catalog_unavailable'
                    return self.send(503,json.dumps({'schema_version':1,'error_code':code}).encode())
                try:
                    url=urlsplit(self.path)
                    query=parse_qs(url.query,keep_blank_values=True,max_num_fields=2 if notes_route else 8)
                    if url.fragment or any(len(v)!=1 for v in query.values()):
                        raise ValueError('Repeated query field')
                    result=run_api.get(service.root,url.path,{k:v[0] for k,v in query.items()},notebook)
                    return self.send(200,json.dumps(result,allow_nan=False).encode())
                except (LookupUnavailable,LookupMissing) as exc:
                    return self.send(exc.status,json.dumps({'schema_version':1,'error_code':exc.code}).encode())
                except RunNotesError as exc:
                    return self.send(exc.status,json.dumps({'schema_version':1,'error_code':exc.code}).encode())
                except (ValueError,TypeError,OverflowError) as exc:
                    if notes_route:return self.send(400,b'{"schema_version":1,"error_code":"invalid_run_notes_query"}')
                    return self.send(400,json.dumps({'schema_version':1,'error_code':'invalid_time_query','error':str(exc)}).encode())
                except KeyError:
                    return self.send(404,b'{"error_code":"run_not_found"}')
                except sqlite3.Error:
                    return self.send(503,b'{"error_code":"catalog_unavailable"}')
            if urlsplit(self.path).path.startswith("/api/v1/annotations"):
                return self.notebook_get()
            if urlsplit(self.path).path == "/api/v1/transfers":
                try:
                    query = parse_qs(urlsplit(self.path).query, keep_blank_values=True, max_num_fields=2)
                    if query.keys() - {'cursor', 'limit'} or any(len(v)!=1 for v in query.values()):
                        raise ValueError('Invalid queue query')
                    result=transfer_page(service.snapshot(),limit=int(query.get('limit',['50'])[0]),cursor=query.get('cursor',[None])[0])
                    return self.send(200,json.dumps(result,allow_nan=False).encode())
                except (ValueError,TypeError,OverflowError):
                    return self.send(400,b'{"schema_version":1,"error_code":"invalid_query"}')
            if self.path == "/api/v1/summaries":
                return self.send(200,json.dumps(service.snapshot()["analytics"],allow_nan=False).encode())
            if self.path == "/summaries":
                return self.send(200,(Path(__file__).parent/"static/summaries.html").read_bytes(),"text/html; charset=utf-8")
            if self.path.startswith("/summaries/"):
                from .analytics import report_file
                try:
                    pieces=self.path.split("/")
                    if len(pieces)!=4:
                        raise KeyError("Unknown report")
                    payload=report_file(service.root,pieces[2],pieces[3])
                    mime={"report.html":"text/html; charset=utf-8","summary.csv":"text/csv; charset=utf-8",
                          "summary.json":"application/json","manifest.json":"application/json"}[pieces[3]]
                    return self.send(200,payload,mime)
                except KeyError:
                    return self.send(404,b'{}')
                except (ValueError,OSError,sqlite3.Error):
                    return self.send(503,b'{"error_code":"summary_integrity_unavailable"}')
            if self.path == "/api/v1/rewind":
                return self.send(200,json.dumps(service.rewind.snapshot(),allow_nan=False).encode())
            if self.path == "/api/v1/log-export":
                return self.send(200,json.dumps(service.snapshot()["log_export"],allow_nan=False).encode())
            if self.path == "/api/v1/backup":
                return self.send(200,json.dumps(service.snapshot()["backup"],allow_nan=False).encode())
            if self.path in ("/api/status", "/api/v1/status"):
                result = service.snapshot()
                result["source_type"] = 'synthetic_demo' if isinstance(source, DemoSource) else getattr(source,'source_type','unconfigured')
                result["demo"] = source.snapshot() if isinstance(source, DemoSource) else None
                if hasattr(source,'connection_status'):
                    result['connection']=source.connection_status()
                if self.path == "/api/v1/status":
                    result = status_view(result)
                return self.send(200, json.dumps(result, allow_nan=False).encode())
            if self.path == "/api/diagnostics":
                result = service.diagnostics.snapshot()
                result["workers"] = service.snapshot()["workers"]
                result["backup"] = service.snapshot()["backup"]
                snapshot = service.snapshot()
                result['transfer_limits'] = {key:snapshot.get(key) for key in ('outstanding_bytes','max_outstanding_bytes','outstanding_byte_limit','source_cancellation_guarantee')}
                return self.send(200, json.dumps(result, allow_nan=False).encode())
            self.send(404, b'{}')

        def marker_request(self,post=False):
            try:
                url=urlsplit(self.path)
                query=parse_qs(url.query,keep_blank_values=True,max_num_fields=2)
                if any(len(v)!=1 for v in query.values()):raise MarkerError('invalid_marker_query')
                prefix='/api/v1/markers/deliveries'
                def owned_read(operation):
                    if not service.settings_lock.acquire(timeout=.25):raise MarkerError('marker_storage_busy',503)
                    try:
                        if service.closed:raise MarkerError('service_stopping',503)
                        return operation()
                    finally:service.settings_lock.release()
                if post:
                    length=int(self.headers.get('Content-Length','0'))
                    if not 0<length<=16384:
                        return self.reject_unread(400,b'{"schema_version":1,"error_code":"invalid_marker_request_size"}')
                    value=marker_json(self.rfile.read(length))
                    if query:raise MarkerError('invalid_marker_query')
                    if url.path==prefix:result=service.markers.schedule(value)
                    elif url.path.startswith(prefix+'/') and url.path.endswith('/retry'):
                        if value!={}:raise MarkerError('invalid_marker_request')
                        result=service.markers.retry(url.path[len(prefix)+1:-6])
                    else:raise MarkerError('marker_route_not_found',404)
                elif url.path.startswith('/api/v1/markers/annotations/'):
                    if set(query)!={'revision'}:raise MarkerError('invalid_marker_query')
                    event_id=url.path[len('/api/v1/markers/annotations/'):]
                    saved=owned_read(lambda:notebook.exact_revision(event_id,int(query['revision'][0])))
                    result={'schema_version':1,'event_id':saved['event_id'],'note_revision':saved['revision'],'annotation_sha256':saved['sha256']}
                elif url.path=='/api/v1/markers':
                    if query:raise MarkerError('invalid_marker_query')
                    result=service.markers.snapshot()
                elif url.path==prefix:
                    if query.keys()-{'limit','cursor'}:raise MarkerError('invalid_marker_query')
                    result=owned_read(lambda:service.markers.store.page(limit=int(query.get('limit',['20'])[0]),cursor=query.get('cursor',[None])[0]))
                elif url.path.startswith(prefix+'/'):
                    if query:raise MarkerError('invalid_marker_query')
                    result=owned_read(lambda:service.markers.store.get(url.path[len(prefix)+1:]))
                else:raise MarkerError('marker_route_not_found',404)
                return self.send(200,json.dumps(result,allow_nan=False).encode())
            except (MarkerError,NotebookError) as exc:
                self.send(exc.status,json.dumps({'schema_version':1,'error_code':exc.code}).encode())
            except (sqlite3.Error,OSError):
                self.send(503,b'{"schema_version":1,"error_code":"marker_storage_unavailable"}')
            except (ValueError,TypeError,KeyError,UnicodeError,RecursionError):
                self.send(400,b'{"schema_version":1,"error_code":"invalid_marker_request"}')

        def notebook_get(self):
            try:
                url = urlsplit(self.path)
                query = parse_qs(url.query, keep_blank_values=True, max_num_fields=8)
                if any(len(values) != 1 for values in query.values()):
                    raise ValueError("Duplicate query field")
                values = {key: items[0] for key, items in query.items()}
                if url.path == "/api/v1/annotations":
                    if values.keys() - {"from", "to", "include_unknown", "limit", "cursor"}:
                        raise ValueError("Unknown query field")
                    unknown = values.get("include_unknown", "true")
                    if unknown not in ("true", "false"):
                        raise ValueError("Invalid include_unknown")
                    result = notebook.list(start_ns=values.get("from"), end_ns=values.get("to"),
                        include_unknown=unknown == "true", limit=int(values.get("limit", "50")), cursor=values.get("cursor"))
                else:
                    prefix = "/api/v1/annotations/"
                    if not url.path.startswith(prefix) or "/" in url.path[len(prefix):]:
                        return self.send(404, b'{}')
                    if values.keys() - {"limit", "after_revision"}:
                        raise ValueError("Unknown query field")
                    result = notebook.history(url.path[len(prefix):], limit=int(values.get("limit", "50")),
                        after_revision=int(values.get("after_revision", "0")))
                return self.send(200, json.dumps(result, allow_nan=False).encode())
            except NotebookError as exc:
                self.send(exc.status, json.dumps({"schema_version": 1, "error_code": exc.code, "error": str(exc)}).encode())
            except (ValueError, TypeError, OverflowError):
                self.send(400, b'{"schema_version":1,"error_code":"invalid_query","error":"Check notebook search parameters"}')
            except sqlite3.Error:
                service.diagnostics.record("notebook_read_failed", "Cannot read hub notebook; check local storage")
                self.send(503, b'{"schema_version":1,"error_code":"notebook_storage_failed","error":"Notebook storage unavailable"}')

        def notebook_post(self):
            try:
                if service.stop.is_set() or service.closed:
                    return self.reject_unread(503, b'{"schema_version":1,"error_code":"service_stopping","error":"Hub is stopping; retry after restart"}')
                length = int(self.headers.get("Content-Length", "0"))
                # Drain a modest rejected body before replying so Windows does
                # not replace the JSON error with a reset for unread TCP data.
                if MAX_BODY < length <= MAX_BODY * 2:
                    self.rfile.read(length)
                if not 0 < length <= MAX_BODY:
                    raise ValueError("Invalid request size")
                payload = json.loads(self.rfile.read(length))
                if self.path == "/api/v1/annotations":
                    result = notebook.save(payload)
                else:
                    prefix, suffix = "/api/v1/annotations/", "/revisions"
                    if not self.path.startswith(prefix) or not self.path.endswith(suffix):
                        return self.send(404, b'{}')
                    event_id = self.path[len(prefix):-len(suffix)]
                    if (not isinstance(payload, dict) or set(payload) != {"annotation", "expected_previous_revision"}
                            or not isinstance(payload["annotation"], dict) or payload["annotation"].get("event_id") != event_id
                            or payload["annotation"].get('revision') == 1):
                        raise ValueError("Invalid revision envelope")
                    result = notebook.save(payload["annotation"], expected_previous_revision=payload["expected_previous_revision"])
                self.send(200 if result["idempotent"] else 201, json.dumps(result, allow_nan=False).encode())
            except NotebookError as exc:
                self.send(exc.status, json.dumps({"schema_version": 1, "error_code": exc.code, "error": str(exc)}).encode())
            except (ValueError, KeyError, TypeError, OverflowError, RecursionError):
                self.send(400, b'{"schema_version":1,"error_code":"invalid_annotation","error":"Check annotation fields, JSON, and request size"}')
            except sqlite3.Error:
                service.diagnostics.record("notebook_write_failed", "Cannot save hub note; retry with the same event/revision after checking storage")
                self.send(503, b'{"schema_version":1,"error_code":"notebook_storage_failed","error":"Note was not confirmed saved; retry the same event/revision"}')

        def do_POST(self):
            if urlsplit(self.path).path.startswith('/api/v1/application'):
                return self.application_request('POST')
            origin = self.headers.get("Origin")
            if (not self.allowed_host() or self.headers.get("X-Hub-Request") != "1"
                    or (origin and (urlsplit(origin).netloc != self.headers.get("Host") or urlsplit(origin).scheme != "http"))
                    or self.headers.get("Content-Type") != "application/json"):
                return self.reject_unread(403, b'{}')
            if self.path == '/api/v1/import-folder':
                return self.folder_import_post()
            if self.path == '/api/v1/pull':
                return self.pull_post()
            if self.path in ('/api/v1/setup/host-key', '/api/v1/setup/test', '/api/v1/setup/save'):
                return self.setup_post()
            if self.path in ('/api/v1/connect/find', '/api/v1/connect/authorize', '/api/v1/connect/save'):
                return self.connect_post()
            if self.path.startswith(('/api/v1/roster', '/api/v1/crew')):
                return self.crew_post()
            if self.path.startswith('/api/v1/matches/') and self.path.endswith('/counted'):
                return self.match_counted_post()
            if self.path == '/api/v1/repairs':
                return self.repair_post()
            if self.path == '/api/v1/notes-import':
                return self.notes_import_post()
            if self.path.startswith('/api/v1/imports/'):
                return self.import_retry_post()
            if self.path.startswith('/api/v1/runs/') and '/streams/' in self.path:
                return self.stream_retry_post()
            if self.path.startswith('/api/v1/markers'):
                return self.marker_request(post=True)
            if self.path in ('/api/v1/video/alignments','/api/v1/video/map','/api/v1/video/associate','/api/v1/video/preservations'):
                return self.video_investigation_post()
            if self.path.startswith("/api/v1/annotations"):
                return self.notebook_post()
            if self.path.startswith('/api/v1/review/'):
                return self.review_post()
            if self.path.startswith('/api/v1/collector/') or self.path.startswith('/api/v1/transfers/'):
                return self.queue_post()
            if self.path != "/api/control":
                return self.reject_unread(404, b'{}')
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 2048:
                    raise ValueError("Invalid request size")
                payload = json.loads(self.rfile.read(length))
                action = payload["action"]
                if action == "paused":
                    service.set_paused(payload.get("value"))
                elif action == "retry":
                    service.retry_errors()
                    return self.send(202, b'{"ok":true,"state":"pending"}')
                else:
                    if not isinstance(source, DemoSource):
                        return self.send(404,b'{"error_code":"demo_only"}')
                    source.configure(action, payload.get("value"))
                self.send(200, b'{"ok":true}')
            except (ValueError, KeyError, TypeError):
                self.send(400, b'{"error_code":"invalid_control","error":"Check action, value, and JSON request size"}')
            except sqlite3.Error:
                service.diagnostics.record("settings_write_failed", "Cannot save operator preference; check catalog/local storage")
                self.send(503, b'{"error_code":"settings_write_failed","error":"Preference was not saved; check local storage"}')

        def bundle_get(self):
            from . import evidence, practice
            import re as _re
            run_id=urlsplit(self.path).path[len('/api/v1/bundles/'):]
            if not _re.fullmatch('[A-Za-z0-9_-]{1,128}',run_id):
                return self.send(400,b'{"error_code":"invalid_run"}')
            bundle=None
            try:
                card=practice.card_for(service.root,run_id)
                if card is None:
                    return self.send(404,b'{"error_code":"run_not_found"}')
                bundle,name=evidence.build(service.root,run_id,card)
                size=bundle.stat().st_size
                self.send_response(200)
                self.send_header('Content-Type','application/zip')
                self.send_header('Content-Length',str(size))
                self.send_header('Content-Disposition',f'attachment; filename="{name}"')
                self.send_header('Cache-Control','no-store');self.send_header('X-Content-Type-Options','nosniff')
                self.end_headers()
                with bundle.open('rb') as stream:
                    while block:=stream.read(1<<20):
                        self.wfile.write(block)
            except evidence.EvidenceError as exc:
                return self.send(exc.status,json.dumps({'error_code':exc.code}).encode())
            except (sqlite3.Error,OSError,RuntimeError):
                return self.send(503,b'{"error_code":"bundle_unavailable"}')
            finally:
                if bundle is not None:
                    bundle.unlink(missing_ok=True)

        def leaderboard_get(self):
            from . import crew, leaderboard
            try:
                url=urlsplit(self.path)
                query=parse_qs(url.query,max_num_fields=1)
                items=leaderboard.records(service.root)
                if url.path=='/api/v1/matches':
                    return self.send(200,json.dumps({'matches':items,'latest':leaderboard.latest_result(items)}).encode())
                window=query.get('window',['week'])[0]
                if window not in ('week','season'):
                    return self.send(400,b'{"error_code":"invalid_window"}')
                week=crew.week_start_utc_ns()
                body={'window':window,'boards':leaderboard.boards(items,since_utc_ns=week if window=='week' else None,week_start_utc_ns=week),
                      'latest':leaderboard.latest_result(items)}
                return self.send(200,json.dumps(body).encode())
            except (sqlite3.Error,RuntimeError,OSError,ValueError):
                return self.send(503,b'{"error_code":"leaderboard_unavailable"}')

        def notes_import_post(self):
            from . import notes_import
            self.close_connection=True
            try:
                length=int(self.headers.get('Content-Length','0'))
                if not 0<length<=notes_import.MAX_BYTES*2:
                    return self.reject_unread(413,b'{"error_code":"file_too_large"}')
                payload=json.loads(self.rfile.read(length))
                if not isinstance(payload,dict) or payload.keys()!={'csv','timezone'} or not all(isinstance(payload[k],str) for k in payload):
                    raise notes_import.ImportError_('Send csv text and a timezone name')
                result=notes_import.import_csv(notebook,payload['csv'],timezone_name=payload['timezone'])
                return self.send(200,json.dumps(result).encode())
            except notes_import.ImportError_ as exc:
                return self.send(400,json.dumps({'error_code':'invalid_notes_csv','error':str(exc)}).encode())
            except (ValueError,TypeError):
                return self.send(400,b'{"error_code":"invalid_notes_csv","error":"Could not read the request"}')
            except sqlite3.Error:
                return self.send(503,b'{"error_code":"notebook_storage_unavailable"}')

        def repair_post(self):
            from . import repairs
            self.close_connection=True
            try:
                length=int(self.headers.get('Content-Length','0'))
                if not 0<length<=2048:
                    return self.reject_unread(400,b'{"error_code":"invalid_repair"}')
                payload=json.loads(self.rfile.read(length))
                if not isinstance(payload,dict) or payload.keys()!={'run_id','component','metric','description'}:
                    raise ValueError('invalid_repair')
                return self.send(201,json.dumps(repairs.record(service.root,payload['run_id'],payload['component'],payload['metric'],payload['description'])).encode())
            except ValueError as exc:
                return self.send(400,json.dumps({'error_code':str(exc) if str(exc) in ('invalid_repair','description_required') else 'invalid_repair'}).encode())
            except sqlite3.Error:
                return self.send(503,b'{"error_code":"repair_storage_unavailable"}')

        def match_counted_post(self):
            from . import leaderboard
            self.close_connection=True
            try:
                length=int(self.headers.get('Content-Length','0'))
                if not 0<length<=2048:
                    return self.reject_unread(400,b'{"error_code":"invalid_match_request"}')
                payload=json.loads(self.rfile.read(length))
                if not isinstance(payload,dict) or payload.keys()-{'counted','reason'} or type(payload.get('counted')) is not bool:
                    raise ValueError('invalid_match_request')
                match_id=self.path[len('/api/v1/matches/'):-len('/counted')]
                return self.send(201,json.dumps(leaderboard.set_counted(service.root,match_id,payload['counted'],payload.get('reason',''))).encode())
            except ValueError as exc:
                code=str(exc) if str(exc) in ('invalid_match','reason_required') else 'invalid_match_request'
                return self.send(400,json.dumps({'error_code':code}).encode())
            except sqlite3.Error:
                return self.send(503,b'{"error_code":"match_storage_unavailable"}')

        def crew_get(self):
            from . import crew
            try:
                url=urlsplit(self.path)
                query=parse_qs(url.query,max_num_fields=1)
                if url.path=='/api/v1/roster':
                    body={'students':crew.roster(service.root)}
                elif url.path=='/api/v1/crew':
                    body={'current':crew.current(service.root),'roles':list(crew.ROLES)}
                else:
                    window=query.get('window',['week'])[0]
                    if window not in ('week','season'):
                        return self.send(400,b'{"error_code":"invalid_window"}')
                    body=dict(crew.stick_time(service.root,since_utc_ns=crew.week_start_utc_ns() if window=='week' else None),window=window)
                return self.send(200,json.dumps(body).encode())
            except (sqlite3.Error,RuntimeError,OSError):
                return self.send(503,b'{"error_code":"crew_unavailable"}')

        def crew_post(self):
            from . import crew
            self.close_connection=True
            try:
                length=int(self.headers.get('Content-Length','0'))
                if not 0<length<=4096:
                    return self.reject_unread(400,b'{"error_code":"invalid_crew_request"}')
                payload=json.loads(self.rfile.read(length))
                if not isinstance(payload,dict):
                    raise crew.CrewError('invalid_crew_request')
                pieces=self.path.split('/')
                if self.path=='/api/v1/roster':
                    if payload.keys()!={'name'}:raise crew.CrewError('invalid_crew_request')
                    return self.send(201,json.dumps(crew.add_student(service.root,payload['name'])).encode())
                if len(pieces)==5 and pieces[3]=='roster':
                    if payload.keys()!={'active'} or type(payload['active']) is not bool:raise crew.CrewError('invalid_crew_request')
                    crew.set_active(service.root,pieces[4],payload['active'])
                    return self.send(200,b'{"ok":true}')
                if self.path=='/api/v1/crew':
                    return self.send(201,json.dumps(crew.select_crew(service.root,payload)).encode())
                if len(pieces)==6 and pieces[3:5]==['crew','runs']:
                    reason=payload.pop('reason','')
                    return self.send(201,json.dumps(crew.correct_run(service.root,pieces[5],payload,reason)).encode())
                return self.send(404,b'{"error_code":"route_not_found"}')
            except crew.CrewError as exc:
                return self.send(exc.status,json.dumps({'error_code':exc.code}).encode())
            except (ValueError,TypeError):
                return self.send(400,b'{"error_code":"invalid_crew_request"}')
            except sqlite3.Error:
                return self.send(503,b'{"error_code":"crew_storage_unavailable"}')

        def practice_get(self):
            from . import practice
            try:
                query=parse_qs(urlsplit(self.path).query,max_num_fields=1)
                if query.keys()-{'date'} or any(len(v)!=1 for v in query.values()):
                    raise ValueError()
                date=query.get('date',[None])[0]
                if date is not None and date != practice.UNDATED:
                    import datetime as _dt
                    _dt.date.fromisoformat(date)
                return self.send(200,json.dumps(practice.day(service.root,date),allow_nan=False).encode())
            except ValueError:
                return self.send(400,b'{"error_code":"invalid_practice_query"}')
            except (sqlite3.Error,RuntimeError,OSError):
                return self.send(503,b'{"error_code":"practice_unavailable"}')

        def connect_post(self):
            from . import connect, setup_wizard
            self.close_connection=True
            try:
                length=int(self.headers.get('Content-Length','0'))
                if not 0<length<=8192:
                    return self.reject_unread(400,b'{"error_code":"connect_problem"}')
                payload=json.loads(self.rfile.read(length))
                if not isinstance(payload,dict):
                    raise setup_wizard.SetupError('Invalid request')
                path=getattr(service,'config_path',None)
                if path is None:
                    raise setup_wizard.SetupError('Start the hub with StartHub.cmd so this page knows where its settings live')
                private_dir=Path(path).parent
                if self.path.endswith('/find'):
                    result=setup_wizard.fetch_host_key(payload.get('host'),payload.get('port',22))
                    result['hub_public_key']=connect.ensure_key(private_dir)[1]
                elif self.path.endswith('/authorize'):
                    key_path,public=connect.ensure_key(private_dir)
                    host_key={k:payload.get(k) for k in ('key_type','key_base64','fingerprint')}
                    result=connect.install_key(payload.get('host'),payload.get('port',22),payload.get('username'),
                                               payload.pop('password',None),host_key,public)
                    test=dict(payload,private_key=str(key_path),confirmed=True)
                    test.pop('password',None)
                    result['test']=setup_wizard.test_connection(test,service.root/'setup-check')
                else:
                    key_path,_=connect.ensure_key(private_dir)
                    values=dict(payload,private_key=str(key_path))
                    values.pop('password',None)
                    result=connect.save(values,path,profile_path=getattr(service,'profile_path',None))
                return self.send(200,json.dumps(result).encode())
            except setup_wizard.SetupError as exc:
                return self.send(400,json.dumps({'error_code':'connect_problem','error':str(exc)}).encode())
            except (ValueError,TypeError,KeyError):
                return self.send(400,b'{"error_code":"connect_problem","error":"Could not read the request"}')
            except OSError:
                return self.send(503,b'{"error_code":"connect_problem","error":"Could not write the settings files"}')

        def setup_post(self):
            from . import setup_wizard
            self.close_connection=True
            try:
                length=int(self.headers.get('Content-Length','0'))
                if not 0<length<=8192:
                    return self.reject_unread(400,b'{"error_code":"invalid_setup_request"}')
                payload=json.loads(self.rfile.read(length))
                if not isinstance(payload,dict):
                    raise setup_wizard.SetupError('Invalid request')
                if self.path.endswith('/host-key'):
                    result=setup_wizard.fetch_host_key(payload.get('host'),payload.get('port',22))
                elif self.path.endswith('/test'):
                    result=setup_wizard.test_connection(payload,service.root/'setup-check')
                else:
                    path=getattr(service,'config_path',None)
                    if path is None:
                        raise setup_wizard.SetupError('Start the hub from a launch profile (StartHub.cmd) so the wizard knows where hub.json is')
                    result=setup_wizard.save(payload,path)
                return self.send(200,json.dumps(result).encode())
            except setup_wizard.SetupError as exc:
                return self.send(400,json.dumps({'error_code':'setup_problem','error':str(exc)}).encode())
            except (ValueError,TypeError,KeyError):
                return self.send(400,b'{"error_code":"setup_problem","error":"Could not read the request"}')
            except OSError:
                return self.send(503,b'{"error_code":"setup_problem","error":"Could not write the configuration files"}')

        def pull_post(self):
            self.close_connection=True
            try:
                length=int(self.headers.get('Content-Length','0'))
                if not 0<length<=1024:
                    return self.reject_unread(400,b'{"error_code":"invalid_pull_request"}')
                payload=json.loads(self.rfile.read(length))
                if not isinstance(payload,dict) or payload.keys()-{'include_newest','profile'}:
                    raise ValueError('invalid_pull_request')
                return self.send(202,json.dumps(service.request_pull(payload.get('include_newest',False),payload.get('profile'))).encode())
            except RuntimeError as exc:
                return self.send(409 if str(exc)=='pull_already_running' else 503,json.dumps({'error_code':str(exc)}).encode())
            except (ValueError,TypeError) as exc:
                code=str(exc) if str(exc) in ('pull_not_configured','invalid_pull_request','pull_requires_live_status','pull_source_mismatch') else 'invalid_pull_request'
                return self.send(400,json.dumps({'error_code':code}).encode())

        def folder_import_post(self):
            self.close_connection=True
            try:
                length=int(self.headers.get('Content-Length','0'))
                if not 0<length<=4096:
                    return self.reject_unread(400,b'{"error_code":"invalid_import_request"}')
                payload=json.loads(self.rfile.read(length))
                if not isinstance(payload,dict) or payload.keys()-{'folder','profile'}:
                    raise ValueError('invalid_import_request')
                result=service.request_folder_import(payload.get('folder'),payload.get('profile'))
                return self.send(202,json.dumps(result).encode())
            except RuntimeError as exc:
                return self.send(409 if str(exc)=='import_already_running' else 503,json.dumps({'error_code':str(exc)}).encode())
            except (ValueError,TypeError) as exc:
                code=str(exc) if str(exc) in ('folder_required','folder_must_be_absolute','folder_not_found','folder_inside_hub_data','invalid_profile') else 'invalid_import_request'
                return self.send(400,json.dumps({'error_code':code}).encode())

        def import_retry_post(self):
            from .import_retry import RetryError
            self.close_connection=True
            pieces=self.path.split('/')
            if (len(pieces)!=6 or pieces[:4]!=['','api','v1','imports'] or pieces[5]!='retry'
                or not __import__('re').fullmatch('[A-Za-z0-9_-]{1,128}',pieces[4])):
                return self.reject_unread(400,b'{"schema_version":1,"error_code":"invalid_import_retry"}')
            if service.stop.is_set() or service.closed:
                return self.reject_unread(503,b'{"schema_version":1,"error_code":"service_stopping"}')
            consumed=False
            try:
                lengths=self.headers.get_all('Content-Length',[])
                if (len(lengths)!=1 or self.headers.get_all('Transfer-Encoding')
                    or len(self.headers.get_all('Origin',[]))>1 or self.headers.get_all('X-Hub-Request',[])!=['1']
                    or self.headers.get_all('Content-Type',[])!=['application/json']):
                    raise RetryError(400,'invalid_import_retry')
                length=int(lengths[0])
                if not 0<length<=4096:raise RetryError(400,'invalid_import_retry')
                raw=self.rfile.read(length)
                consumed=True
                if len(raw)!=length:raise RetryError(400,'invalid_import_retry')
                payload=strict_json(raw)
                result=service.enqueue_import_retry(pieces[4],payload)
                return self.send(202,json.dumps(result,allow_nan=False).encode())
            except RetryError as exc:
                body=json.dumps({'schema_version':1,'error_code':exc.code}).encode()
                return self.send(exc.status,body) if consumed else self.reject_unread(exc.status,body)
            except (ValueError,TypeError,KeyError,OverflowError,RecursionError):
                return self.send(400,b'{"schema_version":1,"error_code":"invalid_import_retry"}')
            except sqlite3.Error:
                return self.send(503,b'{"schema_version":1,"error_code":"import_retry_storage_unavailable"}')

        def stream_retry_post(self):
            from .stream_retry import RetryError, enqueue
            import re
            self.close_connection=True
            match=re.fullmatch('/api/v1/runs/([A-Za-z0-9_-]{1,128})/streams/([a-f0-9]{64})/retry',self.path)
            if match is None:
                return self.reject_unread(400,b'{"schema_version":1,"error_code":"invalid_stream_retry"}')
            consumed=False
            try:
                lengths=self.headers.get_all('Content-Length',[])
                if (len(lengths)!=1 or self.headers.get_all('Transfer-Encoding')
                    or len(self.headers.get_all('Origin',[]))>1 or self.headers.get_all('X-Hub-Request',[])!=['1']
                    or self.headers.get_all('Content-Type',[])!=['application/json']):
                    raise RetryError(400,'invalid_stream_retry')
                length=int(lengths[0])
                if not 0<length<=4096:raise RetryError(400,'invalid_stream_retry')
                raw=self.rfile.read(length);consumed=True
                if len(raw)!=length:raise RetryError(400,'invalid_stream_retry')
                payload=strict_json(raw)
                fields={'request_id','stream_id','expected_generation','expected_state','expected_updated_utc_ns'}
                if (type(payload) is not dict or set(payload)!=fields or payload['stream_id']!=match[2]
                    or type(payload['request_id']) is not str or not re.fullmatch('[A-Za-z0-9_-]{1,128}',payload['request_id'])
                    or payload['expected_state'] not in ('failed','canceled')):
                    raise RetryError(400,'invalid_stream_retry')
                for key in ('expected_generation','expected_updated_utc_ns'):
                    value=payload[key]
                    if type(value) is not str or not re.fullmatch('0|[1-9][0-9]{0,18}',value) or not 0<=int(value)<(1<<63):
                        raise RetryError(400,'invalid_stream_retry')
                generation=int(payload['expected_generation'])
                if generation<1:raise RetryError(400,'invalid_stream_retry')
                with service.settings_lock:
                    if service.closed or service.stop.is_set():raise RetryError(503,'service_stopping')
                    with service.cache_lock:
                        indexer_state=service.health.get('indexer',{}).get('state')
                    if indexer_state!='running':raise RetryError(503,'stream_retry_indexer_unavailable')
                    with closing(sqlite3.connect((service.root/'catalog.sqlite3').as_uri()+'?mode=rw',uri=True,timeout=2)) as db:
                        db.row_factory=sqlite3.Row
                        result=enqueue(db,match[2],dict(payload,expected_generation=generation),run_id=match[1])
                result=dict(result,request=dict(result['request']))
                for key in ('expected_generation','result_generation'):
                    if result['request'][key] is not None:result['request'][key]=str(result['request'][key])
                return self.send(202,json.dumps(result,allow_nan=False).encode())
            except RetryError as exc:
                body=json.dumps({'schema_version':1,'error_code':exc.code}).encode()
                return self.send(exc.status,body) if consumed else self.reject_unread(exc.status,body)
            except (ValueError,TypeError,KeyError,OverflowError,RecursionError):
                return self.send(400,b'{"schema_version":1,"error_code":"invalid_stream_retry"}')
            except sqlite3.Error:
                return self.send(503,b'{"schema_version":1,"error_code":"stream_retry_storage_unavailable"}')

        def video_investigation_error(self, exc):
            if isinstance(exc, InvestigationError):
                status,code=exc.status,exc.code
            elif isinstance(exc,(OSError,sqlite3.Error)):
                status,code=503,'video_investigation_storage_unavailable'
            else:
                status,code=400,'invalid_video_investigation_request'
            return self.send(status,json.dumps({'schema_version':1,'error_code':code}).encode())

        def video_investigation_get(self):
            if service.stop.is_set() or service.closed:
                return self.send(503,b'{"schema_version":1,"error_code":"service_stopping"}')
            try:
                url=urlsplit(self.path)
                query=parse_qs(url.query,keep_blank_values=True,max_num_fields=3)
                if any(len(values)!=1 for values in query.values()):
                    raise ValueError()
                query={key:values[0] for key,values in query.items()}
                if url.path=='/api/v1/video/frames':
                    if query.keys()-{'segment_id','offset','limit'} or 'segment_id' not in query:
                        raise ValueError()
                    result=investigation.frames(query['segment_id'],offset=int(query.get('offset','0')),
                                                limit=int(query.get('limit','50')))
                elif url.path=='/api/v1/video/alignments':
                    if query.keys()-{'limit','cursor'}:raise ValueError()
                    result=investigation.list(limit=int(query.get('limit','20')),cursor=query.get('cursor'))
                else:
                    if set(query)!={'revision','sha256'}:raise ValueError()
                    result=investigation.get(url.path[len('/api/v1/video/alignments/'):],
                        int(query['revision']),query['sha256'])
                return self.send(200,json.dumps(result,allow_nan=False).encode())
            except (InvestigationError,ValueError,TypeError,KeyError,OverflowError,RecursionError,OSError,sqlite3.Error) as exc:
                return self.video_investigation_error(exc)

        def video_investigation_post(self):
            if service.stop.is_set() or service.closed:
                return self.reject_unread(503,b'{"schema_version":1,"error_code":"service_stopping"}')
            try:
                length=int(self.headers.get('Content-Length','0'))
                if not 0<length<=32768:
                    return self.reject_unread(400,b'{"schema_version":1,"error_code":"invalid_request_size"}')
                encoded=self.rfile.read(length)
                if len(encoded)!=length:raise ValueError()
                payload=strict_json(encoded)
                operation={'/api/v1/video/alignments':investigation.create,
                           '/api/v1/video/map':investigation.map,
                           '/api/v1/video/associate':investigation.associate,
                           '/api/v1/video/preservations':service.media.submit}[self.path]
                result=operation(payload)
                return self.send(200,json.dumps(result,allow_nan=False).encode())
            except (InvestigationError,ValueError,TypeError,KeyError,OverflowError,RecursionError,OSError,sqlite3.Error) as exc:
                return self.video_investigation_error(exc)

        def media_get(self):
            if service.stop.is_set() or service.closed:
                return self.send(503,b'{"schema_version":1,"error_code":"service_stopping"}')
            try:
                url=urlsplit(self.path);query=parse_qs(url.query,keep_blank_values=True,max_num_fields=2)
                if any(len(v)!=1 for v in query.values()):raise ValueError()
                if url.path=='/api/v1/video/media-tools':
                    if query:raise ValueError()
                    result=service.media.tools_snapshot()
                elif url.path=='/api/v1/video/preservations':
                    if query.keys()-{'limit','cursor'}:raise ValueError()
                    result=service.media.page(int(query.get('limit',['20'])[0]),query.get('cursor',[None])[0])
                else:
                    if query:raise ValueError()
                    result=service.media.get(url.path[len('/api/v1/video/preservations/'):])
                return self.send(200,json.dumps(result,allow_nan=False).encode())
            except (InvestigationError,OSError,ValueError,TypeError,KeyError) as exc:
                return self.video_investigation_error(exc)

        def do_HEAD(self):
            if not self.allowed_host():return self.send(403,b'{}')
            if urlsplit(self.path).path.startswith('/api/v1/video/media/'):
                if '/logs' in urlsplit(self.path).path:return self.incident_log_request(head=True)
                return self.media_stream(head=True)
            self.send_response(404);self.send_header('Content-Length','0');self.end_headers()

        def media_stream(self,head=False):
            stream=None
            try:
                if service.stop.is_set() or service.closed:raise MediaError('service_stopping',503)
                url=urlsplit(self.path)
                if url.query:raise ValueError()
                parts=url.path[len('/api/v1/video/media/'):].split('/')
                if len(parts)>2 or (len(parts)==2 and parts[1]!='sidecar'):raise ValueError()
                sidecar=len(parts)==2
                stream,size=service.media.open_item(parts[0],sidecar)
                start,end,status=0,size-1,200
                value=self.headers.get('Range')
                if value is not None:
                    import re
                    match=re.fullmatch(r'bytes=(\d*)-(\d*)',value)
                    if match is None or not any(match.groups()):raise MediaError('invalid_media_range',416)
                    a,b=match.groups()
                    if a:
                        start=int(a);end=min(int(b),size-1) if b else size-1
                    else:
                        count=int(b);start=max(0,size-count)
                        if count==0:raise MediaError('invalid_media_range',416)
                    if start>=size or end<start:raise MediaError('invalid_media_range',416)
                    status=206
                self.send_response(status)
                self.send_header('Content-Type','application/json' if sidecar else 'video/mp4')
                self.send_header('Content-Length',str(end-start+1))
                self.send_header('Accept-Ranges','bytes');self.send_header('X-Content-Type-Options','nosniff')
                self.send_header('Cache-Control','no-store')
                if sidecar:self.send_header('Content-Disposition',f'attachment; filename="{parts[0]}.json"')
                if status==206:self.send_header('Content-Range',f'bytes {start}-{end}/{size}')
                self.end_headers()
                if not head:
                    stream.seek(start);remaining=end-start+1
                    while remaining:
                        block=stream.read(min(65536,remaining))
                        if not block:break
                        self.wfile.write(block);remaining-=len(block)
            except (BrokenPipeError,ConnectionResetError,TimeoutError):pass
            except (InvestigationError,OSError,ValueError,TypeError,KeyError) as exc:
                return self.video_investigation_error(exc)
            finally:
                if stream is not None:stream.close()

        def incident_log_request(self,head=False):
            started=False
            try:
                url=urlsplit(self.path)
                if url.query:raise LogError('invalid_incident_log_query')
                parts=url.path[len('/api/v1/video/media/'):].split('/')
                if len(parts) not in (2,3) or parts[1]!='logs':raise LogError('invalid_incident_log_route')
                if len(parts)==2:
                    if head:raise LogError('invalid_incident_log_route',405)
                    result=incident_logs.metadata(parts[0])
                    return self.send(200,json.dumps(result,allow_nan=False).encode())
                if len(self.headers.get_all('Range',[]))>1:raise LogError('invalid_incident_log_range',416)
                with incident_logs.open(parts[0],parts[2]) as original:
                    size=original.receipt['size_bytes']
                    start,end,status=byte_range(self.headers.get('Range'),size)
                    self.send_response(status)
                    self.send_header('Content-Type','application/octet-stream')
                    self.send_header('Content-Length',str(end-start+1))
                    self.send_header('Content-Disposition',f'attachment; filename="{original.receipt["sha256"]}{original.suffix}"')
                    self.send_header('Accept-Ranges','bytes');self.send_header('Cache-Control','no-store')
                    self.send_header('X-Content-Type-Options','nosniff')
                    if status==206:self.send_header('Content-Range',f'bytes {start}-{end}/{size}')
                    self.end_headers();started=True
                    if not head:
                        original.seek(start);remaining=end-start+1
                        while remaining:
                            block=original.read(min(65536,remaining))
                            if not block:raise LogError('incident_log_evidence_conflict',409)
                            self.wfile.write(block);remaining-=len(block)
            except (BrokenPipeError,ConnectionResetError,TimeoutError):
                self.close_connection=True
            except (InvestigationError,OSError,ValueError,TypeError,KeyError,sqlite3.Error) as exc:
                if started:self.close_connection=True
                else:return self.video_investigation_error(exc)

        def review_post(self):
            actions={'assignments':'assign_component','maintenance':'record_maintenance','baselines':'approve_baseline',
                     'findings':'review_finding','bundles':'regression_bundle','analysis-plans':'record_analysis_plan'}
            action=self.path[len('/api/v1/review/'):]
            if action not in actions:
                return self.reject_unread(404,b'{}')
            if service.stop.is_set() or service.closed:
                return self.reject_unread(503,b'{"error_code":"service_stopping"}')
            try:
                length=int(self.headers.get('Content-Length','0'))
                if not 0 < length <= 16384:
                    return self.reject_unread(400,b'{"error_code":"invalid_request_size"}')
                body=self.rfile.read(length)
                if len(body)!=length:raise ValueError('Incomplete review body')
                payload=strict_json(body)
                if not isinstance(payload,dict):
                    raise ValueError('Expected a JSON object')
                with service.settings_lock:
                    if service.stop.is_set() or service.closed:
                        return self.send(503,b'{"error_code":"service_stopping"}')
                    with closing(sqlite3.connect(service.root/'catalog.sqlite3',timeout=2)) as db:
                        result=getattr(ReviewStore(db),actions[action])(payload)
                return self.send(200,json.dumps(result,allow_nan=False).encode())
            except (ValueError,TypeError,KeyError,OverflowError,RecursionError) as exc:
                return self.send(400,b'{"error_code":"invalid_review"}')
            except sqlite3.Error:
                return self.send(503,b'{"error_code":"review_storage_unavailable"}')

        def queue_post(self):
            try:
                length=int(self.headers.get('Content-Length','0'))
                if not 0 < length <= 2048:
                    raise ValueError('Invalid request size')
                payload=json.loads(self.rfile.read(length))
                if not isinstance(payload,dict):
                    raise ValueError('Expected JSON object')
                if self.path in ('/api/v1/collector/pause','/api/v1/collector/resume'):
                    if payload:
                        raise ValueError('Unexpected fields')
                    service.set_paused(self.path.endswith('/pause'))
                    return self.send(200,b'{"schema_version":1,"state":"saved"}')
                parts=self.path.split('/')
                if len(parts)!=6 or parts[:4]!=['','api','v1','transfers']:
                    return self.send(404,b'{}')
                identity,action=parts[4:]
                if action=='retry' and not payload:
                    service.retry_errors(identity)
                elif action=='priority' and not payload.keys()-{'priority','urgent'}:
                    service.set_priority(identity,payload['priority'],payload.get('urgent',False))
                else:
                    raise ValueError('Invalid transfer action')
                self.send(202,b'{"schema_version":1,"state":"pending"}')
            except (ValueError,TypeError,KeyError,OverflowError,RecursionError):
                self.send(400,b'{"schema_version":1,"error_code":"invalid_control","error":"Check transfer identity and action fields"}')
            except sqlite3.Error:
                self.send(503,b'{"schema_version":1,"error_code":"settings_write_failed","error":"Preference was not saved"}')

    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    httpd.daemon_threads = True
    return httpd


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, help="Versioned JSON configuration; CLI options override its values")
    parser.add_argument("--port", type=int)
    parser.add_argument("--data-dir")
    parser.add_argument("--idle-delay", type=float)
    parser.add_argument('--source-config',type=Path,help='Explicit SFTP source configuration; enables live transfer')
    parser.add_argument('--nt-host',help='Explicit authoritative status endpoint; required with --source-config')
    parser.add_argument('--nt-port',type=int,help='Explicit authoritative NT port; required with --source-config')
    parser.add_argument('--wpilib-install',type=Path,help='Pinned Alpha 7 installation for native status reader')
    parser.add_argument('--offline',action='store_true',help='No robot connection: logs come only from Import logs')
    parser.add_argument('--rewind-config',type=Path,help='Explicit private Limelight4 Rewind configuration; opts into run-end save requests')
    parser.add_argument('--video-config',type=Path,help='Private explicit video JSON; opts into independent recording')
    parser.add_argument('--marker-config',type=Path,help='Private explicit marker endpoint and boot-aware note delivery opt-in')
    parser.add_argument('--video-media-config',type=Path,help='Explicit pinned local tools for historical media derivatives')
    parser.add_argument('--resolve-config-paths', action='store_true', help='Resolve JSON archive/destination paths against its configuration file')
    parser.add_argument('--launch-control', type=Path, help='Private launcher runtime credential; enables authenticated graceful stop')
    args = parser.parse_args(argv)
    try:
        config = Config.load(args.config, resolve_paths=args.resolve_config_paths, port=args.port, data_dir=args.data_dir, idle_delay=args.idle_delay)
        try:
            rewind_config=load_rewind_config(args.rewind_config)
        except ValueError:
            parser.error('Invalid private Rewind configuration; check explicit endpoint, identity and bounds')
        marker_config=load_marker_config(args.marker_config) if args.marker_config is not None else None
        video_config=load_video_config(args.video_config) if args.video_config is not None else None
        video_media_config=load_media_config(args.video_media_config) if args.video_media_config is not None else None
    except ConfigError as exc:
        parser.error(str(exc))
    except RecordingError:
        parser.error('Invalid private video configuration; check --video-config schema, paths, explicit input and bounds')
    except MarkerError:
        parser.error('Invalid private marker configuration; check explicit identity, endpoint, runtime and bounds')
    except MediaError:
        parser.error('Invalid local media tools configuration; check --video-media-config paths, binary pins and bounds')
    service = None
    source = None
    httpd = None
    shutdown = threading.Event()
    old_handlers = {}
    application_control = ApplicationControl(args.launch_control, shutdown) if args.launch_control else None
    try:
        if application_control is not None:
            application_control.check_available()
        if args.source_config is not None:
            from .live import configure
            explicit_idle=args.idle_delay is not None
            if args.config is not None:
                explicit_idle=explicit_idle or 'idle_delay' in json.loads(args.config.read_text(encoding='utf-8'))
            config,source=configure(config,args.source_config,args.nt_host,args.nt_port,args.wpilib_install,
                                    idle_delay_explicit=explicit_idle)
        else:
            if args.nt_host is not None or args.nt_port is not None or args.wpilib_install is not None:
                raise ValueError('NT options require --source-config; no endpoint is inferred')
            from .demo import OfflineSource
            source = OfflineSource() if args.offline else DemoSource()
        hub_config_path = args.config.resolve() if args.config is not None else None
        service = HubService(config, source,video_config=video_config,video_media_config=video_media_config,marker_config=marker_config,rewind_config=rewind_config)
        # A pending worker retains its service and therefore this OS lease even
        # after main returns. Release only once every service worker has closed.
        service.application_control_owner = application_control
        service.config_path = hub_config_path
        # StartHub passes <profile>.runtime.json; the profile itself sits beside it.
        service.profile_path = (Path(args.launch_control).with_name(Path(args.launch_control).name.replace('.runtime.json', '.json'))
                                if args.launch_control else None)
        if config.lan_notes_port is not None:
            from .lan_notes import LanNotes
            service.lan_notes = LanNotes(Notebook(service.root / "catalog.sqlite3"), host=config.lan_notes_host, port=config.lan_notes_port)
            service.lan_notes.start()
            print(f"Phone notes on the practice network: port {config.lan_notes_port} (PIN on the admin page)", flush=True)
        httpd = create_http_server(service, source, config.port, application_control=application_control)
        httpd.timeout = 0.2
        for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
            if hasattr(signal, name):
                number = getattr(signal, name)
                old_handlers[number] = signal.signal(number, lambda *_: shutdown.set())
        if hasattr(source,'start'):
            source.start()
        service.start()
        if application_control is not None:
            application_control.publish(httpd.server_address[1])
        label=('OFFLINE — no robot connection; use Import logs' if getattr(source,'source_type','')=='offline_import_only' else None) or (('DEMO TRANSFER â€” synthetic bytes; explicit marker connection enabled' if marker_config is not None
               else 'DEMO ONLY â€” synthetic bytes, no robot connection') if isinstance(source,DemoSource) else 'LIVE READER â€” physical performance unqualified')
        print(f"{label}: http://127.0.0.1:{config.port}", flush=True)
        if not isinstance(source,DemoSource) and getattr(source,'source_type','')!='offline_import_only':
            print(f"Idle delay {config.idle_delay:g} s; freshness {config.freshness:g} s; chunk {config.chunk_size} bytes",flush=True)
        print(f"Checkpoints: {service.root}", flush=True)
        while not shutdown.is_set():
            httpd.handle_request()
        return 0
    except (OwnershipError, SchemaError, ControlError) as exc:
        print(f"Hub startup failed: {exc}", file=sys.stderr, flush=True)
        return 2
    except OSError:
        print("Hub startup failed: cannot bind loopback port or open local storage; check --port and --data-dir", file=sys.stderr, flush=True)
        return 2
    except (ValueError,RuntimeError,ImportError,subprocess.SubprocessError):
        print('Hub source startup failed: check explicit source/NT settings, pinned sftp extra and Alpha 7 native installation',file=sys.stderr,flush=True)
        return 2
    finally:
        if service is not None and getattr(service, 'lan_notes', None) is not None:
            service.lan_notes.close()
        fully_closed = service is None or service.close()
        if not fully_closed:
            _pending_shutdown_services.append(service)
            print("Shutdown pending: outstanding adapter I/O; ownership retained. See diagnostics.", file=sys.stderr, flush=True)
        if httpd is not None:
            httpd.server_close()
        if source is not None and service is None and hasattr(source,'close'):
            source.close()
        if application_control is not None and fully_closed:
            try:
                if application_control.payload is not None and not application_control.remove():
                    print("Private runtime record retained; inspect it after the hub process exits before restarting.", file=sys.stderr, flush=True)
            finally:
                application_control.close()
        for number, handler in old_handlers.items():
            signal.signal(number, handler)


if __name__ == "__main__":
    raise SystemExit(main())
