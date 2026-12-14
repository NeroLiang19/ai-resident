"""Admission rules for the resident's untrusted site files."""

import html
import re
import stat
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath


EXTENSIONS = {'.html', '.css', '.js', '.mjs', '.svg', '.json', '.txt', '.md'}
WINDOWS_RESERVED = re.compile(r'(?:con|prn|aux|nul|com[0-9]|lpt[0-9])\Z')
NAMESPACES = (
    'http://www.w3.org/2000/svg',
    'http://www.w3.org/1999/xhtml',
    'http://www.w3.org/1998/Math/MathML',
    'http://www.w3.org/1999/xlink',
)
NAMESPACE = re.compile(r'(?P<quote>[\'\"])(?:' + '|'.join(map(re.escape, NAMESPACES)) + r')(?P=quote)')
PROTOCOL_RELATIVE = re.compile(
    r'''(?:\b(?:\w*src|\w*href|ping|poster|action|cite|data|background)\s*=\s*|\burl\s*\(\s*|\bimport\s*(?:\(\s*)?|\bfrom\s+)["']?\s*[/\\]{2}''',
    re.IGNORECASE,
)
CSS_ESCAPE = re.compile(r'\\([0-9a-f]{1,6})(?:\r\n|[ \t\r\n\f])?|\\(\r\n|[\n\r\f]|.)', re.IGNORECASE)
CSS_COMMENT = re.compile(r'/\*.*?\*/', re.DOTALL)
CSS_REMOTE = re.compile(r'\b(?:https?|ftp|wss?):', re.IGNORECASE)
BANNED_TAGS = {'form', 'iframe', 'object', 'embed', 'base', 'foreignobject'}
RAW_BANNED_TAG = re.compile(r'<\s*(?:form|iframe|object|embed|base|foreignobject)', re.IGNORECASE)
RAW_EVENT = re.compile(r'\bon[a-z0-9_:-]*\s*=', re.IGNORECASE)
RAW_META = re.compile(r'<\s*meta\b[^<]*?\bhttp-equiv\b', re.IGNORECASE)
RAW_SCRIPT = re.compile(r'<\s*script', re.IGNORECASE)
RAW_OPEN = re.compile(
    r'''<(?P<tag>style|title|textarea|xmp|plaintext|noscript|noembed|noframes)(?=[\s/>])(?:[^'">]|"[^"]*"|'[^']*')*>''',
    re.IGNORECASE,
)
RAW_TAG = re.compile(r'<\s*(?:/?[a-z]|[!?])', re.IGNORECASE)
RAW_STYLE = re.compile(r'''\bstyle\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))''', re.IGNORECASE)
RAW_ELEMENTS = {'style', 'title', 'textarea', 'xmp', 'plaintext', 'noscript', 'noembed', 'noframes'}
SVG_MUTATORS = {'animate', 'animatecolor', 'animatetransform', 'set'}
OPAQUE_ELEMENTS = RAW_ELEMENTS | {'template', 'svg', 'math', 'head'}
BANNED_JS = re.compile(
    r'\b(?:eval\s*(?:\?\.\s*)?\(|new\s+Function\b|'
    r'document\s*(?:(?:\?\.)?\s*\[\s*[\'\"]cookie[\'\"]\s*\]|\??\.\s*cookie\b)|'
    r'localStorage\b|sessionStorage\b|indexedDB\b|sendBeacon\b|'
    r'WebSocket\b|XMLHttpRequest\b|importScripts\b|serviceWorker\b)', re.IGNORECASE,
)
FETCH = re.compile(r'''\[\s*["']fetch["']\s*\]|\bfetch\b''', re.IGNORECASE)
FETCH_PATH = re.compile(r'''\s*(?:\?\.\s*)?\(\s*(?P<quote>["'])(?:/(?![/\\])|\./)[a-z0-9_./?&=%#~:@+,-]*(?P=quote)\s*(?:\)|,)''', re.IGNORECASE)
JS_ESCAPE = re.compile(r'\\(?:u\{([0-9a-f]{1,6})\}|u([0-9a-f]{4})|x([0-9a-f]{2}))', re.IGNORECASE)
SCRIPT_PATH = re.compile(r'(?:/(?!/)|\./|(?:\.\./)*)[a-z0-9_./-]+\.(?:m?js)\Z', re.IGNORECASE)
URL_ATTRIBUTES = {'href', 'src', 'xlink:href', 'poster', 'background', 'cite', 'action', 'formaction', 'manifest', 'data'}
URL_SCHEME = re.compile(r'^[a-z][a-z0-9+.-]*:', re.IGNORECASE)
SAFE_DATA_IMAGE = re.compile(r'^data:image/(?:png|jpeg|gif|webp|avif);base64,[a-z0-9+/=]+$', re.IGNORECASE)
LEADING_URL_SPACE = ''.join(map(chr, range(33)))


