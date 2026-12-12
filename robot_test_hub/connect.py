"""Connect to robot: one page that sets up network log collection (Collect now).

Built so a student can do it with the laptop on the robot network:

1. Find the robot (team address 10.TE.AM.2) and remember its SSH host key. The first
   connection pins that key; if it ever changes, collection refuses to connect.
2. Make the hub's own login key (ed25519, on this laptop, no passphrase).
3. Ask once for the robot account's password and use it only to add the hub's public
   key to that account's ~/.ssh/authorized_keys. The password is never stored or
   logged. This is the one place the hub writes to the robot, done only when a person
   presses the button; collection itself never writes or deletes anything there.
4. Test that the key logs in and can list the robot's log folder (read-only).
5. Save robot_source.json, robot_known_hosts and the key next to hub.json, point
   hub.json at them, and update the StartHub launch profile to the live mode that Collect
   now requires (status over NetworkTables from the same robot). Restart the hub after.
"""
from __future__ import annotations

from pathlib import Path
import socket

from . import setup_wizard
from .setup_wizard import SetupError

DEFAULT_ROBOT_ID = '6391-practice'   # 27_AK_Skeleton default for -Dfirst.robotId
DEFAULT_NT_PORT = 5810
DEFAULT_USER = 'systemcore'
DEFAULT_WPILIB = Path(r'C:\Users\Public\wpilib\2027_alpha7')
KEY_NAME = 'robot_key'


def ensure_key(folder):
    """Create the hub's ed25519 login key in `folder` once; return (private path, public line)."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    private, public = folder / KEY_NAME, folder / (KEY_NAME + '.pub')
    if not private.is_file():
        key = Ed25519PrivateKey.generate()
        private.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH,
                                              serialization.NoEncryption()))
        line = key.public_key().public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH)
        public.write_text(line.decode() + ' robot-test-hub\n')
    if not public.is_file():
        raise SetupError('The hub key file is incomplete; delete robot_key and try again')
    return private, public.read_text().strip()


def _client(host, port, host_key):
    import base64
    import paramiko
    client = paramiko.SSHClient()
    key = paramiko.PKey.from_type_string(host_key['key_type'], base64.b64decode(host_key['key_base64']))
    client.get_host_keys().add(host if port == 22 else f'[{host}]:{port}', host_key['key_type'], key)
    client.set_missing_host_key_policy(paramiko.RejectPolicy())
    return client


def install_key(host, port, username, password, host_key, public_line, *, timeout=5.0):
    """Log in once with a password and add `public_line` to ~/.ssh/authorized_keys (no shell commands)."""
    import paramiko
    setup_wizard._check_host(host, port)
    if not isinstance(username, str) or not setup_wizard.USER.fullmatch(username):
        raise SetupError('Enter the robot login name (for example systemcore)')
    if not isinstance(password, str) or not password or len(password) > 256:
        raise SetupError('Enter the robot password')
    client = _client(host, port, host_key)
    try:
        try:
            client.connect(host, port=port, username=username, password=password, timeout=timeout,
                           banner_timeout=timeout, auth_timeout=timeout, allow_agent=False, look_for_keys=False)
        except paramiko.AuthenticationException as exc:
            raise SetupError('The robot did not accept that login name and password') from exc
        except paramiko.BadHostKeyException as exc:
            raise SetupError("The robot's identity changed since it was found; find it again") from exc
        except (OSError, paramiko.SSHException) as exc:
            raise SetupError(f'Could not log in to {host}. Is the robot on and is this laptop on its network?') from exc
        sftp = client.open_sftp()
        try:
            home = sftp.normalize('.')
            ssh_dir = home.rstrip('/') + '/.ssh'
            try:
                sftp.stat(ssh_dir)
            except FileNotFoundError:
                sftp.mkdir(ssh_dir, mode=0o700)
            path = ssh_dir + '/authorized_keys'
            try:
                with sftp.open(path, 'r') as stream:
                    existing = stream.read().decode('utf-8', 'replace')
            except FileNotFoundError:
                existing = ''
            key_part = ' '.join(public_line.split()[:2])
            already = any(' '.join(line.split()[:2]) == key_part for line in existing.splitlines())
            if not already:
                with sftp.open(path, 'a') as stream:
                    stream.write(('' if existing.endswith('\n') or not existing else '\n') + public_line + '\n')
            try:
                sftp.chmod(path, 0o600)   # sshd ignores keys in group/world-writable files
            except OSError:
                pass
            return {'already_installed': already}
        finally:
            sftp.close()
    finally:
        client.close()


def save(values, hub_config_path, *, profile_path=None, wpilib_install=DEFAULT_WPILIB):
    """Save robot settings and switch the launch profile to live. Returns what was written."""
    from . import launcher
    hub_config_path = Path(hub_config_path)
    robot_id = values.get('robot_id') or DEFAULT_ROBOT_ID
    if not isinstance(robot_id, str) or not robot_id.replace('-', '').replace('_', '').isalnum() or len(robot_id) > 100:
        raise SetupError('Robot ID must be letters, digits, - or _ (the robot code default is 6391-practice)')
    nt_port = values.get('nt_port', DEFAULT_NT_PORT)
    if type(nt_port) is not int or not 1 <= nt_port <= 65535:
        raise SetupError('NetworkTables port must be 1-65535')
    if profile_path is not None and not Path(wpilib_install).is_dir():
        raise SetupError(f'WPILib 2027 Alpha 7 is needed at {wpilib_install} for live status')
    result = setup_wizard.save(dict(values, confirmed=True), hub_config_path, robot_id=robot_id)
    result['profile'] = None
    if profile_path is not None:
        launcher.configure_profile(profile_path, {
            'schema_version': 1, 'mode': 'live', 'hub_config': str(hub_config_path),
            'source_config': result['source_config'], 'nt_host': values['host'], 'nt_port': nt_port,
            'wpilib_install': str(wpilib_install)}, force=Path(profile_path).exists())
        report = launcher.check_profile(profile_path)
        result.update(profile=str(profile_path), ready=report.get('ready', False),
                      checks=[{'name': c['name'], 'passed': c['passed']} for c in report.get('checks', [])])
    return result


def reachable(host, port=22, timeout=1.5):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False
