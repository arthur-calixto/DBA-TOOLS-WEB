"""Trusted operator pairing. No password input and no host-side shell execution."""
import argparse
import json
import sys
import time
from pathlib import Path
from uuid import uuid4, UUID
from sqlalchemy import select
from app.audit import record
from app.launcher.service import public_key, enabled
from app.persistence.database import session_scope
from app.persistence.models import User, LauncherDevice


def pair(session, username, name, request):
    enabled()
    if set(request) != {'public_key', 'request_id'}:
        raise ValueError()
    key = public_key(request['public_key'])
    request_id = str(UUID(request['request_id']))
    if not 1 <= len(name) <= 160 or any(ord(c) < 32 for c in name):
        raise ValueError()
    user = session.scalar(select(User).where(User.username == username).with_for_update())
    if not user or not user.is_active:
        raise ValueError()
    device = LauncherDevice(id=str(uuid4()), user_id=user.id, name=name, public_key=key,
                            auth_version=user.auth_version, created_at=int(time.time()))
    session.add(device)
    record(session, 'launcher.device.pair.operator', 'success', None, device.id)
    return {'device_id': device.id, 'public_key': key, 'request_id': request_id, 'name': name}


def main():
    parser = argparse.ArgumentParser(description='Pareamento confiável de Launcher, somente HML.')
    sub = parser.add_subparsers(dest='operation', required=True)
    create = sub.add_parser('pair')
    create.add_argument('--user', required=True)
    create.add_argument('--name', required=True)
    create.add_argument('--request', required=True)
    create.add_argument('--host', required=True)
    create.add_argument('--port', type=int, default=2222)
    create.add_argument('--host-public-key', required=True, help='Arquivo público obtido no console do broker')
    revoke = sub.add_parser('revoke')
    revoke.add_argument('device_id', type=UUID)
    args = parser.parse_args()
    try:
        with session_scope() as session:
            if args.operation == 'pair':
                with open(args.request, 'rb') as source:
                    request = json.loads(source.read(4097))
                server_key = public_key(Path(args.host_public_key).read_text().strip().split(' ', 2)[0] + ' ' +
                                        Path(args.host_public_key).read_text().strip().split(' ', 2)[1])
                if not 1 <= args.port <= 65535 or not args.host or any(c.isspace() for c in args.host):
                    raise ValueError()
                result = pair(session, args.user, args.name, request)
                result.update(host=args.host, port=args.port, server_key=server_key, version=1)
            else:
                device = session.get(LauncherDevice, str(args.device_id))
                if not device:
                    raise ValueError()
                session.scalar(select(User).where(User.id == device.user_id).with_for_update())
                session.refresh(device, with_for_update=True)
                device.revoked_at = int(time.time())
                record(session, 'launcher.device.revoke.operator', 'success', None, device.id)
                result = {'revoked': True}
        print(json.dumps(result))  # Public enrollment profile only, after commit.
        return 0
    except Exception:
        print('Operação recusada. Confira usuário, solicitação, chave pública e disponibilidade do banco.', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
