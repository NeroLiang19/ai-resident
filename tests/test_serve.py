"""The loopback preview server must never serve anything outside the release."""

import http.client
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock

from resident.config import Paths, ResidentError
from resident.serve import create_server
from resident.storage import activate


HOME = '<!doctype html><html><p>home</p></html>'
ROOM = '<!doctype html><html><p>room</p></html>'


class ServeTests(unittest.TestCase):
    def setUp(self):
        if os.name == 'nt':
            # The text pointer keeps this test runnable without symlink privileges.
            pointer = mock.patch.dict(os.environ, {'RESIDENT_WINDOWS_POINTER': '1'})
            pointer.start()
            self.addCleanup(pointer.stop)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.paths = Paths(self.root)
        self.release = self.paths.releases / '001-abcdef12'
        (self.release / 'room').mkdir(parents=True)
        (self.release / 'index.html').write_text(HOME, encoding='utf-8')
        (self.release / 'style.css').write_text('body{margin:0}', encoding='utf-8')
        (self.release / 'note.txt').write_text('plain', encoding='utf-8')
        (self.release / 'room' / 'index.html').write_text(ROOM, encoding='utf-8')
        (self.release / 'secret.bin').write_bytes(b'\x00\x01')
        (self.release / '.hidden').write_text('nope', encoding='utf-8')
        (self.root / 'state.json').write_text('{"outside": "state"}', encoding='utf-8')
        activate(self.paths, self.release)
        self.server = create_server(self.paths, '127.0.0.1', 0)
        thread = threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, host=None):
        connection = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=15)
        try:
            connection.request(method, path, headers={'Host': host} if host is not None else {})
            response = connection.getresponse()
            return response.status, {name.lower(): value for name, value in response.getheaders()}, response.read()
        finally:
            connection.close()

    def test_release_files_are_served_with_security_headers(self):
        status, headers, body = self.request('GET', '/')
        self.assertEqual(status, 200)
        self.assertEqual(body.decode('utf-8'), HOME)
        self.assertEqual(headers['content-type'], 'text/html; charset=utf-8')
        self.assertEqual(headers['content-length'], str(len(HOME.encode('utf-8'))))
        policy = headers['content-security-policy']
        for directive in ("default-src 'none'", "script-src 'self'", "base-uri 'none'",
                          "form-action 'none'", "frame-ancestors 'none'"):
            self.assertIn(directive, policy)
        self.assertEqual(headers['x-content-type-options'], 'nosniff')
        self.assertEqual(headers['referrer-policy'], 'no-referrer')
        self.assertEqual(headers['cache-control'], 'no-cache, no-transform')
        self.assertEqual(self.request('GET', '/style.css')[1]['content-type'], 'text/css; charset=utf-8')
        self.assertEqual(self.request('GET', '/note.txt')[0], 200)

    def test_directory_redirects_to_slash_then_serves_its_index(self):
        status, headers, _ = self.request('GET', '/room')
        self.assertEqual((status, headers['location']), (301, '/room/'))
        status, _, body = self.request('GET', '/room/')
        self.assertEqual((status, body.decode('utf-8')), (200, ROOM))

    def test_unpublished_extensions_and_dot_paths_are_missing(self):
        for path in ('/secret.bin', '/.hidden', '/room/.hidden', '/state.json', '/missing.html'):
            with self.subTest(path=path):
                self.assertEqual(self.request('GET', path)[0], 404)

    def test_windows_drive_and_colon_paths_are_refused(self):
        for path in ('/C:/Windows/win.ini', '/C%3A/state.json', '/C:/', '/room/C:/x.html',
                     '/file:name.html', '/%3A/state.json'):
            with self.subTest(path=path):
                status, _, body = self.request('GET', path)
                self.assertEqual(status, 404)
                self.assertNotIn(b'outside', body)

    def test_traversal_in_any_encoding_is_refused(self):
        for path in ('/../state.json', '/room/../../state.json', '/%2e%2e/state.json',
                     '/..%2fstate.json', '/%2e%2e%2fstate.json', '/room/%2e%2e/%2e%2e/state.json',
                     '/./../state.json', '/room%5c..%5cstate.json', '/%2E%2E/state.json'):
            with self.subTest(path=path):
                status, _, body = self.request('GET', path)
                self.assertEqual(status, 404)
                self.assertNotIn(b'outside', body)

    def test_write_methods_are_rejected(self):
        for method in ('POST', 'PUT', 'DELETE', 'PATCH'):
            with self.subTest(method=method):
                status, headers, _ = self.request(method, '/')
                self.assertEqual(status, 405)
                self.assertEqual(headers['allow'], 'GET, HEAD')

    def test_requests_naming_another_host_are_refused(self):
        for host in ('evil.example', 'example.com:8765', '192.0.2.10', '127.0.0.1.evil.example',
                     '', '[2001:db8::1]:8765'):
            with self.subTest(host=host):
                status, _, body = self.request('GET', '/', host=host)
                self.assertEqual(status, 421)
                self.assertNotIn(b'home', body)
        self.assertEqual(self.request('POST', '/', host='evil.example')[0], 421)
        port = self.server.server_port
        for host in (f'127.0.0.1:{port}', 'localhost', 'LOCALHOST', f'[::1]:{port}', '::1'):
            with self.subTest(host=host):
                self.assertEqual(self.request('GET', '/', host=host)[0], 200)

    def test_directory_redirect_keeps_the_original_encoding(self):
        spaced = self.release / 'my room'
        spaced.mkdir()
        (spaced / 'index.html').write_text(ROOM, encoding='utf-8')
        status, headers, _ = self.request('GET', '/my%20room')
        self.assertEqual((status, headers['location']), (301, '/my%20room/'))
        status, _, body = self.request('GET', '/my%20room/')
        self.assertEqual((status, body.decode('utf-8')), (200, ROOM))

    def test_head_returns_headers_without_a_body(self):
        status, headers, body = self.request('HEAD', '/')
        self.assertEqual(status, 200)
        self.assertEqual(headers['content-length'], str(len(HOME.encode('utf-8'))))
        self.assertEqual(body, b'')

    def test_no_published_release_is_service_unavailable(self):
        self.paths.current.unlink()
        status, _, body = self.request('GET', '/')
        self.assertEqual(status, 503)
        self.assertNotIn(b'home', body)

    def test_broken_pointer_is_service_unavailable(self):
        if os.name == 'nt':
            self.paths.current.write_text('releases/not-a-release', encoding='ascii')
        else:
            self.paths.current.unlink()
            self.paths.current.symlink_to(Path('releases') / 'not-a-release', target_is_directory=True)
        self.assertEqual(self.request('GET', '/')[0], 503)

    def test_link_inside_the_release_cannot_escape(self):
        try:
            os.symlink(self.root / 'state.json', self.release / 'escape.txt')
        except (OSError, NotImplementedError):
            self.skipTest('filesystem does not grant symlink creation privileges')
        status, _, body = self.request('GET', '/escape.txt')
        self.assertEqual(status, 404)
        self.assertNotIn(b'outside', body)

    def test_only_loopback_addresses_are_accepted(self):
        for host in ('0.0.0.0', '::', '192.0.2.10', 'example.com'):
            with self.subTest(host=host), self.assertRaises(ResidentError):
                create_server(self.paths, host, 0)


if __name__ == '__main__':
    unittest.main()
