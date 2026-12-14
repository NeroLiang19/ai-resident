#!/usr/bin/env python3
"""Start the AI resident from a fresh checkout, using only the standard library.

    python start.py --demo        offline first day: scripted model, no key, no network
    python start.py               live: RESIDENT_API_BASE / RESIDENT_API_KEY / RESIDENT_MODEL

With no command, ``start.py`` initializes the home if needed, runs one wake and
then serves the published site on a loopback address until interrupted.
Demo data and live data live in separate state directories and never mix.
"""

import argparse
import os
from pathlib import Path
import shutil
import sys
from uuid import uuid4


ROOT = Path(__file__).resolve().parent
STATE_ROOT = ROOT / '.local-state'
DEMO_STATE = STATE_ROOT / 'demo'
LIVE_STATE = STATE_ROOT / 'live'
DEFAULT_PROMPT = ROOT / 'resident' / 'templates' / 'system.zh.txt'
# Cleared in demo mode so a real key in the environment can never be sent to
# the scripted loopback endpoint.
API_VARIABLES = ('RESIDENT_API_BASE', 'RESIDENT_API_KEY', 'RESIDENT_MODEL',
                 'RESIDENT_MAX_TOKENS_FIELD')
COMMANDS = ('init', 'wake', 'publish', 'status', 'rollback')
MINIMUM_PYTHON = (3, 12)
STARTUP_FAILED = 2
# --fresh only moves a marked demo aside. Preserve nested files in the backup.
DEMO_MARKER = '.ai-resident-demo'
MARKER_TOKEN = 'ai-resident demo state; safe to remove with --fresh'
STATE_ENTRIES = {'state.json', 'home', 'releases', 'runs', 'current', '.lock', 'PAUSED', DEMO_MARKER}


def parse(argv):
    parser = argparse.ArgumentParser(
        prog='python start.py',
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='Commands: ' + ', '.join(COMMANDS) + '\n'
               'Without a command: init (if needed) + one wake + local site server.',
    )
    parser.add_argument('command', nargs='?', choices=COMMANDS,
                        help='run a single resident command and exit')
    parser.add_argument('count', nargs='?', type=int,
                        help='number of wakes to roll back (rollback only, default 1)')
    parser.add_argument('--demo', action='store_true',
                        help='offline first day against a scripted loopback model')
    parser.add_argument('--state-dir', type=Path,
                        help='state directory (default: .local-state/demo or .local-state/live)')
    parser.add_argument('--prompt', type=Path, default=DEFAULT_PROMPT,
                        help='system prompt file (default: resident/templates/system.zh.txt)')
    parser.add_argument('--host', default='127.0.0.1',
                        help='loopback address for the local site server (default 127.0.0.1)')
    parser.add_argument('--port', type=int, default=8765,
                        help='port for the local site server, 0 picks a free one (default 8765)')
    parser.add_argument('--no-wake', action='store_true', help='do not run a wake')
    parser.add_argument('--no-serve', action='store_true', help='do not start the site server')
    parser.add_argument('--fresh', action='store_true',
                         help='move a marked demo to a sibling backup before starting over')
    parser.add_argument('--verbose', action='store_true', help='log site server requests')
    args = parser.parse_args(argv)
    if args.count is not None and args.command != 'rollback':
        parser.error('count is only valid after rollback')
    if args.fresh and not args.demo:
        parser.error('--fresh only applies to --demo')
    if args.command is not None and (args.no_wake or args.no_serve or args.fresh):
        parser.error('--no-wake, --no-serve and --fresh need the default no-command mode')
    if not args.prompt.is_file():
        parser.error(f'prompt file not found: {args.prompt}')
    return parser, args


def _inside(path, parent):
    return path == parent or path.is_relative_to(parent)


def _check_runtime():
    if sys.version_info < MINIMUM_PYTHON:
        wanted = '.'.join(str(part) for part in MINIMUM_PYTHON)
        print(f'python {wanted} or newer is required (found {sys.version.split()[0]})', file=sys.stderr)
        return False
    if shutil.which('git') is None:
        print('git is required on PATH; the resident keeps its home in a git repository',
              file=sys.stderr)
        return False
    return True


def _demo_root():
    """Where demo data may live; overridable so tests and operators can move it."""
    return Path(os.environ.get('RESIDENT_DEMO_STATE_DIR', DEMO_STATE)).resolve()


def _state_dir(args):
    demo_root = _demo_root()
    live_root = LIVE_STATE.resolve()
    if args.state_dir is not None:
        state = args.state_dir.resolve()
    else:
        state = demo_root if args.demo else live_root
    # A demo must never write into live data, whatever the operator passes.
    if args.demo and not _inside(state, demo_root):
        raise SystemExit(f'--demo refuses a state directory outside {demo_root}')
    # Demo and live data must stay disjoint in both directions.
    other = live_root if args.demo else demo_root
    if _inside(state, other) or _inside(other, state):
        raise SystemExit(f'state directory {state} and {other} must not contain each other')
    if not args.demo and any(os.path.lexists(path / DEMO_MARKER) for path in (state, *state.parents)):
        raise SystemExit('live mode refuses an existing demo directory')
    if args.demo and any((p / 'state.json').is_file() and (p / 'home').is_dir() for p in state.parents):
        raise SystemExit('demo mode refuses to run inside an existing home')
    return state