class RuleError(ValueError):
    """A validation error safe to present as feedback after redaction."""


def site_path(root: Path, name: str, limits, *, directory: bool = False) -> Path:
    """Resolve a portable site name and reject filesystem aliases and links."""
    if not isinstance(name, str) or not name or len(name) > limits.path_length:
        raise RuleError('invalid or too long site path')
    parts = name.split('/')
    if len(parts) > limits.path_depth:
        raise RuleError('site path is too deep')
    if parts[0] == '_house':
        raise RuleError('_house is reserved')
    for part in parts:
        if not re.fullmatch(r'[a-z0-9._-]+', part) or part.startswith('.') or part.endswith('.'):
            raise RuleError('invalid or nonportable site path segment')
        if WINDOWS_RESERVED.fullmatch(part.split('.')[0]):
            raise RuleError('Windows reserved name')
    if not directory and PurePosixPath(name).suffix not in EXTENSIONS:
        raise RuleError('unsupported file extension')
    try:
        resolved_root = root.resolve(strict=True)
        candidate = root.joinpath(*parts)
        if not candidate.resolve().is_relative_to(resolved_root):
            raise RuleError('path escapes the site')
        for index in range(1, len(parts) + 1):
            entry = root.joinpath(*parts[:index])
            if entry.is_symlink() or entry.is_junction():
                raise RuleError('site paths cannot contain links')
    except (OSError, RuntimeError) as exc:
        raise RuleError('site path cannot be resolved') from exc
    return candidate


def text_bytes(content: str) -> bytes:
    if not isinstance(content, str) or '\x00' in content:
        raise RuleError('expected text without NUL')
    try:
        return content.encode('utf-8')
    except UnicodeEncodeError as exc:
        raise RuleError('text is not valid UTF-8') from exc


def _decode_css(match: re.Match) -> str:
    if match[1]:
        codepoint = int(match[1], 16)
        return chr(codepoint) if 0 < codepoint <= 0x10ffff else '\ufffd'
    return '' if match[2] in ('\r', '\n', '\r\n', '\f') else match[2]


def _decode_js(match: re.Match) -> str:
    codepoint = int(next(part for part in match.groups() if part), 16)
    return chr(codepoint) if codepoint <= 0x10ffff else '\ufffd'


def _source_urls(text: str) -> None:
    if '://' in NAMESPACE.sub('', text):
        raise RuleError('external addresses are forbidden')
    if PROTOCOL_RELATIVE.search(text):
        raise RuleError('protocol-relative addresses are forbidden')


def _unsafe_schemes(text: str) -> None:
    compact = re.sub(r'[\x00-\x20]', '', text).lower()
    if 'javascript:' in compact or 'data:text/html' in compact:
        raise RuleError('javascript: and HTML data URLs are forbidden')


def _lexical_views(text: str, escape_pattern: re.Pattern, decode) -> tuple[str, ...]:
    decoded = escape_pattern.sub(decode, text)
    views = [text, decoded]
    for replacement in (' ', ''):
        stripped = CSS_COMMENT.sub(replacement, text)
        views.extend((stripped, escape_pattern.sub(decode, stripped), CSS_COMMENT.sub(replacement, decoded)))
    return tuple(dict.fromkeys(views))


