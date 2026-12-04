"""SSH-only broker transport, fixed host identity and fixed command; no HTTP fallback."""
import base64
import io
import json
import logging
import re
import time
from launcher.core import LauncherError

# Catalog passwords allow 8192 Unicode code points. JSON surrogate escaping can
# need 12 bytes each; leave room for username and catalog metadata, with a hard bound.
MAX_REPLY_BYTES = 128 * 1024


def parse_ticket(uri):
    if not isinstance(uri, str) or not re.fullmatch(r'dbatools://launch/[A-Za-z0-9_-]{43}', uri):
        raise LauncherError('Solicitação do Launcher inválida.')
    return uri.rsplit('/', 1)[1]


def rpc(profile, operation, ticket=None):
    import paramiko
    if operation not in ('inspect', 'redeem', 'revoke'):
        raise LauncherError('Operação não suportada.')
    if operation != 'revoke' and (not isinstance(ticket, str) or not re.fullmatch(r'[A-Za-z0-9_-]{43}', ticket)):
        raise LauncherError('Ticket inválido.')
    # No protocol packet/session logs; exceptions never reach UI as raw strings.
    log = logging.getLogger('dbatools.ssh')
    log.addHandler(logging.NullHandler())
    log.propagate = False
    client = paramiko.SSHClient()
    client.set_log_channel('dbatools.ssh')
    client.set_missing_host_key_policy(paramiko.RejectPolicy())
    channel = None
    try:
        server_key = paramiko.Ed25519Key(data=base64.b64decode(profile['server_key'].split()[1]))
        host = profile['host']
        known_name = host if profile['port'] == 22 else f"[{host}]:{profile['port']}"
        client.get_host_keys().add(known_name, 'ssh-ed25519', server_key)
        key = paramiko.Ed25519Key.from_private_key(io.StringIO(profile['private_key']))
        client.connect(hostname=host, port=profile['port'], username='root', pkey=key,
                       allow_agent=False, look_for_keys=False, timeout=10,
                       banner_timeout=10, auth_timeout=10)
        channel = client.get_transport().open_session(timeout=10)
        channel.settimeout(10)
        channel.exec_command('launcher-v1')
        payload = {'op': operation}
        if ticket is not None:
            payload['ticket'] = ticket
        channel.sendall(json.dumps(payload).encode() + b'\n')
        channel.shutdown_write()
        data = bytearray()
        deadline = time.monotonic() + 20
        while b'\n' not in data:
            if time.monotonic() >= deadline or len(data) > MAX_REPLY_BYTES:
                raise ValueError()
            block = channel.recv(min(4096, MAX_REPLY_BYTES + 1 - len(data)))
            if not block:
                raise ValueError()
            data.extend(block)
        result = json.loads(data)
        if result.get('ok') is not True:
            raise LauncherError('Solicitação recusada ou expirada. Verifique o pareamento e gere um novo ticket no painel.')
        return result['result']
    except LauncherError:
        raise
    except Exception:
        raise LauncherError('Canal seguro indisponível. Confira rede, pareamento e identidade SSH de HML com o operador.') from None
    finally:
        if channel is not None:
            channel.close()
        client.close()
