"""Authorization shared by HTTP ticket issuance and SSH-only redemption."""
import hashlib
import re
import secrets
import time
from pathlib import Path
from uuid import UUID

from cryptography.hazmat.primitives.serialization import load_ssh_public_key, Encoding, PublicFormat
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from sqlalchemy import select, update, func

from app.audit import record
from app.config import settings
from app.connections.vault import unseal
from app.errors import PublicHTTPException
from app.persistence.models import (User, AuthSession, Client, Environment, Connection, Credential,
                                    LauncherDevice, LauncherTicket)


def reject():
    raise PublicHTTPException(403, 'Dispositivo ou solicitação inválida, expirada ou revogada. Gere uma nova solicitação.')


def enabled():
    if not (settings.launcher_enabled and settings.auth_enabled and settings.connections_enabled and settings.csrf_enabled):
        raise PublicHTTPException(503, 'Launcher não habilitado neste ambiente.')


def public_key(value):
    if not isinstance(value, str) or len(value) > 200 or '\n' in value or '\r' in value:
        reject()
    try:
        key = load_ssh_public_key(value.encode('ascii'))
        if not isinstance(key, Ed25519PublicKey):
            reject()
        canonical = key.public_bytes(Encoding.OpenSSH, PublicFormat.OpenSSH).decode()
        if canonical != value:
            reject()
        return canonical
    except (ValueError, UnicodeError, TypeError):
        reject()


def device_user(session, identifier):
    enabled()
    try:
        identifier = str(UUID(identifier))
    except (ValueError, TypeError, AttributeError):
        reject()
    device = session.get(LauncherDevice, identifier)
    if device is None:
        reject()
    # All launcher operations serialize against user revocation first.
    user = session.scalar(select(User).where(User.id == device.user_id).with_for_update())
    device = session.scalar(select(LauncherDevice).where(LauncherDevice.id == identifier)
                            .with_for_update().execution_options(populate_existing=True))
    if (not user or not user.is_active or device.revoked_at is not None
            or device.auth_version != user.auth_version):
        reject()
    return device, user


def active_session(session, user, session_hash):
    row = session.scalar(select(AuthSession).where(AuthSession.id_hash == session_hash).with_for_update())
    if (not row or row.user_id != user.id or row.revoked_at is not None
            or row.auth_version != user.auth_version or row.expires_at <= int(time.time())):
        reject()


def catalog(session, identifier):
    # Same shared catalog authorization as member(): every authenticated active member.
    connection = session.get(Connection, identifier)
    if not connection:
        reject()
    environment = session.get(Environment, connection.environment_id)
    if not environment:
        reject()
    client = session.get(Client, environment.client_id)
    credential = session.get(Credential, connection.credential_id)
    if not client or not credential:
        reject()
    rows = []
    # Match catalog write lock order; reload to detect concurrent association changes.
    for obj in (client, environment, credential, connection):
        row = session.scalar(select(type(obj)).where(type(obj).id == obj.id)
                             .with_for_update().execution_options(populate_existing=True))
        if not row or not row.active:
            reject()
        rows.append(row)
    client, environment, credential, connection = rows
    if (connection.type != 'ssh' or connection.environment_id != environment.id
            or connection.credential_id != credential.id or environment.client_id != client.id):
        reject()
    snapshot = {type(row).__name__: [row.id, row.version] for row in rows}
    metadata = {'connection_id': connection.id, 'connection': connection.name,
                'client': client.name, 'environment': environment.name,
                'host': connection.host, 'port': connection.port}
    return snapshot, metadata, credential


def issue(session, user_id, session_hash, device_id, connection_id):
    device, user = device_user(session, device_id)
    if user.id != user_id:
        reject()
    active_session(session, user, session_hash)
    pending = session.scalar(select(func.count()).select_from(LauncherTicket).where(
        LauncherTicket.device_id == device.id, LauncherTicket.used_at.is_(None),
        LauncherTicket.expires_at > int(time.time())))
    if pending >= 10:
        raise PublicHTTPException(429, 'Há solicitações pendentes. Aguarde até 60 segundos e tente novamente.')
    snapshot, _, _ = catalog(session, connection_id)
    token = secrets.token_urlsafe(32)
    session.add(LauncherTicket(token_hash=hashlib.sha256(token.encode()).hexdigest(), device_id=device.id,
                              session_hash=session_hash, connection_id=connection_id, snapshot=snapshot,
                              expires_at=int(time.time()) + 60))
    record(session, 'launcher.ticket.issue', 'success', user.id, connection_id)
    return token


def request(session, device_id, operation, token=None):
    device, user = device_user(session, device_id)
    if operation == 'revoke':
        device.revoked_at = int(time.time())
        record(session, 'launcher.device.revoke', 'success', user.id, device.id)
        return {'revoked': True}
    if operation not in ('inspect', 'redeem') or not isinstance(token, str) or not re.fullmatch(r'[A-Za-z0-9_-]{43}', token):
        reject()
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    ticket = session.get(LauncherTicket, token_hash)
    if (not ticket or ticket.device_id != device.id or ticket.used_at is not None
            or ticket.expires_at <= int(time.time())):
        reject()
    active_session(session, user, ticket.session_hash)
    snapshot, metadata, credential = catalog(session, ticket.connection_id)
    if snapshot != ticket.snapshot:
        reject()
    if operation == 'inspect':
        return metadata
    # Commit precedes SSH output. A lost response requires a new ticket, never replay.
    result = session.execute(update(LauncherTicket).where(
        LauncherTicket.token_hash == token_hash, LauncherTicket.used_at.is_(None),
        LauncherTicket.expires_at > int(time.time())).values(used_at=int(time.time())))
    if result.rowcount != 1:
        reject()
    if not settings.credential_keys and (not settings.credential_key_file or not Path(settings.credential_key_file).is_file()):
        raise PublicHTTPException(503, 'Chave do cofre ausente. Restaure a chave existente; o Launcher não gera uma nova.')
    secret = unseal(credential)
    record(session, 'launcher.ticket.redeem', 'success', user.id, ticket.connection_id)
    return {**metadata, **secret}
