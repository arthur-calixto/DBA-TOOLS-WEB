"""Real HTTP login/catalog/vault + transactional ticket flow, no customer network."""
import hashlib
import io
import json
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from sqlalchemy import select
import test_connections as support
from app.config import settings
from app.errors import PublicHTTPException
from app.persistence.database import session_scope
from app.persistence.models import LauncherDevice, LauncherTicket, User, Connection, Credential, AuthSession
from app.launcher import service
from app.launcher.admin import pair
from app.launcher.ssh import authorized_key, serve
from uuid import uuid4


class LauncherBackendTests(unittest.TestCase):
    setUpClass = classmethod(support.ConnectionsTests.setUpClass.__func__)
    login = support.ConnectionsTests.login
    cookie = support.ConnectionsTests.cookie
    headers = support.ConnectionsTests.headers
    events = support.ConnectionsTests.events
    api = support.ConnectionsTests.api
    create = support.ConnectionsTests.create
    fixture = support.ConnectionsTests.fixture

    def setUp(self):
        support.ConnectionsTests.setUp(self)
        patcher = patch.object(settings, 'launcher_enabled', True)
        patcher.start()
        self.addCleanup(patcher.stop)
        client, _, credential, _, _ = self.fixture()
        self.connection = self.api('/clients/' + client['id'] + '/connections?type=ssh').json()['items'][0]['id']
        self.credential = credential['id']
        key = Ed25519PrivateKey.generate().public_key().public_bytes(Encoding.OpenSSH, PublicFormat.OpenSSH).decode()
        with session_scope() as session:
            self.device = pair(session, 'reader', 'Windows analyst A', {'public_key': key, 'request_id': str(uuid4())})

    def ticket(self):
        response = self.api('/launcher/tickets', 'POST', {'device_id': self.device['device_id'], 'connection_id': self.connection})
        self.assertEqual(response.status, 200, response.text)
        self.assertNotIn('synthetic-secret', response.text)
        self.assertEqual(response.headers[b'cache-control'], b'no-store')
        return response.json()['uri'].rsplit('/', 1)[1]

    def call(self, token, operation='redeem', device=None):
        with session_scope() as session:
            return service.request(session, device or self.device['device_id'], operation, token)

    def test_http_to_ssh_complete_inspect_redeem_and_replay(self):
        token = self.ticket()
        metadata = self.call(token, 'inspect')
        self.assertNotIn('password', metadata)
        self.assertNotIn('username', metadata)
        output = io.BytesIO()
        serve(self.device['device_id'], io.BytesIO(json.dumps({'op': 'redeem', 'ticket': token}).encode() + b'\n'), output)
        self.assertEqual(json.loads(output.getvalue())['result']['password'], 'synthetic-secret')
        with self.assertRaises(PublicHTTPException):
            self.call(token)
        with session_scope() as session:
            row = session.get(LauncherTicket, hashlib.sha256(token.encode()).hexdigest())
            self.assertIsNotNone(row.used_at)
            self.assertNotIn(token, repr(row.snapshot))
        self.assertIn(('launcher.ticket.redeem', 'success'), [(a,b) for a,b,_,_ in self.events()])

    def test_no_http_redemption_and_auth_csrf_required(self):
        payload = {'device_id': self.device['device_id'], 'connection_id': self.connection}
        self.assertEqual(self.api('/launcher/tickets', 'POST', payload, headers={}).status, 401)
        headers = self.headers(self.token)
        headers.pop(b'x-csrf-token')
        self.assertEqual(self.api('/launcher/tickets', 'POST', payload, headers=headers).status, 403)
        self.assertEqual(self.api('/launcher/redeem', 'POST', payload).status, 404)
        with patch.object(settings, 'launcher_enabled', False):
            self.assertEqual(self.api('/launcher/tickets', 'POST', payload).status, 503)

    def test_other_user_device_and_wrong_type_denied(self):
        with session_scope() as session:
            other = session.scalar(select(User).where(User.username == 'admin'))
            session.get(LauncherDevice, self.device['device_id']).user_id = other.id
        self.assertEqual(self.api('/launcher/tickets', 'POST', {'device_id': self.device['device_id'], 'connection_id': self.connection}).status, 403)

    def test_expiry_revocation_and_version_changes(self):
        for target in ('expired', 'session', 'device', 'user', 'auth_version', 'connection', 'credential'):
            with self.subTest(target=target):
                token = self.ticket()
                with session_scope() as session:
                    ticket = session.get(LauncherTicket, hashlib.sha256(token.encode()).hexdigest())
                    device = session.get(LauncherDevice, self.device['device_id'])
                    user = session.get(User, device.user_id)
                    stored = session.get(AuthSession, ticket.session_hash)
                    if target == 'expired': obj, attr, value = ticket, 'expires_at', 0
                    elif target == 'session': obj, attr, value = stored, 'revoked_at', int(time.time())
                    elif target == 'device': obj, attr, value = device, 'revoked_at', int(time.time())
                    elif target == 'user': obj, attr, value = user, 'is_active', False
                    elif target == 'auth_version': obj, attr, value = user, 'auth_version', user.auth_version+1
                    elif target == 'connection': obj, attr, value = session.get(Connection, self.connection), 'active', False
                    else: obj, attr, value = session.get(Credential, self.credential), 'version', 99
                    cls, identity, original = type(obj), session.identity_key(instance=obj)[1][0], getattr(obj, attr)
                    setattr(obj, attr, value)
                with self.assertRaises(PublicHTTPException):
                    self.call(token)
                with session_scope() as session:
                    setattr(session.get(cls, identity), attr, original)

    def test_device_revoke_and_authorized_key_forced_command(self):
        output = authorized_key(self.device['public_key'])
        self.assertIn('restrict,command="/usr/local/bin/launcher-broker serve ', output)
        self.assertIn(self.device['device_id'], output)
        self.call(None, 'revoke')
        with self.assertRaises(PublicHTTPException):
            authorized_key(self.device['public_key'])

    def test_concurrent_redemption_exactly_once(self):
        token = self.ticket()
        def redeem(_):
            try:
                return self.call(token)['password']
            except PublicHTTPException:
                return 'denied'
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(redeem, range(4)))
        self.assertEqual(results.count('synthetic-secret'), 1)
        self.assertEqual(results.count('denied'), 3)

    def test_invalid_broker_frames_and_vault_failure(self):
        for raw in (b'{}\n', b'{"op":"exec","cmd":"id"}\n', b'x'*4097, b'{}'):
            with self.assertRaises((PublicHTTPException, ValueError)):
                serve(self.device['device_id'], io.BytesIO(raw), io.BytesIO())
        token = self.ticket()
        with patch('app.launcher.service.unseal', side_effect=PublicHTTPException(503, 'Cofre indisponível.')):
            with self.assertRaises(PublicHTTPException):
                self.call(token)
        # Failed vault transaction did not issue a secret or consume the grant.
        self.assertEqual(self.call(token)['password'], 'synthetic-secret')

    def test_wrong_device_and_non_ssh_connection_fail_closed(self):
        token = self.ticket()
        with session_scope() as session:
            public = Ed25519PrivateKey.generate().public_key().public_bytes(Encoding.OpenSSH, PublicFormat.OpenSSH).decode()
            other = pair(session, 'reader', 'Other Windows user profile', {'request_id':str(uuid4()), 'public_key':public})
        with self.assertRaises(PublicHTTPException):
            self.call(token, device=other['device_id'])
        with session_scope() as session:
            session.get(Connection, self.connection).type = 'sftp'
        self.assertEqual(self.api('/launcher/tickets', 'POST', {'device_id':self.device['device_id'], 'connection_id':self.connection}).status, 403)

    def test_pending_tickets_bounded_and_other_user_cannot_revoke(self):
        for _ in range(10): self.ticket()
        self.assertEqual(self.api('/launcher/tickets', 'POST', {'device_id':self.device['device_id'], 'connection_id':self.connection}).status, 429)
        self.token = self.cookie('admin')
        self.assertEqual(self.api('/launcher/devices/'+self.device['device_id']+'/revoke', 'POST').status, 403)
