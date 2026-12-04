"""HTTP never returns a credential: device list, issuance and own-device revocation."""
from uuid import UUID
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from app.auth import _decode_session, _session_hash
from app.connections.routes import member, transaction
from app.persistence.models import LauncherDevice, User
from app.launcher import service

router = APIRouter(prefix='/api/launcher', dependencies=[Depends(member)])


class TicketInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    device_id: UUID
    connection_id: UUID


@router.get('/devices')
def devices(user=Depends(member)):
    service.enabled()
    with transaction() as session:
        items = [{'id': row.id, 'name': row.name} for row in session.scalars(select(LauncherDevice).join(User, User.id == LauncherDevice.user_id).where(
            LauncherDevice.user_id == user.id, LauncherDevice.revoked_at.is_(None),
            LauncherDevice.auth_version == User.auth_version))]
    return JSONResponse({'items': items}, headers={'Cache-Control': 'no-store'})


@router.post('/tickets')
def tickets(payload: TicketInput, request: Request, user=Depends(member)):
    session_hash = _session_hash(_decode_session(request.state.auth_token))
    with transaction() as session:
        token = service.issue(session, user.id, session_hash, str(payload.device_id), str(payload.connection_id))
    return JSONResponse({'uri': 'dbatools://launch/' + token, 'expires_in': 60},
                        headers={'Cache-Control': 'no-store', 'Referrer-Policy': 'no-referrer'})


@router.post('/devices/{identifier}/revoke')
def revoke(identifier: UUID, user=Depends(member)):
    with transaction() as session:
        _, owner = service.device_user(session, str(identifier))
        if owner.id != user.id:
            service.reject()
        result = service.request(session, str(identifier), 'revoke')
    return result
