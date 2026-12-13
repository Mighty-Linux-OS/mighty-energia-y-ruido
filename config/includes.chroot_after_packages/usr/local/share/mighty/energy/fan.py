# SPDX-License-Identifier: GPL-3.0-or-later
"""ASUS WMI SPEC83 CPU fan only. The service owns the timed override."""
from pathlib import Path
import sys
import time

MARKER = Path('/run/mighty-cooling/active')
UNIT = 'mighty-cooling.service'


def supported_fan(root):
    devices = Path(root) / 'class/hwmon'
    for device in devices.glob('hwmon*'):
        try:
            if (device / 'name').read_text().strip() != 'asus':
                continue
            if (device / 'device/driver').resolve().name != 'asus-nb-wmi':
                continue
            # AGFN exposes pwm1 and uses a different control protocol.
            if (device / 'pwm1').exists() or (device / 'fan2_input').exists():
                continue
            if any(devices.glob('hwmon*/pwm1_auto_point1_temp')):
                continue
            control = device / 'pwm1_enable'
            if control.read_text().strip() == '2' and (device / 'fan1_input').read_text().strip().isdigit():
                return control
        except OSError:
            continue
    return None


def restore(marker):
    if not marker.exists():
        return
    control = Path(marker.read_text())
    control.write_text('2\n')
    if control.read_text().strip() != '2':
        raise RuntimeError('Firmware control could not be restored')
    marker.unlink()


def boost(root, marker):
    control = supported_fan(root)
    if control is None:
        raise RuntimeError('No compatible automatic CPU fan')
    with marker.open('x') as stream:
        stream.write(str(control.resolve()))
    try:
        control.write_text('0\n')
        if control.read_text().strip() != '0':
            raise RuntimeError('Maximum fan request rejected')
        time.sleep(5)
        if int((control.parent / 'fan1_input').read_text()) <= 0:
            raise RuntimeError('No fan speed detected')
        time.sleep(295)
    finally:
        restore(marker)


if __name__ == '__main__':
    if sys.argv[1:] == ['start']:
        boost(Path('/sys'), MARKER)
    elif sys.argv[1:] == ['restore']:
        restore(MARKER)
    else:
        raise SystemExit(2)
