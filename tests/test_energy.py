# SPDX-License-Identifier: GPL-3.0-or-later
import importlib.util
from dataclasses import replace
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('mighty_energy_core_test', ROOT / 'app/energy/core.py')
core = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = core
spec.loader.exec_module(core)


class DeliveryTests(unittest.TestCase):
    def test_cpu_and_fan_readings(self):
        with tempfile.TemporaryDirectory() as root:
            device = Path(root) / 'class/hwmon/hwmon0'
            device.mkdir(parents=True)
            (device / 'name').write_text('coretemp')
            (device / 'temp1_input').write_text('52750')
            (device / 'temp2_input').write_text('unavailable')
            (device / 'fan1_input').write_text('0')
            self.assertEqual(core.thermal_readings(root), (52.75, [('coretemp', 'fan1', 0)]))
            (device / 'name').write_text('nvme')
            (device / 'fan1_input').unlink()
            self.assertEqual(core.thermal_readings(root), (None, []))


    def test_staged_modules_and_launcher_match_source(self):
        staged = ROOT / 'config/includes.chroot_after_packages'
        for name in ('core.py', 'runtime.py', 'gui.py'):
            self.assertEqual((ROOT / 'app/energy' / name).read_bytes(),
                (staged / 'usr/local/share/mighty/energy' / name).read_bytes())
        launcher = staged / 'usr/local/bin/mighty-energy'
        self.assertTrue(launcher.stat().st_mode & 0o111)
        self.assertIn('energy/gui.py', launcher.read_text())
        desktop = staged / 'usr/share/applications/org.mighty.EnergyNoise.desktop'
        self.assertIn('NoDisplay=true', desktop.read_text())


class Runtime:
    def __init__(self):
        self.state = core.State(active='balanced', profiles=core.PROFILES,
            owner=':1.2', platform='platform_profile', version='0.30', firmware='balanced',
            choices=('quiet', 'balanced', 'performance'))
        self.calls = []
        self.cookie = None
        self.base = None
        self.failure = ''
        self.bad_firmware = False
        self.fail_read_after_write = False

    def snapshot(self, cancellable=None):
        if self.fail_read_after_write and self.calls:
            raise core.EnergyError('unavailable')
        return self.state

    def set_profile(self, profile, owner, cancellable=None):
        if self.failure:
            raise core.EnergyError(self.failure)
        self.calls.append(('set', profile, owner))
        firmware = {'power-saver': 'quiet', 'balanced': 'balanced', 'performance': 'performance'}[profile]
        if self.bad_firmware:
            firmware = 'balanced'
        self.state = replace(self.state, active=profile, firmware=firmware)

    def hold_profile(self, profile, owner, cancellable=None):
        self.base = self.state
        self.cookie = 0
        self.set_profile(profile, owner, cancellable)
        self.state = replace(self.state, holds=(('org.mighty.EnergyNoise', profile, 'temporary'),))
        return self.cookie

    def release_profile(self, cookie, owner, cancellable=None):
        if self.failure:
            raise core.EnergyError(self.failure)
        self.calls.append(('release', cookie, owner))
        self.state = self.base
        self.cookie = None

    def close(self):
        if self.cookie is not None:
            if self.state.active == 'power-saver':
                self.state = self.base
            self.cookie = None


