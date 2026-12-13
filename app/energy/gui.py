#!/usr/bin/python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""On-demand GTK interface for the existing system energy manager."""
import argparse
import locale
import threading
from fan import MARKER, UNIT, supported_fan
from core import thermal_readings, Controller, EnergyError, State, VERSION

WARNINGS = (
    'Alpha utility. Behaviour depends on your laptop model and firmware. Testing is required on each device. After changing profiles, check noise, temperature and performance. If the result is unexpected, return to the previous profile. Mighty is a personal distribution provided as is, without warranty. Users install and use it at their own risk. To the extent permitted by applicable law, its authors and contributors accept no liability for damages arising from its use.',
    'Utilidad en fase Alpha. El comportamiento depende del modelo y del firmware de tu notebook. Necesita pruebas en cada equipo. Al cambiar de perfil, comprobá el ruido, la temperatura y el rendimiento. Si el resultado es inesperado, volvé al perfil anterior. Mighty es una distribución personal que se ofrece tal cual, sin garantías. Su instalación y uso quedan bajo la exclusiva responsabilidad de quien la utiliza. En la medida permitida por la ley aplicable, sus autores y colaboradores no responden por los daños derivados de su uso.')


def run(options, runtime_factory=None):
    import gi
    gi.require_version('Gtk', '4.0')
    gi.require_version('Adw', '1')
    from gi.repository import Adw, Gtk, Gio, GLib, Pango
    es = (options.language or locale.getlocale()[0] or 'en').startswith('es')
    def tr(en, spanish):
        return spanish if es else en
    messages = {
        'battery': tr('Performance requires AC power.', 'Rendimiento requiere alimentación externa.'),
        'unavailable': tr('The energy service is unavailable. Open GNOME Power settings or refresh.', 'El servicio de energía no está disponible. Abrí Energía en Ajustes o actualizá.'),
        'conflict': tr('Another energy manager is active. Use that manager to choose a profile.', 'Hay otro gestor de energía activo. Elegí el perfil desde ese gestor.'),
        'unsupported': tr('This profile is unavailable on this device.', 'Este perfil no está disponible en este equipo.'),
        'denied': tr('Authorization was not granted. Refresh to check the current profile.', 'No se concedió la autorización. Actualizá para consultar el perfil actual.'),
        'cancelled': tr('Request cancelled. Check the effective profile shown below.', 'Solicitud cancelada. Revisá el perfil efectivo que se muestra abajo.'),
        'request-failed': tr('The request could not finish. Check the effective profile and try again.', 'La solicitud no pudo terminar. Revisá el perfil efectivo antes de reintentar.'),
        'verification': tr('The requested result could not be verified. Review the current profile.', 'No se pudo verificar el resultado solicitado. Revisá el perfil actual.'),
        'firmware-verification': tr('The service accepted power saving, but quiet could not be verified in the firmware. You can return to the previous profile.', 'El servicio aceptó el ahorro, pero no se pudo verificar quiet en el firmware. Podés volver al perfil anterior.'),
        'changed': tr('The profile changed since your request. Refresh before choosing a profile.', 'El perfil cambió desde tu solicitud. Actualizá antes de elegir un perfil.'),
        'temporary-active': tr('Finish this temporary profile before applying another.', 'Finalizá este perfil temporal antes de aplicar otro.'),
        'temporary-unsupported': tr('The service supports temporary power saving. Balanced uses the remembered mode.', 'El servicio admite ahorro temporal. Equilibrado usa el modo recordado.'),
    }
    def profile_name(value):
        return {'power-saver': tr('Power saving', 'Ahorro de energía'),
                'balanced': tr('Balanced', 'Equilibrado'),
                'performance': tr('Performance', 'Rendimiento')}.get(value, tr('Unavailable', 'No disponible'))

    class PreviewRuntime:
        def snapshot(self, cancellable=None):
            blocked = options.scenario if options.scenario in ('conflict', 'unavailable') else ''
            choices = ('quiet', 'balanced', 'performance')
            if options.scenario == 'low-power':
                choices = ('low-power', 'balanced', 'performance')
            if options.scenario == 'missing-firmware':
                choices = ()
            return State(active='balanced', profiles=('power-saver', 'balanced', 'performance'),
                         platform='platform_profile', version='0.30', owner='preview',
                         firmware='balanced' if choices else '', choices=choices, blocked=blocked)
        def watch(self, callback):
            pass
        def close(self):
            pass

    class Window(Adw.ApplicationWindow):
        def __init__(self, app):
            super().__init__(application=app, title=tr('Energy and noise · Alpha', 'Energía y ruido · Alpha'))
            self.set_default_size(640, 700)
            self.set_icon_name('mighty-energy')
            self.busy = False
            self.closed = False
            self.pending_refresh = False
            self.close_when_idle = False
            self.state = State(blocked='unavailable')
            self.thread = None
            self.cancellable = None
            self.connect('close-request', self.closing)
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            header = Adw.HeaderBar()
            menu = Gio.Menu()
            for name, label, callback in (
                ('help', tr('User guide', 'Manual de uso'), self.help),
                ('about', tr('About', 'Acerca de'), self.about),
                ('close', tr('Quit', 'Salir'), lambda *_: self.close()),
            ):
                action = Gio.SimpleAction.new(name, None)
                action.connect('activate', callback)
                self.add_action(action)
                menu.append(label, 'win.' + name)
            header.pack_end(Gtk.MenuButton(icon_name='open-menu-symbolic', menu_model=menu))
            box.append(header)
            scroll = Gtk.ScrolledWindow(vexpand=True)
            self.controls = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
            for side in ('top', 'bottom', 'start', 'end'):
                getattr(self.controls, 'set_margin_' + side)(20)
            scroll.set_child(self.controls)
            box.append(scroll)
            title = Gtk.Box(spacing=14)
            title.append(Gtk.Image(icon_name='mighty-energy', pixel_size=64))
            title.append(Gtk.Label(label=tr('Energy and noise', 'Energía y ruido'), css_classes=['title-1']))
            self.controls.append(title)
            self.sensors = Gtk.Label(xalign=0, wrap=True, selectable=True)
            self.controls.append(self.sensors)
            self.history = []
            self.hot_samples = 0
            self.chart = Gtk.DrawingArea(content_height=64, visible=False)
            self.chart.set_draw_func(self.draw_history)
            self.controls.append(self.chart)
            if options.preview:
                self.controls.append(Gtk.Label(label=tr('Preview mode', 'Modo de vista previa'), xalign=0, css_classes=['dim-label']))
            self.warning = Gtk.Label(label=tr(*WARNINGS), xalign=0, wrap=True, css_classes=['warning'])
            notice = Gtk.Expander(label=tr('Alpha · Usage and liability', 'Alpha · Uso y responsabilidad'))
            notice.set_child(self.warning)
            self.controls.append(notice)
            self.current = Gtk.Label(xalign=0, wrap=True, selectable=True, css_classes=['title-3'])
            self.controls.append(self.current)
            self.firmware = Gtk.Label(xalign=0, wrap=True, selectable=True)
            self.controls.append(self.firmware)
            self.remember = Gtk.CheckButton(label=tr('Remember the profile after closing', 'Recordar el perfil después de cerrar'), active=True)
            self.controls.append(self.remember)
            self.duration = Gtk.Label(xalign=0, wrap=True, css_classes=['dim-label'])
            self.controls.append(self.duration)
            self.silent = Gtk.Button()
            self.silent.connect('clicked', lambda *_: self.apply('power-saver'))
            self.balanced = Gtk.Button(label=tr('Balanced', 'Equilibrado'))
            self.balanced.connect('clicked', lambda *_: self.apply('balanced'))
            self.balanced.add_css_class('suggested-action')
            self.controls.append(self.balanced)
            self.controls.append(self.silent)
            self.controls.append(Gtk.Label(xalign=0, wrap=True, css_classes=['dim-label'], label=tr(
                'With this window open, three CPU readings at or above 85 °C end a new Quiet request. Temporary mode returns to the previous profile.',
                'Con esta ventana abierta, tres lecturas de CPU de 85 °C o más finalizan una nueva solicitud de Silencioso. El modo temporal vuelve al perfil anterior.')))
            self.performance = Gtk.Button(label=profile_name('performance'))
            self.performance.connect('clicked', lambda *_: self.apply('performance'))
            self.controls.append(self.performance)
            self.undo = Gtk.Button()
            self.undo.connect('clicked', lambda *_: self.job(self.controller.restore))
            self.controls.append(self.undo)
            self.boost = Gtk.Button(label='Full Throttle', sensitive=False)
            self.boost.connect('clicked', self.toggle_boost)
            self.controls.append(self.boost)
            self.cooling_info = Gtk.Label(xalign=0, wrap=True, css_classes=['dim-label'])
            self.controls.append(self.cooling_info)
            self.boost_pending = False
            self.can_boost = False
            self.controls.append(Gtk.Label(label=tr('The firmware controls fan speed. On some laptops, Silent can limit cooling under load. If the temperature keeps rising in Silent, switch to Balanced and check it again.', 'El firmware regula los ventiladores. En algunas notebooks, Silencioso puede limitar la refrigeración bajo carga. Si la temperatura sigue subiendo en Silencioso, pasá a Equilibrado y volvé a comprobarla.'), xalign=0, wrap=True))
            advanced = Gtk.Expander(label=tr('Available profiles and service', 'Perfiles disponibles y servicio'))
            self.details = Gtk.Label(xalign=0, wrap=True, selectable=True)
            self.details.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            advanced.set_child(self.details)
            self.controls.append(advanced)
            refresh = Gtk.Button(label=tr('Refresh', 'Actualizar'))
            refresh.connect('clicked', lambda *_: self.refresh())
            self.controls.append(refresh)
            settings = Gtk.Button(label=tr('GNOME Power settings', 'Ajustes de energía de GNOME'))
            settings.connect('clicked', self.open_settings)
            self.controls.append(settings)
            feedback = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            for side in ('top', 'bottom', 'start', 'end'):
                getattr(feedback, 'set_margin_' + side)(12)
            self.status = Gtk.Label(xalign=0, wrap=True, selectable=True)
            feedback.append(self.status)
            self.spinner = Gtk.Spinner(visible=False)
            feedback.append(self.spinner)
            self.cancel = Gtk.Button(label=tr('Cancel request', 'Cancelar solicitud'), visible=False)
            self.cancel.connect('clicked', lambda *_: self.cancellable.cancel() if self.cancellable else None)
            feedback.append(self.cancel)
            box.append(feedback)
            self.set_content(box)
            if options.preview:
                self.runtime = PreviewRuntime()
            else:
                from runtime import Runtime
                self.runtime = runtime_factory() if runtime_factory else Runtime()
            self.controller = Controller(self.runtime)
            self.remember.connect('toggled', lambda *_: self.render())
            self.render()
            self.refresh()

            self.poll_sensors()

        def poll_sensors(self):
            if self.closed:
                return False
            def sample():
                if options.preview:
                    result = (52, [('Demo', 'CPU', 1800)])
                else:
                    result = thermal_readings(self.runtime.sys_root)
                supported = not options.preview and supported_fan(self.runtime.sys_root) is not None
                GLib.idle_add(self.show_readings, *result, supported)
            threading.Thread(target=sample, daemon=True).start()
            return False

        def toggle_boost(self, *_):
            if options.preview or self.boost_pending:
                return
            command = 'stop' if MARKER.exists() else 'start'
            self.boost_pending = True
            self.boost.set_sensitive(False)

            def finished(process, result):
                self.boost_pending = False
                try:
                    process.wait_check_finish(result)
                except GLib.Error:
                    self.status.set_text(tr('Fan request failed or was cancelled.', 'Falló o se canceló la solicitud de ventilación.'))
                self.update_boost()

            try:
                process = Gio.Subprocess.new(['/usr/bin/systemctl', command, UNIT], Gio.SubprocessFlags.NONE)
                process.wait_check_async(None, finished)
            except GLib.Error:
                self.boost_pending = False
                self.update_boost()
                self.status.set_text(tr('Fan control unavailable.', 'Control de ventilación no disponible.'))

        def update_boost(self):
            active = not options.preview and MARKER.exists()
            self.boost.set_label(tr('Stop Full Throttle', 'Finalizar Full Throttle') if active else 'Full Throttle · 5 min')
            self.boost.set_sensitive(not self.boost_pending and (active or (
                self.can_boost and not self.state.blocked and self.state.on_battery is False)))
            if active:
                message = tr('Maximum CPU fan requested. Check RPM. Automatic control resumes when the timer ends.',
                             'Ventilación máxima solicitada. Comprobá las RPM. El control automático vuelve al finalizar.')
            elif self.can_boost:
                message = tr('Use on AC for intensive work. Maximum CPU fan speed is loud. The timer continues after closing.',
                             'Para trabajo intenso con cargador. La velocidad máxima del ventilador de CPU genera ruido. El temporizador sigue al cerrar.')
            else:
                message = tr('Compatible manual fan control unavailable.', 'Control manual de ventilación compatible no disponible.')
            self.cooling_info.set_text(message)

        def show_readings(self, temperature, fans, supported):
            if self.closed:
                return False
            self.can_boost = supported
            self.update_boost()
            missing = tr('No reading', 'Sin lectura')
            # Only release a quiet request owned by this window.
            quiet = self.state.firmware == 'quiet' and self.state.active == 'power-saver'
            self.hot_samples = self.hot_samples + 1 if quiet and temperature is not None and temperature >= 85 else 0
            if self.hot_samples >= 3 and not self.busy and self.controller.can_restore(self.state):
                self.hot_samples = 0
                if self.controller.undo.cookie is not None:
                    self.job(self.controller.restore)
                elif 'balanced' in self.state.profiles:
                    self.job(lambda cancel: self.controller.apply('balanced', True, cancel))
            self.history.append(temperature)
            self.history = self.history[-60:]
            self.chart.set_visible(temperature is not None)
            self.chart.queue_draw()
            cpu = missing if temperature is None else f'{temperature:g} °C'
            lines = [tr('CPU maximum', 'Máxima de CPU') + ' · ' + cpu]
            if temperature is not None:
                peak = max(t for t in self.history if t is not None)
                lines.append(tr('Peak over last 60 samples', 'Pico en las últimas 60 muestras') + f' · {peak:g} °C')
            lines.extend(f'{driver} · {label} · {rpm} RPM' for driver, label, rpm in fans)
            if not fans:
                lines.append(tr('Fans', 'Ventiladores') + ' · ' + missing)
            self.sensors.set_text('    '.join(lines))
            GLib.timeout_add_seconds(3, self.poll_sensors)
            return False

        def draw_history(self, area, context, width, height):
            context.set_source_rgb(0.18, 0.52, 0.89)
            context.set_line_width(2)
            for index, value in enumerate(self.history):
                if value is None:
                    context.new_sub_path()
                    continue
                x = width * (60 - len(self.history) + index) / 59
                context.line_to(x, height * (1 - value / 150))
            context.stroke()

        def render(self):
            state = self.state
            ready = not self.busy and not state.blocked
            temporary = bool(self.controller.undo and self.controller.undo.cookie is not None)
            current_name = profile_name(state.active)
            if state.active == 'power-saver' and state.firmware == 'quiet':
                current_name = tr('Quiet', 'Silencioso')
            self.current.set_text(tr('Current profile · ', 'Perfil actual · ') + current_name)
            self.firmware.set_text(tr('Firmware · ', 'Firmware · ') + (state.firmware or tr('Not reported', 'Sin información')))
            self.silent.set_label(tr('Quiet', 'Silencioso') if state.quiet else profile_name('power-saver'))
            self.silent.set_sensitive(ready and not temporary and 'power-saver' in state.profiles)
            self.balanced.set_sensitive(ready and not temporary and self.remember.get_active() and 'balanced' in state.profiles)
            self.performance.set_visible('performance' in state.profiles)
            self.performance.set_sensitive(ready and not temporary and self.remember.get_active() and not state.on_battery)
            self.performance.set_label(tr('Performance · plug in to use', 'Rendimiento · conectá el cargador')
                                       if state.on_battery else profile_name('performance'))
            self.remember.set_sensitive(not self.busy and not temporary)
            self.undo.set_sensitive(not self.busy and self.controller.can_restore(state))
            self.undo.set_label(tr('Finish temporary profile', 'Finalizar perfil temporal') if temporary else tr('Return to previous profile', 'Volver al perfil anterior'))
            self.duration.set_text(tr('Applies to the next change. The system service saves the profile between restarts.', 'Se aplica al próximo cambio. El servicio del sistema guarda el perfil entre reinicios.') if self.remember.get_active() else
                tr('Temporary power saving lasts while this window is open. Enable remembering for Balanced or Performance.', 'El ahorro temporal dura mientras esta ventana esté abierta. Activá Recordar para usar Equilibrado o Rendimiento.'))
            text = [tr('Service · ', 'Servicio · ') + 'power-profiles-daemon ' + state.version,
                    tr('Driver · ', 'Controlador · ') + state.platform,
                    tr('Profiles · ', 'Perfiles · ') + ', '.join(state.profiles),
                    tr('Firmware options · ', 'Opciones del firmware · ') + ', '.join(state.choices)]
            for name, current, choices in state.devices:
                text.append(name + ' · ' + current + ' · ' + ', '.join(choices))
            self.update_boost()
            self.details.set_text('\n'.join(text))

        def apply(self, profile):
            remember = self.remember.get_active()
            self.job(lambda cancel: self.controller.apply(profile, remember, cancel))

        def refresh(self):
            self.job()
            return False

        def changed(self):
            if self.closed:
                return
            if self.busy:
                self.pending_refresh = True
            else:
                GLib.idle_add(self.refresh)

        def job(self, action=None):
            if self.busy or self.closed:
                return
            if options.preview and action is not None:
                self.status.set_text(tr('Preview mode', 'Modo de vista previa'))
                return
            self.busy = True
            self.cancellable = Gio.Cancellable()
            self.spinner.set_visible(True)
            self.spinner.start()
            self.cancel.set_visible(action is not None)
            self.status.set_text(tr('Reading profiles…', 'Consultando perfiles…') if action is None else tr('Applying request…', 'Aplicando solicitud…'))
            self.render()
            def work():
                error = ''
                try:
                    state = action(self.cancellable) if action else self.controller.refresh(self.cancellable)
                except Exception as exc:
                    error = exc.code if isinstance(exc, EnergyError) else 'request-failed'
                    try:
                        state = self.controller.refresh()
                    except Exception:
                        state = State(blocked='unavailable')
                GLib.idle_add(finish, state, error)
            def finish(state, error):
                self.busy = False
                self.state = state
                self.spinner.stop()
                self.spinner.set_visible(False)
                self.cancel.set_visible(False)
                self.status.set_text(messages.get(error or state.blocked, tr('Profile applied.', 'Perfil aplicado.') if action else tr('Profile refreshed.', 'Perfil actualizado.')))
                self.render()
                self.runtime.watch(self.changed)
                if self.close_when_idle:
                    self.close()
                    return False
                if self.pending_refresh:
                    self.pending_refresh = False
                    GLib.idle_add(self.refresh)
                return False
            self.thread = threading.Thread(target=work, daemon=False)
            self.thread.start()

        def closing(self, *_):
            if self.busy:
                self.close_when_idle = True
                self.cancellable.cancel()
                return True
            self.closed = True
            self.controller.close()
            return False

        def open_settings(self, *_):
            if options.preview:
                return
            try:
                Gio.Subprocess.new(['gnome-control-center', 'power'], Gio.SubprocessFlags.NONE)
            except GLib.Error:
                self.status.set_text(tr('Open Power from GNOME Settings.', 'Abrí Energía desde Ajustes de GNOME.'))

        def about(self, *_):
            Adw.AboutWindow(transient_for=self, modal=True,
                application_name=tr('Energy and noise', 'Energía y ruido'), version=VERSION,
                application_icon='mighty-energy', developer_name='Mighty contributors',
                license_type=Gtk.License.GPL_3_0).present()

        def help(self, *_):
            text = tr('Start with Balanced. Quiet can restrict cooling under load. Remember uses the system service’s saved preference. Temporary power saving ends when the window closes, including an abrupt application exit. Return to previous profile is available while the applied state is still current.\n\nIf TLP or another manager is active, use that manager. If noise persists with little load, check temperatures, running tasks and the device firmware. A fan or connector fault may need hardware diagnosis. Firmware profiles influence the manufacturer’s thermal policy.',
                'Empezá con Equilibrado. Silencioso puede limitar la refrigeración bajo carga. Recordar usa la preferencia guardada del servicio del sistema. El ahorro temporal finaliza al cerrar la ventana, incluso ante un cierre abrupto de la aplicación. Volver al perfil anterior está disponible mientras el estado aplicado siga vigente.\n\nSi TLP u otro gestor está activo, usá ese gestor. Si el ruido persiste con poca carga, revisá temperaturas, tareas activas y firmware. Un fallo del ventilador o su conector puede requerir diagnóstico de hardware. Los perfiles influyen en la política térmica del fabricante.')
            dialog = Adw.MessageDialog.new(self, tr('Using energy profiles', 'Usar perfiles de energía'), text)
            dialog.add_response('close', tr('Close', 'Cerrar'))
            dialog.set_close_response('close')
            dialog.present()

    class App(Adw.Application):
        def __init__(self):
            super().__init__(application_id='org.mighty.EnergyNoise',
                flags=Gio.ApplicationFlags.NON_UNIQUE if options.preview else Gio.ApplicationFlags.FLAGS_NONE)
        def do_activate(self):
            if not hasattr(self, 'window'):
                self.window = Window(self)
            self.window.present()
            if options.smoke_test:
                def done():
                    if self.window.busy:
                        return True
                    print('Energy and noise preview PASS')
                    self.window.close()
                    return False
                GLib.timeout_add(200, done)
    app = App()
    try:
        return app.run(['mighty-energy'])
    finally:
        if hasattr(app, 'window'):
            if app.window.cancellable:
                app.window.cancellable.cancel()
            if app.window.thread:
                app.window.thread.join(timeout=5)
            app.window.controller.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--version', action='version', version=VERSION)
    parser.add_argument('--language', choices=('en', 'es'))
    parser.add_argument('--preview', action='store_true')
    parser.add_argument('--scenario', choices=('quiet', 'low-power', 'missing-firmware', 'conflict', 'unavailable'), help='Fictional preview scenario')
    parser.add_argument('--smoke-test', action='store_true', help=argparse.SUPPRESS)
    options = parser.parse_args()
    if options.scenario:
        options.preview = True
    else:
        options.scenario = 'quiet'
    if options.smoke_test and not options.preview:
        parser.error('--smoke-test requires --preview')
    return run(options)


if __name__ == '__main__':
    raise SystemExit(main())
