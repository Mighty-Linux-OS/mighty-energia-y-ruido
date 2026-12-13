# SPDX-License-Identifier: GPL-3.0-or-later
"""Native power-profiles-daemon API, with a dedicated connection for holds."""
from pathlib import Path
from core import EnergyError, State, PROFILES, firmware_state

SERVICE = 'org.freedesktop.UPower.PowerProfiles'
PATH = '/org/freedesktop/UPower/PowerProfiles'
PROPERTIES = 'org.freedesktop.DBus.Properties'
CONFLICTS = ('tlp.service', 'tlp-pd.service', 'tuned.service',
             'tuned-ppd.service', 'auto-cpufreq.service')


class Runtime:
    def __init__(self, sys_root=Path('/sys'), bus_address=None):
        from gi.repository import Gio, GLib
        self.Gio, self.GLib = Gio, GLib
        self.sys_root = Path(sys_root)
        self.address = bus_address
        self.connection = None
        self.subscriptions = []

    def bus(self, cancellable=None):
        if self.connection is None or self.connection.is_closed():
            address = self.address or self.Gio.dbus_address_get_for_bus_sync(self.Gio.BusType.SYSTEM, cancellable)
            flags = self.Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | self.Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION
            self.connection = self.Gio.DBusConnection.new_for_address_sync(address, flags, None, cancellable)
            self.connection.set_exit_on_close(False)
        return self.connection

    def call(self, destination, path, interface, method, parameters=None, cancellable=None, mutate=False):
        flags = self.Gio.DBusCallFlags.ALLOW_INTERACTIVE_AUTHORIZATION if mutate else self.Gio.DBusCallFlags.NO_AUTO_START
        return self.bus(cancellable).call_sync(destination, path, interface, method, parameters,
            None, flags, 90000 if mutate else 3000, cancellable)

    def conflict(self, cancellable):
        for unit in CONFLICTS:
            try:
                result = self.call('org.freedesktop.systemd1', '/org/freedesktop/systemd1',
                    'org.freedesktop.systemd1.Manager', 'GetUnit',
                    self.GLib.Variant('(s)', (unit,)), cancellable)
                path = result.unpack()[0]
                result = self.call('org.freedesktop.systemd1', path, PROPERTIES, 'Get',
                    self.GLib.Variant('(ss)', ('org.freedesktop.systemd1.Unit', 'ActiveState')), cancellable)
                if result.unpack()[0] in ('active', 'activating', 'reloading', 'deactivating'):
                    return 'conflict'
            except self.GLib.Error as error:
                remote = self.Gio.DBusError.get_remote_error(error) or ''
                if remote not in ('org.freedesktop.systemd1.NoSuchUnit', 'org.freedesktop.DBus.Error.UnknownObject'):
                    raise
        return ''

    def on_battery(self):
        try:
            result = self.call('org.freedesktop.UPower', '/org/freedesktop/UPower',
                PROPERTIES, 'Get', self.GLib.Variant('(ss)', ('org.freedesktop.UPower', 'OnBattery')))
            return result.unpack()[0]
        except self.GLib.Error:
            return None

    def snapshot(self, cancellable=None):
        current, choices, devices = firmware_state(self.sys_root)
        firmware = dict(firmware=current, choices=choices, devices=devices)
        try:
            blocked = self.conflict(cancellable)
            if blocked:
                return State(blocked=blocked, **firmware)
            owner = self.call('org.freedesktop.DBus', '/org/freedesktop/DBus',
                'org.freedesktop.DBus', 'GetNameOwner', self.GLib.Variant('(s)', (SERVICE,)), cancellable).unpack()[0]
            result = self.call(owner, PATH, PROPERTIES, 'GetAll',
                self.GLib.Variant('(s)', (SERVICE,)), cancellable)
            data = result.unpack()[0]
            rows = data.get('Profiles', [])
            profiles = tuple(p for p in PROFILES if any(row.get('Profile') == p for row in rows))
            platform = next((row.get('PlatformDriver', row.get('Driver', '')) for row in rows
                             if row.get('Profile') == 'power-saver'), '')
            holds = tuple(sorted((row.get('ApplicationId', ''), row.get('Profile', ''), row.get('Reason', ''))
                                 for row in data.get('ActiveProfileHolds', [])))
            active = data.get('ActiveProfile', '')
            return State(active=active, profiles=profiles, platform=platform, on_battery=self.on_battery(),
                version=data.get('Version', ''), owner=owner, holds=holds,
                blocked='' if active in profiles else 'unavailable', **firmware)
        except self.GLib.Error as error:
            if error.matches(self.Gio.io_error_quark(), self.Gio.IOErrorEnum.CANCELLED):
                raise EnergyError('cancelled') from error
            return State(blocked='unavailable', **firmware)

    def mutation(self, owner, method, parameters, cancellable):
        try:
            if method == 'Set':
                return self.call(owner, PATH, PROPERTIES, method, parameters, cancellable, True)
            return self.call(owner, PATH, SERVICE, method, parameters, cancellable, True)
        except self.GLib.Error as error:
            if error.matches(self.Gio.io_error_quark(), self.Gio.IOErrorEnum.CANCELLED):
                self.close()
                raise EnergyError('cancelled') from error
            remote = self.Gio.DBusError.get_remote_error(error) or ''
            if 'AccessDenied' in remote or 'NotAuthorized' in remote or 'Auth' in remote:
                raise EnergyError('denied') from error
            raise EnergyError('request-failed') from error

    def set_profile(self, profile, owner, cancellable=None):
        value = self.GLib.Variant('(ssv)', (SERVICE, 'ActiveProfile', self.GLib.Variant('s', profile)))
        self.mutation(owner, 'Set', value, cancellable)

    def hold_profile(self, profile, owner, cancellable=None):
        parameters = self.GLib.Variant('(sss)', (profile, 'Energy and noise temporary profile', 'org.mighty.EnergyNoise'))
        return self.mutation(owner, 'HoldProfile', parameters, cancellable).unpack()[0]

    def release_profile(self, cookie, owner, cancellable=None):
        self.mutation(owner, 'ReleaseProfile', self.GLib.Variant('(u)', (cookie,)), cancellable)

    def watch(self, changed):
        self.unwatch()
        if self.connection is None or self.connection.is_closed():
            return
        def notify(*_):
            changed()
        connection = self.connection
        for sender, interface, signal, path, argument in (
            (SERVICE, PROPERTIES, 'PropertiesChanged', PATH, SERVICE),
            ('org.freedesktop.UPower', PROPERTIES, 'PropertiesChanged', '/org/freedesktop/UPower', 'org.freedesktop.UPower'),
            ('org.freedesktop.DBus', 'org.freedesktop.DBus', 'NameOwnerChanged', '/org/freedesktop/DBus', 'org.freedesktop.UPower'),
            ('org.freedesktop.DBus', 'org.freedesktop.DBus', 'NameOwnerChanged', '/org/freedesktop/DBus', SERVICE)):
            token = connection.signal_subscribe(sender, interface, signal, path, argument,
                self.Gio.DBusSignalFlags.NONE, notify)
            self.subscriptions.append((connection, token))

    def unwatch(self):
        for connection, token in self.subscriptions:
            connection.signal_unsubscribe(token)
        self.subscriptions.clear()

    def close(self):
        self.unwatch()
        if self.connection is not None:
            try:
                self.connection.close_sync(None)
            except self.GLib.Error:
                pass
            self.connection = None
