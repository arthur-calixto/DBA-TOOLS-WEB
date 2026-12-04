"""Per-Windows-user enrollment: only public material leaves the machine."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
from uuid import uuid4, UUID
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from launcher.core import LauncherError, config_path


def path():
    return config_path().parent / 'pairing.dpapi'


def protect(data):
    import win32crypt
    return win32crypt.CryptProtectData(data, 'DBA-TOOLS Launcher pairing', None, None, None, 1)


def unprotect(data):
    import win32crypt
    return win32crypt.CryptUnprotectData(data, None, None, None, 1)[1]


def load():
    try:
        with path().open('rb') as source:
            blob = source.read(32769)
        if len(blob) > 32768:
            raise ValueError()
        return json.loads(unprotect(blob))
    except FileNotFoundError:
        return {}
    except Exception:
        raise LauncherError('Pareamento indisponível neste usuário Windows. Restaure o perfil ou refaça o pareamento.') from None


def save(state):
    temporary = None
    try:
        target = path()
        target.parent.mkdir(parents=True, exist_ok=True)
        encoded = protect(json.dumps(state).encode())
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as output:
            temporary = Path(output.name)
            output.write(encoded)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, target)
    except Exception:
        raise LauncherError('Não foi possível persistir o pareamento protegido para este usuário Windows.') from None
    finally:
        if temporary:
            temporary.unlink(missing_ok=True)


def new_request():
    state = load()
    # Keep the current enrollment usable until the new profile is imported.
    key = Ed25519PrivateKey.generate()
    public = key.public_key().public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH).decode()
    pending = {'request_id': str(uuid4()), 'public_key': public,
               'private_key': key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH,
                                                serialization.NoEncryption()).decode()}
    state['pending'] = pending
    save(state)
    return {k: pending[k] for k in ('request_id', 'public_key')}


def validate_profile(profile, pending):
    expected = {'version', 'device_id', 'request_id', 'name', 'public_key', 'host', 'port', 'server_key'}
    if not isinstance(profile, dict) or set(profile) != expected or profile['version'] != 1:
        raise ValueError()
    if (profile['public_key'] != pending['public_key'] or profile['request_id'] != pending['request_id']
            or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.:-]{0,252}', profile['host'])
            or type(profile['port']) is not int or not 1 <= profile['port'] <= 65535):
        raise ValueError()
    UUID(profile['device_id'])
    key = serialization.load_ssh_public_key(profile['server_key'].encode())
    if not isinstance(key, Ed25519PublicKey):
        raise ValueError()
    if key.public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH).decode() != profile['server_key']:
        raise ValueError()
    return {**profile, 'private_key': pending['private_key']}


def import_profile(profile):
    try:
        state = load()
        approved = validate_profile(profile, state['pending'])
        save({'active': approved})
    except LauncherError:
        raise
    except Exception:
        raise LauncherError('Perfil não corresponde à solicitação deste usuário. Importe o arquivo aprovado pelo operador.') from None


def fingerprint(public):
    return 'SHA256:' + base64.b64encode(hashlib.sha256(base64.b64decode(public.split()[1])).digest()).decode().rstrip('=')
