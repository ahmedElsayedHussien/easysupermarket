"""First run at the client: write .env from .env.example with production values.

    python -m config.write_env            (does nothing if .env exists; runs from the .pyc in a release too)

SETTINGS_PROFILE=production, DEBUG=False, a random SECRET_KEY, ALLOWED_HOSTS = this machine's name + its current IPv4
addresses + localhost (and its subdomains, for the company domains), the HTTPS settings off — Waitress serves
plain HTTP on the LAN (config/settings/production.py reads them) —, a key of its own for the encrypted fields
(FIELD_ENCRYPTION_KEY, never derived from SECRET_KEY) and a backup password (BACKUP_PASSWORD) — printed once so they
are written down and kept OUTSIDE this machine.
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
    'BEHIND_PROXY': 'False',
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


def new_secrets():
    from cryptography.fernet import Fernet
    return {'SECRET_KEY': secrets.token_urlsafe(50), 'FIELD_ENCRYPTION_KEY': Fernet.generate_key().decode('ascii'),
            'BACKUP_PASSWORD': secrets.token_urlsafe(18)}


def env_text(template, generated=None):
    values = dict(PRODUCTION, **(generated or new_secrets()), ALLOWED_HOSTS=','.join(machine_hosts()))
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
    generated = new_secrets()
    io.open(env, 'w', encoding='utf-8').write(env_text(template, generated))
    print(f'.env written (production). ALLOWED_HOSTS: {",".join(machine_hosts())}')
    print()
    print('  ============================================================')
    print('  WRITE THESE DOWN AND KEEP THEM OUTSIDE THIS MACHINE:')
    print(f'    Encryption key  : {generated["FIELD_ENCRYPTION_KEY"]}')
    print(f'    Backup password : {generated["BACKUP_PASSWORD"]}')
    print('  If they are lost, the encrypted data and the backups are lost.')
    print('  (An admin can show them again: Settings > «انسخ مفتاح التشفير».)')
    print('  ============================================================')
    return 0


if __name__ == '__main__':
    sys.exit(main())
