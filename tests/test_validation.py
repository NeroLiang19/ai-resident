"""Path, content, quota, and diary-rendering regression tests."""

from dataclasses import replace
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import tempfile
import unittest

from resident.config import Limits
from resident.pages import TEMPLATES, build_shell, markdown, write_entry
from resident.tools import StagedTools
from resident.validation import RuleError, site_path, validate_content, validate_site


INDEX = '<!doctype html><html><a href="/_house/">日记</a></html>'


class PathTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / 'site'
        self.root.mkdir()
        self.limits = Limits()

    def test_rejects_invalid_paths_and_file_names(self):
        for name in ('../a.html', 'x/../a.html', '/a.html', 'c:/a.html', '\\a.html',
                     'x\\a.html', '_house/a.html', 'HOME/a.html', '.hidden/a.html',
                     'x/.a.html', 'x//a.html', 'a.html/', 'a\x00.html', 'a\t.html',
                     'a\x7f.html', 'a b.html', '中.html', 'x/y/z/a/b/c/d.html',
                     'x' * 116 + '.html', 'a.gif', 'a', 'con.html', 'x/AUX.html',
                     'prn/a.html', 'nul.txt', 'com1.css', 'lpt9.foo.html', 'x./a.html'):
            with self.subTest(name=name):
                with self.assertRaises(RuleError):
                    site_path(self.root, name, self.limits)

    def test_accepts_exact_length_depth_and_all_supported_extensions(self):
        for extension in ('html', 'css', 'js', 'mjs', 'svg', 'json', 'txt', 'md'):
            name = f'a._-/{"x" * 108}/b.{extension}'
            self.assertLessEqual(len(name), 120)
            self.assertEqual(site_path(self.root, name, self.limits), self.root / name)
        name = f'{"x" * 115}/a.js'
        self.assertEqual(len(name), 120)
        (self.root / name).parent.mkdir()
        (self.root / name).write_bytes(b'// a comment')
        (self.root / 'index.html').write_text(INDEX, encoding='utf-8')
        self.assertEqual(site_path(self.root, 'a/b/c/d/e/f.html', self.limits),
                         self.root / 'a/b/c/d/e/f.html')
        validate_site(self.root, self.limits)

    def test_symlink_escape_cannot_be_read_written_or_deleted(self):
        external = self.root.parent / 'outside'
        external.mkdir()
        sentinel = external / 'file.txt'
        sentinel.write_bytes(b'outside')
        try:
            (self.root / 'linked').symlink_to(external, target_is_directory=True)
        except (NotImplementedError, OSError) as exc:
            if isinstance(exc, NotImplementedError) or getattr(exc, 'winerror', None) == 1314:
                self.skipTest('filesystem does not grant symlink creation privileges')
            raise
        tools = StagedTools(self.root.parent, self.limits, '')
        for action in (tools.read_file, tools.delete_file):
            with self.assertRaisesRegex(RuleError, 'escapes'):
                action('linked/file.txt')
        with self.assertRaisesRegex(RuleError, 'escapes'):
            tools.write_file('linked/file.txt', 'edited')
        with self.assertRaisesRegex(RuleError, 'linked'):
            validate_site(self.root, self.limits)
        self.assertEqual(sentinel.read_bytes(), b'outside')

    def test_file_and_site_budgets_are_transactional(self):
        (self.root / 'index.html').write_text(INDEX, encoding='utf-8')
        tools = StagedTools(self.root.parent, replace(self.limits, file_bytes=100, daily_write_bytes=18,
                                                    site_bytes=len(INDEX.encode()) + 8, site_files=2), '')
        with self.assertRaisesRegex(RuleError, 'file size'):
            StagedTools(self.root.parent, replace(self.limits, file_bytes=100), '').write_file('a.txt', 'x' * 101)
        tools.write_file('a.txt', 'x' * 8)
        with self.assertRaisesRegex(RuleError, 'file count'):
            tools.write_file('b.txt', 'x')
        with self.assertRaisesRegex(RuleError, 'site size'):
            tools.write_file('a.txt', 'x' * 9)
        tools.write_file('a.txt', 'y' * 8)
        with self.assertRaisesRegex(RuleError, 'daily write'):
            tools.write_notes('xyz')
        self.assertEqual((self.root / 'a.txt').read_bytes(), b'yyyyyyyy')
        self.assertEqual(tools.written, 16)
        self.assertFalse((self.root.parent / 'notes.md').exists())

    def test_finish_and_write_notes_enforce_character_budgets(self):
        (self.root / 'index.html').write_text(INDEX, encoding='utf-8')
        limits = replace(self.limits, notes_chars=2, diary_chars=2, title_chars=2)
        tools = StagedTools(self.root.parent, limits, '')
        with self.assertRaisesRegex(RuleError, 'notes character'):
            tools.write_notes('太长了')
        with self.assertRaisesRegex(RuleError, 'diary'):
            tools.finish('标题', '太长了')
        with self.assertRaisesRegex(RuleError, 'title'):
            tools.finish('太长了', '日记')
        tools.write_notes('笔记')
        tools.finish('标题', '日记')
        self.assertEqual(tools.finished, ('标题', '日记'))