def _unexpected_entries(state):
    try:
        return sorted(entry.name for entry in state.iterdir() if entry.name not in STATE_ENTRIES)
    except OSError:
        return ['<unreadable>']


def _prepare_demo(state, args):
    if state.exists() and (args.fresh or not state.is_dir() or any(state.iterdir())):
        refusal = _fresh_refusal(state)
        if refusal:
            raise ValueError(f'--demo refuses to delete or reuse {state}: {refusal}')
        if args.fresh:
            backup = state.with_name(f'{state.name}.previous-{uuid4().hex}')
            state.rename(backup)
            print(f'previous demo saved at {backup}')
    if args.command in (None, 'init') and not (state / DEMO_MARKER).exists():
        state.mkdir(parents=True, exist_ok=True)
        with (state / DEMO_MARKER).open('x', encoding='ascii') as stream:
            stream.write(MARKER_TOKEN + '\n')


def _fresh_refusal(state):
    """Only directories previously initialized for a demo can be reused."""
    if state == Path(state.anchor):
        return 'it is a filesystem root'
    if state == Path.home().resolve():
        return 'it is the home directory'
    if _inside(ROOT, state):
        return 'it contains this package'
    if (state / DEMO_MARKER).is_symlink():
        return 'invalid demo marker'
    try:
        if (state / DEMO_MARKER).read_text(encoding='ascii').strip() != MARKER_TOKEN:
            return 'it has no demo marker'
    except (OSError, UnicodeError):
        return 'it has no demo marker'
    unexpected = _unexpected_entries(state)
    if unexpected:
        return 'it holds files this launcher did not create: ' + ', '.join(unexpected[:5])
    return None


def _prepare_environment(demo):
    if os.name == 'nt':
        # Windows cannot publish a symlink without privileges; use the text pointer.
        os.environ.setdefault('RESIDENT_WINDOWS_POINTER', '1')
    if demo:
        for name in API_VARIABLES:
            os.environ.pop(name, None)


def _runner(state, args, command, count=None):
    from resident import run

    argv = ['--state-dir', str(state), '--prompt', str(args.prompt), command]
    if count is not None:
        argv.append(str(count))
    return run.main(argv)


def _serve(state, args):
    from resident.config import Paths
    from resident.serve import create_server

    server = create_server(Paths(state), args.host, args.port, verbose=args.verbose)
    shown = f'[{args.host}]' if ':' in args.host else args.host
    print(f'serving the current release at http://{shown}:{server.server_port}/')
    print('press Ctrl+C to stop')
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        print('site server stopped')
    finally:
        server.server_close()
    return 0


def _first_day(state, args):
    code = _runner(state, args, 'init')
    if code:
        return code
    if not args.no_wake:
        code = _runner(state, args, 'wake')
        if code:
            return code
    if args.no_serve:
        return 0
    return _serve(state, args)


def main(argv=None):
    parser, args = parse(argv)
    if not _check_runtime():
        return STARTUP_FAILED
    from resident.serve import LOOPBACK_HOSTS

    if args.host not in LOOPBACK_HOSTS:
        print(f'--host must be a loopback address ({", ".join(sorted(LOOPBACK_HOSTS))})',
              file=sys.stderr)
        return STARTUP_FAILED
    try:
        state = _state_dir(args)
    except SystemExit as exc:
        parser.error(str(exc))
    _prepare_environment(args.demo)
    if args.command is None:
        # A forwarded command prints its own machine-readable output, so the
        # banner only appears in the default start mode.
        print(f'mode:  {"demo (offline, scripted model)" if args.demo else "live"}')
        print(f'state: {state}')

    if args.demo:
        from resident.demo import DEMO_KEY, DEMO_MODEL, demo_model

        try:
            _prepare_demo(state, args)
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
        with demo_model() as base:
            os.environ['RESIDENT_API_BASE'] = base
            os.environ['RESIDENT_API_KEY'] = DEMO_KEY
            os.environ['RESIDENT_MODEL'] = DEMO_MODEL
            return _dispatch(state, args)
    return _dispatch(state, args)


def _dispatch(state, args):
    if args.command is not None:
        return _runner(state, args, args.command, args.count)
    code = _first_day(state, args)
    from resident import run

    if code == run.MISSING_CONFIG:
        print('set RESIDENT_API_BASE, RESIDENT_API_KEY and RESIDENT_MODEL, '
              'or run "python start.py --demo" for an offline first day')
    return code


if __name__ == '__main__':
    raise SystemExit(main())
