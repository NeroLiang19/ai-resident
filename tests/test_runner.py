"""Exercise the real CLI against a loopback model and disposable state."""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import itertools
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import threading
import unittest

from resident.storage import command_lock


ROOT = Path(__file__).resolve().parent.parent
KEY = 'resident-test-secret-never-store-88903'
INDEX = '<!doctype html><html><a href="/_house/">日记</a><a href="/toy.html">玩具</a></html>'
TOY = '<!doctype html><html><p>转一转</p><script src="/toy.mjs"></script></html>'
SCRIPT = 'document.querySelector("p").classList.add("toy");'


def tool(name, **arguments):
    return name, arguments


def completion(*tools, prompt_tokens=10, completion_tokens=3):
    return {'usage': {'prompt_tokens': prompt_tokens, 'completion_tokens': completion_tokens},
            'choices': [{'message': {'role': 'assistant', 'content': None, 'tool_calls': [
                {'id': f'call-{index}', 'type': 'function', 'function': {
                    'name': name, 'arguments': json.dumps(args, ensure_ascii=False),
                }} for index, (name, args) in enumerate(tools)
            ]}}]}


def finish(title='第一件小玩具', diary='今天做了一个**玩具**，下次继续。'):
    return tool('finish', title=title, diary=diary)


@contextmanager
def fake_model(replies):
    queue = iter(replies)
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            requests.append(request)
            reply = next(queue, (400, b'unexpected call'))
            if self.headers.get('User-Agent', '').startswith('Python-urllib'):
                # Cloudflare-fronted gateways refuse the default urllib signature.
                reply = (403, b'error code: 1010')
            elif callable(reply):
                reply = reply(self.headers.get('Authorization', ''), request)
            if isinstance(reply, tuple):
                status, data = reply
            else:
                status, data = 200, json.dumps(reply).encode('utf-8')
            self.send_response(status, data.decode('ascii') if status >= 400 else None)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01})
        thread.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}/v1', requests
        finally:
            server.shutdown()
            thread.join()


def snapshot(root):
    return {path.relative_to(root).as_posix(): path.read_bytes()
            for path in root.rglob('*') if path.is_file()}


class RunnerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / 'home'
        self.pointer = self.root / 'current'
        self.env = {key: value for key, value in os.environ.items() if not key.startswith('RESIDENT_')}
        self.env.update(PYTHONIOENCODING='utf-8', RESIDENT_HTTP_BACKOFF_SECONDS='0',
                        RESIDENT_HTTP_TIMEOUT_SECONDS='3')
        if os.name == 'nt':
            self.env['RESIDENT_WINDOWS_POINTER'] = '1'
        self.cli('init')

    def cli(self, *args, code=0, **env):
        result = subprocess.run([sys.executable, str(ROOT / 'resident' / 'run.py'),
                                 '--state-dir', str(self.root), *args], cwd=ROOT,
                                env={**self.env, **env}, capture_output=True, text=True,
                                encoding='utf-8', timeout=15)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def model_wake(self, base, code=0, **env):
        return self.cli('wake', code=code, RESIDENT_API_BASE=base,
                        RESIDENT_API_KEY=KEY, RESIDENT_MODEL='test', **env)

    def state(self):
        return json.loads((self.root / 'state.json').read_text(encoding='utf-8'))

    def target(self):
        relative = self.pointer.read_text(encoding='ascii') if os.name == 'nt' else self.pointer.readlink()
        return self.root / relative

    def published(self):
        return snapshot(self.home), self.target(), snapshot(self.target())

    def git(self, *args):
        return subprocess.check_output(['git', '-C', str(self.home), *args], encoding='utf-8').strip()

    def add_toy(self):
        return completion(tool('write_file', path='toy.html', content=TOY),
                          tool('write_file', path='toy.mjs', content=SCRIPT),
                          tool('write_file', path='index.html', content=INDEX),
                          tool('write_notes', content='下次做一个钟。'), finish())

    def test_init_idempotent_and_status(self):
        before = self.published(), self.state()
        self.cli('init')
        self.assertEqual((self.published(), self.state()), before)
        result = json.loads(self.cli('status'))
        self.assertEqual(result, {'day': 0, 'last_result': 'initialized',
                                  'current_release': self.target().name, 'paused': False, 'total_tokens': 0})
        self.assertEqual(self.git('rev-list', '--count', 'HEAD'), '1')
        self.assertIn('空房间', (self.target() / 'index.html').read_text(encoding='utf-8'))
        self.assertIn('日记还没有开始', (self.target() / '_house' / 'index.html').read_text(encoding='utf-8'))

    def test_wake_commits_and_publishes_a_full_day(self):
        before = self.target()
        with fake_model([self.add_toy()]) as (base, _):
            self.model_wake(base)
        self.assertEqual(self.git('log', '-1', '--format=%an %ae %s'), 'resident resident@localhost Wake on day 1')
        self.assertEqual(self.git('rev-list', '--count', 'HEAD'), '2')
        self.assertEqual(self.git('status', '--porcelain'), '')
        self.assertEqual((self.home / 'site' / 'toy.mjs').read_text(encoding='utf-8'), SCRIPT)
        self.assertEqual((self.home / 'site' / 'toy.html').read_text(encoding='utf-8'), TOY)
        self.assertEqual((self.home / 'site' / 'index.html').read_text(encoding='utf-8'), INDEX)
        self.assertIn('第一件小玩具', (self.home / 'diary' / 'day-001.md').read_text(encoding='utf-8'))
        self.assertEqual((self.home / 'notes.md').read_text(encoding='utf-8'), '下次做一个钟。')
        self.assertNotEqual(before, self.target())
        self.assertFalse((before / 'toy.html').exists())
        for name in ('toy.html', 'toy.mjs', 'index.html'):
            self.assertEqual((self.target() / name).read_bytes(), (self.home / 'site' / name).read_bytes())
        house = (self.target() / '_house' / 'index.html').read_text(encoding='utf-8')
        for value in ('id="day-001"', '第 1 天', '<time datetime=', '第一件小玩具', '<strong>玩具</strong>'):
            self.assertIn(value, house)
        self.assertEqual(self.state()['day'], 1)
        self.assertEqual(self.state()['total_tokens'], 13)
        self.assertEqual(self.state()['last_result'], 'success')
        log = next((self.root / 'runs').glob('*.jsonl'))
        records = [json.loads(line) for line in log.read_text(encoding='utf-8').splitlines()]
        write = next(record for record in records if record.get('path') == 'toy.mjs')
        self.assertEqual((write['tool'], write['bytes']), ('write_file', len(SCRIPT.encode())))
        entry = next(record for record in records if record.get('tool') == 'finish')
        self.assertEqual(entry['title'], '第一件小玩具')
        self.assertNotIn('content', write)
        self.assertNotIn('diary', entry)
        self.assertEqual(records[-1]['total_tokens'], 13)

    def test_next_wake_reads_diary_notes_and_staged_files(self):
        with fake_model([self.add_toy()]) as (base, _):
            self.model_wake(base)
        def second_reply(_authorization, request):
            messages = request['messages']
            context = json.loads(messages[1]['content'])
            tool_result = json.loads(messages[-1]['content'])
            can_finish = ('第 2 次醒来' in context['今天'] and re.search(r'入住第 \d+ 天', context['今天'])
                          and all(context['今天'][:match.start()].endswith('入住')
                                  for match in re.finditer(r'第 \d+ 天', context['今天']))
                          and '玩具' in context['日记（最近的在前）'][0]['正文']
                          and context['长期笔记'] == '下次做一个钟。' and 'toy.mjs' in context['文件（路径及字节数）']
                          and tool_result['content'] == SCRIPT[:8] and tool_result['truncated'])
            return completion(finish('钟走了一步')) if can_finish else (422, b'missing prior context')
        with fake_model([completion(tool('read_file', path='toy.mjs')), second_reply]) as (base, _):
            self.model_wake(base, RESIDENT_READ_CHARS='8')
        self.assertIn('钟走了一步', (self.home / 'diary' / 'day-002.md').read_text(encoding='utf-8'))
        self.assertEqual(self.state()['total_tokens'], 39)

    def test_two_wakes_on_one_day_share_a_single_residence_day(self):
        with fake_model([self.add_toy()]) as (first_base, first_requests):
            self.model_wake(first_base)
        with fake_model([completion(finish('同一天的第二次'))]) as (second_base, second_requests):
            self.model_wake(second_base)
        first = json.loads(first_requests[0]['messages'][1]['content'])
        second = json.loads(second_requests[0]['messages'][1]['content'])
        self.assertIn('第 1 次醒来', first['今天'])
        self.assertIn('第 2 次醒来', second['今天'])
        self.assertRegex(first['现在'], r'^北京时间 \d{4}-\d{2}-\d{2} \d{2}:\d{2}$')
        self.assertRegex(second['现在'], r'^北京时间 \d{4}-\d{2}-\d{2} \d{2}:\d{2}$')
        self.assertEqual(first['入住日期'], second['入住日期'])
        lived = re.compile(r'入住第 (\d+) 天')
        self.assertEqual(lived.search(first['今天']).group(1), lived.search(second['今天']).group(1))
        self.assertEqual([(item['条目'], item['时间']) for item in second['日记（最近的在前）']],
                         [('day-001', re.search(r'(\d{2}:\d{2})$', first['现在']).group(1))])
        house = (self.target() / '_house' / 'index.html').read_text(encoding='utf-8')
        self.assertIn('id="day-001"', house)
        self.assertIn('id="day-002"', house)
        labels = re.findall(r'第 (\d+) 次醒来 · 入住第 (\d+) 天 · <time datetime="[^"]+\+08:00">'
                            r'\d{4}-\d{2}-\d{2} \d{2}:\d{2}</time>', house)
        self.assertEqual([wake for wake, _ in labels], ['2', '1'])  # newest entry first
        self.assertEqual(len({day for _, day in labels}), 1)
        for match in re.finditer(r'第 \d+ 天', house):
            self.assertTrue(house[:match.start()].endswith('入住'))
        self.assertIn('每天醒来三次', house)

    def test_validation_feedback_allows_repair(self):
        def repair(_authorization, request):
            feedback = json.loads(request['messages'][-1]['content'])
            if 'toy.html: inline script' not in feedback.get('error', ''):
                return 422, b'validation details missing'
            return completion(tool('write_file', path='toy.html', content='<p>已修好</p>'), finish())
        with fake_model([completion(tool('write_file', path='toy.html', content='<script>alert(1)</script>'),
                                    finish()), repair]) as (base, _):
            self.model_wake(base)
        self.assertEqual((self.target() / 'toy.html').read_text(encoding='utf-8'), '<p>已修好</p>')
        self.assertEqual(self.state()['total_tokens'], 26)
        log = next((self.root / 'runs').glob('*.jsonl'))
        records = [json.loads(line) for line in log.read_text(encoding='utf-8').splitlines()]
        self.assertTrue(any('toy.html: inline script' in record.get('error', '') for record in records))

    def assert_no_publication(self, before, result):
        self.assertEqual(self.published(), before)
        self.assertEqual(self.state()['day'], 0)
        self.assertEqual(self.state()['last_result'], result)

    def test_round_budget_leaves_all_bytes_unchanged(self):
        before = self.published()
        with fake_model([completion(tool('write_file', path='toy.html', content=TOY),
                                    tool('write_notes', content='pending'))]) as (base, _):
            self.model_wake(base, code=1, RESIDENT_ROUNDS='1')
        self.assert_no_publication(before, 'tool round limit exhausted')
        self.assertEqual(self.state()['total_tokens'], 13)

    def test_over_budget_reply_can_finish_without_another_request(self):
        with fake_model([self.add_toy()]) as (base, _):
            self.model_wake(base, RESIDENT_TOKENS='12')
        self.assertEqual(self.state()['day'], 1)
        self.assertEqual(self.state()['total_tokens'], 13)
        self.assertTrue((self.target() / 'toy.html').is_file())

    def test_over_budget_without_finish_leaves_all_bytes_unchanged(self):
        before = self.published()
        with fake_model([completion(tool('write_file', path='toy.html', content=TOY))]) as (base, _):
            self.model_wake(base, code=1, RESIDENT_TOKENS='12')
        self.assert_no_publication(before, 'token budget exhausted')
        self.assertEqual(self.state()['total_tokens'], 13)

    def test_wall_clock_budget_stops_before_next_request(self):
        before = self.published()
        def slow_reply(_authorization, _request):
            # Hold the local response longer than this test's one-second budget.
            threading.Event().wait(1.05)
            return completion(tool('write_file', path='toy.html', content=TOY))
        with fake_model([slow_reply]) as (base, _):
            self.model_wake(base, code=1, RESIDENT_WAKE_TIMEOUT_SECONDS='1')
        self.assert_no_publication(before, 'wake time limit exhausted')
        self.assertEqual(self.state()['total_tokens'], 13)

    def test_exact_token_exhaustion_discards_staging(self):
        before = self.published()
        with fake_model([completion(tool('write_file', path='toy.html', content=TOY))]) as (base, _):
            self.model_wake(base, code=1, RESIDENT_TOKENS='13')
        self.assert_no_publication(before, 'token budget exhausted')
        self.assertEqual(self.state()['total_tokens'], 13)

    def test_validation_never_passes_leaves_all_bytes_unchanged(self):
        before = self.published()
        with fake_model([completion(tool('delete_file', path='index.html'), finish()),
                         completion(finish())]) as (base, _):
            self.model_wake(base, code=1, RESIDENT_ROUNDS='2')
        self.assert_no_publication(before, 'tool round limit exhausted')
        self.assertEqual(self.state()['total_tokens'], 26)

    def test_paused_and_missing_config_leave_entire_state_unchanged(self):
        flag = self.root / 'PAUSED'
        flag.write_bytes(b'hold')
        before = self.published(), snapshot(self.root)
        self.assertIn('paused', self.model_wake('http://127.0.0.1:1/v1', code=3))
        self.assertTrue(json.loads(self.cli('status'))['paused'])
        self.assertEqual((self.published(), snapshot(self.root)), before)
        flag.unlink()
        before = self.published(), snapshot(self.root)
        self.assertIn('missing', self.cli('wake', code=4))
        self.assertEqual((self.published(), snapshot(self.root)), before)

    def test_concurrent_cli_cannot_enter_while_lock_is_held(self):
        before = self.published(), snapshot(self.root)
        with command_lock(self.root):
            self.assertIn('lock', self.model_wake('http://127.0.0.1:1/v1', code=5))
            self.assertEqual(json.loads(self.cli('status'))['day'], 0)
        self.assertEqual((self.published(), snapshot(self.root)), before)
        with fake_model([self.add_toy()]) as (base, _):
            self.model_wake(base)
        self.assertEqual(self.state()['day'], 1)

    def test_next_mutation_sweeps_crash_temps_and_keeps_recovery_backup(self):
        before = self.published()
        staging = self.root / '.wake-1234abcd'
        staging.mkdir()
        draft = self.root / 'releases' / '.build-1234abcd'
        draft.mkdir()
        spare_pointer = self.root / f'.current-{"a" * 32}'
        spare_pointer.write_text('temporary', encoding='ascii')
        spare_state = self.root / f'.state-{"a" * 32}.tmp'
        spare_state.write_text('temporary', encoding='ascii')
        recovery = self.root / '.wake-5678abcd' / 'backup'
        recovery.mkdir(parents=True)
        (recovery / 'notes.md').write_bytes(b'previous home')
        self.cli('publish')
        self.assertEqual(self.published(), before)
        for stale in (staging, draft, spare_pointer, spare_state):
            self.assertFalse(stale.exists(), stale)
        self.assertEqual((recovery / 'notes.md').read_bytes(), b'previous home')

    def test_interrupt_during_model_loop_cleans_stage_and_preserves_publication(self):
        before = self.published()
        script = '''
import signal
from resident.client import Client
from resident.run import main
complete = Client.complete
def interrupted(self, messages, *args):
    if len(messages) > 2:
        signal.raise_signal(signal.SIGTERM)
    return complete(self, messages, *args)
Client.complete = interrupted
raise SystemExit(main())
'''
        with fake_model([completion(tool('write_file', path='toy.html', content=TOY))]) as (base, _):
            env = {**self.env, 'RESIDENT_API_BASE': base, 'RESIDENT_API_KEY': KEY, 'RESIDENT_MODEL': 'test'}
            result = subprocess.run([sys.executable, '-c', script, '--state-dir', str(self.root), 'wake'],
                                    cwd=ROOT, env=env, capture_output=True, text=True, encoding='utf-8', timeout=15)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('resident command interrupted', result.stdout)
        self.assert_no_publication(before, 'resident command interrupted')
        self.assertEqual(list(self.root.glob('.wake-*')), [])
        self.assertEqual(self.state()['total_tokens'], 13)

    def test_rollback_makes_a_revert_commit_and_keeps_a_notice(self):
        initial = self.target()
        with fake_model([self.add_toy(), completion(tool('delete_file', path='toy.html'), finish('第二天'))]) as (base, _):
            self.model_wake(base)
            self.model_wake(base)
        day_two_commit = self.git('rev-parse', 'HEAD')
        day_two_release = snapshot(self.target())
        day_two_path = self.target()
        self.cli('rollback', '2')
        self.assertEqual(self.git('rev-parse', 'HEAD^'), day_two_commit)
        self.assertEqual(self.git('rev-list', '--count', 'HEAD'), '4')
        self.assertEqual(self.git('status', '--porcelain'), '')
        self.assertEqual(self.state()['day'], 0)
        self.assertEqual(self.state()['total_tokens'], 26)
        self.assertEqual(snapshot(day_two_path), day_two_release)
        self.assertEqual(snapshot(self.home / 'site'), {name: data for name, data in snapshot(initial).items()
                                                       if not name.startswith('_house/')})
        house = (self.target() / '_house' / 'index.html').read_text(encoding='utf-8')
        self.assertIn('房东撤销了第 1 次至第 2 次醒来的改动', house)
        self.assertNotIn('id="day-001"', house)
        self.assertFalse((self.home / 'diary' / 'day-001.md').exists())
        with fake_model([self.add_toy()]) as (base, _):
            self.model_wake(base)
        self.cli('rollback')
        house = (self.target() / '_house' / 'index.html').read_text(encoding='utf-8')
        self.assertIn('房东撤销了第 1 次醒来的改动', house)
        self.assertIn('房东撤销了第 1 次至第 2 次醒来的改动', house)

    def test_publish_reads_head_and_rebuilds_the_shell(self):
        head = self.git('rev-parse', 'HEAD')
        original = self.target()
        (original / '_house' / 'house.css').write_bytes(b'/* old shell */')
        prior = snapshot(original)
        dirty = self.home / 'site' / 'index.html'
        committed = dirty.read_bytes()
        dirty.write_bytes(b'uncommitted changes')
        self.cli('publish')
        self.assertEqual(self.git('rev-parse', 'HEAD'), head)
        self.assertNotEqual(self.target(), original)
        self.assertEqual(snapshot(original), prior)
        self.assertEqual((self.target() / 'index.html').read_bytes(), committed)
        self.assertNotIn(b'old shell', (self.target() / '_house' / 'house.css').read_bytes())
        self.assertEqual(dirty.read_bytes(), b'uncommitted changes')
        pointer = self.target()
        self.assertIn('already current', self.cli('publish'))
        self.assertEqual(self.target(), pointer)

    def test_publish_uses_distinct_release_after_every_commit_prefix_is_occupied(self):
        sha = self.git('rev-parse', 'HEAD')
        original = self.target()
        (original / '_house' / 'house.css').write_bytes(b'/* retired shell */')
        for length in range(9, len(sha) + 1):
            occupied = original.parent / f'000-{sha[:length]}'
            occupied.mkdir()
            (occupied / 'index.html').write_bytes(b'previous release')
        before = snapshot(original)
        self.cli('publish')
        self.assertRegex(self.target().name, f'^000-{sha}-[a-f0-9]{{32}}$')
        self.assertEqual(snapshot(original), before)
        self.assertEqual((original.parent / f'000-{sha}' / 'index.html').read_bytes(), b'previous release')
        current = self.target()
        self.assertIn('already current', self.cli('publish'))
        self.assertEqual(self.target(), current)

    def test_429_and_503_retry_then_publish(self):
        with fake_model([(429, b'too many requests'), (503, b'unavailable'), self.add_toy()]) as (base, _):
            self.model_wake(base)
        self.assertEqual(self.state()['day'], 1)
        self.assertTrue((self.target() / 'toy.html').is_file())
        self.assertEqual(self.state()['total_tokens'], 13)

    def test_key_is_absent_from_http_connection_and_json_failure_outputs(self):
        def echo_http_error(auth, _request):
            return 401, auth.encode('ascii')

        def echo_invalid_json(auth, _request):
            return 200, auth.encode('ascii')

        def check(base, reason):
            before = self.published()
            output = self.model_wake(base, code=1) + self.cli('status')
            self.assertIn(reason, output)
            self.assert_no_publication(before, reason)
            self.assertNotIn(KEY, output)
            for path in itertools.chain((self.root / 'runs').glob('*.jsonl'), (self.root / 'state.json',)):
                self.assertNotIn(KEY.encode(), path.read_bytes())

        with fake_model([echo_http_error]) as (base, _):
            check(base, 'model HTTP error 401')
        with fake_model([echo_invalid_json]) as (base, _):
            check(base, 'model returned invalid JSON')
        with socket.socket() as reserved:
            reserved.bind(('127.0.0.1', 0))
            check(f'http://127.0.0.1:{reserved.getsockname()[1]}/v1', 'model connection failed')

    def test_reported_usage_is_kept_when_message_shape_is_invalid(self):
        before = self.published()
        reply = {'usage': {'prompt_tokens': 22, 'completion_tokens': 3}, 'choices': KEY}
        with fake_model([reply]) as (base, _):
            output = self.model_wake(base, code=1)
        self.assertNotIn(KEY, output)
        self.assert_no_publication(before, 'model response has invalid message fields')
        self.assertEqual(self.state()['total_tokens'], 25)

    def test_model_content_with_key_cannot_leave_the_staging_area(self):
        before = self.published()
        with fake_model([completion(tool('write_notes', content=KEY), finish(diary=KEY))]) as (base, _):
            output = self.model_wake(base, code=1, RESIDENT_ROUNDS='1')
        self.assertNotIn(KEY, output)
        self.assert_no_publication(before, 'tool round limit exhausted')
        record = next((self.root / 'runs').glob('*.jsonl')).read_text(encoding='utf-8')
        self.assertIn('protected configuration', record)
        self.assertNotIn(KEY, record)