def _css_rules(text: str) -> None:
    for view in _lexical_views(text, CSS_ESCAPE, _decode_css):
        _source_urls(view)
        _unsafe_schemes(view)
        if CSS_REMOTE.search(view):
            raise RuleError('external CSS addresses are forbidden')


def _markup_rules(text: str) -> int:
    if RAW_BANNED_TAG.search(text):
        raise RuleError('forbidden markup tag')
    if RAW_META.search(text):
        raise RuleError('<meta http-equiv> is forbidden')
    if RAW_EVENT.search(text):
        raise RuleError('inline event handlers are forbidden')
    for opening in RAW_OPEN.finditer(text):
        tag = opening['tag'].lower()
        closing = re.compile(rf'</{tag}\s*>', re.IGNORECASE).search(text, opening.end())
        content = text[opening.end():closing.start() if closing else len(text)]
        if RAW_TAG.search(content):
            raise RuleError(f'tag-like text inside <{tag}> is forbidden')
        if tag == 'style':
            _css_rules(content)
    return sum(1 for _ in RAW_SCRIPT.finditer(text))


class _Markup(HTMLParser):
    def __init__(self, svg: bool):
        super().__init__(convert_charrefs=True)
        self.svg = svg
        self.has_house_link = False
        self.script_count = 0
        self.opaque = []
        self.in_script = False

    def handle_starttag(self, tag, attrs):
        if tag.split(':')[-1] in BANNED_TAGS:
            raise RuleError(f'<{tag}> is forbidden')
        attributes = {}
        for style in RAW_STYLE.finditer(self.get_starttag_text()):
            _css_rules(style[style.lastindex])
        for name, value in attrs:
            if name in attributes:
                raise RuleError('duplicate HTML attribute')
            if name.split(':')[-1].startswith('on'):
                raise RuleError('inline event handlers are forbidden')
            attributes[name] = value
            if value is not None:
                if name in {'xmlns', 'xmlns:xlink'} and value in NAMESPACES:
                    continue
                _source_urls(value)
                _unsafe_schemes(value)
                if name == 'style':
                    _css_rules(value)
                url_value = re.sub(r'[\t\r\n]', '', value).strip(LEADING_URL_SPACE)
                if re.search(r'(^|[\s,])[/\\]{2}', url_value):
                    raise RuleError('protocol-relative attribute addresses are forbidden')
                if name in URL_ATTRIBUTES and URL_SCHEME.match(url_value):
                    if tag not in {'img', 'image'} or not SAFE_DATA_IMAGE.fullmatch(url_value):
                        raise RuleError('attribute addresses must stay on this site')
                if name in {'srcset', 'imagesrcset', 'ping', 'attributionsrc'}:
                    if re.search(r'(^|[\s,])[a-z][a-z0-9+.-]*:', url_value, re.IGNORECASE):
                        raise RuleError('attribute addresses must stay on this site')
        if tag == 'meta' and 'http-equiv' in attributes:
            raise RuleError('<meta http-equiv> is forbidden')
        if tag.split(':')[-1] in SVG_MUTATORS:
            animated = (attributes.get('attributename') or '').strip().lower()
            if animated in URL_ATTRIBUTES or animated in {'style', 'srcset'} or animated.split(':')[-1].startswith('on'):
                raise RuleError('SVG cannot animate URLs, inline styles, or events')
        if tag.split(':')[-1] == 'script':
            source = attributes.get('src')
            if self.svg or tag != 'script' or any(context != 'head' for context in self.opaque):
                raise RuleError('scripts are forbidden in this markup context')
            if not source:
                raise RuleError('inline script code is forbidden')
            if not SCRIPT_PATH.fullmatch(source):
                raise RuleError('scripts require a same-site .js or .mjs source')
            self.in_script = True
            self.script_count += 1
        if tag == 'a' and not self.opaque and attributes.get('href') == '/_house/':
            if not {'download', 'ping', 'attributionsrc'}.intersection(attributes):
                self.has_house_link = True
        if tag in OPAQUE_ELEMENTS:
            self.opaque.append(tag)

    def handle_startendtag(self, tag, attrs):
        if tag.split(':')[-1] == 'script':
            raise RuleError('script tags must have a closing tag')
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag == 'script':
            self.in_script = False
        if self.opaque and self.opaque[-1] == tag:
            self.opaque.pop()

    def handle_data(self, data):
        if self.in_script and data.strip():
            raise RuleError('inline script code is forbidden')
        if self.opaque and self.opaque[-1] in RAW_ELEMENTS and RAW_TAG.search(data):
            raise RuleError(f'tag-like text inside <{self.opaque[-1]}> is forbidden')

    def handle_decl(self, declaration):
        if declaration.lower() != 'doctype html':
            raise RuleError('unsupported markup declaration')

    def unknown_decl(self, declaration):
        raise RuleError('unsupported markup declaration')


