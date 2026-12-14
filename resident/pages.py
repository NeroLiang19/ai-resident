"""Trusted shell generation and a deliberately small Markdown renderer."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path
import re
from string import Template

from resident.config import ResidentError


TEMPLATES = Path(__file__).resolve().parent / 'templates'
INLINE = re.compile(r'`([^`\n]+)`|\*\*([^*\n]+)\*\*|\*([^*\n]+)\*')
DAY_ENTRY = re.compile(r'day-([0-9]{3,})\.md\Z')
ROLLBACK_ENTRY = re.compile(r'rollback-[a-f0-9]{32}\.md\Z')
# Beijing has a fixed +08:00 offset with no daylight saving, so a fixed offset
# is exact and does not depend on the tzdata package being installed.
BEIJING = timezone(timedelta(hours=8), 'Asia/Shanghai')


def beijing(when: datetime) -> datetime:
    """Return the same instant expressed in Beijing time."""
    return when.astimezone(BEIJING)


def residence_days(moved_in: datetime, when: datetime) -> int:
    """Count Beijing calendar days of residence, with move-in day as day one."""
    return (beijing(when).date() - beijing(moved_in).date()).days + 1


def _inline(text: str) -> str:
    def replace(match):
        tag = ('code', 'strong', 'em')[match.lastindex - 1]
        return f'<{tag}>{match[match.lastindex]}</{tag}>'

    return INLINE.sub(replace, text)


def markdown(text: str, *, heading_offset=0) -> str:
    output = []
    paragraph = []
    items = []

    def flush():
        if paragraph:
            output.append(f'<p>{_inline(" ".join(paragraph))}</p>')
            paragraph.clear()
        if items:
            output.append('<ul>' + ''.join(f'<li>{_inline(item)}</li>' for item in items) + '</ul>')
            items.clear()

    for line in escape(text).splitlines():
        heading = re.fullmatch(r'(#{1,3})\s+(.+)', line)
        item = re.fullmatch(r'[-*+]\s+(.+)', line)
        if heading:
            flush()
            level = len(heading[1]) + heading_offset
            output.append(f'<h{level}>{_inline(heading[2])}</h{level}>')
        elif item:
            if paragraph:
                flush()
            items.append(item[1])
        elif line.strip():
            if items:
                flush()
            paragraph.append(line.strip())
        else:
            flush()
    flush()
    return '\n'.join(output)


@dataclass(frozen=True)
class Entry:
    anchor: str
    day: int | None
    when: datetime
    title: str
    body: str


def entries(home: Path) -> list[Entry]:
    result = []
    directory = home / 'diary'
    if not directory.exists():
        return result
    for path in directory.iterdir():
        day = DAY_ENTRY.fullmatch(path.name)
        if not day and not ROLLBACK_ENTRY.fullmatch(path.name):
            continue
        try:
            if path.is_symlink() or not path.is_file():
                raise ValueError
            title, timestamp, body = path.read_text(encoding='utf-8').split('\n\n', maxsplit=2)
            if not title.startswith('# ') or '\n' in title:
                raise ValueError
            when = datetime.fromisoformat(timestamp)
            if when.tzinfo is None:
                raise ValueError
            result.append(Entry(path.stem, int(day[1]) if day else None, when, title[2:], body))
        except ValueError:
            raise ResidentError(f'invalid diary entry {path.name}') from None
    return sorted(result, key=lambda entry: (entry.when, entry.anchor), reverse=True)


def write_entry(home: Path, anchor: str, when: datetime, title: str, body: str) -> None:
    diary = home / 'diary'
    diary.mkdir(exist_ok=True)
    (diary / f'{anchor}.md').write_text(f'# {title}\n\n{when.isoformat()}\n\n{body}\n', encoding='utf-8', newline='\n')


def moved_in_time(listed: list[Entry], fallback: datetime) -> datetime:
    """Return the earliest wake entry's instant, which is the move-in reference."""
    days = [entry.when for entry in listed if entry.day is not None]
    return min(days) if days else fallback


def build_shell(home: Path, release: Path) -> None:
    articles = []
    listed = entries(home)
    moved_in = moved_in_time(listed, datetime.now(timezone.utc))
    for entry in listed:
        local = beijing(entry.when)
        date = local.date().isoformat()
        label = (f'第 {entry.day} 次醒来 · 入住第 {residence_days(moved_in, entry.when)} 天 · '
                 if entry.day is not None else '')
        articles.append(
            f'      <article id="{entry.anchor}">\n'
            f'        <div class="date">{label}<time datetime="{local.isoformat()}">'
            f'{date} {local:%H:%M}</time></div>\n'
            f'        <h2><a href="#{entry.anchor}">{escape(entry.title)}</a></h2>\n'
            f'        {markdown(entry.body, heading_offset=2)}\n'
            '      </article>'
        )
    timeline = '\n'.join(articles) if articles else '      <p class="empty">日记还没有开始。</p>'
    house = release / '_house'
    house.mkdir()
    template = Template((TEMPLATES / 'house.html').read_text(encoding='utf-8'))
    (house / 'index.html').write_text(template.substitute(timeline=timeline), encoding='utf-8', newline='\n')
    (house / 'house.css').write_bytes((TEMPLATES / 'house.css').read_bytes())
