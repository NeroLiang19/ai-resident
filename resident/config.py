"""Runtime settings and resource limits."""

from dataclasses import dataclass, fields
import os
from pathlib import Path


class ResidentError(Exception):
    """An operational error whose message is suitable for the operator."""


@dataclass(frozen=True)
class Limits:
    rounds: int = 30
    tokens: int = 200_000
    max_tokens: int = 8192
    file_bytes: int = 200 * 1024
    daily_write_bytes: int = 400 * 1024
    site_bytes: int = 20 * 1024 * 1024
    site_files: int = 500
    path_length: int = 120
    path_depth: int = 6
    diary_chars: int = 6000
    notes_chars: int = 20_000
    read_chars: int = 12_000
    recent_diaries: int = 7
    history_chars: int = 16_000
    title_chars: int = 120
    wake_timeout_seconds: int = 2400
    http_timeout_seconds: int = 300
    http_retries: int = 2
    http_backoff_seconds: float = 1.0

    @classmethod
    def from_env(cls):
        values = {}
        for field in fields(cls):
            key = f'RESIDENT_{field.name.upper()}'
            if key not in os.environ:
                continue
            try:
                value = field.type(os.environ[key])
                minimum = 0 if field.name in {'http_retries', 'http_backoff_seconds', 'recent_diaries'} else 1
                if not minimum <= value < float('inf'):
                    raise ValueError
            except ValueError:
                raise ResidentError(f'invalid limit {key}') from None
            values[field.name] = value
        return cls(**values)


@dataclass(frozen=True)
class Paths:
    root: Path

    @property
    def home(self):
        return self.root / 'home'

    @property
    def state(self):
        return self.root / 'state.json'

    @property
    def current(self):
        return self.root / 'current'

    @property
    def releases(self):
        return self.root / 'releases'

    @property
    def logs(self):
        return self.root / 'runs'

    @property
    def paused(self):
        return self.root / 'PAUSED'


@dataclass(frozen=True)
class ModelConfig:
    base: str
    key: str
    model: str
    # Most OpenAI-compatible gateways accept "max_tokens". Reasoning models and
    # some newer gateways require "max_completion_tokens" instead.
    max_tokens_field: str = 'max_tokens'

    @classmethod
    def from_env(cls):
        return cls(*(os.environ.get(f'RESIDENT_{name}', '') for name in ('API_BASE', 'API_KEY', 'MODEL')),
                   max_tokens_field=os.environ.get('RESIDENT_MAX_TOKENS_FIELD', 'max_tokens'))

    @property
    def complete(self):
        return all(value.strip() for value in (self.base, self.key, self.model))

    def redact(self, message: str) -> str:
        return message.replace(self.key, '[redacted]') if self.key else message
