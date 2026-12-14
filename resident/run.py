"""Command-line entry point for the AI resident."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import signal
import tempfile
import time
from uuid import uuid4

if __package__ in (None, ''):
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from resident.budget import daily_remaining
from resident.client import Client
from resident.config import Limits, ModelConfig, Paths, ResidentError
from resident.pages import TEMPLATES, entries, write_entry
from resident.storage import (
    BusyError, Repository, activate, command_lock, commit_and_publish, current_release,
    prepare_release, read_state, remove_tree, sweep_stale_temps, write_state,
)
from resident.tools import StagedTools, TOOLS, TOOL_SPECS
from resident.validation import RuleError


FAILED = 1
PAUSED = 3
MISSING_CONFIG = 4
BUSY = 5


def now():
    return datetime.now(timezone.utc)


def status(paths):
    state = read_state(paths.state)
    return json.dumps({
        'day': state['day'],
        'last_result': state['last_result'],
        'current_release': current_release(paths),
        'paused': os.path.lexists(paths.paused),
        'total_tokens': state['total_tokens'],
    }, ensure_ascii=False, indent=2)


def init(paths, limits):
    if paths.state.exists():
        read_state(paths.state)
        if not paths.home.is_dir() or current_release(paths) is None:
            raise ResidentError('existing home is incomplete')
        return 'existing home is initialized'
    if paths.home.exists() or os.path.lexists(paths.current):
        raise ResidentError('existing home has no state; inspect before running init')
    paths.logs.mkdir(exist_ok=True)
    paths.home.mkdir()
    repo = Repository(paths.home)
    try:
        repo.init()
        with tempfile.TemporaryDirectory(prefix='.init-', dir=paths.root) as directory:
            workspace = Path(directory)
            stage = workspace / 'home'
            site = stage / 'site'
            site.mkdir(parents=True)
            (stage / 'diary').mkdir()
            for name in ('index.html', 'style.css'):
                (site / name).write_bytes((TEMPLATES / name).read_bytes())
            (stage / 'notes.md').write_bytes(b'')
            state = {'day': 0, 'last_result': 'initialized', 'total_tokens': 0, 'day_commits': ['']}
            release = commit_and_publish(paths, repo, stage, workspace, None, 'Initialize resident home', state, limits)
    except (OSError, ResidentError, RuleError):
        if not paths.state.exists():
            remove_tree(paths.home)
        raise
    return f'initialized release {release}'


def publish(paths, limits):
    state = read_state(paths.state)
    repo = Repository(paths.home)
    sha = repo.head()
    with tempfile.TemporaryDirectory(prefix='.publish-', dir=paths.root) as directory:
        repo.export(sha, Path(directory), limits)
        release = prepare_release(paths, Path(directory), state['day'], sha, limits)
        if current_release(paths) == release.name:
            return f'release {release.name} is already current'
        activate(paths, release)
    return f'published release {release.name}'


def rollback(paths, limits, count):
    state = read_state(paths.state)
    day = state['day'] - count
    if count < 1 or day < 0:
        raise ResidentError('rollback count must be between 1 and the current day')
    repo = Repository(paths.home)
    repo.require_clean()
    parent = repo.head()
    with tempfile.TemporaryDirectory(prefix='.rollback-', dir=paths.root) as directory:
        workspace = Path(directory)
        stage = workspace / 'home'
        stage.mkdir()
        original = state['day_commits'][day]
        repo.export(original, stage, limits)
        (stage / 'diary').mkdir(exist_ok=True)
        for entry in entries(paths.home):
            if entry.day is None:
                name = f'{entry.anchor}.md'
                (stage / 'diary' / name).write_bytes((paths.home / 'diary' / name).read_bytes())
        body = f'房东撤销了第 {day + 1} 次醒来的改动。' if count == 1 else (
            f'房东撤销了第 {day + 1} 次至第 {state["day"]} 次醒来的改动。')
        write_entry(stage, f'rollback-{uuid4().hex}', now(), '房东撤销了改动', body)
        state.update(day=day, last_result=f'rolled back {count} wake(s)', day_commits=state['day_commits'][:day + 1])
        release = commit_and_publish(paths, repo, stage, workspace, parent,
                                      f'Roll back {count} resident wake(s)', state, limits)
    return f'rolled back to wake {day} in release {release}'


def _record(log, config, event, **details):
    clean = {key: config.redact(value) if isinstance(value, str) else value for key, value in details.items()}
    line = json.dumps({'at': now().isoformat(), 'event': event, **clean}, ensure_ascii=True)
    log.write(config.redact(line) + '\n')
    log.flush()


def _model_loop(client, tools, prompt, day, when, log, config, limits, usage, deadline):
    messages = tools.context(day, when, prompt)
    for number in range(1, limits.rounds + 1):
        reply, prompt_tokens, completion_tokens = client.complete(
            messages, TOOLS, min(limits.max_tokens, limits.tokens - usage[0]), deadline,
        )
        usage[0] += prompt_tokens + completion_tokens
        _record(log, config, 'round', round=number, prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens, total_tokens=usage[0])
        assistant = client.assistant_message(reply)
        calls = assistant.get('tool_calls', [])
        messages.append(assistant)
        for index, call in enumerate(calls):
            function = call['function']
            name = function['name']
            safe_name = name if name in TOOL_SPECS else 'unknown'
            final_call = index + 1 == len(calls)
            try:
                output = tools.invoke(name, function['arguments'], final_call=final_call)
            except RuleError as exc:
                reason = config.redact(str(exc))
                output = {'error': reason}
                _record(log, config, 'tool', round=number, tool=safe_name, error=reason, **tools.summary)
            else:
                _record(log, config, 'tool', round=number, tool=safe_name, result='ok', **tools.summary)
            if tools.finished is not None:
                return tools.finished
            if final_call:
                output['remaining'] = tools.remaining(limits.rounds - number, max(0, limits.tokens - usage[0]))
            messages.append({'role': 'tool', 'tool_call_id': call['id'],
                             'content': json.dumps(output, ensure_ascii=False)})
        if usage[0] >= limits.tokens:
            raise ResidentError('token budget exhausted')
        if not calls:
            messages.append({'role': 'user', 'content': '请用工具继续，完成后调用 finish。'})
    raise ResidentError('tool round limit exhausted')


def wake(paths, config, limits, prompt):
    state = read_state(paths.state)
    day = state['day'] + 1
    when = now()
    log_path = paths.logs / f'{when:%Y%m%dT%H%M%S}-{uuid4().hex}.jsonl'
    usage = [0]
    deadline = time.monotonic() + limits.wake_timeout_seconds
    with log_path.open('x', encoding='utf-8', newline='\n') as log:
        _record(log, config, 'start', day=day)
        try:
            limits = daily_remaining(paths.logs, when, limits)
            client = Client(config, limits)
            repo = Repository(paths.home)
            repo.require_clean()
            parent = repo.head()
            with tempfile.TemporaryDirectory(prefix='.wake-', dir=paths.root) as directory:
                workspace = Path(directory)
                stage = workspace / 'home'
                stage.mkdir()
                repo.export(parent, stage, limits)
                tools = StagedTools(stage, limits, config.key)
                title, diary = _model_loop(client, tools, prompt, day, when, log, config, limits, usage, deadline)
                write_entry(stage, f'day-{day:03d}', when, title, diary)
                new_state = {**state, 'day': day, 'last_result': 'success',
                             'day_commits': [*state['day_commits'], ''],
                             'total_tokens': state['total_tokens'] + usage[0]}
                release = commit_and_publish(paths, repo, stage, workspace, parent,
                                             f'Wake on day {day}', new_state, limits)
        except (ResidentError, RuleError, OSError, ValueError) as exc:
            reason = config.redact(str(exc)) if isinstance(exc, (ResidentError, RuleError)) else 'wake storage or configuration error'
            state['last_result'] = reason
            state['total_tokens'] += usage[0]
            write_state(paths.state, state)
            _record(log, config, 'failure', reason=reason, total_tokens=usage[0])
            raise ResidentError(reason) from None
        _record(log, config, 'success', day=day, release=release, total_tokens=usage[0])
    return f'published day {day} in release {release}'


def _interrupt(_signum, _frame):
    raise ResidentError('resident command interrupted')


def main(argv=None):
    previous = signal.signal(signal.SIGTERM, _interrupt)
    try:
        return _command(argv)
    finally:
        signal.signal(signal.SIGTERM, previous)


def _command(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state-dir', type=Path, default=Path(os.environ.get('RESIDENT_STATE_DIR', '/var/lib/ai-resident')))
    parser.add_argument('--prompt', type=Path, default=Path(os.environ.get('RESIDENT_PROMPT_FILE', TEMPLATES / 'system.zh.txt')))
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('init', 'wake', 'publish', 'status'):
        commands.add_parser(name)
    commands.add_parser('rollback').add_argument('count', nargs='?', type=int, default=1)
    args = parser.parse_args(argv)
    config = ModelConfig.from_env()

    def output(message, code=0):
        print(config.redact(message))
        return code

    try:
        paths = Paths(args.state_dir.resolve())
        if args.command == 'wake':
            if os.path.lexists(paths.paused):
                return output('resident is paused', PAUSED)
            if not config.complete:
                return output('missing resident API configuration', MISSING_CONFIG)
        if args.command == 'status':
            if not paths.state.is_file():
                raise ResidentError('state is missing, run init first')
            return output(status(paths))
        limits = Limits.from_env()
        if args.command == 'init':
            paths.root.mkdir(parents=True, exist_ok=True)
        elif not paths.root.is_dir():
            raise ResidentError('state directory is missing, run init first')
        with command_lock(paths.root):
            if args.command == 'wake' and os.path.lexists(paths.paused):
                return output('resident is paused', PAUSED)
            sweep_stale_temps(paths)
            if args.command == 'init':
                return output(init(paths, limits))
            if args.command == 'wake':
                return output(wake(paths, config, limits, args.prompt))
            if args.command == 'publish':
                return output(publish(paths, limits))
            return output(rollback(paths, limits, args.count))
    except BusyError as exc:
        return output(str(exc), BUSY)
    except (ResidentError, RuleError) as exc:
        return output(str(exc), FAILED)
    except (OSError, ValueError):
        return output('resident filesystem or configuration error', FAILED)


if __name__ == '__main__':
    raise SystemExit(main())
