# SPDX-License-Identifier: GPL-3.0-or-later
"""Event-driven session policy for laptops using power-profiles-daemon."""
from pathlib import Path
from core import Controller, EnergyError
from runtime import Runtime
from fan import MARKER


def enforce(runtime, after_boost=False):
    state = runtime.snapshot()
    if state.blocked or state.holds or (not after_boost and state.active != 'performance'):
        return
    if 'balanced' in state.profiles and runtime.on_battery():
        Controller(runtime).apply('balanced', battery_fallback=True, after_boost=after_boost)


def main():
    from gi.repository import Gio, GLib
    # Desktops without a system battery need no session listener.
    supplies = Path('/sys/class/power_supply')
    for supply in supplies.glob('*/type'):
        try:
            if supply.read_text().strip() == 'Battery':
                break
        except OSError:
            continue
    else:
        return
    runtime = Runtime()
    connection = runtime.bus()
    loop = GLib.MainLoop()
    connection.connect('closed', lambda *_: loop.quit())

    cooling = MARKER.exists()

    def update(*_):
        nonlocal cooling
        if MARKER.exists():
            cooling = True
            return
        try:
            if runtime.on_battery():
                enforce(runtime, cooling)
            cooling = False
        except (GLib.Error, EnergyError) as error:
            print('Battery profile unavailable:', error, flush=True)

    runtime.watch(update)
    monitor = Gio.File.new_for_path(str(MARKER.parent)).monitor_file(Gio.FileMonitorFlags.NONE, None)
    monitor.connect('changed', lambda *_: GLib.timeout_add_seconds(1, update))
    update()
    loop.run()


if __name__ == '__main__':
    main()
