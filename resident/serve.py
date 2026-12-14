"""A loopback-only static server for the published release.

This is the local stand-in for the reverse proxy a public deployment uses. It
serves exactly one directory, the release that ``current`` points at, and it
refuses everything else: other methods, dot paths, traversal, links that leave
the release, and files whose extension the resident is not allowed to publish.
"""

import http.server
from pathlib import Path
import shutil
import socket
import stat
import urllib.parse

from resident.config import ResidentError
from resident.storage import current_release


LOOPBACK_HOSTS = {'127.0.0.1', 'localhost', '::1'}
CONTENT_TYPES = {
    '.html': 'text/html; charset=utf-8',
    '.css': 'text/css; charset=utf-8',
    '.js': 'application/javascript; charset=utf-8',
    '.mjs': 'application/javascript; charset=utf-8',
    '.json': 'application/json; charset=utf-8',
    '.svg': 'image/svg+xml',
    '.txt': 'text/plain; charset=utf-8',
    '.md': 'text/plain; charset=utf-8',
}
SECURITY_HEADERS = (
    ('Content-Security-Policy', "default-src 'none'; script-src 'self'; style-src 'self' "
                               "'unsafe-inline'; img-src 'self' data:; font-src 'self'; "
                               "media-src 'self'; connect-src 'self'; base-uri 'none'; "
                               "form-action 'none'; frame-ancestors 'none'"),
    ('X-Content-Type-Options', 'nosniff'),
    ('Referrer-Policy', 'no-referrer'),
    ('Cache-Control', 'no-cache, no-transform'),
)
CHUNK = 64 * 1024


def _segments(raw_path):
    """Decode a request path into safe path segments, or return None."""
    try:
        text = urllib.parse.unquote(raw_path, errors='strict')
    except UnicodeDecodeError:
        return None
    if '\x00' in text or '\\' in text:
        return None
    parts = []
    for part in text.split('/'):
        if part in ('', '.'):
            continue
        # Dot paths cover both traversal and hidden files, as the proxy rule does.
        # A colon is how Windows spells a drive, and joining such a part would
        # replace the release root instead of extending it. Published site paths
        # never contain one, so refusing is free.
        if part.startswith('.') or any(ord(char) < 32 or ord(char) == 127 or char in '?#:'
                                       for char in part):
            return None
        parts.append(part)
    return parts


def _host_is_loopback(value):
    """Only this machine's own names may appear in the Host header."""
    if not value:
        return False
    host = value.strip()
    if host.startswith('['):
        end = host.find(']')
        return end > 1 and host[1:end] in LOOPBACK_HOSTS
    if host.count(':') > 1:
        return host in LOOPBACK_HOSTS
    if ':' in host:
        host = host.rsplit(':', 1)[0]
    return host.lower() in LOOPBACK_HOSTS


def locate(paths, raw_path):
    """Map a request path to ('ok', file, type), ('redirect', url, None),
    ('missing', None, None) or ('unavailable', None, None)."""
    parts = _segments(raw_path)
    if parts is None:
        return 'missing', None, None
    if not parts:
        raw_path = '/'
    name = current_release(paths)
    if name is None:
        return 'unavailable', None, None
    try:
        root = (paths.releases / name).resolve(strict=True)
        candidate = root.joinpath(*parts).resolve(strict=True)
    except OSError:
        return 'missing', None, None
    if candidate != root and not candidate.is_relative_to(root):
        return 'missing', None, None
    if candidate.is_dir():
        if not raw_path.endswith('/'):
            # Redirect to the original spelling plus a slash, so the index page
            # resolves its relative links against the directory it lives in.
            return 'redirect', raw_path + '/', None
        candidate = candidate / 'index.html'
    try:
        info = candidate.lstat()
    except OSError:
        return 'missing', None, None
    content_type = CONTENT_TYPES.get(candidate.suffix.lower())
    if content_type is None or not stat.S_ISREG(info.st_mode):
        return 'missing', None, None
    return 'ok', candidate, content_type


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = 'ai-resident'
    sys_version = ''

    def log_message(self, format, *args):
        if getattr(self.server, 'verbose', False):
            super().log_message(format, *args)

    def _respond(self, status, body=b'', content_type='text/plain; charset=utf-8', extra=()):
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        for header, value in (*SECURITY_HEADERS, *extra):
            self.send_header(header, value)
        self.end_headers()
        if self.command != 'HEAD' and body:
            self.wfile.write(body)

    def _local_request(self):
        """Answer only requests that name this machine; this blocks rebinding."""
        if _host_is_loopback(self.headers.get('Host')):
            return True
        self._respond(421, b'this server only answers loopback hosts\n')
        return False

    def _serve(self):
        if not self._local_request():
            return
        try:
            kind, target, content_type = locate(self.server.paths, urllib.parse.urlsplit(self.path).path)
        except ResidentError:
            self._respond(503, b'no valid release is published\n')
            return
        if kind == 'unavailable':
            self._respond(503, b'no release is published yet\n')
        elif kind == 'redirect':
            self._respond(301, b'', extra=(('Location', target),))
        elif kind == 'missing':
            self._respond(404, b'not found\n')
        else:
            try:
                with target.open('rb') as stream:
                    size = target.stat().st_size
                    self.send_response(200)
                    self.send_header('Content-Type', content_type)
                    self.send_header('Content-Length', str(size))
                    for header, value in SECURITY_HEADERS:
                        self.send_header(header, value)
                    self.end_headers()
                    if self.command != 'HEAD':
                        shutil.copyfileobj(stream, self.wfile, CHUNK)
            except OSError:
                self._respond(404, b'not found\n')

    def do_GET(self):
        self._serve()

    def do_HEAD(self):
        self._serve()

    def _reject(self):
        if not self._local_request():
            return
        self._respond(405, b'method not allowed\n', extra=(('Allow', 'GET, HEAD'),))

    do_POST = do_PUT = do_DELETE = do_PATCH = _reject


class _LoopbackServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _LoopbackServer6(_LoopbackServer):
    address_family = socket.AF_INET6


def create_server(paths, host='127.0.0.1', port=8765, *, verbose=False):
    """Build a server bound to a loopback address only."""
    if host not in LOOPBACK_HOSTS:
        raise ResidentError('the static server only binds loopback addresses')
    server_class = _LoopbackServer6 if ':' in host else _LoopbackServer
    server = server_class((host, port), Handler)
    server.paths = paths
    server.verbose = verbose
    return server


def serve(paths, host='127.0.0.1', port=8765, *, verbose=False):
    """Serve the current release until interrupted; returns the bound port."""
    server = create_server(paths, host, port, verbose=verbose)
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return server.server_port
