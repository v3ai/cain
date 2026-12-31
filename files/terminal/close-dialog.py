#!/usr/bin/python3
"""Make kitty ask before closing the way GNOME Terminal does.

One file, used two ways:
  * kitty loads it ("watcher close-dialog.py" in kitty.conf) and it replaces kitty's
    text prompt for closing a pane, tab or window.
  * kitty then runs it as a program to show the GTK dialog, because kitty's own Python
    has no GTK. It exits with CLOSE or CANCEL; anything else means the dialog failed
    and kitty falls back to its own prompt.

Like GNOME Terminal, it only asks if something other than the shell is running.
"""
import sys

CLOSE, CANCEL = 10, 11

# GNOME Terminal's wording. It has no panes, so "tab" (a tab with several panes) is ours.
TEXT = {
    'terminal': ('Close this terminal?',
                 'There is still a process running in this terminal. '
                 'Closing the terminal will kill it.',
                 'C_lose Terminal'),
    'tab': ('Close this tab?',
            'There are still processes running in some terminals in this tab. '
            'Closing the tab will kill all of them.',
            'C_lose Tab'),
    'window': ('Close this window?',
               'There are still processes running in some terminals in this window. '
               'Closing the window will kill all of them.',
               'C_lose Window'),
}


# ------------------------------------------------------------------ the dialog (own process)

def show_dialog(kind, parent_xid):
    import os
    import gi
    gi.require_version('Gtk', '3.0')
    gi.require_version('Gdk', '3.0')
    from gi.repository import Gdk, GLib, Gtk

    GLib.set_prgname('kitty')
    Gdk.set_program_class('kitty')
    if not Gtk.init_check()[0]:
        return 1
    # GNOME Terminal asks for the dark theme, which also makes the title bar dark
    Gtk.Settings.get_default().set_property('gtk-application-prefer-dark-theme', True)
    title, details, button = TEXT[kind]
    dialog = Gtk.MessageDialog(modal=True, message_type=Gtk.MessageType.WARNING,
                               buttons=Gtk.ButtonsType.CANCEL, text=title)
    dialog.format_secondary_text(details)
    dialog.set_title('')
    close = dialog.add_button(button, Gtk.ResponseType.ACCEPT)
    close.get_style_context().add_class('destructive-action')
    dialog.set_default_response(Gtk.ResponseType.ACCEPT)

    # attach it to the kitty window (X11 only)
    if parent_xid:
        try:
            gi.require_version('GdkX11', '3.0')
            from gi.repository import GdkX11
            parent = GdkX11.X11Window.foreign_new_for_display(
                Gdk.Display.get_default(), parent_xid)
            dialog.realize()
            dialog.get_window().set_transient_for(parent)
        except Exception as err:
            print('close-dialog: not attached to the kitty window:', err, file=sys.stderr)

    # kitty writes a byte to bring the dialog to the front, and closes the pipe when the
    # window is gone
    def from_kitty(fd, condition):
        if os.read(fd, 64):
            dialog.present()
            return True
        dialog.response(Gtk.ResponseType.CANCEL)
        return False
    GLib.unix_fd_add_full(GLib.PRIORITY_DEFAULT, 0,
                          GLib.IOCondition.IN | GLib.IOCondition.HUP, from_kitty)

    return CLOSE if dialog.run() == Gtk.ResponseType.ACCEPT else CANCEL


# ------------------------------------------------------------------ the hooks (inside kitty)

