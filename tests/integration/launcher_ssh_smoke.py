"""Explicit local Docker SSH integration; owns/removes only its disposable container.
Run with: python tests/integration/launcher_ssh_smoke.py IMAGE
No VM or customer connection. IMAGE must be the locally built broker image.
"""
import base64
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PrivateFormat, PublicFormat, NoEncryption
import paramiko


def docker(*args):
    return subprocess.check_output(['docker', *args], stderr=subprocess.DEVNULL, text=True).strip()


def main():
    image = sys.argv[1]
    container = None
    with tempfile.TemporaryDirectory(prefix='ter13-ssh-smoke-') as directory:
        root = Path(directory)
        key = Ed25519PrivateKey.generate()
        host_key = root / 'ssh_host_ed25519_key'
        host_key.write_bytes(key.private_bytes(Encoding.PEM, PrivateFormat.OpenSSH, NoEncryption()))
        host_key.chmod(0o600)
        server_key = key.public_key().public_bytes(Encoding.OpenSSH, PublicFormat.OpenSSH).decode()
        values = {'DATABASE_URL': f'sqlite:///{root}/database.sqlite', 'AUTH_ENABLED':'true',
                  'AUTH_SESSION_KEY':Fernet.generate_key().decode(), 'CONNECTIONS_ENABLED':'true',
                  'LAUNCHER_ENABLED':'true', 'CSRF_ENABLED':'true', 'CREDENTIAL_KEYS':Fernet.generate_key().decode()}
        os.environ.update(values)
        from app.persistence.database import get_engine, session_scope, close_database
        from app.persistence.models import Base, User, Client, Environment, Credential, Connection
        from app.connections.vault import seal
        from app.auth import issue_session, _decode_session, _session_hash
        from app.launcher.admin import pair
        from app.launcher.service import issue
        from launcher.transport import rpc
        from launcher.core import LauncherError
        Base.metadata.create_all(get_engine())
        device_key = Ed25519PrivateKey.generate()
        device_public = device_key.public_key().public_bytes(Encoding.OpenSSH, PublicFormat.OpenSSH).decode()
        with session_scope() as session:
            user = User(username='lab', password_hash='not-used', is_admin=True, is_active=True,
                        role='dba', permissions={}, access_scopes={}, auth_version=1)
            session.add(user); session.flush()
            def row(cls, **attrs):
                entity = cls(id=str(uuid4()), name='Lab', normalized_name='lab', created_by=user.id, updated_by=user.id, **attrs)
                session.add(entity); session.flush(); return entity
            client = row(Client)
            env = row(Environment, client_id=client.id)
            credential_id = str(uuid4())
            cipher, key_id = seal(credential_id, 'lab-user', 'synthetic-ç-$!漢字')
            credential = Credential(id=credential_id, name='Lab', normalized_name='lab', ciphertext=cipher,
                                    key_id=key_id, created_by=user.id, updated_by=user.id)
            session.add(credential); session.flush()
            connection = row(Connection, environment_id=env.id, credential_id=credential.id, type='ssh',
                             host='127.0.0.1', port=22, parameters={})
            cookie = issue_session(user, session)
            device = pair(session, 'lab', 'Windows lab', {'request_id': str(uuid4()), 'public_key': device_public})
        def ticket():
            with session_scope() as session:
                return issue(session, user.id, _session_hash(_decode_session(cookie)), device['device_id'], connection.id)
        env_file = root / 'runtime.env'
        # Path inside container is intentionally identical to the local temporary path.
        env_file.write_text(''.join(f'{k}={v}\n' for k,v in values.items()))
        env_file.chmod(0o600)
        # Model HML ownership without granting DAC_OVERRIDE to the broker. The
        # caller owns the disposable DB; gid 0 permits only the container's root
        # group to access it. The SSH host private key is owned by root, mode 600.
        root.chmod(0o770)
        (root / 'database.sqlite').chmod(0o660)
        docker('run', '--rm', '--cap-drop', 'ALL', '--cap-add', 'CHOWN',
               '--entrypoint', '/usr/local/bin/python', '-v', f'{root}:/fixture', image,
               '-c', 'import os; os.chown("/fixture", -1, 0); '
               'os.chown("/fixture/database.sqlite", -1, 0); '
               'os.chown("/fixture/ssh_host_ed25519_key", 0, 0)')
        try:
            container = docker('run', '-d', '--label', 'com.dba-tools.test=ter13',
                '--cap-drop', 'ALL', '--cap-add', 'SETUID', '--cap-add', 'SETGID', '--cap-add', 'SYS_CHROOT',
                '--security-opt', 'no-new-privileges:true', '--read-only', '--tmpfs', '/run:mode=755', '--tmpfs', '/tmp:mode=1777',
                '--env-file', str(env_file), '-v', f'{root}:{root}', '-v', f'{root}:/hostkeys:ro',
                '-p', '127.0.0.1::2222', image)
            port = int(docker('port', container, '2222/tcp').rsplit(':',1)[1])
            profile = {'host':'127.0.0.1', 'port':port, 'server_key':server_key,
                       'private_key': device_key.private_bytes(Encoding.PEM, PrivateFormat.OpenSSH, NoEncryption()).decode()}
            token = ticket()
            for _ in range(30):
                try:
                    metadata = rpc(profile, 'inspect', token)
                    break
                except LauncherError:
                    time.sleep(0.2)
            else:
                raise AssertionError('Broker did not accept paired key')
            assert 'password' not in metadata
            result = rpc(profile, 'redeem', token)
            assert result['password'] == 'synthetic-ç-$!漢字'
            try: rpc(profile, 'redeem', token)
            except LauncherError: pass
            else: raise AssertionError('Replay accepted')
            token = ticket()
            def consume(_):
                try: return rpc(profile, 'redeem', token)['password']
                except LauncherError: return None
            with ThreadPoolExecutor(max_workers=3) as pool:
                outputs = list(pool.map(consume, range(3)))
            assert sum(value is not None for value in outputs) == 1
            wrong = {**profile, 'server_key': device_public}
            try: rpc(wrong, 'inspect', ticket())
            except LauncherError: pass
            else: raise AssertionError('Wrong server identity accepted')
            unpaired = {**profile, 'private_key': Ed25519PrivateKey.generate().private_bytes(
                Encoding.PEM, PrivateFormat.OpenSSH, NoEncryption()).decode()}
            try: rpc(unpaired, 'inspect', token)
            except LauncherError: pass
            else: raise AssertionError('Unpaired key accepted')
            # A valid SSH key cannot execute a shell command: forced broker rejects it.
            transport = paramiko.SSHClient()
            transport.get_host_keys().add(f'[127.0.0.1]:{port}', 'ssh-ed25519', paramiko.Ed25519Key(data=base64.b64decode(server_key.split()[1])))
            transport.connect('127.0.0.1', port=port, username='root',
                              pkey=paramiko.Ed25519Key.from_private_key(io.StringIO(profile['private_key'])),
                              allow_agent=False, look_for_keys=False)
            _, stdout, _ = transport.exec_command('id', timeout=10)
            assert stdout.read() == b''
            assert stdout.channel.recv_exit_status() != 0
            try:
                transport.get_transport().open_channel('direct-tcpip', ('127.0.0.1', 1), ('127.0.0.1', 1), timeout=5)
            except paramiko.ChannelException as error:
                assert error.code == 1  # Administratively prohibited, not connection refused.
            else:
                raise AssertionError('TCP forwarding accepted')
            pty = transport.get_transport().open_session(timeout=5)
            try:
                pty.get_pty()
            except paramiko.SSHException:
                pass
            else:
                raise AssertionError('PTY accepted')
            finally:
                pty.close()
            transport.close()
            rpc(profile, 'revoke')
            try: rpc(profile, 'inspect', token)
            except LauncherError: pass
            else: raise AssertionError('Revoked device accepted')
            logs = subprocess.check_output(['docker', 'logs', container], stderr=subprocess.STDOUT, text=True)
            assert 'synthetic-ç-$!漢字' not in logs and token not in logs
            print('PASS: real OpenSSH pairing, inspect, UTF-8 redemption, replay, concurrent redemption, host identity, forced command, forwarding/PTY denied, revocation, sanitized logs')
        except Exception:
            if container:
                logs = subprocess.check_output(['docker', 'logs', container], stderr=subprocess.STDOUT, text=True)
                for sensitive in [*values.values(), 'synthetic-ç-$!漢字', locals().get('token', '')]:
                    if sensitive:
                        logs = logs.replace(sensitive, '[redacted]')
                print(logs[-2000:], file=sys.stderr)
            raise
        finally:
            close_database()
            if container:
                subprocess.run(['docker','rm','-f',container], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)


if __name__ == '__main__':
    main()
