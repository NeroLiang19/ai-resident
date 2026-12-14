"""Git snapshots, the command lock, state, and atomic release activation."""

from contextlib import contextmanager
import errno
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import signal
import stat
import subprocess
import tempfile
from uuid import uuid4

from resident.config import ResidentError
from resident.pages import DAY_ENTRY, ROLLBACK_ENTRY, build_shell
from resident.validation import site_path, validate_site


COMMIT_ID = re.compile(r'[0-9a-f]{40}\Z')
RELEASE_NAME = re.compile(r'[0-9]{3,}-[0-9a-f]{8,40}(?:-[0-9a-f]{32})?\Z')


class BusyError(ResidentError):
    pass


def remove_tree(path: Path) -> None:
    def remove_readonly(function, name, exc):
        if os.name != 'nt' or not isinstance(exc, PermissionError):
            raise exc
        os.chmod(name, stat.S_IWRITE | stat.S_IREAD)
        function(name)

    shutil.rmtree(path, onexc=remove_readonly)


def sweep_stale_temps(paths) -> None:
    workspace_name = re.compile(r'\.(?:init|wake|publish|rollback)-[a-z0-9_]{8}\Z')
    pointer_name = re.compile(r'\.(?:current-[a-f0-9]{32}|state-[a-f0-9]{32}\.tmp)\Z')
    for path in paths.root.iterdir():
        if pointer_name.fullmatch(path.name) and (path.is_file() or path.is_symlink()):
            path.unlink()
        if workspace_name.fullmatch(path.name) and path.is_dir() and not path.is_symlink() and not path.is_junction():
            backup = path / 'backup'
            if not backup.is_dir() or not any(backup.iterdir()):
                remove_tree(path)
    if paths.releases.is_dir():
        for path in paths.releases.glob('.build-*'):
            if (re.fullmatch(r'\.build-[a-z0-9_]{8}', path.name) and path.is_dir()
                    and not path.is_symlink() and not path.is_junction()):
                remove_tree(path)


@contextmanager
def command_lock(root: Path):
    with (root / '.lock').open('a+b') as lock:
        try:
            if os.name == 'nt':
                import msvcrt
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                raise
            raise BusyError('another resident command holds the lock') from None
        yield


def write_state(path: Path, state: dict) -> None:
    tmp = path.with_name(f'.state-{uuid4().hex}.tmp')
    try:
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + '\n', encoding='utf-8', newline='\n')
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def read_state(path: Path) -> dict:
    try:
        state = json.loads(path.read_text(encoding='utf-8'))
        day, commits = state['day'], state['day_commits']
        if (type(day) is not int or day < 0 or len(commits) != day + 1
                or not all(COMMIT_ID.fullmatch(sha) for sha in commits)
                or type(state['total_tokens']) is not int or state['total_tokens'] < 0
                or not isinstance(state['last_result'], str)):
            raise ValueError
    except FileNotFoundError:
        raise ResidentError('state is missing, run init first') from None
    except (ValueError, KeyError, TypeError):
        raise ResidentError('state.json is invalid') from None
    return state


