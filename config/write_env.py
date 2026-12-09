"""First run at the client: write .env from .env.example with production values.

    python -m config.write_env            (does nothing if .env exists; runs from the .pyc in a release too)

SETTINGS_PROFILE=production, DEBUG=False, a random SECRET_KEY, ALLOWED_HOSTS = this machine's name + its current IPv4
addresses + localhost (and its subdomains, for the company domains), and the HTTPS settings off — Waitress serves
plain HTTP on the LAN (config/settings/production.py reads them).
"""
import io
import os
import secrets
import socket
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

PRODUCTION = {
    'SETTINGS_PROFILE': 'production',
    'DEBUG': 'False',
    'SECURE_SSL_REDIRECT': 'False',
    'SESSION_COOKIE_SECURE': 'False',
    'CSRF_COOKIE_SECURE': 'False',
    'SECURE_HSTS_SECONDS': '0',
    'ALLOW_DEMO_RESET': 'False',
}


def machine_hosts():
    name = (os.environ.get('COMPUTERNAME') or socket.gethostname()).strip()
    hosts = [name, name.lower()] if name else []
    try:
        hosts += [ip for ip in socket.gethostbyname_ex(socket.gethostname())[2] if not ip.startswith('127.')]
    except OSError:
        pass
    hosts += ['.localhost', '127.0.0.1']
    return list(dict.fromkeys(h for h in hosts if h))


def env_text(template):
    values = dict(PRODUCTION, SECRET_KEY=secrets.token_urlsafe(50), ALLOWED_HOSTS=','.join(machine_hosts()))
    lines, seen = [], set()
    for line in template.splitlines():
        key = line.split('=', 1)[0].strip() if '=' in line and not line.lstrip().startswith('#') else None
        if key in values:
            lines.append(f'{key}={values[key]}')
            seen.add(key)
        else:
            lines.append(line)
    lines += [f'{key}={value}' for key, value in values.items() if key not in seen]
    return '\n'.join(lines) + '\n'


def main():
    env, example = ROOT / '.env', ROOT / '.env.example'
    if env.exists():
        print('.env exists — left as it is.')
        return 0
    template = io.open(example, encoding='utf-8').read() if example.exists() else ''
    io.open(env, 'w', encoding='utf-8').write(env_text(template))
    print(f'.env written (production). ALLOWED_HOSTS: {",".join(machine_hosts())}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
