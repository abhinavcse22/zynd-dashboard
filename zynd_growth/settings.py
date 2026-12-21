"""Server-side configuration with safe errors and no credential diagnostics."""
import copy
import os
import threading
try:
    import tomllib
except ImportError:  # Existing Community Cloud Python runtimes may predate 3.11.
    import tomli as tomllib
from pathlib import Path
from .config import ROOT


class SettingsError(RuntimeError):
    pass


def merge(target, incoming):
    for key, value in incoming.items():
        if isinstance(value, dict) and isinstance(target.get(key), dict):
            merge(target[key], value)
        else:
            target[key] = copy.deepcopy(value)


def get_settings(streamlit_secrets=None):
    result = {}
    paths = [Path.home()/'.streamlit/secrets.toml', ROOT/'.streamlit/secrets.toml']
    if os.environ.get('ZYND_SECRETS_FILE'):
        paths.append(Path(os.environ['ZYND_SECRETS_FILE']).expanduser())
    for path in paths:
        if path.exists():
            try:
                with path.open('rb') as f:
                    merge(result, tomllib.load(f))
            except Exception:
                raise SettingsError('Local secrets could not be read. Fix the private TOML file; values are not displayed.') from None
    if streamlit_secrets is not None:
        try:
            cloud = streamlit_secrets.to_dict() if hasattr(streamlit_secrets, 'to_dict') else dict(streamlit_secrets)
            merge(result, cloud)
        except FileNotFoundError:
            pass  # Includes StreamlitSecretNotFoundError; authentication remains locked.
    overrides = [('ZYND_DASHBOARD_PASSWORD', 'passwords', 'local'),
                 ('ZYND_GROWTH_DATABASE_URL', 'growth', 'database_url'),
                 ('ZYND_GROWTH_BACKEND', 'growth', 'backend'),
                 ('ZYND_GROWTH_DEPLOYMENT', 'growth', 'deployment')]
    for env, section, key in overrides:
        if os.environ.get(env):
            result.setdefault(section, {})[key] = os.environ[env]
    return result


def secret_inventory(settings):
    """Only booleans/key names; safe to display after password authentication."""
    growth, supabase = settings.get('growth', {}), settings.get('supabase', {})
    dsn = growth.get('database_url') or supabase.get('database_url') or supabase.get('db_url')
    return {'workspace_password': bool([v for v in settings.get('passwords', {}).values() if isinstance(v, str) and v]),
            'github_token': bool(os.environ.get('GITHUB_TOKENS') or os.environ.get('GITHUB_TOKEN') or os.environ.get('GH_TOKEN') or settings.get('github', {}).get('tokens')),
            'legacy_google_service_account': bool(settings.get('gcp_service_account')),
            'legacy_supabase_url_and_api_key': bool(supabase.get('url') and supabase.get('key')),
            'growth_database_connection': bool(dsn),
            'growth_backend': growth.get('backend', 'postgres' if dsn else 'sqlite'),
            'deployment': growth.get('deployment', 'local')}


def with_deployment_context(settings, url=None):
    from urllib.parse import urlparse
    result = copy.deepcopy(settings)
    if (urlparse(url or '').hostname or '').endswith('.streamlit.app'):
        result.setdefault('growth', {})['deployment'] = 'community_cloud'
    return result


_PG_STORES = {}
_PG_STORES_LOCK = threading.Lock()


def open_store(settings=None, local_path=None, backend=None):
    from .store import Store
    from .config import DEFAULT_DB
    settings = settings if settings is not None else get_settings()
    growth, supabase = settings.get('growth', {}), settings.get('supabase', {})
    dsn = growth.get('database_url') or supabase.get('database_url') or supabase.get('db_url')
    selected = backend or growth.get('backend', 'postgres' if dsn else 'sqlite')
    if selected == 'postgres':
        if not dsn:
            raise SettingsError('Persistent growth storage needs [growth].database_url. The Supabase URL/API key are not a Postgres connection string.')
        validate_supabase_target(settings, dsn)
        from .postgres_store import PostgresStore
        # Disabling TLS is limited to explicitly configured loopback test/dev databases.
        from urllib.parse import urlparse
        host = urlparse(dsn).hostname
        local = host in ('127.0.0.1', 'localhost', '::1')
        cache_key = (dsn, not local)
        with _PG_STORES_LOCK:
            cached = _PG_STORES.get(cache_key)
            if cached is not None:
                return cached
        store = PostgresStore(dsn, require_tls=not local)
        with _PG_STORES_LOCK:
            existing = _PG_STORES.get(cache_key)
            if existing is not None:
                store.close()
                return existing
            _PG_STORES[cache_key] = store
        return store
    if selected != 'sqlite':
        raise SettingsError('Unsupported growth storage backend.')
    if growth.get('deployment') == 'community_cloud':
        raise SettingsError('Community Cloud discovery requires persistent Postgres storage; local SQLite fallback is disabled.')
    return Store(local_path or DEFAULT_DB)


def validate_supabase_target(settings, dsn):
    """Prevent accidentally pointing growth at a different existing Supabase project."""
    from urllib.parse import urlparse, unquote
    expected = urlparse(settings.get('supabase', {}).get('url', '')).hostname or ''
    if not expected.endswith('.supabase.co'):
        return
    parsed = urlparse(dsn)
    if parsed.hostname in ('127.0.0.1', 'localhost', '::1'):
        return  # Explicit local tests do not identify a hosted project.
    reference = expected.split('.')[0]
    direct = parsed.hostname == 'db.'+expected
    pooler = (parsed.hostname or '').endswith('.pooler.supabase.com') and unquote(parsed.username or '').endswith('.'+reference)
    if not (direct or pooler):
        raise SettingsError('The growth connection does not match the existing Supabase project. No database operation was performed.')