class ContentTests(unittest.TestCase):
    def test_external_and_protocol_relative_addresses(self):
        examples = (
            ('a.txt', 'https://outside.example'), ('a.md', 'ftp://outside.example'),
            ('a.html', '<a HrEF = " //outside.example">x</a>'),
            ('a.html', '<img src=//outside.example>'),
            ('a.html', '<img srcset="/local.png 1x, //outside.example/image.png 2x">'),
            ('a.svg', '<image href="&#47;&#47;outside.example"/>'),
            ('a.css', 'p { background: url( "//outside.example/a" ) }'),
            ('a.css', 'p { background: url( \\2f \\2f outside.example/a ) }'),
            ('a.css', 'p { background: url("http://www.w3.org/2000/svg") }'),
            ('a.html', '<a href="mailto:test@example.org">outside</a>'),
            ('a.svg', '<svg><set attributeName="href" to="/x"/></svg>'),
            ('a.mjs', 'import("//outside.example/a.js")'),
            ('a.js', 'import "//outside.example/a.js";'),
        )
        for name, text in examples:
            with self.subTest(text=text), self.assertRaises(RuleError):
                validate_content(name, text)

    def test_markup_denies_active_elements_and_attributes(self):
        for text in ('<FoRM>', '<IFRAME>', '<ObjEcT data="/a">', '<EMBED src="/a">',
                     '<BASE href="/">', '<MeTa  HTtP-EqUiV\n = "refresh" content="2">',
                     '<ScRiPt>console.log(1)</sCrIpT>', '<script src="/a.js">call()</script>',
                     '<script src="data:application/javascript,hello"></script>',
                     '<script src="/a.js" />', '<script src="/a.js">',
                     "<img OnErRoR   =   'anything'>", '<p oNcLiCk=anything>',
                     '<a href="JaVaScRiPt:hello">x</a>',
                     '<a href="j&#97;va&#x73;cript&#58;hello">x</a>',
                     '<a href="javas&#x09;cript:hello">x</a>',
                     '<a href="DATA:TEXT/HTML,a">x</a>'):
            with self.subTest(text=text), self.assertRaises(RuleError):
                validate_content('a.html', text)
        for text in ('<svg><SCRipt href="/a.js"/></svg>', '<svg oNlOaD="a"/>'):
            with self.subTest(text=text), self.assertRaises(RuleError):
                validate_content('a.svg', text)

    def test_js_lexical_blacklist_and_fetch(self):
        for text in ('eval(1)', 'eval /* x */ (1)', 'new\nFunction("foo")',
                     'document . cookie', 'window.localStorage', 'window.sessionStorage',
                     'window.indexedDB', 'navigator . sendBeacon("/ping")', 'new WebSocket()',
                     'new XMLHttpRequest()', 'importScripts("/a")', 'navigator.serviceWorker',
                     'fetch(endpoint)', 'fetch(`./a`)', 'fetch("data:text/plain,a")',
                     'fetch("//outside.example")', 'fetch("/" + destination)',
                     'fetch("https://outside.example")', 'fetch("foo.json")'):
            with self.subTest(text=text), self.assertRaises(RuleError):
                validate_content('a.js', text)
        validate_content('a.mjs', 'fetch("/data.json"); fetch("./relative.json", {method: "GET"});')

    def test_valid_html_script_svg_and_namespaces(self):
        validate_content('index.html', '<!doctype html><a HREF=/_house/>日记</a>')
        validate_content('page.html', '<script defer src="/assets/page.mjs"></script>')
        validate_content('page.html', '<script src="./site.js"></script>')
        validate_content('a.svg', '<svg xmlns="http://www.w3.org/2000/svg"><path d="M0 0"/></svg>')
        validate_content('a.html', '<math xmlns="http://www.w3.org/1998/Math/MathML"><mi>x</mi></math>')
        validate_content('a.html', '<html xmlns="http://www.w3.org/1999/xhtml"></html>')
        with self.assertRaises(RuleError):
            validate_content('a.svg', '<svg xmlns="http://www.w3.org/not-a-namespace"/>')

    def test_index_link_must_be_a_real_visible_anchor(self):
        for text in ('<p>/_house/</p>', '<!-- <a href="/_house/">x</a> -->',
                     '<template><a href="/_house/">x</a></template>',
                     '<svg><a href="/_house/">x</a></svg>', '<a href="/_house/" download>x</a>',
                     '<a href="/elsewhere" href="/_house/">x</a>'):
            with self.subTest(text=text), self.assertRaises(RuleError):
                validate_content('index.html', text)

    def test_nul_and_invalid_utf8(self):
        with self.assertRaisesRegex(RuleError, 'NUL'):
            validate_content('a.txt', 'text\x00')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'index.html').write_text(INDEX, encoding='utf-8')
            (root / 'a.txt').write_bytes(b'\xff')
            with self.assertRaisesRegex(RuleError, 'a.txt: file is not valid UTF-8'):
                validate_site(root, Limits())

    def test_raw_markup_coverage_is_independent_of_parser_raw_text_modes(self):
        house = '<a href="/_house/">h</a>'
        denied = (
            ('index.html', house + '<svg><style><img src=x onerror=alert(1)></style></svg>'),
            ('index.html', house + '<svg><title><img src=x onerror=alert(1)></title></svg>'),
            ('index.html', house + '<svg><style><form action=/x><iframe src=/y></style></svg>'),
            ('index.html', house + '<svg><style><script src="/a.js"></script></style></svg>'),
            ('index.html', house + '<!-- <script src="/a.js"></script> -->'),
            ('pic.svg', '<svg xmlns="http://www.w3.org/2000/svg"><style><img src=x onerror=alert(1)></style></svg>'),
        )
        for name, text in denied:
            with self.subTest(name=name, text=text), self.assertRaises(RuleError):
                validate_content(name, text)
        validate_content('index.html', '<!doctype html><html><head><title>Room</title>'
                         '<link rel="stylesheet" href="/a.css"><script src="/a.js"></script></head>'
                         '<body>' + house + '<svg xmlns="http://www.w3.org/2000/svg">'
                         '<title>pic</title></svg></body></html>')

    def test_js_raw_view_and_fetch_identifier_are_both_enforced(self):
        denied = (
            'var s = "/*"; eval(x); var t = "*/";',
            'var s = "/*"; new WebSocket(u); document.cookie; var t = "*/";',
            'var s = "/*"; fetch("/" + "/evil.example/?" + d); var t = "*/";',
            'fetch // c\n (u)', 'const f = fetch; f(u)', 'fetch.call(null, u)',
            'const f = window["fetch"]; f(u)', r'window["\u0066etch"](u)',
        )
        for text in denied:
            with self.subTest(text=text), self.assertRaises(RuleError):
                validate_content('a.js', text)
        validate_content('a.js', 'document.createElementNS("http://www.w3.org/2000/svg", "circle"); '
                         'fetch("/data.json").then(r => r.json());')

    def test_css_schemes_are_checked_in_raw_and_normalised_contexts(self):
        denied = (
            ('a.css', 'a{background:image-set("http:evil.example/a.png" 1x)}'),
            ('a.css', 'a{content:"/*"} b{background:url(http:evil.example/a.png)} c{content:"*/"}'),
            ('index.html', '<a href="/_house/">h</a><p style="content:\'/*\';'
                           'background:url(http:evil.example/a.png);x:\'*/\'">x</p>'),
            ('a.html', '<style>a{background:image-set("wss:evil.example/a.png" 1x)}</style>'),
        )
        for name, text in denied:
            with self.subTest(name=name, text=text), self.assertRaises(RuleError):
                validate_content(name, text)
        validate_content('a.css', '@media (min-width: 400px){a{color:red;background:url(/a.svg)}}')

    def test_starter_site_is_subject_to_the_normal_rules(self):
        for name in ('index.html', 'style.css'):
            validate_content(name, (TEMPLATES / name).read_text(encoding='utf-8'))


