"""Which settings run: SETTINGS_PROFILE in .env (or the environment) — `production` at the client, `development` on a
developer machine. No key = development (an install from before the key existed keeps running as it did).

manage.py, config/wsgi.py and config/asgi.py use this, so every launcher (.bat, the scheduled backup task, Waitress)
runs on the same settings. An explicit DJANGO_SETTINGS_MODULE (or --settings) still wins.
"""
from pathlib import Path

from decouple import AutoConfig

# .env next to manage.py, wherever this copy runs. Never decouple's own `config`: it looks beside the caller's source
# file, and a .pyc of the release remembers the folder it was BUILT in — elsewhere the client's .env was not read.
config = AutoConfig(search_path=str(Path(__file__).resolve().parent.parent))

PROFILES = {
    'production': 'config.settings.production',
    'development': 'config.settings.development',
}


def settings_module():
    profile = config('SETTINGS_PROFILE', default='development')
    return PROFILES.get(profile.strip().lower(), PROFILES['development'])
