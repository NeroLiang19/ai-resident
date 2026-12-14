"""The model's complete set of operations on its staged home."""

from dataclasses import asdict
import json
from pathlib import Path
from string import Template

from resident.pages import beijing, entries, moved_in_time, residence_days
from resident.validation import RuleError, file_tree, site_path, text_bytes, validate_site


TOOL_SPECS = {
    'list_files': ('列出站点中的文件及字节数。', ()),
    'read_file': ('读取站点文件，太长时返回开头。', ('path',)),
    'write_file': ('写入或覆盖一个站点文件。', ('path', 'content')),
    'delete_file': ('删除一个站点文件。', ('path',)),
    'write_notes': ('用新文本覆盖长期笔记。', ('content',)),
    'finish': ('提交今天的改动、标题和中文日记。', ('title', 'diary')),
}
TOOLS = [{'type': 'function', 'function': {
    'name': name,
    'description': description,
    'parameters': {
        'type': 'object',
        'properties': {key: {'type': 'string'} for key in keys},
        'required': list(keys),
        'additionalProperties': False,
    },
}} for name, (description, keys) in TOOL_SPECS.items()]


class StagedTools:
    def __init__(self, stage: Path, limits, secret: str):
        self.stage = stage
        self.site = stage / 'site'
        self.limits = limits
        self.secret = secret
        self.written = 0
        self.finished = None
        self.summary = {}

    def _can_write(self, size):
        if size > self.limits.daily_write_bytes - self.written:
            raise RuleError('daily write byte limit exceeded')

    def _text(self, content):
        if self.secret and self.secret in content:
            raise RuleError('text contains protected configuration')
        return text_bytes(content)

    def _path(self, name):
        if self.secret and self.secret in name:
            raise RuleError('path contains protected configuration')
        path = site_path(self.site, name, self.limits)
        self.summary['path'] = name
        return path

    def context(self, day, when, prompt):
        system = Template(prompt.read_text(encoding='utf-8')).substitute(asdict(self.limits))
        history = []
        available = self.limits.history_chars
        listed = entries(self.stage)
        moved_in = moved_in_time(listed, when)
        for index, entry in enumerate(listed):
            local = beijing(entry.when)
            item = {'条目': entry.anchor, '日期': local.date().isoformat(),
                    '时间': f'{local:%H:%M}', '标题': entry.title}
            if index < self.limits.recent_diaries and len(entry.body) <= available:
                item['正文'] = entry.body
                available -= len(entry.body)
            history.append(item)
        notes = self.stage / 'notes.md'
        note_text = notes.read_text(encoding='utf-8') if notes.is_file() else ''
        now_local = beijing(when)
        lived = residence_days(moved_in, when)
        user = {
            '现在': f'北京时间 {now_local:%Y-%m-%d %H:%M}',
            '今天': (f'北京时间 {now_local:%Y-%m-%d %H:%M}，入住第 {lived} 天；'
                     f'这是你的第 {day} 次醒来（一天可能醒来多次，醒来次数不等于天数）'),
            '入住日期': beijing(moved_in).date().isoformat(),
            '提醒': ('一天可能醒来多次。写日记、改页面时都按北京时间显示日期和时间，'
                     '并把第几次醒来和入住第几天分开写；下次更新首页或其他页面时也请遵守。'),
            '日记（最近的在前）': history,
            '长期笔记': note_text[:self.limits.notes_chars],
            '文件（路径及字节数）': file_tree(self.site, self.limits),
            '额度': self.remaining(self.limits.rounds, self.limits.tokens),
        }
        return [{'role': 'system', 'content': system},
                {'role': 'user', 'content': json.dumps(user, ensure_ascii=False)}]

    def remaining(self, rounds, tokens):
        sizes = file_tree(self.site, self.limits)
        return {
            '工具轮数': rounds,
            'token': tokens,
            '单次回复 token': min(tokens, self.limits.max_tokens),
            '今日写入字节': self.limits.daily_write_bytes - self.written,
            '可新增站点字节': self.limits.site_bytes - sum(sizes.values()),
            '可新增文件数': self.limits.site_files - len(sizes),
            '单文件字节': self.limits.file_bytes,
            '路径字符': self.limits.path_length,
            '路径层数': self.limits.path_depth,
            '日记字符': self.limits.diary_chars,
            '笔记字符': self.limits.notes_chars,
        }

    def invoke(self, name, encoded, *, final_call):
        self.summary = {}
        if name not in TOOL_SPECS:
            raise RuleError('unknown tool')
        try:
            arguments = json.loads(encoded)
        except (ValueError, RecursionError):
            raise RuleError('invalid JSON tool arguments') from None
        if (not isinstance(arguments, dict) or set(arguments) != set(TOOL_SPECS[name][1])
                or not all(isinstance(value, str) for value in arguments.values())):
            raise RuleError('unexpected tool arguments')
        if name == 'finish' and not final_call:
            raise RuleError('finish must be the last tool in its reply')
        return getattr(self, name)(**arguments)

    def list_files(self):
        return {'files': file_tree(self.site, self.limits)}

    def read_file(self, path):
        source = self._path(path)
        if not source.is_file():
            raise RuleError('site file does not exist')
        data = source.read_bytes()
        self.summary['bytes'] = len(data)
        content = data.decode('utf-8')
        maximum = self.limits.read_chars
        return {'content': content[:maximum], 'truncated': len(content) > maximum}

    def write_file(self, path, content):
        target = self._path(path)
        data = self._text(content)
        self._can_write(len(data))
        if len(data) > self.limits.file_bytes:
            raise RuleError('file size limit exceeded')
        if target.is_dir() or any(parent.is_file() for parent in target.parents if parent != self.site):
            raise RuleError('site path conflicts with an existing file or directory')
        sizes = file_tree(self.site, self.limits)
        if path not in sizes and len(sizes) == self.limits.site_files:
            raise RuleError('site file count limit exceeded')
        if sum(sizes.values()) - sizes.get(path, 0) + len(data) > self.limits.site_bytes:
            raise RuleError('site size limit exceeded')
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        self.written += len(data)
        self.summary['bytes'] = len(data)
        return {'written_bytes': len(data)}

    def delete_file(self, path):
        target = self._path(path)
        if not target.is_file():
            raise RuleError('site file does not exist')
        size = target.stat().st_size
        target.unlink()
        self.summary['bytes'] = size
        parent = target.parent
        while parent != self.site and not any(parent.iterdir()):
            parent.rmdir()
            parent = parent.parent
        return {'deleted': True}

    def write_notes(self, content):
        data = self._text(content)
        if len(content) > self.limits.notes_chars:
            raise RuleError('notes character limit exceeded')
        self._can_write(len(data))
        (self.stage / 'notes.md').write_bytes(data)
        self.written += len(data)
        self.summary['bytes'] = len(data)
        return {'written_bytes': len(data)}

    def finish(self, title, diary):
        title, diary = title.strip(), diary.strip()
        if not title or len(title) > self.limits.title_chars or len(title.splitlines()) != 1:
            raise RuleError('title must be one non-empty line within the character limit')
        if not diary or len(diary) > self.limits.diary_chars:
            raise RuleError('diary must be non-empty and within the character limit')
        if any(ord(char) < 32 for char in title):
            raise RuleError('title cannot contain control characters')
        size = len(self._text(title)) + len(self._text(diary))
        self.summary['title'] = title
        self._can_write(size)
        validate_site(self.site, self.limits)
        self.finished = title, diary
        self.written += size
        self.summary['bytes'] = size
        return {'accepted': True}
