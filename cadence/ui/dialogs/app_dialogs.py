"""Native Libadwaita About and Keyboard Shortcuts dialogs."""

from __future__ import annotations

import gi

gi.require_version("Adw", "1")
gi.require_version("Gtk", "4.0")
from gi.repository import Adw, Gtk


def show_about_dialog(parent: Gtk.Widget | None = None) -> Adw.AboutDialog:
    """Present the native Adw.AboutDialog for Cadence."""
    dlg = Adw.AboutDialog()
    dlg.set_application_name("Cadence")
    dlg.set_application_icon("io.github.cadence_music.Cadence")
    dlg.set_version("0.1.0")
    dlg.set_developer_name("Aayush Chauhan")
    dlg.set_developers(["Aayush Chauhan"])
    dlg.set_copyright("© 2026 Aayush Chauhan")
    dlg.set_website("https://github.com/aayush010904/cadence")
    dlg.set_issue_url("https://github.com/aayush010904/cadence/issues")
    dlg.set_license_type(Gtk.License.GPL_3_0)
    dlg.set_comments("A native GNOME desktop client for YouTube Music.")
    dlg.present(parent)
    return dlg


def show_shortcuts_dialog(parent: Gtk.Widget | None = None) -> Adw.ShortcutsDialog:
    """Present the native Adw.ShortcutsDialog for Cadence."""
    dlg = Adw.ShortcutsDialog()

    nav_section = Adw.ShortcutsSection.new("Navigation")
    nav_section.add(Adw.ShortcutsItem.new("Search Music", "<Primary>k <Primary>f"))
    nav_section.add(Adw.ShortcutsItem.new("Go Back", "<Alt>Left"))
    nav_section.add(Adw.ShortcutsItem.new("Go Forward", "<Alt>Right"))
    nav_section.add(Adw.ShortcutsItem.new("Toggle Sidebar", "F9"))
    nav_section.add(Adw.ShortcutsItem.new("Toggle Fullscreen", "F11"))
    nav_section.add(Adw.ShortcutsItem.new("Close Now Playing", "Escape"))
    dlg.add(nav_section)

    playback_section = Adw.ShortcutsSection.new("Playback")
    playback_section.add(Adw.ShortcutsItem.new("Play / Pause", "space"))
    playback_section.add(Adw.ShortcutsItem.new("Expand Now Playing", "<Primary>n"))
    dlg.add(playback_section)

    app_section = Adw.ShortcutsSection.new("Application")
    app_section.add(Adw.ShortcutsItem.new("Zoom In", "<Primary>plus <Primary>equal"))
    app_section.add(Adw.ShortcutsItem.new("Zoom Out", "<Primary>minus"))
    app_section.add(Adw.ShortcutsItem.new("Reset Zoom (100%)", "<Primary>0"))
    app_section.add(Adw.ShortcutsItem.new("Preferences", "<Primary>comma"))
    app_section.add(Adw.ShortcutsItem.new("Keyboard Shortcuts", "<Primary>question"))
    app_section.add(Adw.ShortcutsItem.new("Quit", "<Primary>q"))
    dlg.add(app_section)

    dlg.present(parent)
    return dlg