def install_hooks():
    import os
    import subprocess
    from kitty.boss import Boss
    from kitty.fast_data_types import NO_CLOSE_REQUESTED, add_timer, get_options, monitor_pid
    from kitty.utils import log_error, platform_window_id

    if hasattr(Boss, 'close_dialogs'):
        return
    Boss.close_dialogs = {}  # pid -> (process, OS window id, answer, fallback)

    kitty_confirm_os_window_close = Boss.confirm_os_window_close
    kitty_confirm_tab_close = Boss.confirm_tab_close
    kitty_close_window_with_confirmation = Boss.close_window_with_confirmation
    kitty_on_monitored_pid_death = Boss.on_monitored_pid_death
    kitty_on_os_window_closed = Boss.on_os_window_closed

    def is_busy(window):
        """GNOME Terminal's test: is something other than the shell in the foreground?"""
        try:
            foreground = os.tcgetpgrp(window.child.child_fd)
        except Exception:
            return False
        return foreground > 0 and foreground != window.child.pid

    def must_ask(windows):
        return get_options().confirm_os_window_close != 0 and any(map(is_busy, windows))

    def already_asking(boss, os_window_id):
        """One dialog per OS window: if there is one already, bring it to the front."""
        for process, os_window_id_, *_ in boss.close_dialogs.values():
            if os_window_id_ == os_window_id:
                try:
                    process.stdin.write(b'\n')
                except (OSError, ValueError):
                    pass
                return True
        return False

    def ask(boss, kind, os_window_id, answer, fallback):
        if already_asking(boss, os_window_id):
            return
        try:
            process = subprocess.Popen(
                ['/usr/bin/python3', __file__, kind, str(platform_window_id(os_window_id) or 0)],
                stdin=subprocess.PIPE, bufsize=0)
        except Exception as err:
            log_error(f'close-dialog: {err}')
            fallback()
            return
        boss.close_dialogs[process.pid] = process, os_window_id, answer, fallback
        monitor_pid(process.pid)

    def on_monitored_pid_death(self, pid, exit_status):
        entry = self.close_dialogs.pop(pid, None)
        if entry is None:
            return kitty_on_monitored_pid_death(self, pid, exit_status)
        process, os_window_id, answer, fallback = entry
        process.stdin.close()
        try:
            code = os.waitstatus_to_exitcode(exit_status)
        except ValueError:
            code = -1
        process.returncode = code  # kitty already reaped it
        # kitty holds its lock on the list of children while it calls this, and closing or
        # opening a window needs that lock, so answer from a timer or kitty would freeze
        add_timer(lambda timer_id: finish(self, code, os_window_id, answer, fallback), 0, False)

    def finish(boss, code, os_window_id, answer, fallback):
        if os_window_id not in boss.os_window_map:
            return
        if code in (CLOSE, CANCEL):
            answer(code == CLOSE)
        else:
            log_error(f'close-dialog: the dialog failed (exit code {code}), using kitty\'s prompt')
            fallback()

    def on_os_window_closed(self, os_window_id, *args):
        for process, os_window_id_, *_ in self.close_dialogs.values():
            if os_window_id_ == os_window_id:
                process.stdin.close()
        return kitty_on_os_window_closed(self, os_window_id, *args)

    def confirm_os_window_close(self, os_window_id):
        tm = self.os_window_map.get(os_window_id)
        windows = [w for tab in tm for w in tab] if tm is not None else []
        if not must_ask(windows):
            self.mark_os_window_for_close(os_window_id)
            return
        if already_asking(self, os_window_id):
            # that dialog is about a pane or tab; forget this request so the next one counts
            self.mark_os_window_for_close(os_window_id, NO_CLOSE_REQUESTED)
            return
        ask(self, 'window' if len(windows) > 1 else 'terminal',
            os_window_id,
            lambda yes: self.handle_close_os_window_confirmation(yes, os_window_id),
            lambda: kitty_confirm_os_window_close(self, os_window_id))

    def confirm_tab_close(self, tab):
        windows = list(tab)
        if not must_ask(windows):
            self.close_tab_no_confirm(tab)
            return
        tm = tab.tab_manager_ref()
        if tm is not None and tab is not self.active_tab:
            tm.set_active_tab(tab)
        ask(self, 'tab' if len(windows) > 1 else 'terminal', tab.os_window_id,
            lambda yes: self.handle_close_tab_confirmation(yes, tab.id),
            lambda: kitty_confirm_tab_close(self, tab))

    def close_window_with_confirmation(self, ignore_shell=False):
        window = self.active_window
        if window is None:
            return
        if not must_ask([window]):
            self.mark_window_for_close(window)
            return
        ask(self, 'terminal', window.os_window_id,
            lambda yes: self.handle_close_window_confirmation(yes, window.id),
            lambda: kitty_close_window_with_confirmation(self, ignore_shell))

    # kitty finds key binding actions through these attributes
    for name in ('action_spec', '__doc__'):
        if hasattr(kitty_close_window_with_confirmation, name):
            setattr(close_window_with_confirmation, name,
                    getattr(kitty_close_window_with_confirmation, name))

    for hook in (on_monitored_pid_death, on_os_window_closed, confirm_os_window_close,
                 confirm_tab_close, close_window_with_confirmation):
        setattr(Boss, hook.__name__, hook)


if __name__ == '__main__':
    sys.exit(show_dialog(sys.argv[1], int(sys.argv[2])))
elif __name__ == '__kitty_watcher__':
    install_hooks()
