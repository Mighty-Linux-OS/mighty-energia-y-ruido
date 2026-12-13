# SPDX-License-Identifier: GPL-3.0-or-later
"""Profile decisions and reversible requests, independent of GTK and D-Bus."""
from dataclasses import dataclass
from pathlib import Path

PROFILES = ('power-saver', 'balanced', 'performance')
VERSION = '0.2.0-alpha'


class EnergyError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def firmware_state(root=Path('/sys')):
    root = Path(root)
    def read(path):
        try:
            with path.open() as stream:
                return stream.read(512).strip()
        except OSError:
            return ''
    legacy = root / 'firmware/acpi'
    devices = []
    for path in sorted((root / 'class/platform-profile').glob('*'))[:32]:
        devices.append((path.name, read(path / 'profile'), tuple(read(path / 'choices').split())))
    return read(legacy / 'platform_profile'), tuple(read(legacy / 'platform_profile_choices').split()), tuple(devices)


@dataclass(frozen=True)
class State:
    active: str = ''
    profiles: tuple = ()
    platform: str = ''
    version: str = ''
    owner: str = ''
    firmware: str = ''
    choices: tuple = ()
    devices: tuple = ()
    holds: tuple = ()
    blocked: str = ''
    on_battery: bool | None = None

    @property
    def quiet(self):
        return (self.version == '0.30' and self.platform == 'platform_profile'
                and {'quiet', 'balanced', 'performance'} <= set(self.choices)
                and 'low-power' not in self.choices)

    @property
    def fingerprint(self):
        return (self.active, self.profiles, self.owner, self.platform, self.version,
                self.firmware, self.choices, self.devices, self.holds)


@dataclass
class Undo:
    previous: str
    applied: tuple
    owner: str
    cookie: int | None = None


class Controller:
    def __init__(self, runtime):
        self.runtime = runtime
        self.undo = None

    def refresh(self, cancellable=None):
        state = self.runtime.snapshot(cancellable)
        if self.undo and (state.blocked or state.fingerprint != self.undo.applied):
            # Close only our connection if a temporary request became obsolete.
            if self.undo.cookie is not None:
                self.runtime.close()
                state = self.runtime.snapshot(cancellable)
            self.undo = None
        return state

    def can_restore(self, state):
        return bool(self.undo and not state.blocked and state.fingerprint == self.undo.applied)

    def apply(self, profile, remember=True, cancellable=None, *, battery_fallback=False, after_boost=False):
        before = self.refresh(cancellable)
        if before.blocked:
            raise EnergyError(before.blocked)
        if battery_fallback and (not before.on_battery or (not after_boost and before.active != 'performance') or before.holds):
            return before
        if profile == 'performance' and before.on_battery:
            raise EnergyError('battery')
        if profile not in PROFILES or profile not in before.profiles:
            raise EnergyError('unsupported')
        if self.undo and self.undo.cookie is not None:
            raise EnergyError('temporary-active')
        if not remember and profile != 'power-saver':
            raise EnergyError('temporary-unsupported')
        if (remember and before.active == profile and not before.holds
                and not (before.quiet and profile == 'power-saver' and before.firmware != 'quiet')):
            return before
        cookie = None
        try:
            if remember:
                self.runtime.set_profile(profile, before.owner, cancellable)
            else:
                cookie = self.runtime.hold_profile(profile, before.owner, cancellable)
            after = self.runtime.snapshot(cancellable)
        except Exception:
            # Disconnecting releases requests even if a cancelled reply hid its cookie.
            if not remember:
                self.runtime.close()
            raise
        if after.blocked or after.owner != before.owner or after.active != profile:
            self.undo = None
            if not remember:
                self.runtime.close()
            raise EnergyError('verification')
        self.undo = None
        if cookie is not None or before.active != after.active:
            self.undo = Undo(before.active, after.fingerprint, after.owner, cookie)
        if before.quiet and profile == 'power-saver' and after.firmware != 'quiet':
            raise EnergyError('firmware-verification')
        return after

    def restore(self, cancellable=None):
        state = self.runtime.snapshot(cancellable)
        if not self.can_restore(state):
            if self.undo and self.undo.cookie is not None:
                self.runtime.close()
            self.undo = None
            raise EnergyError('changed')
        record = self.undo
        if record.cookie is None and record.previous == 'performance' and state.on_battery:
            raise EnergyError('battery')
        if record.cookie is not None:
            self.runtime.release_profile(record.cookie, record.owner, cancellable)
        else:
            if record.previous not in state.profiles:
                raise EnergyError('unsupported')
            self.runtime.set_profile(record.previous, record.owner, cancellable)
        self.undo = None
        after = self.runtime.snapshot(cancellable)
        if after.blocked or after.active != record.previous:
            raise EnergyError('verification')
        return after

    def close(self):
        self.runtime.close()
        self.undo = None


def thermal_readings(root):
    """Return the hottest CPU reading and named fan speeds, including zero RPM."""
    temperatures = []
    fans = []

    def read(path):
        try:
            return path.read_text().strip()
        except (OSError, UnicodeError):
            return ''

    for device in sorted((Path(root) / 'class/hwmon').glob('hwmon*')):
        driver = read(device / 'name')
        if driver in ('coretemp', 'k10temp', 'zenpower', 'cpu_thermal'):
            for sensor in device.glob('temp*_input'):
                value = read(sensor)
                if value.isdecimal() and 0 < int(value) <= 150000:
                    temperatures.append(int(value) / 1000)
        for sensor in sorted(device.glob('fan*_input')):
            value = read(sensor)
            if value.isdecimal():
                channel = sensor.name.removesuffix('_input')
                label = read(device / (channel + '_label')) or channel
                fans.append((driver or device.name, label, int(value)))
    return max(temperatures, default=None), fans
