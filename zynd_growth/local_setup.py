"""Create an owner-only local password config, never change Cloud credentials."""
import json
import os
import secrets
from .config import ROOT


def main():
    path = ROOT/'.streamlit/secrets.toml'
    path.parent.mkdir(exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY|os.O_CREAT|os.O_EXCL, 0o600)
    except FileExistsError:
        print('Existing local secrets file preserved; no credentials changed.')
        return
    password = secrets.token_urlsafe(32)
    with os.fdopen(fd, 'w') as f:
        f.write('[passwords]\nlocal = '+json.dumps(password)+'\n\n[growth]\nbackend = "sqlite"\ndeployment = "local"\n')
    print('Created ignored .streamlit/secrets.toml with owner-only permissions and a unique local password. No values are displayed. Cloud authentication is unchanged.')


if __name__ == '__main__':
    main()
