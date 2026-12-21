import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = ROOT / '.growth' / 'discovery.sqlite3'


def utcnow():
    return datetime.now(timezone.utc).isoformat()


def normalize_tokens(tokens):
    values = tokens.split(',') if isinstance(tokens, str) else (tokens or [])
    return list(dict.fromkeys(value.strip() for value in values
                              if isinstance(value, str) and value.strip()))


def load_tokens(secrets=None):
    """Resolve a deduplicated token pool in memory; never write credentials."""
    tokens = normalize_tokens(os.environ.get('GITHUB_TOKENS'))
    if tokens:
        return tokens
    from .settings import get_settings
    settings = get_settings(secrets)
    tokens = normalize_tokens(settings.get('github', {}).get('tokens'))
    if tokens:
        return tokens
    tokens = normalize_tokens(settings.get('growth', {}).get('github_tokens'))
    if tokens:
        return tokens
    return normalize_tokens(load_token(secrets))


def load_token(secrets=None):
    """Resolve existing credentials in memory. Never persist/log their values."""
    token = os.environ.get('GITHUB_TOKEN') or os.environ.get('GH_TOKEN')
    if token:
        return token
    if secrets is not None:
        from .settings import get_settings
        tokens = get_settings(secrets).get('github', {}).get('tokens', [])
        if tokens:
            return tokens if isinstance(tokens, str) else tokens[0]
    paths = [ROOT / '.streamlit/secrets.toml', Path.home() / '.streamlit/secrets.toml']
    if os.environ.get('ZYND_SECRETS_FILE'):
        paths.insert(0, Path(os.environ['ZYND_SECRETS_FILE']).expanduser())
    for path in paths:
        if path.exists():
            from .settings import tomllib
            with path.open('rb') as f:
                tokens = tomllib.load(f).get('github', {}).get('tokens', [])
            if tokens:
                return tokens if isinstance(tokens, str) else tokens[0]
    for command, stdin in [(['gh', 'auth', 'token'], None),
                            (['git', 'credential', 'fill'], 'protocol=https\nhost=github.com\n\n')]:
        try:
            result = subprocess.run(command, input=stdin, capture_output=True, text=True,
                                    timeout=10, env={**os.environ, 'GIT_TERMINAL_PROMPT': '0'})
            if result.returncode == 0:
                if stdin:
                    values = dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)
                    if values.get('password'):
                        return values['password']
                elif result.stdout.strip():
                    return result.stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            pass
    raise RuntimeError('No GitHub credential found. Set GITHUB_TOKEN or ZYND_SECRETS_FILE locally.')


def event_config():
    return json.loads((ROOT / 'config/hackathon_growth.json').read_text())
