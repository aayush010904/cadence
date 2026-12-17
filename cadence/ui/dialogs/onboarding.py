"""Onboarding and frictionless default-browser YouTube Music sign-in dialog."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Callable

import gi

gi.require_version("Adw", "1")
gi.require_version("Gio", "2.0")
gi.require_version("Gtk", "4.0")
from gi.repository import Adw, Gio, Gtk

from cadence.core.auth import (
    AuthCredentials,
    BrowserProfile,
    auto_import_default_browser,
    detect_browsers,
    import_from_chromium,
    import_from_firefox,
    import_from_netscape_file,
    parse_raw_headers,
)
from cadence.core.workers import WorkerPool
from cadence.ui.errors import friendly_error_message

logger = logging.getLogger("cadence.ui.onboarding")

_YTM_SIGNIN_URL = "https://music.youtube.com"


class OnboardingDialog(Adw.Dialog):
    """First-run and account-reconnection dialog with frictionless default-browser sign-in."""

    def __init__(
        self,
        *,
        worker_pool: WorkerPool,
        on_authenticated: Callable[[AuthCredentials], None],
        on_browse_guest: Callable[[], None] | None = None,
    ) -> None:
        super().__init__()
        self.set_title("Sign in to YouTube Music")
        self.set_content_width(500)
        self.set_content_height(600)

        self._worker_pool = worker_pool
        self._on_authenticated = on_authenticated
        self._on_browse_guest = on_browse_guest
        self._busy = False

        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()
        header.set_title_widget(Adw.WindowTitle.new("Sign in to YouTube Music", ""))
        toolbar.add_top_bar(header)

        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_vexpand(True)

        clamp = Adw.Clamp()
        clamp.set_maximum_size(520)
        clamp.set_margin_top(16)
        clamp.set_margin_bottom(24)
        clamp.set_margin_start(18)
        clamp.set_margin_end(18)

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)

        # Hero
        hero = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        hero.set_halign(Gtk.Align.CENTER)
        icon = Gtk.Image.new_from_icon_name("io.github.cadence_music.Cadence")
        icon.set_pixel_size(64)
        hero.append(icon)

        title_lbl = Gtk.Label(label="Sign in to Cadence")
        title_lbl.add_css_class("title-2")
        hero.append(title_lbl)

        desc_lbl = Gtk.Label(
            label=(
                "1. Open YouTube Music in your browser and sign in.\n"
                "2. Come back here and click Connect Account.\n\n"
                "Your login stays private and local on your computer."
            )
        )
        desc_lbl.set_wrap(True)
        desc_lbl.set_justify(Gtk.Justification.CENTER)
        desc_lbl.add_css_class("dimmed")
        hero.append(desc_lbl)
        body.append(hero)

        # Primary Frictionless Sign-In Actions
        cta_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        cta_box.set_halign(Gtk.Align.FILL)

        self._signin_btn = Gtk.Button(label="1. Open YouTube Music in Browser")
        self._signin_btn.add_css_class("suggested-action")
        self._signin_btn.add_css_class("pill")
        self._signin_btn.set_tooltip_text("Opens music.youtube.com in your web browser")
        self._signin_btn.connect("clicked", self._on_open_default_browser)
        cta_box.append(self._signin_btn)

        self._connect_btn = Gtk.Button(label="2. I'm Signed In — Connect Account")
        self._connect_btn.add_css_class("pill")
        self._connect_btn.set_tooltip_text(
            "Connects your YouTube Music session from your browser"
        )
        self._connect_btn.connect("clicked", self._on_auto_connect_clicked)
        cta_box.append(self._connect_btn)

        body.append(cta_box)

        # Status / error feedback box
        self._status_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._status_box.set_visible(False)
        self._status_box.add_css_class("card")
        self._spinner = Gtk.Spinner()
        self._spinner.set_margin_start(12)
        self._status_label = Gtk.Label()
        self._status_label.set_wrap(True)
        self._status_label.set_xalign(0.0)
        self._status_label.set_hexpand(True)
        self._status_label.set_margin_top(10)
        self._status_label.set_margin_bottom(10)
        self._status_label.set_margin_start(12)
        self._status_label.set_margin_end(12)
        self._status_box.append(self._spinner)
        self._status_box.append(self._status_label)
        body.append(self._status_box)

        # Advanced Sign-In (tucked cleanly behind a single expander)
        adv_group = Adw.PreferencesGroup()

        adv_expander = Adw.ExpanderRow()
        adv_expander.set_title("Advanced Sign-In")
        adv_expander.set_subtitle("Use a different browser profile or manual sign-in")

        self._browsers_expander = Adw.ExpanderRow()
        self._browsers_expander.set_title("Choose a Specific Browser Profile")
        self._browsers_expander.set_subtitle("If you use more than one browser or profile")
        self._browser_rows: list[Gtk.Widget] = []
        loading_row = Adw.ActionRow()
        loading_row.set_title("Scanning installed browsers…")
        self._browser_rows.append(loading_row)
        self._browsers_expander.add_row(loading_row)
        adv_expander.add_row(self._browsers_expander)

        paste_expander = Adw.ExpanderRow()
        paste_expander.set_title("Manual Header Sign-In")
        paste_expander.set_subtitle("For sandboxed or unsupported browsers")

        paste_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        paste_box.set_margin_top(8)
        paste_box.set_margin_bottom(12)
        paste_box.set_margin_start(12)
        paste_box.set_margin_end(12)

        guide_lbl = Gtk.Label(
            label=(
                "1. Open music.youtube.com in your browser and sign in.\n"
                "2. Open Developer Tools (F12) → Network tab, then click any request to music.youtube.com.\n"
                "3. Copy the Request Headers (or Cookie header) and paste below."
            )
        )
        guide_lbl.set_wrap(True)
        guide_lbl.set_xalign(0.0)
        guide_lbl.add_css_class("caption")
        guide_lbl.add_css_class("dimmed")
        paste_box.append(guide_lbl)

        text_frame = Gtk.Frame()
        text_scroll = Gtk.ScrolledWindow()
        text_scroll.set_min_content_height(90)
        text_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)

        self._headers_view = Gtk.TextView()
        self._headers_view.set_wrap_mode(Gtk.WrapMode.CHAR)
        self._headers_view.add_css_class("monospace")
        self._headers_view.set_top_margin(8)
        self._headers_view.set_bottom_margin(8)
        self._headers_view.set_left_margin(8)
        self._headers_view.set_right_margin(8)
        text_scroll.set_child(self._headers_view)
        text_frame.set_child(text_scroll)
        paste_box.append(text_frame)

        paste_btn = Gtk.Button(label="Connect Using Headers")
        paste_btn.add_css_class("suggested-action")
        paste_btn.set_halign(Gtk.Align.END)
        paste_btn.connect("clicked", self._on_import_pasted_clicked)
        paste_box.append(paste_btn)

        paste_expander.add_row(paste_box)
        adv_expander.add_row(paste_expander)

        file_row = Adw.ActionRow()
        file_row.set_title("Import Session File (cookies.txt)")
        file_row.set_subtitle("Select an exported Netscape cookies.txt file")
        file_btn = Gtk.Button(label="Choose File…")
        file_btn.set_valign(Gtk.Align.CENTER)
        file_btn.connect("clicked", self._on_choose_file_clicked)
        file_row.add_suffix(file_btn)
        file_row.set_activatable_widget(file_btn)
        adv_expander.add_row(file_row)

        adv_group.add(adv_expander)
        body.append(adv_group)

        # Guest browse button
        guest_btn = Gtk.Button(label="Browse Without Signing In")
        guest_btn.add_css_class("flat")
        guest_btn.set_halign(Gtk.Align.CENTER)
        guest_btn.connect("clicked", self._on_guest_clicked)
        body.append(guest_btn)

        clamp.set_child(body)
        scroll.set_child(clamp)
        toolbar.set_content(scroll)
        self.set_child(toolbar)

        self._scan_browsers()

    def _on_open_default_browser(self, _btn: Gtk.Button) -> None:
        root = self.get_root()
        parent = root if isinstance(root, Gtk.Window) else None
        try:
            launcher = Gtk.UriLauncher.new(_YTM_SIGNIN_URL)
            launcher.launch(parent, None, None)
        except Exception:
            try:
                Gio.AppInfo.launch_default_for_uri(_YTM_SIGNIN_URL, None)
            except Exception as exc:
                self._set_status(
                    f"Could not open browser automatically ({exc}). Open {_YTM_SIGNIN_URL} manually.",
                    error=True,
                )
                return

        self._set_status(
            "Opened YouTube Music in your default browser. Sign in there, then click "
            "\"I'm Signed In — Connect Account\" above.",
            loading=False,
            error=False,
        )
        self._connect_btn.add_css_class("suggested-action")
        self._signin_btn.remove_css_class("suggested-action")

    def _on_auto_connect_clicked(self, _btn: Gtk.Button) -> None:
        if self._busy:
            return
        self._busy = True
        self._set_status("Connecting from your default browser…", loading=True)

        def _on_success(result: tuple[AuthCredentials, str]) -> None:
            creds, browser_name = result
            self._busy = False
            self._set_status(None)
            logger.info("Connected YouTube Music account via %s", browser_name)
            self._on_authenticated(creds)
            self.close()

        def _on_error(exc: Exception) -> None:
            self._busy = False
            logger.warning("Auto-connect failed: %s", exc)
            self._set_status(
                friendly_error_message(exc, context="auth"),
                loading=False,
                error=True,
            )

        self._worker_pool.submit(
            auto_import_default_browser,
            on_success=_on_success,
            on_error=_on_error,
        )

    def _set_status(self, message: str | None, *, loading: bool = False, error: bool = False) -> None:
        if not message:
            self._status_box.set_visible(False)
            self._spinner.stop()
            return
        self._status_box.set_visible(True)
        self._status_label.set_text(message)
        if loading:
            self._spinner.set_visible(True)
            self._spinner.start()
        else:
            self._spinner.stop()
            self._spinner.set_visible(False)
        if error:
            self._status_label.add_css_class("error")
        else:
            self._status_label.remove_css_class("error")

    def _scan_browsers(self) -> None:
        self._worker_pool.submit(
            detect_browsers,
            on_success=self._populate_browser_rows,
            on_error=lambda _exc: self._populate_browser_rows([]),
        )

    def _populate_browser_rows(self, profiles: list[BrowserProfile]) -> None:
        for row in self._browser_rows:
            self._browsers_expander.remove(row)
        self._browser_rows.clear()

        if not profiles:
            empty_row = Adw.ActionRow()
            empty_row.set_title("No local browser profiles detected")
            empty_row.set_subtitle("Use Paste Request Headers or Import cookies.txt below.")
            self._browsers_expander.add_row(empty_row)
            self._browser_rows.append(empty_row)
            return

        for profile in profiles:
            row = Adw.ActionRow()
            title = f"{profile.name} (Default)" if profile.is_default else profile.name
            row.set_title(title)
            subtitle = (
                f"Flatpak profile • {profile.profile_dir.name}"
                if profile.is_flatpak
                else str(profile.profile_dir)
            )
            row.set_subtitle(subtitle)
            btn = Gtk.Button(label="Import")
            btn.set_valign(Gtk.Align.CENTER)
            btn.connect("clicked", self._on_import_profile_clicked, profile)
            row.add_suffix(btn)
            row.set_activatable_widget(btn)
            self._browsers_expander.add_row(row)
            self._browser_rows.append(row)

    def _run_import(self, label: str, fn: Callable[[], AuthCredentials]) -> None:
        if self._busy:
            return
        self._busy = True
        self._set_status(f"Importing credentials from {label}…", loading=True)

        def _on_success(creds: AuthCredentials) -> None:
            self._busy = False
            self._set_status(None)
            self._on_authenticated(creds)
            self.close()

        def _on_error(exc: Exception) -> None:
            self._busy = False
            logger.warning("Credential import failed (%s): %s", label, exc)
            self._set_status(
                friendly_error_message(exc, context="auth"),
                loading=False,
                error=True,
            )

        self._worker_pool.submit(fn, on_success=_on_success, on_error=_on_error)

    def _on_import_profile_clicked(self, _btn: Gtk.Button, profile: BrowserProfile) -> None:
        if profile.browser_type == "firefox":
            self._run_import(profile.name, lambda p=profile.profile_dir: import_from_firefox(p))
        else:
            self._run_import(profile.name, lambda p=profile.profile_dir: import_from_chromium(p))

    def _on_import_pasted_clicked(self, _btn: Gtk.Button) -> None:
        buf = self._headers_view.get_buffer()
        start, end = buf.get_bounds()
        raw_text = buf.get_text(start, end, False)
        self._run_import("pasted headers", lambda txt=raw_text: parse_raw_headers(txt))

    def _on_choose_file_clicked(self, _btn: Gtk.Button) -> None:
        dialog = Gtk.FileDialog()
        dialog.set_title("Select cookies.txt")

        txt_filter = Gtk.FileFilter()
        txt_filter.set_name("Cookie files (*.txt)")
        txt_filter.add_pattern("*.txt")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(txt_filter)
        dialog.set_filters(filters)

        root = self.get_root()
        parent = root if isinstance(root, Gtk.Window) else None
        dialog.open(parent, None, self._on_file_selected)

    def _on_file_selected(self, dialog: Gtk.FileDialog, result: Gio.AsyncResult) -> None:
        try:
            gfile = dialog.open_finish(result)
        except Exception:
            return
        if gfile is None:
            return
        raw_path = gfile.get_path()
        if not raw_path:
            self._set_status("Selected file is not accessible on local filesystem.", error=True)
            return
        self._run_import("cookies.txt", lambda p=Path(raw_path): import_from_netscape_file(p))

    def _on_guest_clicked(self, _btn: Gtk.Button) -> None:
        if self._on_browse_guest is not None:
            self._on_browse_guest()
        self.close()
