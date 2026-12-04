"""OpenSSH forced command: bounded JSON over encrypted stdin/stdout, never a shell."""
import json
import os
import signal
import sys
from uuid import UUID
from sqlalchemy import select
from app.audit import record
from app.launcher import service
from app.persistence.database import session_scope
from app.persistence.models import LauncherDevice
from app.errors import PublicHTTPException


def authorized_key(key):
    key = service.public_key(key)
    with session_scope() as session:
        device = session.scalar(select(LauncherDevice).where(LauncherDevice.public_key == key))
        if not device:
            return ''
        device, _ = service.device_user(session, device.id)
        return f'restrict,command="/usr/local/bin/launcher-broker serve {device.id}" {key}'


def serve(device_id, source, target):
    device_id = str(UUID(device_id))
    data = source.readline(4097)
    if len(data) > 4096 or not data.endswith(b'\n'):
        service.reject()
    payload = json.loads(data)
    if not isinstance(payload, dict) or set(payload) - {'op', 'ticket'} or 'op' not in payload:
        service.reject()
    with session_scope() as session:
        result = service.request(session, device_id, payload['op'], payload.get('ticket'))
    # Must remain after transaction commit. No logging of response or request.
    target.write(json.dumps({'ok': True, 'result': result}, ensure_ascii=True).encode() + b'\n')
    target.flush()


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    # signal exits after 20s, even if peer never terminates its line.
    signal.alarm(20)
    try:
        if len(argv) == 3 and argv[0] == 'keys' and argv[1] == 'ssh-ed25519':
            result = authorized_key(argv[1] + ' ' + argv[2])
            if result:
                print(result)
        elif len(argv) == 2 and argv[0] == 'serve' and os.environ.get('SSH_ORIGINAL_COMMAND') == 'launcher-v1':
            serve(argv[1], sys.stdin.buffer, sys.stdout.buffer)
        else:
            return 1
        return 0
    except Exception as error:
        if len(argv) == 2 and argv[0] == 'serve':
            try:
                with session_scope() as session:
                    device = session.get(LauncherDevice, str(UUID(argv[1])))
                    if device:
                        record(session, 'launcher.request', 'denied', device.user_id, device.id)
            except Exception:
                pass  # Unavailability never causes a secret response or raw traceback.
            message = error.detail if isinstance(error, PublicHTTPException) else 'Resgate indisponível; solicite novo ticket.'
            sys.stdout.write(json.dumps({'ok': False, 'error': message}) + '\n')
        return 1
    finally:
        signal.alarm(0)


if __name__ == '__main__':
    raise SystemExit(main())
