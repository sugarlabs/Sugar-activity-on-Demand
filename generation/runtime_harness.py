# Copyright (C) 2026 Sugar Labs
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Subprocess body for the generation runtime check.

Runs a generated activity the same way the studio preview does:
instantiate it against the PreviewActivity stubs, pump the GTK loop,
and exercise the generated class's own Journal round-trip.  Exits 0
and prints RUNTIME-OK on success; any crash prints the traceback and
exits nonzero so the parent can feed it back to the model.
"""

import logging
import os
import random
import sys
import tempfile
import traceback


# How far a failing activity got, in order.  The parent process reads the
# matching phrase to tell whether a repair moved the activity forward.
PHASES = (
    'loading activity.py',
    'starting the activity',
    'drawing or handling input',
    'saving to or reading from the Journal',
)
_MAX_CALLBACK_FAILURES = 3

_reached = [PHASES[0]]


class _StartupProblems(logging.Handler):
    """Collect WARNING+ records emitted while the activity starts.

    The preview runner deliberately degrades — salvaging a partial
    canvas after an __init__ crash, stubbing failed imports — so
    learners always see something.  The gate must not accept degraded
    code, and every degradation is logged as a warning, so warnings
    during startup are failures here.
    """

    def __init__(self):
        logging.Handler.__init__(self)
        self.setFormatter(logging.Formatter('%(message)s'))
        self.problems = []

    def emit(self, record):
        # Theme noise (missing stock icons etc.) also lands on the
        # root logger; every degradation message from the preview
        # runner mentions "preview", so key on that.
        if record.levelno >= logging.WARNING \
                and 'preview' in record.getMessage().lower():
            self.problems.append(self.format(record))


def main(project_dir):
    import gi
    gi.require_version('Gtk', '3.0')
    gi.require_version('Gdk', '3.0')
    from gi.repository import Gdk
    from gi.repository import GLib
    from gi.repository import Gtk

    from preview.runner import render_activity_preview

    # Generated games commonly use random entity types. Keep the acceptance
    # run reproducible so a broken delayed branch cannot pass or fail by luck.
    random.seed(0)
    problems = _StartupProblems()
    logging.getLogger().addHandler(problems)
    try:
        instance, canvas, toolbar_ = render_activity_preview(project_dir)
    finally:
        logging.getLogger().removeHandler(problems)
    if instance is None:
        if 'Could not load activity' not in str(canvas):
            _reached[0] = PHASES[1]
        sys.stderr.write('Activity failed to start: %s\n' % canvas)
        return 1
    _reached[0] = PHASES[1]
    if problems.problems:
        sys.stderr.write(
            'Activity started only in degraded mode:\n%s\n'
            % '\n\n'.join(problems.problems))
        return 1

    _reached[0] = PHASES[2]

    # Realize the returned canvas in an offscreen toplevel. Merely creating a
    # Gtk.DrawingArea does not dispatch its draw signal, which previously let
    # broken callbacks ship as a blank white activity. The Studio embeds the
    # same canvas in a visible container, so this is the faithful runtime gate.
    host = Gtk.OffscreenWindow()
    host.set_default_size(1024, 700)
    host.add(canvas)

    # PyGObject reports draw/timer callback exceptions through sys.excepthook
    # instead of propagating them out of Gtk.main_iteration_do(). Record the
    # hook before showing the host so even the very first draw is checked.
    spin_seconds = _env_float('AOD_RUNTIME_SPIN_SECONDS', 3.0)
    callback_failures = []
    previous_hook = sys.excepthook

    def _record_failure(exc_type, exc_value, exc_tb):
        # A broken draw callback fails again on every frame.  Report each
        # distinct failure once so it cannot hide the others.
        failure = ''.join(
            traceback.format_exception(exc_type, exc_value, exc_tb))
        if failure not in callback_failures and \
                len(callback_failures) < _MAX_CALLBACK_FAILURES:
            callback_failures.append(failure)

    sys.excepthook = _record_failure
    try:
        host.show_all()
        canvas.queue_draw()
        for _ in range(30):
            while Gtk.events_pending():
                Gtk.main_iteration_do(False)
            Gtk.main_iteration_do(False)
        # Exercise the most common game controls. This starts games that wait
        # for input and catches event-handler or delayed draw failures that a
        # passive first-frame check cannot reach. Non-game widgets simply
        # ignore these standard GTK key events.
        for keyval in (
                Gdk.KEY_Up, Gdk.KEY_Down, Gdk.KEY_Left, Gdk.KEY_Right,
                Gdk.KEY_space):
            press = Gdk.Event.new(Gdk.EventType.KEY_PRESS)
            press.keyval = keyval
            release = Gdk.Event.new(Gdk.EventType.KEY_RELEASE)
            release.keyval = keyval
            canvas.emit('key-press-event', press)
            canvas.emit('key-release-event', release)
            while Gtk.events_pending():
                Gtk.main_iteration_do(False)
        _exercise_canvas_controls(canvas, Gdk, Gtk, GLib)
        _exercise_delayed_game_state(instance, canvas, Gtk, GLib)
        if spin_seconds > 0:
            loop = GLib.MainLoop()
            GLib.timeout_add(int(spin_seconds * 1000), loop.quit)
            loop.run()
    finally:
        sys.excepthook = previous_hook
    if callback_failures:
        sys.stderr.write(
            'Activity crashed inside an event callback:\n%s\n'
            % '\n'.join(callback_failures))
        host.destroy()
        return 1

    if _blank_with_detached_controls(instance, canvas, host, Gtk):
        sys.stderr.write(
            'The canvas is blank and visible buttons are in a detached '
            'container. Pass the container holding the controls to '
            'self.set_canvas().\n')
        host.destroy()
        return 1

    _reached[0] = PHASES[3]

    # Some generated games invoke write_file(None) only on victory or a
    # level transition. Exercise that same call when it exists in the source;
    # the ordinary Journal round-trip below uses a real path and cannot expose
    # a broken autosave-only branch such as self.metadata.save().
    if _source_calls_write_file_none(project_dir):
        instance.write_file(None)

    # The generated class overrides read_file/write_file; run them for
    # real so broken Journal persistence fails the gate.
    handle, journal_path = tempfile.mkstemp(prefix='aod-runtime-journal-')
    os.close(handle)
    try:
        instance.write_file(journal_path)
        instance.read_file(journal_path)
    finally:
        try:
            os.remove(journal_path)
        except OSError:
            pass

    try:
        instance.cleanup()
    except Exception:
        pass
    host.destroy()

    print('RUNTIME-OK')
    return 0


def _blank_with_detached_controls(instance, canvas, host, Gtk):
    """A blank drawing surface alone is normal for drawing activities."""
    if not isinstance(canvas, Gtk.DrawingArea):
        return False
    for widget in vars(instance).values():
        if not isinstance(widget, Gtk.Button) or not widget.get_visible():
            continue
        root = widget.get_toplevel()
        # Exclude toolbars, dialogs and hidden pages prepared for later.
        if not isinstance(root, (Gtk.Box, Gtk.Grid)) or not root.get_visible():
            continue
        frame = host.get_pixbuf()
        if frame is None:
            return False
        pixels = frame.get_pixels()
        stride = frame.get_rowstride()
        size = frame.get_n_channels()
        colours = {pixels[y * stride + x * size:y * stride + (x + 1) * size]
                   for y in range(frame.get_height())
                   for x in range(frame.get_width())}
        # Fully transparent pixels were never painted.
        if frame.get_has_alpha():
            colours.discard(bytes(size))
        return len(colours) <= 1
    return False


def _exercise_canvas_controls(canvas, Gdk, Gtk, GLib):
    """Exercise canvas buttons and custom-drawn widgets in display order.

    Mouse-driven games do nothing until the first click, so a crash in the
    click handler used to pass the gate and reach the learner.
    """
    areas = []
    buttons = []
    pending = [canvas]
    while pending:
        widget = pending.pop()
        if isinstance(widget, Gtk.DrawingArea):
            areas.append(widget)
        elif type(widget) is Gtk.Button:
            # Avoid toolbars, links and GTK's own composite controls.
            buttons.append(widget)
        elif isinstance(widget, Gtk.Container) and not isinstance(
                widget, (Gtk.Toolbar, Gtk.Button)):
            pending.extend(reversed(widget.get_children()))

    def close_dialogs():
        # A handler may open a modal dialog, which would block this process.
        for window in Gtk.Window.list_toplevels():
            if isinstance(window, Gtk.Dialog) and window.get_visible():
                window.response(Gtk.ResponseType.CANCEL)
        return True

    closer = GLib.timeout_add(200, close_dialogs)
    try:
        # Keep this bounded for activities with large grids. A button
        # can replace its page or disable other choices during a click.
        for button in buttons[:6]:
            if button.get_mapped() and button.is_sensitive():
                button.clicked()
                while Gtk.events_pending():
                    Gtk.main_iteration_do(False)
        for area in areas:
            width = area.get_allocated_width()
            height = area.get_allocated_height()
            for row in range(1, 6, 2):
                for column in range(1, 6, 2):
                    for kind, signal in (
                            (Gdk.EventType.BUTTON_PRESS,
                             'button-press-event'),
                            (Gdk.EventType.BUTTON_RELEASE,
                             'button-release-event')):
                        event = Gdk.Event.new(kind)
                        event.button.button = 1
                        event.button.x = width * column / 6.0
                        event.button.y = height * row / 6.0
                        area.emit(signal, event)
                    while Gtk.events_pending():
                        Gtk.main_iteration_do(False)
    finally:
        GLib.source_remove(closer)


def _exercise_delayed_game_state(instance, canvas, Gtk, GLib):
    """Move common generated games near a level transition before spinning.

    A passive three-second run only covers startup. Scrolling games commonly
    reveal their finish gate, boss, or next-level drawing branches much later,
    which allowed callback crashes to ship. Advancing progress state keeps the
    gate fast while exercising those delayed branches deterministically.
    """
    try:
        configs = getattr(instance, 'level_configs', None)
        level = int(getattr(instance, 'current_level', 0))
        config = configs[level] if isinstance(configs, (list, tuple)) else None
        length = config.get('length') if isinstance(config, dict) else None
        if not isinstance(length, (int, float)) or length <= 0 or \
                not hasattr(instance, 'distance_traveled'):
            return
        instance.distance_traveled = max(0.0, float(length) - 200.0)
        if getattr(instance, 'game_state', None) == 'START':
            instance.game_state = 'PLAYING'
        canvas.queue_draw()
        for _ in range(30):
            while Gtk.events_pending():
                Gtk.main_iteration_do(False)

        # Exercise common late state-machine drawing branches immediately.
        # Unsupported state names are harmless; supported but incomplete
        # branches surface through the callback-failure hook above.
        original_state = getattr(instance, 'game_state', None)
        if isinstance(original_state, str):
            for state in ('CINEMATIC', 'DRAGON_FIGHT', 'VICTORY', 'GAMEOVER'):
                instance.game_state = state
                canvas.queue_draw()
                phase_loop = GLib.MainLoop()
                GLib.timeout_add(30, phase_loop.quit)
                phase_loop.run()
            instance.game_state = original_state
            canvas.queue_draw()
    except Exception:
        # Generated callbacks are captured by sys.excepthook. Introspection
        # itself is best-effort and must not fail non-game activities.
        return


def _env_float(name, default):
    try:
        return float(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


def _source_calls_write_file_none(project_dir):
    try:
        with open(os.path.join(project_dir, 'activity.py'),
                  encoding='utf-8') as source_file:
            return 'write_file(None)' in source_file.read()
    except OSError:
        return False


if __name__ == '__main__':
    try:
        _exit_code = main(sys.argv[1])
    except BaseException:
        # BaseException: a generated sys.exit()/SystemExit must produce a
        # traceback for the repair loop, not a silent exit code.
        traceback.print_exc()
        _exit_code = 1
    if _exit_code:
        sys.stderr.write('Failed while %s.\n' % _reached[0])
    sys.exit(_exit_code)