def validate_content(name: str, text: str) -> None:
    text_bytes(text)
    ext = PurePosixPath(name).suffix
    _source_urls(text)
    if ext in {'.html', '.svg'}:
        _unsafe_schemes(text)
        expanded = html.unescape(text)
        _source_urls(expanded)
        _unsafe_schemes(expanded)
        raw_scripts = _markup_rules(text)
        markup = _Markup(svg=ext == '.svg')
        try:
            markup.feed(text)
            markup.close()
        except AssertionError as exc:
            raise RuleError('malformed markup declaration') from exc
        if markup.in_script:
            raise RuleError('script is missing its closing tag')
        if markup.script_count != raw_scripts:
            raise RuleError('every script tag must be structurally validated')
        if name == 'index.html' and not markup.has_house_link:
            raise RuleError('index.html requires an ordinary link to /_house/')
    if ext == '.css':
        _css_rules(text)
    if ext in {'.js', '.mjs'}:
        for view in _lexical_views(text, JS_ESCAPE, _decode_js):
            _source_urls(view)
            if BANNED_JS.search(view):
                raise RuleError('forbidden JavaScript construct')
            for match in FETCH.finditer(view):
                if not FETCH_PATH.match(view, match.end()):
                    raise RuleError('fetch may only appear as a call with a literal same-site path, such as fetch("/data.json")')


def file_tree(root: Path, limits) -> dict[str, int]:
    """List only regular site files, applying path and whole-tree quotas."""
    if root.is_symlink() or root.is_junction() or not root.is_dir():
        raise RuleError('site root must be a real directory')
    sizes = {}
    total = 0
    for directory, dirs, files in root.walk(follow_symlinks=False, on_error=_walk_error):
        for subdirectory in dirs:
            child = directory / subdirectory
            name = child.relative_to(root).as_posix()
            try:
                if child.is_symlink() or child.is_junction():
                    raise RuleError('site directories cannot be links')
                site_path(root, name, limits, directory=True)
            except RuleError as exc:
                raise RuleError(f'{name}: {exc}') from exc
        for filename in files:
            name = (directory / filename).relative_to(root).as_posix()
            try:
                path = site_path(root, name, limits)
                entry = path.lstat()
                if not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1:
                    raise RuleError('site files must be regular unlinked files')
                if entry.st_size > limits.file_bytes:
                    raise RuleError('file size limit exceeded')
            except RuleError as exc:
                raise RuleError(f'{name}: {exc}') from exc
            sizes[name] = entry.st_size
            total += entry.st_size
            if len(sizes) > limits.site_files or total > limits.site_bytes:
                raise RuleError(f'{name}: site file count or size limit exceeded')
    return dict(sorted(sizes.items()))


def _walk_error(error: OSError) -> None:
    raise error


def validate_site(root: Path, limits) -> None:
    sizes = file_tree(root, limits)
    if 'index.html' not in sizes:
        raise RuleError('index.html: required file is missing')
    for name in sizes:
        try:
            content = root.joinpath(*name.split('/')).read_bytes().decode('utf-8')
            validate_content(name, content)
        except UnicodeDecodeError as exc:
            raise RuleError(f'{name}: file is not valid UTF-8') from exc
        except RuleError as exc:
            raise RuleError(f'{name}: {exc}') from exc