class EnergyTests(unittest.TestCase):
    def setUp(self):
        self.runtime = Runtime()
        self.controller = core.Controller(self.runtime)

    def test_performance_blocked_on_battery(self):
        self.runtime.state = replace(self.runtime.state, on_battery=True)
        with self.assertRaisesRegex(core.EnergyError, 'battery'):
            self.controller.apply('performance')
        self.assertFalse(self.runtime.calls)
        self.assertEqual(self.controller.apply('power-saver').active, 'power-saver')

    def test_mapping_requires_the_reviewed_driver_and_real_choices(self):
        self.assertTrue(self.runtime.state.quiet)
        for changes in ({'version': '0.31'}, {'platform': 'placeholder'},
                        {'choices': ('low-power', 'quiet', 'balanced', 'performance')},
                        {'choices': ()}):
            self.assertFalse(replace(self.runtime.state, **changes).quiet)

    def test_apply_verify_restore_and_repeat(self):
        state = self.controller.apply('power-saver')
        self.assertEqual(state.firmware, 'quiet')
        self.assertTrue(self.controller.can_restore(state))
        self.controller.apply('power-saver')
        self.assertEqual(len(self.runtime.calls), 1)
        state = self.controller.restore()
        self.assertEqual(state.active, 'balanced')
        self.assertIsNone(self.controller.undo)

    def test_persistent_close_keeps_the_system_profile(self):
        self.controller.apply('power-saver')
        self.controller.close()
        self.assertEqual(self.runtime.state.active, 'power-saver')

    def test_temporary_profile_releases_on_close_and_restore(self):
        self.controller.apply('power-saver', False)
        self.assertEqual(self.controller.undo.cookie, 0)
        self.controller.restore()
        self.assertEqual(self.runtime.state.active, 'balanced')
        self.controller.apply('power-saver', False)
        self.controller.close()
        self.assertEqual(self.runtime.state.active, 'balanced')

    def test_temporary_mode_requires_supported_profile(self):
        with self.assertRaisesRegex(core.EnergyError, 'temporary-unsupported'):
            self.controller.apply('balanced', False)
        self.assertEqual(self.runtime.calls, [])

    def test_temporaries_finish_before_another_request(self):
        self.controller.apply('power-saver', False)
        with self.assertRaisesRegex(core.EnergyError, 'temporary-active'):
            self.controller.apply('balanced')

    def test_external_change_blocks_stale_restoration(self):
        self.controller.apply('power-saver')
        self.runtime.state = replace(self.runtime.state, active='performance', firmware='performance')
        with self.assertRaisesRegex(core.EnergyError, 'changed'):
            self.controller.restore()
        self.assertEqual(len(self.runtime.calls), 1)

    def test_service_restart_and_capability_changes_invalidate_undo(self):
        for changes in ({'owner': ':1.3'}, {'choices': ('balanced', 'performance')}, {'blocked': 'conflict'}):
            self.setUp()
            self.controller.apply('power-saver')
            self.runtime.state = replace(self.runtime.state, **changes)
            self.controller.refresh()
            self.assertIsNone(self.controller.undo)

    def test_conflicts_and_unsupported_profiles_never_write(self):
        self.runtime.state = replace(self.runtime.state, blocked='conflict')
        with self.assertRaisesRegex(core.EnergyError, 'conflict'):
            self.controller.apply('power-saver')
        self.runtime.state = replace(self.runtime.state, blocked='', profiles=('balanced',))
        for target in ('power-saver', 'arbitrary-value'):
            with self.assertRaisesRegex(core.EnergyError, 'unsupported'):
                self.controller.apply(target)
        self.assertEqual(self.runtime.calls, [])

    def test_denied_or_cancelled_requests_have_no_fake_success(self):
        for failure in ('denied', 'cancelled', 'request-failed'):
            self.runtime.failure = failure
            with self.assertRaisesRegex(core.EnergyError, failure):
                self.controller.apply('power-saver')
            self.assertIsNone(self.controller.undo)

    def test_denied_request_preserves_the_previous_valid_recovery(self):
        state = self.controller.apply('power-saver')
        self.runtime.failure = 'denied'
        with self.assertRaisesRegex(core.EnergyError, 'denied'):
            self.controller.apply('balanced')
        self.assertTrue(self.controller.can_restore(state))
        self.runtime.failure = ''
        self.assertEqual(self.controller.restore().active, 'balanced')

    def test_failed_firmware_verification_keeps_a_recovery_action(self):
        self.runtime.bad_firmware = True
        with self.assertRaisesRegex(core.EnergyError, 'firmware-verification'):
            self.controller.apply('power-saver')
        self.assertTrue(self.controller.can_restore(self.runtime.state))
        self.controller.restore()
        self.assertEqual(self.runtime.state.active, 'balanced')

    def test_lost_read_after_hold_closes_our_request(self):
        self.runtime.fail_read_after_write = True
        with self.assertRaises(core.EnergyError):
            self.controller.apply('power-saver', False)
        self.assertIsNone(self.runtime.cookie)
        self.assertEqual(self.runtime.state.active, 'balanced')

    def test_firmware_reading_supports_legacy_multiple_and_missing(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self.assertEqual(core.firmware_state(root), ('', (), ()))
            path = root / 'firmware/acpi'
            path.mkdir(parents=True)
            (path / 'platform_profile').write_text('quiet\n')
            (path / 'platform_profile_choices').write_text('quiet balanced performance\n')
            device = root / 'class/platform-profile/platform-profile-0'
            device.mkdir(parents=True)
            (device / 'profile').write_text('quiet\n')
            (device / 'choices').write_text('quiet balanced performance\n')
            current, choices, devices = core.firmware_state(root)
            self.assertEqual(current, 'quiet')
            self.assertIn('balanced', choices)
            self.assertEqual(devices[0][1], 'quiet')


if __name__ == '__main__':
    unittest.main()