class MarkdownTests(unittest.TestCase):
    def test_only_supported_markdown_constructs_emit_markup(self):
        result = markdown('# 标题\n\n**粗体** 和 *斜体* 和 `<tag>`\n\n- 第一项\n- 第二项')
        self.assertEqual(result, '<h1>标题</h1>\n<p><strong>粗体</strong> 和 <em>斜体</em> 和 '
                                 '<code>&lt;tag&gt;</code></p>\n<ul><li>第一项</li><li>第二项</li></ul>')

    def test_raw_html_and_markdown_links_remain_inert_text(self):
        result = markdown('<script>alert(1)</script>\n<img onerror=anything>\n[x](javascript:hello)\n![alt](x.png)')
        self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;', result)
        self.assertIn('&lt;img onerror=anything&gt;', result)
        self.assertIn('[x](javascript:hello)', result)
        self.assertIn('![alt](x.png)', result)
        for markup in ('<a ', '<img', '<script'):
            self.assertNotIn(markup, result)


class DiaryTimelineTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / 'home'
        (self.home / 'site').mkdir(parents=True)
        (self.home / 'site' / 'index.html').write_text(INDEX, encoding='utf-8')
        self.release = self.root / 'release'
        self.release.mkdir()

    def page(self):
        build_shell(self.home, self.release)
        return (self.release / '_house' / 'index.html').read_text(encoding='utf-8')

    def test_three_wakes_on_one_day_share_one_residence_day_in_beijing_time(self):
        for anchor, hour, title in (('day-001', 1, '上午'), ('day-002', 7, '下午'), ('day-003', 13, '晚上')):
            write_entry(self.home, anchor, datetime(2026, 12, 14, hour, 5, tzinfo=timezone.utc), title, '正文')
        page = self.page()
        for anchor, wake, stamp in (('day-001', 1, '2026-12-14T09:05:00+08:00'),
                                    ('day-002', 2, '2026-12-14T15:05:00+08:00'),
                                    ('day-003', 3, '2026-12-14T21:05:00+08:00')):
            self.assertIn(f'id="{anchor}"', page)
            self.assertIn(f'第 {wake} 次醒来 · 入住第 1 天 · <time datetime="{stamp}">'
                          f'{stamp[:10]} {stamp[11:16]}</time>', page)
        for match in re.finditer(r'第 \d+ 天', page):
            self.assertTrue(page[:match.start()].endswith('入住'), page[match.start() - 2:match.end()])
        self.assertIn('每天醒来三次', page)

    def test_beijing_calendar_decides_the_date_and_the_residence_day(self):
        write_entry(self.home, 'day-001', datetime(2026, 12, 14, 1, 5, tzinfo=timezone.utc), '上午', '正文')
        # 17:30 UTC is already 01:30 on the next Beijing day.
        write_entry(self.home, 'day-002', datetime(2026, 12, 14, 17, 30, tzinfo=timezone.utc), '凌晨', '正文')
        page = self.page()
        self.assertIn('第 1 次醒来 · 入住第 1 天 · <time datetime="2026-12-14T09:05:00+08:00">'
                      '2026-12-14 09:05</time>', page)
        self.assertIn('第 2 次醒来 · 入住第 2 天 · <time datetime="2026-12-15T01:30:00+08:00">'
                      '2026-12-15 01:30</time>', page)
        self.assertNotIn('2026-12-14T17:30', page)

    def test_landlord_notice_keeps_its_anchor_and_gets_beijing_time(self):
        write_entry(self.home, f'rollback-{"a" * 32}',
                    datetime(2026, 12, 15, 2, 0, tzinfo=timezone.utc), '房东撤销了改动', '撤销说明')
        page = self.page()
        self.assertIn(f'id="rollback-{"a" * 32}"', page)
        self.assertIn('<time datetime="2026-12-15T10:00:00+08:00">2026-12-15 10:00</time>', page)


class ContextTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name) / 'home'
        (self.home / 'site').mkdir(parents=True)
        (self.home / 'site' / 'index.html').write_text(INDEX, encoding='utf-8')
        write_entry(self.home, 'day-001', datetime(2026, 12, 14, 1, 5, tzinfo=timezone.utc), '上午', '上午的正文')
        write_entry(self.home, 'day-002', datetime(2026, 12, 14, 7, 5, tzinfo=timezone.utc), '下午', '下午的正文')

    def context(self, day, when):
        tools = StagedTools(self.home, Limits(), '')
        messages = tools.context(day, when, TEMPLATES / 'system.zh.txt')
        return messages[0]['content'], json.loads(messages[1]['content'])

    def test_model_sees_beijing_time_wake_count_and_residence_day_apart(self):
        system, context = self.context(3, datetime(2026, 12, 14, 13, 5, tzinfo=timezone.utc))
        self.assertEqual(context['现在'], '北京时间 2026-12-14 21:05')
        self.assertEqual(context['入住日期'], '2026-12-14')
        self.assertIn('入住第 1 天', context['今天'])
        self.assertIn('第 3 次醒来', context['今天'])
        self.assertNotIn('第 3 天', context['今天'])
        self.assertIn('入住第几天', context['提醒'])
        self.assertIn('每天醒来三次', system)
        self.assertNotIn('每天醒一次', system)
        self.assertEqual([(item['条目'], item['日期'], item['时间'])
                          for item in context['日记（最近的在前）']],
                         [('day-002', '2026-12-14', '15:05'), ('day-001', '2026-12-14', '09:05')])

    def test_next_beijing_day_advances_the_residence_day_only(self):
        _, context = self.context(4, datetime(2026, 12, 14, 17, 30, tzinfo=timezone.utc))
        self.assertEqual(context['现在'], '北京时间 2026-12-15 01:30')
        self.assertIn('入住第 2 天', context['今天'])
        self.assertIn('第 4 次醒来', context['今天'])

    def test_residence_day_starts_at_one_when_no_wake_entry_exists(self):
        for path in (self.home / 'diary').glob('day-*.md'):
            path.unlink()
        _, context = self.context(1, datetime(2026, 12, 14, 13, 5, tzinfo=timezone.utc))
        self.assertEqual(context['入住日期'], '2026-12-14')
        self.assertIn('入住第 1 天', context['今天'])
        self.assertIn('第 1 次醒来', context['今天'])


class TimerTests(unittest.TestCase):
    def test_timer_wakes_three_times_a_day_in_beijing_with_delay_and_persistence(self):
        lines = [line.strip() for line in
                 (Path(__file__).resolve().parent.parent / 'deploy' / 'resident.timer')
                 .read_text(encoding='utf-8').splitlines()]
        self.assertEqual([line for line in lines if line.startswith('OnCalendar=')],
                         ['OnCalendar=*-*-* 01:00:00 UTC',
                          'OnCalendar=*-*-* 07:00:00 UTC',
                          'OnCalendar=*-*-* 13:00:00 UTC'])
        self.assertIn('Persistent=true', lines)
        self.assertIn('RandomizedDelaySec=5min', lines)