class Repository:
    def __init__(self, home: Path):
        self.home = home
        self.git_dir = home / '.git'
        self.env = {name: os.environ[name] for name in (
            'PATH', 'PATHEXT', 'SystemRoot', 'WINDIR', 'COMSPEC', 'TEMP', 'TMP',
        ) if name in os.environ}
        self.env.update({
            'HOME': str(home.parent),
            'XDG_CONFIG_HOME': str(home.parent),
            'GIT_CONFIG_NOSYSTEM': '1',
            'GIT_CONFIG_GLOBAL': os.devnull,
            'GIT_TERMINAL_PROMPT': '0',
            'GIT_AUTHOR_NAME': 'resident',
            'GIT_AUTHOR_EMAIL': 'resident@localhost',
            'GIT_COMMITTER_NAME': 'resident',
            'GIT_COMMITTER_EMAIL': 'resident@localhost',
            'GIT_OPTIONAL_LOCKS': '0',
            'LC_ALL': 'C',
        })

    def _run(self, *args, tree=None, index=None, input_data=None, init=False) -> bytes:
        tree = self.home if tree is None else tree
        options = [
            '-c', f'safe.directory={self.home.as_posix()}',
            '-c', 'core.autocrlf=false',
            '-c', 'core.fsmonitor=false',
            '-c', f'core.hooksPath={(self.git_dir / "disabled-hooks").as_posix()}',
        ]
        if not init:
            options.extend([f'--git-dir={self.git_dir}', f'--work-tree={tree}'])
        env = self.env.copy()
        if index is not None:
            env['GIT_INDEX_FILE'] = str(index)
        try:
            result = subprocess.run(['git', *options, *args], cwd=tree, env=env,
                                    input=input_data if input_data is not None else b'',
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
        except (OSError, subprocess.CalledProcessError):
            raise ResidentError(f'git {args[0]} failed') from None
        return result.stdout

    def init(self) -> None:
        self._run('init', '--quiet', '--initial-branch=main', '--object-format=sha1', '--template=', init=True)

    def head(self) -> str:
        sha = self._run('rev-parse', '--verify', 'HEAD^{commit}').decode('ascii').strip()
        if not COMMIT_ID.fullmatch(sha):
            raise ResidentError('unexpected Git commit ID')
        return sha

    def require_clean(self) -> None:
        if self._run('status', '--porcelain=v1', '--untracked-files=all', '--ignored'):
            raise ResidentError('home has uncommitted files')

    def prepare(self, tree: Path, index: Path, parent: str | None, message: str) -> str:
        self._run('add', '--all', '--force', '--', '.', tree=tree, index=index)
        tree_id = self._run('write-tree', tree=tree, index=index).decode('ascii').strip()
        parents = ['-p', parent] if parent else []
        return self._run('commit-tree', tree_id, *parents, '-m', message).decode('ascii').strip()

    def install_commit(self, sha: str, old: str | None) -> None:
        self._run('read-tree', sha)
        self._run('update-ref', 'HEAD', sha, old or '0' * 40)

    def restore_commit(self, old: str | None, new: str) -> None:
        if old is None:
            self._run('update-ref', '-d', 'HEAD', new)
            self._run('read-tree', '--empty')
        else:
            self._run('update-ref', 'HEAD', old, new)
            self._run('read-tree', old)

    def export(self, sha: str, root: Path, limits) -> None:
        """Export committed files as raw blobs, independent of checkout or archive filters."""
        listing = self._run('ls-tree', '-r', '-z', sha)
        records = []
        site = root / 'site'
        site.mkdir()
        for record in listing.split(b'\x00'):
            if not record:
                continue
            details, raw_name = record.split(b'\t', 1)
            mode, kind, blob = details.split(b' ')
            try:
                name = raw_name.decode('ascii')
            except UnicodeDecodeError:
                raise ResidentError('home contains a nonportable tracked path') from None
            if mode != b'100644' or kind != b'blob':
                raise ResidentError(f'{name}: tracked entries must be regular files')
            path = PurePosixPath(name)
            if name.startswith('site/'):
                destination = site_path(site, name[5:], limits)
            elif path.parts == ('notes.md',):
                destination = root / 'notes.md'
            elif len(path.parts) == 2 and path.parts[0] == 'diary' and (
                    DAY_ENTRY.fullmatch(path.name) or ROLLBACK_ENTRY.fullmatch(path.name)):
                destination = root / 'diary' / path.name
            else:
                raise ResidentError(f'{name}: unexpected tracked home file')
            records.append((blob, destination))
        payload = b''.join(blob + b'\n' for blob, _ in records)
        response = io.BytesIO(self._run('cat-file', '--batch', input_data=payload))
        for blob, destination in records:
            header = response.readline().split()
            if len(header) != 3 or header[0] != blob or header[1] != b'blob':
                raise ResidentError('git returned an invalid blob')
            data = response.read(int(header[2]))
            if response.read(1) != b'\n':
                raise ResidentError('git returned an incomplete blob')
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(data)


def _same_files(left: Path, right: Path) -> bool:
    if right.is_symlink() or right.is_junction() or not right.is_dir():
        return False
    first = {item.relative_to(left): item for item in left.rglob('*')}
    second = {item.relative_to(right): item for item in right.rglob('*')}
    if first.keys() != second.keys():
        return False
    for name, candidate in second.items():
        if candidate.is_symlink() or candidate.is_junction():
            return False
        if first[name].is_dir():
            if not candidate.is_dir():
                return False
        elif (not candidate.is_file() or candidate.stat().st_nlink != 1
              or first[name].read_bytes() != candidate.read_bytes()):
            return False
    return True


def prepare_release(paths, home: Path, day: int, sha: str, limits) -> Path:
    validate_site(home / 'site', limits)
    paths.releases.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.build-', dir=paths.releases) as temp:
        draft = Path(temp) / 'release'
        shutil.copytree(home / 'site', draft)
        build_shell(home, draft)
        active = current_release(paths)
        if active and active.startswith(f'{day:03d}-{sha}-'):
            candidate = paths.releases / active
            if _same_files(draft, candidate):
                return candidate
        for length in range(8, len(sha) + 1):
            candidate = paths.releases / f'{day:03d}-{sha[:length]}'
            if _same_files(draft, candidate):
                return candidate
            if not os.path.lexists(candidate):
                os.rename(draft, candidate)
                return candidate
        while True:
            candidate = paths.releases / f'{day:03d}-{sha}-{uuid4().hex}'
            if not os.path.lexists(candidate):
                os.rename(draft, candidate)
                return candidate


def _windows_pointer() -> bool:
    # The opt-in text pointer supports Windows tests without symlink privileges.
    return os.name == 'nt' and os.environ.get('RESIDENT_WINDOWS_POINTER') == '1'


def activate(paths, release: Path) -> None:
    if current_release(paths) == release.name:
        return
    tmp = paths.root / f'.current-{uuid4().hex}'
    target = Path('releases') / release.name
    try:
        if _windows_pointer():
            tmp.write_text(target.as_posix(), encoding='ascii')
        else:
            tmp.symlink_to(target, target_is_directory=True)
        os.replace(tmp, paths.current)
    finally:
        tmp.unlink(missing_ok=True)


def current_release(paths) -> str | None:
    try:
        if _windows_pointer():
            target = Path(paths.current.read_text(encoding='ascii'))
        else:
            target = paths.current.readlink()
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        raise ResidentError('current is not a release pointer') from None
    if len(target.parts) != 2 or target.parts[0] != 'releases' or not RELEASE_NAME.fullmatch(target.name):
        raise ResidentError('current does not point to a release')
    release = paths.root / target
    if release.is_symlink() or release.is_junction() or not release.is_dir():
        raise ResidentError('current does not point to a release directory')
    return target.name


@contextmanager
def _defer_interrupts():
    requested = False

    def defer(_signum, _frame):
        nonlocal requested
        requested = True

    def check():
        if requested:
            raise ResidentError('resident command interrupted')

    previous = signal.signal(signal.SIGTERM, defer)
    try:
        yield check
    finally:
        signal.signal(signal.SIGTERM, previous)


def commit_and_publish(paths, repo, stage: Path, workspace: Path, old: str | None,
                       message: str, state: dict, limits) -> str:
    sha = repo.prepare(stage, workspace / 'index', old, message)
    state['day_commits'][-1] = sha
    release = prepare_release(paths, stage, state['day'], sha, limits)
    with _defer_interrupts() as check:
        _install(paths, repo, stage, workspace, old, sha, release, state, check)
    return release.name


def _install(paths, repo, stage, workspace, old, sha, release, state, check) -> None:
    backup = workspace / 'backup'
    backup.mkdir()
    previous_state = paths.state.read_bytes() if paths.state.exists() else None
    old_entries, new_entries = [], []
    installed = False
    state_written = False
    try:
        for name in ('site', 'diary', 'notes.md'):
            dest, source = paths.home / name, stage / name
            if dest.exists():
                os.rename(dest, backup / name)
                old_entries.append(name)
            if source.exists():
                os.rename(source, dest)
                new_entries.append(name)
            check()
        try:
            repo.install_commit(sha, old)
        except ResidentError:
            repo._run('read-tree', old) if old else repo._run('read-tree', '--empty')
            raise
        installed = True
        check()
        write_state(paths.state, state)
        state_written = True
        check()
        activate(paths, release)
    except (OSError, ResidentError):
        if state_written:
            if previous_state is None:
                paths.state.unlink()
            else:
                (backup / 'state.json').write_bytes(previous_state)
                os.replace(backup / 'state.json', paths.state)
        if installed:
            repo.restore_commit(old, sha)
        for name in reversed(new_entries):
            os.rename(paths.home / name, stage / name)
        for name in reversed(old_entries):
            os.rename(backup / name, paths.home / name)
        raise
