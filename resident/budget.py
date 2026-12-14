"""Share the original daily limits across wakes, including interrupted ones."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json

from resident.config import ResidentError
from resident.pages import BEIJING


def daily_remaining(logs, when, limits):
    # A run belongs to its start date. The runner holds the command lock.
    local = when.astimezone(BEIJING).replace(hour=0, minute=0, second=0, microsecond=0)
    start = local.astimezone(timezone.utc)
    end = start + timedelta(days=1)
    tokens, rounds, written = 0, 0, 0
    for date in (start, end):
        for path in logs.glob(f'{date:%Y%m%d}T*-*.jsonl'):
            instant = datetime.strptime(path.name[:15], '%Y%m%dT%H%M%S').replace(tzinfo=timezone.utc)
            if not start <= instant < end:
                continue
            with path.open(encoding='utf-8') as stream:
                for line in stream:
                    event = json.loads(line)
                    if event['event'] == 'round':
                        tokens += event['prompt_tokens'] + event['completion_tokens']
                        rounds += 1
                    elif event['event'] == 'tool' and event.get('result') == 'ok' and event['tool'] in (
                            'write_file', 'write_notes', 'finish'):
                        # Older runs omit sizes for notes and finish. Reserve their
                        # maximum UTF-8 size on the transition day only.
                        chars = (limits.notes_chars if event['tool'] == 'write_notes'
                                 else limits.diary_chars + limits.title_chars)
                        written += event.get('bytes', 4 * chars)
    if tokens >= limits.tokens:
        raise ResidentError('daily token budget exhausted')
    if rounds >= limits.rounds:
        raise ResidentError('daily tool round limit exhausted')
    if written >= limits.daily_write_bytes:
        raise ResidentError('daily write byte limit exhausted')
    return replace(limits, tokens=limits.tokens-tokens, rounds=limits.rounds-rounds,
                   daily_write_bytes=limits.daily_write_bytes-written)
