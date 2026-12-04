#!/usr/local/bin/python
"""Only the dedicated HML container. Never rotates the SSH host key on restart."""
import os
from pathlib import Path
from dotenv import set_key

os.umask(0o077)
Path('/run/sshd').mkdir(mode=0o755, exist_ok=True)
os.chmod('/run/sshd', 0o755)
config = Path('/run/launcher.env')
config.touch(mode=0o600)
# SSH children do not inherit Docker environment. Persist only in root-only tmpfs.
for name in ('DATABASE_URL', 'AUTH_ENABLED', 'AUTH_SESSION_KEY', 'CSRF_ENABLED',
             'CONNECTIONS_ENABLED', 'LAUNCHER_ENABLED', 'CREDENTIAL_KEYS', 'CREDENTIAL_KEY_FILE'):
    if name in os.environ:
        set_key(str(config), name, os.environ[name], quote_mode='always')
key = Path('/hostkeys/ssh_host_ed25519_key')
if not key.exists():
    # Provision explicitly; missing key must never silently change trust.
    raise SystemExit('Chave SSH HML ausente. Execute o provisionamento documentado.')
os.execv('/usr/sbin/sshd', ['/usr/sbin/sshd', '-D', '-e'])
