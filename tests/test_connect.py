"""Connect to robot over real loopback SSH: find, one-time password key install, key login, save."""
import http.client
import json
import os
from pathlib import Path
import socket
import stat as statmod
import tempfile
import threading
import unittest

try:
    import paramiko
except ImportError:
    paramiko = None

from robot_test_hub import connect, setup_wizard
from robot_test_hub.config import Config
from robot_test_hub.demo import DemoSource
from robot_test_hub.server import create_http_server
from robot_test_hub.service import HubService
from robot_test_hub.sftp_source import SFTPConfig


class FakeRobot:
    """SSH server with password + key login and SFTP over a temporary home folder."""
    def __init__(self, home, password='robotpass'):
        self.home, self.password = Path(home), password
        (self.home / 'logs').mkdir(parents=True)
        (self.home / 'logs' / 'akit_1.wpilog').write_bytes(b'x' * 10)
        self.host_key = paramiko.Ed25519Key.from_private_key_file(self._make_key(Path(home).parent / 'host_key'))
        self.listener = socket.socket(); self.listener.bind(('127.0.0.1', 0)); self.listener.listen(5)
        self.listener.settimeout(.1)
        self.port = self.listener.getsockname()[1]
        self.stop = threading.Event(); self.transports = []; self.modes = {}
        threading.Thread(target=self._accept, daemon=True).start()

    @staticmethod
    def _make_key(path):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        path.write_bytes(Ed25519PrivateKey.generate().private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH, serialization.NoEncryption()))
        return str(path)

    def _local(self, path):
        path = path if path.startswith('/') else '/' + path
        return self.home / path.lstrip('/').removeprefix('home/robot').lstrip('/') if path.startswith('/home/robot') \
            else self.home / path.lstrip('/')

    def _accept(self):
        owner = self

        class Auth(paramiko.ServerInterface):
            def check_auth_password(self, username, password):
                return paramiko.AUTH_SUCCESSFUL if (username, password) == ('robot', owner.password) else paramiko.AUTH_FAILED

            def check_auth_publickey(self, username, key):
                keys = owner.home / '.ssh' / 'authorized_keys'
                if username == 'robot' and keys.exists() and any(
                        line.split()[1:2] == [key.get_base64()] for line in keys.read_text().splitlines() if line.strip()):
                    return paramiko.AUTH_SUCCESSFUL
                return paramiko.AUTH_FAILED

            def get_allowed_auths(self, username):
                return 'password,publickey'

            def check_channel_request(self, kind, channel_id):
                return paramiko.OPEN_SUCCEEDED if kind == 'session' else paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

        class Files(paramiko.SFTPServerInterface):
            def canonicalize(self, path):
                return '/home/robot' if path in ('.', '') else path

            def _attrs(self, local):
                attributes = paramiko.SFTPAttributes.from_stat(os.stat(local))
                attributes.filename = local.name
                return attributes

            def stat(self, path):
                local = owner._local(path)
                return self._attrs(local) if local.exists() else paramiko.SFTP_NO_SUCH_FILE
            lstat = stat

            def list_folder(self, path):
                local = owner._local(path)
                return [self._attrs(child) for child in local.iterdir()] if local.is_dir() else paramiko.SFTP_NO_SUCH_FILE

            def mkdir(self, path, attr):
                owner._local(path).mkdir()
                return paramiko.SFTP_OK

            def chattr(self, path, attr):
                owner.modes[path] = attr.st_mode
                return paramiko.SFTP_OK

            def open(self, path, flags, attr):
                local = owner._local(path)
                if not flags & (os.O_WRONLY | os.O_RDWR) and not local.exists():
                    return paramiko.SFTP_NO_SUCH_FILE
                mode = 'ab' if flags & os.O_APPEND else ('wb' if flags & (os.O_WRONLY | os.O_RDWR) else 'rb')
                handle = paramiko.SFTPHandle(flags)
                stream = open(local, mode)
                handle.readfile = stream if mode == 'rb' else None
                handle.writefile = stream if mode != 'rb' else None
                return handle

        while not self.stop.is_set():
            try:
                client, _ = self.listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            transport = paramiko.Transport(client)
            self.transports.append(transport)
            transport.add_server_key(self.host_key)
            transport.set_subsystem_handler('sftp', paramiko.SFTPServer, Files)
            try:
                transport.start_server(server=Auth())
            except (EOFError, OSError, paramiko.SSHException):
                pass

    def close(self):
        self.stop.set()
        self.listener.close()
        for transport in self.transports:
            transport.close()


