import base64
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from launcher import pairing, transport
from launcher.core import LauncherError
from launcher.putty_lab import encode_password, launch_saved


class LauncherIntegrationTests(unittest.TestCase):
    def test_protocol_strict_allowlist(self):
        self.assertEqual(transport.parse_ticket('dbatools://launch/'+'a'*43), 'a'*43)
        for uri in ('dbatools://launch/'+'a'*42, 'dbatools://launch/'+'a'*43+'?host=evil',
                    'dbatools://launch/%61', 'dbatools://evil/abc', 'dbatools://launch/'+'a'*43+'/'):
            with self.assertRaises(LauncherError): transport.parse_ticket(uri)

    def test_password_special_characters_utf8_and_no_silent_truncation(self):
        for password in ('a $!"\\&<>;`% ', 'áéç漢字🔑'):
            self.assertEqual(encode_password(password), password.encode('utf-8')+b'\n')
        for password in ('', 'a\nb', 'a\rb', 'a\0b', '\ud800', 'é'*2048):
            with self.assertRaises(LauncherError): encode_password(password)

    def test_integrated_putty_native_host_verification_no_secret_in_argv(self):
        metadata = {'host': 'lab.internal', 'port': 22}
        secret = {'username': 'lab', 'password': 'a$!ç'}
        with patch('launcher.putty_lab.os', SimpleNamespace(name='nt')), \
             patch('launcher.putty_lab.validate_executable', return_value='/tmp/putty.exe'), \
             patch('launcher.putty_lab._launch') as start:
            launch_saved('/tmp/putty.exe', metadata, secret)
        args = start.call_args.args[1](r'\\.\pipe\test')
        self.assertNotIn('-hostkey', args)
        self.assertNotIn('-batch', args)
        self.assertNotIn('-pw', args)
        self.assertNotIn(secret['password'], args)
        self.assertIn('-pwfile', args)

    def test_pairing_export_public_only_import_matching_and_persist(self):
        with tempfile.TemporaryDirectory() as directory, patch('launcher.pairing.path', return_value=Path(directory)/'state'), \
             patch('launcher.pairing.protect', side_effect=lambda b: b'protected:'+base64.b64encode(b)), \
             patch('launcher.pairing.unprotect', side_effect=lambda b: base64.b64decode(b[10:])):
            request = pairing.new_request()
            self.assertEqual(set(request), {'public_key', 'request_id'})
            server = Ed25519PrivateKey.generate().public_key().public_bytes(Encoding.OpenSSH, PublicFormat.OpenSSH).decode()
            profile = {**request, 'version':1, 'device_id':'00000000-0000-0000-0000-000000000001',
                       'name':'Analista A', 'host':'hml.internal', 'port':2222, 'server_key':server}
            pairing.import_profile(profile)
            self.assertEqual(pairing.load()['active']['host'], 'hml.internal')
            raw = (Path(directory)/'state').read_bytes()
            self.assertNotIn(b'PRIVATE KEY', raw)
            pairing.new_request()
            with self.assertRaises(LauncherError): pairing.import_profile(profile)
            self.assertIn('active', pairing.load())

    def test_transport_pins_server_disables_agent_and_bounds_response(self):
        module = Mock()
        client = module.SSHClient.return_value
        channel = client.get_transport.return_value.open_session.return_value
        channel.recv.return_value = b'{"ok":true,"result":{"host":"lab"}}\n'
        profile = {'server_key':'ssh-ed25519 YWJj', 'host':'hml', 'port':2222, 'private_key':'memory only'}
        with patch.dict(sys.modules, {'paramiko': module}):
            self.assertEqual(transport.rpc(profile, 'inspect', 'a'*43), {'host':'lab'})
        client.set_missing_host_key_policy.assert_called_once_with(module.RejectPolicy.return_value)
        self.assertFalse(client.connect.call_args.kwargs['allow_agent'])
        self.assertFalse(client.connect.call_args.kwargs['look_for_keys'])
        channel.exec_command.assert_called_once_with('launcher-v1')
        client.close.assert_called_once()
        self.assertNotIn('a'*43, repr(channel.exec_command.call_args))

    def test_transport_errors_never_expose_internal_secret(self):
        module = Mock()
        client = module.SSHClient.return_value
        client.connect.side_effect = ValueError('synthetic-private-secret')
        with patch.dict(sys.modules, {'paramiko': module}):
            with self.assertRaises(LauncherError) as error:
                transport.rpc({'server_key':'ssh-ed25519 YWJj', 'host':'hml', 'port':2222, 'private_key':'x'}, 'revoke')
        self.assertNotIn('synthetic-private-secret', str(error.exception))
        client.close.assert_called_once()


@unittest.skipUnless(sys.platform == 'win32', 'DPAPI must be validated on Windows')
class NativePairingTests(unittest.TestCase):
    def test_dpapi_roundtrip_and_tampering(self):
        encrypted = pairing.protect(b'synthetic-key')
        self.assertNotIn(b'synthetic-key', encrypted)
        self.assertEqual(pairing.unprotect(encrypted), b'synthetic-key')
        with self.assertRaises(Exception): pairing.unprotect(encrypted[:-8] + b'12345678')


class PuttyDefaultsTests(unittest.TestCase):
    def test_unsafe_logging_or_manual_keys_fail_closed(self):
        from launcher.putty_lab import check_putty_defaults
        module = Mock()
        module.OpenKey.return_value.__enter__ = Mock(return_value='key')
        module.OpenKey.return_value.__exit__ = Mock(return_value=False)
        for log_type, keys in ((1, ''), (0, 'unverified-key')):
            module.QueryValueEx.side_effect = lambda _, name: (log_type if name == 'LogType' else keys, 1)
            with patch.dict(sys.modules, {'winreg': module}), self.assertRaises(LauncherError):
                check_putty_defaults()


class BrokerReplySizeTests(unittest.TestCase):
    def test_unicode_reply_reaches_explicit_password_validation(self):
        import json
        module = Mock()
        client = module.SSHClient.return_value
        channel = client.get_transport.return_value.open_session.return_value
        password = 'é' * 4094
        wire = json.dumps({'ok':True, 'result':{'password':password}}).encode() + b'\n'
        channel.recv.side_effect = [wire[i:i+4096] for i in range(0, len(wire), 4096)]
        with patch.dict(sys.modules, {'paramiko': module}):
            result = transport.rpc({'server_key':'ssh-ed25519 YWJj', 'host':'hml', 'port':2222, 'private_key':'memory'}, 'redeem', 'a'*43)
        self.assertEqual(result['password'], password)
        with self.assertRaisesRegex(LauncherError, '4094 bytes'):
            encode_password(result['password'])

    def test_unbounded_reply_is_rejected_and_channel_closed(self):
        module = Mock()
        client = module.SSHClient.return_value
        channel = client.get_transport.return_value.open_session.return_value
        channel.recv.return_value = b'x' * 4096
        with patch.dict(sys.modules, {'paramiko': module}), self.assertRaises(LauncherError):
            transport.rpc({'server_key':'ssh-ed25519 YWJj', 'host':'hml', 'port':2222, 'private_key':'memory'}, 'inspect', 'a'*43)
        self.assertLessEqual(channel.recv.call_count, 34)
        channel.close.assert_called_once()
        client.close.assert_called_once()
