"""Write small invented AdvantageKit 27 beta logs for tests (no real robot data).

Field names, types and units copied from a log recorded by the Team 6391 robot code in
simulation on WPILib 2027.1-1.0-beta and AdvantageKit 27.0.0-beta-1. The values are invented.
"""
import json
import lzma
import struct

from akit26_fixture import Writer as Writer26
from robot_test_hub.wpilog import PROFILE_BETA1  # noqa: F401  (re-exported for tests)

VELOCITY = 'struct:SwerveModuleVelocity[]'
UNITS = {'/Timestamp': 'nanoseconds', '/SystemStats/EpochTime': 'microseconds',
         '/SystemStats/BatteryVoltage': 'volts', '/SystemStats/CPU/Temperature': 'celsius'}
FAULTS = ('Brownout', 'CANBusDown', 'CANBusUnavail', 'Display', 'IMU', 'IO', 'RSL', 'USB',
          'Undervoltage', 'UndervoltageSticky', 'eMMC')


class Writer(Writer26):
    """Adds unit metadata, on-change logging and the beta's types. Record times are microseconds."""
    def __init__(self):
        super().__init__()
        self.last = {}

    def _entry(self, name, kind, timestamp_us):
        if name not in self.entries:
            identity = self.entries[name] = len(self.entries) + 1
            unit = 'percent' if name.endswith('/Utilization') else UNITS.get(name)
            metadata = {'source': 'AdvantageKit', **({'unit': unit} if unit else {})}
            payload = bytes([0]) + identity.to_bytes(4, 'little')
            for part in (name.encode(), kind.encode(), json.dumps(metadata).encode()):
                payload += len(part).to_bytes(4, 'little') + part
            self._record(0, timestamp_us, payload)
        return self.entries[name]

    def value(self, name, kind, timestamp_us, value):
        if name != '/Timestamp' and self.last.get(name) == value:
            return
        self.last[name] = value
        if kind == VELOCITY:
            for schema, text in (('Rotation2d', 'double value'),
                                 ('SwerveModuleVelocity', 'double velocity;Rotation2d angle')):
                self.value('/.schema/struct:' + schema, 'structschema', timestamp_us, text)
            payload = b''.join(struct.pack('<dd', *module) for module in value)
        elif kind == 'struct:Pose2d':
            for schema, text in (('Rotation2d', 'double value'), ('Translation2d', 'double x;double y'),
                                 ('Pose2d', 'Translation2d translation;Rotation2d rotation')):
                self.value('/.schema/struct:' + schema, 'structschema', timestamp_us, text)
            payload = struct.pack('<ddd', *value)
        elif kind.startswith('log:'):
            payload = value
        else:
            return super().value(name, kind, timestamp_us, value)
        self._record(self._entry(name, kind, timestamp_us), timestamp_us, payload)


def beta_log(*, wpilib='2027.1-1.0-beta', akit='27.0.0-beta-1', broken_module=3, can_busy=97.0,
             faults=(), always=(), sticky=False,
             queue=0, seconds=2, pose=False):
    """One autonomous and one teleop run of `seconds` each. Returns plain WPILOG bytes."""
    w, t = Writer(), 1_000_000
    errors = 4  # The bus counter was already at 4 before the first run.

    def cycle(mode, enabled, index):
        nonlocal t, errors
        w.value('/Timestamp', 'int64', t, t * 1000 + 200)
        w.value('/DriverStation/Enabled', 'boolean', t, enabled)
        w.value('/DriverStation/RobotMode', 'string', t, mode)
        w.value('/SystemStats/EpochTime', 'double', t, float(1_798_000_000_000_000 + t))
        w.value('/SystemStats/EpochTimeValid', 'boolean', t, True)
        w.value('/SystemStats/Versions/WPILib', 'string', t, wpilib)
        w.value('/SystemStats/Versions/AdvantageKit', 'string', t, akit)
        w.value('/SystemStats/BatteryVoltage', 'double', t, 11.0 if enabled else 12.4)
        w.value('/SystemStats/CPU/Temperature', 'double', t, 61.0 if enabled else 50.0)
        teleop = enabled and mode == 'TELEOPERATED'
        for name in FAULTS:
            raised = name in always or (teleop and name in faults) or (sticky and name == 'UndervoltageSticky')
            w.value('/SystemStats/Faults/' + name, 'boolean', t, raised)
        errors += 1 if teleop and index % 20 == 0 else 0
        for bus, available in (('CAN0', True), ('CAN1', False)):
            base = f'/SystemStats/Network/{bus}/'
            w.value(base + 'Available', 'boolean', t, available)
            w.value(base + 'Utilization', 'double', t,
                    (can_busy if teleop and index == 5 else 40.0 + index % 2) if available else 0.0)
            w.value(base + 'RX/Errors', 'int64', t, errors if available else 0)
            w.value(base + 'TX/Errors', 'int64', t, 0)
        w.value('/RealOutputs/Logger/DataReceivers/QueuedCycles', 'int64', t, queue if teleop else 0)
        speed = 3.0 if enabled else 0.0
        w.value('/RealOutputs/SwerveStates/SetpointsOptimized', VELOCITY, t, [(speed, 0.0)] * 4)
        w.value('/RealOutputs/SwerveStates/Measured', VELOCITY, t,
                [(0.0 if i == broken_module else speed * 0.95, 0.0) for i in range(4)])
        if pose:
            w.value('/RealOutputs/Odometry/Robot', 'struct:Pose2d', t, (1.0, 2.0, 0.5))
        w.value('/Hoot', 'log:hoot', t, bytes([index % 256]) * 24)
        t += 20_000

    count = seconds * 50
    for mode, enabled, cycles in (('AUTONOMOUS', False, 10), ('AUTONOMOUS', True, count),
                                  ('TELEOPERATED', False, 10), ('TELEOPERATED', True, count),
                                  ('TELEOPERATED', False, 10)):
        for index in range(cycles):
            cycle(mode, enabled, index)
    return bytes(w.data)


def compress(data, *, finished=True):
    """A .wpilogxz. finished=False is what a power cut leaves: flushed blocks, no end marker."""
    encoder = lzma.LZMACompressor(lzma.FORMAT_XZ, preset=0)
    body = encoder.compress(data)
    whole = body + encoder.flush()
    return whole if finished else whole[:int(len(whole) * 0.8)]