@unittest.skipIf(paramiko is None, 'Install the optional pinned sftp extra for loopback SSH qualification')
class ConnectTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(); self.addCleanup(folder.cleanup)
        self.base = Path(folder.name)
        self.robot = FakeRobot(self.base / 'robothome'); self.addCleanup(self.robot.close)
        self.private = self.base / 'private'
        self.private.mkdir()
        self.hub = self.private / 'hub.json'
        self.hub.write_text(json.dumps({'schema_version': 1, 'data_dir': str(self.base / 'data')}))

    def found(self):
        return setup_wizard.fetch_host_key('127.0.0.1', self.robot.port)

    def test_key_is_made_once_and_reused(self):
        first = connect.ensure_key(self.private)
        self.assertEqual(connect.ensure_key(self.private), first)
        self.assertTrue(first[1].startswith('ssh-ed25519 '))
        paramiko.Ed25519Key.from_private_key_file(str(first[0]))

    def test_password_once_installs_key_then_key_login_lists_logs(self):
        host_key = self.found()
        key_path, public = connect.ensure_key(self.private)
        result = connect.install_key('127.0.0.1', self.robot.port, 'robot', 'robotpass', host_key, public)
        self.assertEqual(result, {'already_installed': False})
        again = connect.install_key('127.0.0.1', self.robot.port, 'robot', 'robotpass', host_key, public)
        self.assertEqual(again, {'already_installed': True})
        self.assertEqual((self.robot.home / '.ssh' / 'authorized_keys').read_text().count('ssh-ed25519'), 1)
        self.assertEqual(self.robot.modes['/home/robot/.ssh/authorized_keys'] & 0o777, 0o600)
        values = dict(host_key, host='127.0.0.1', port=self.robot.port, username='robot', private_key=str(key_path),
                      log_root='/home/robot/logs', confirmed=True)
        self.assertEqual(setup_wizard.test_connection(values, self.base / 'check')['logs'], 1)

    def test_wrong_password_and_changed_identity_are_refused(self):
        host_key = self.found()
        _, public = connect.ensure_key(self.private)
        with self.assertRaisesRegex(setup_wizard.SetupError, 'did not accept'):
            connect.install_key('127.0.0.1', self.robot.port, 'robot', 'wrong', host_key, public)
        other = paramiko.Ed25519Key.from_private_key_file(FakeRobot._make_key(self.base / 'other_key'))
        forged = dict(host_key, key_base64=other.get_base64())
        with self.assertRaisesRegex(setup_wizard.SetupError, 'identity changed'):
            connect.install_key('127.0.0.1', self.robot.port, 'robot', 'robotpass', forged, public)
        self.assertFalse((self.robot.home / '.ssh' / 'authorized_keys').exists())

    def test_save_writes_source_with_robot_id_and_hub_pointer(self):
        host_key = self.found()
        key_path, _ = connect.ensure_key(self.private)
        values = dict(host_key, host='127.0.0.1', port=self.robot.port, username='robot', private_key=str(key_path),
                      log_root='/home/robot/logs')
        result = connect.save(values, self.hub)
        self.assertIsNone(result['profile'])
        source = SFTPConfig.load(Config.load(self.hub, resolve_paths=True).pull_source_config)
        self.assertEqual((source.robot_id, source.username, source.port), ('6391-practice', 'robot', self.robot.port))


    def test_page_flow_over_http_never_stores_the_password(self):
        source = DemoSource(); service = HubService(Config(data_dir=str(self.base / 'data')), source)
        self.addCleanup(service.close)
        service.config_path = self.hub; service.profile_path = None
        server = create_http_server(service, source, 0)
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01}); thread.start()
        self.addCleanup(lambda: (server.shutdown(), thread.join(2), server.server_close()))

        def post(path, payload):
            connection = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=10)
            try:
                connection.request('POST', path, json.dumps(payload),
                                   {'Content-Type': 'application/json', 'X-Hub-Request': '1'})
                response = connection.getresponse()
                return response.status, json.loads(response.read())
            finally:
                connection.close()

        status, found = post('/api/v1/connect/find', {'host': '127.0.0.1', 'port': self.robot.port})
        self.assertEqual(status, 200, found)
        self.assertTrue(found['hub_public_key'].startswith('ssh-ed25519 '))
        base = {k: found[k] for k in ('key_type', 'key_base64', 'fingerprint')}
        base.update(host='127.0.0.1', port=self.robot.port, username='robot', log_root='/home/robot/logs')
        status, body = post('/api/v1/connect/authorize', dict(base, password='wrong-secret'))
        self.assertEqual((status, body['error_code']), (400, 'connect_problem'))
        status, body = post('/api/v1/connect/authorize', dict(base, password='robotpass'))
        self.assertEqual((status, body['already_installed'], body['test']['logs']), (200, False, 1), body)
        status, body = post('/api/v1/connect/save', dict(base, password='robotpass'))
        self.assertEqual(status, 200, body)
        for path in self.base.rglob('*'):
            if path.is_file() and 'robothome' not in path.parts:
                try:
                    data = path.read_bytes()
                except PermissionError:   # the open catalog database on Windows
                    continue
                self.assertNotIn(b'robotpass', data, path); self.assertNotIn(b'wrong-secret', data, path)
        self.assertEqual(SFTPConfig.load(self.private / 'robot_source.json').robot_id, '6391-practice')

    def test_save_switches_launch_profile_to_live(self):
        host_key = self.found()
        key_path, _ = connect.ensure_key(self.private)
        wpilib = self.base / 'wpilib'; wpilib.mkdir()
        profile = self.private / 'hub-profile.json'
        values = dict(host_key, host='127.0.0.1', port=self.robot.port, username='robot', private_key=str(key_path),
                      log_root='/home/robot/logs')
        with self.assertRaisesRegex(setup_wizard.SetupError, 'WPILib 2027'):
            connect.save(values, self.hub, profile_path=profile, wpilib_install=self.base / 'missing')
        self.assertFalse((self.private / 'robot_source.json').exists())
        result = connect.save(values, self.hub, profile_path=profile, wpilib_install=wpilib)
        written = json.loads(profile.read_text())
        self.assertEqual((written['mode'], written['nt_host'], written['nt_port']), ('live', '127.0.0.1', 5810))
        self.assertEqual(Path(written['source_config']), self.private / 'robot_source.json')
        self.assertIn('ready', result)

if __name__ == '__main__':
    unittest.main()
