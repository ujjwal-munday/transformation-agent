"""Load config.yaml into the process environment.

A value already set in the environment wins, so a ConfigMap envFrom injection
overrides the file. Nothing in this module supplies a host, path, or secret.
"""
import os
from pathlib import Path


def config_path(environ=None, path=None):
    environ = os.environ if environ is None else environ
    if path:
        return Path(path)
    configured = (environ.get('CONFIG_FILE') or '').strip()
    if configured:
        return Path(configured)
    candidates = (
        Path.cwd() / 'config.yaml',
        Path(__file__).resolve().parents[2] / 'config.yaml',
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def parse_config_yaml(text):
    """Read a flat key: value document. Nested blocks are rejected."""
    values = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        if line.startswith('-') or line.endswith(':') or line.startswith('{'):
            raise ValueError('config.yaml must be a flat key: value mapping.')
        if ':' not in line:
            raise ValueError('config.yaml line must be key: value.')
        key, value = line.split(':', 1)
        key, value = key.strip(), value.strip()
        if not key or any(character.isspace() for character in key):
            raise ValueError('config.yaml key must be a single token.')
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
            value = value[1:-1]
        values[key] = value
    return values


def apply_config_file(environ=None, path=None):
    """Copy config.yaml into environ when that key is unset or blank."""
    environ = os.environ if environ is None else environ
    source = config_path(environ, path)
    if source is None or not source.is_file():
        return {}
    loaded = parse_config_yaml(source.read_text(encoding='utf-8'))
    applied = {}
    for key, value in loaded.items():
        if not str(environ.get(key, '')).strip():
            environ[key] = value
            applied[key] = value
    return applied
