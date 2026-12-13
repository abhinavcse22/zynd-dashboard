"""Read only deployment metadata; output neither credentials nor secret values."""
import json
import subprocess
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import requests
from zynd_growth.config import load_token

try:
    token = load_token()
    headers = {'Authorization': 'Bearer '+token, 'Accept': 'application/vnd.github+json'}
    base = 'https://api.github.com/repos/abhinavcse22/zynd-dashboard'
    repo = requests.get(base, headers=headers, timeout=20)
    if repo.ok:
        data = repo.json()
        print(json.dumps({'repository': data['full_name'], 'default_branch': data['default_branch'],
                          'homepage': data.get('homepage'), 'private': data.get('private')}))
    for endpoint in ('deployments?per_page=10', 'actions/workflows'):
        response = requests.get(base+'/'+endpoint, headers=headers, timeout=20)
        if not response.ok:
            print(json.dumps({'endpoint': endpoint, 'status': response.status_code}))
            continue
        data = response.json()
        if isinstance(data, list):
            print(json.dumps({'deployment_environments': [row.get('environment') for row in data]}))
        else:
            print(json.dumps({'workflows': [{'name': row['name'], 'path': row['path'], 'state': row['state']} for row in data.get('workflows', [])]}))
except Exception:
    print('GitHub deployment metadata unavailable; no credentials displayed.')
try:
    result = subprocess.run(['supabase','projects','list','--output','json'], capture_output=True, text=True, timeout=30)
    data = json.loads(result.stdout) if result.returncode == 0 else []
    matches = [{'name': row.get('name'), 'id': row.get('id'), 'region': row.get('region'), 'status': row.get('status')}
               for row in data if 'zynd' in str(row.get('name', '')).lower()]
    print(json.dumps({'accessible_zynd_supabase_projects': matches, 'cli_authenticated': result.returncode == 0}))
except Exception:
    print('Supabase project metadata unavailable; no credentials displayed.')
