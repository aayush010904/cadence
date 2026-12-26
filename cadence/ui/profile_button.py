"""Top-right Profile button and native Account Hub popover."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Callable

import gi

gi.require_version("Adw", "1")
gi.require_version("Gtk", "4.0")
gi.require_version("Pango", "1.0")
from gi.repository import Adw, Gtk, Pango

from cadence.core.models import AccountInfo
from cadence.core.workers import WorkerPool
from cadence.core.ytm_client import YTMClient
from cadence.ui.artwork import ArtworkCache

logger = logging.getLogger("cadence.ui.profile_button")


class ProfileMenuButton(Gtk.MenuButton):
    """Adaptive header-bar Profile button (Avatar when signed in, Sign In pill when signed out)."""

    def __init__(
        self,
        *,
        ytm_client: YTMClient,
        artwork_cache: ArtworkCache,
        worker_pool: WorkerPool,
        on_navigate: Callable[[str], None],
        on_open_signin: Callable[[], None],
        on_open_preferences: Callable[[], None],
        on_open_shortcuts: Callable[[], None],
        on_open_about: Callable[[], None],
        on_sign_out: Callable[[], None],
    ) -> None:
        super().__init__()
        self._ytm_client = ytm_client
        self._artwork_cache = artwork_cache
        self._worker_pool = worker_pool
        self._on_navigate = on_navigate
        self._on_open_signin = on_open_signin
        self._on_open_preferences = on_open_preferences
        self._on_open_shortcuts = on_open_shortcuts
        self._on_open_about = on_open_about
        self._on_sign_out = on_sign_out

        self._account: AccountInfo | None = None
        self._fetch_gen = 0
        self._expected_avatar_url: str | None = None

        self._build_button_content()
        self._build_popover()
        self.refresh_account(self._ytm_client.is_authenticated)

    def _build_button_content(self) -> None:
        self._btn_stack = Gtk.Stack()
        self._btn_stack.set_vhomogeneous(False)
        self._btn_stack.set_hhomogeneous(False)

        # Signed-in: Circular Adw.Avatar
        self._header_avatar = Adw.Avatar.new(28, "YouTube Music", True)
        self._btn_stack.add_named(self._header_avatar, "avatar")

        # Signed-out: Approachable Sign In pill content
        signin_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        signin_icon = Gtk.Image.new_from_icon_name("avatar-default-symbolic")
        signin_lbl = Gtk.Label(label="Sign In")
        signin_lbl.add_css_class("heading")
        signin_box.append(signin_icon)
        signin_box.append(signin_lbl)
        self._btn_stack.add_named(signin_box, "signin")

        self.set_child(self._btn_stack)
        self.add_css_class("cadence-profile-btn")

    def _build_popover(self) -> None:
        self._popover = Gtk.Popover()
        self._popover.add_css_class("cadence-profile-popover")

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        root.set_size_request(264, -1)
        root.set_margin_top(12)
        root.set_margin_bottom(12)
        root.set_margin_start(12)
        root.set_margin_end(12)

        # 1. Account Header
        header_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        header_box.set_margin_bottom(4)

        self._pop_avatar = Adw.Avatar.new(44, "Guest", True)
        header_box.append(self._pop_avatar)

        header_text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        header_text.set_valign(Gtk.Align.CENTER)
        header_text.set_hexpand(True)

        self._pop_name_lbl = Gtk.Label(label="Not Signed In")
        self._pop_name_lbl.set_xalign(0.0)
        self._pop_name_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self._pop_name_lbl.add_css_class("heading")
        header_text.append(self._pop_name_lbl)

        self._pop_sub_lbl = Gtk.Label(label="Sign in to sync your library")
        self._pop_sub_lbl.set_xalign(0.0)
        self._pop_sub_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        self._pop_sub_lbl.add_css_class("caption")
        self._pop_sub_lbl.add_css_class("dimmed")
        header_text.append(self._pop_sub_lbl)

        status_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        status_row.set_margin_top(2)
        self._status_dot = Gtk.Box()
        self._status_dot.set_size_request(8, 8)
        self._status_dot.set_valign(Gtk.Align.CENTER)
        self._status_dot.add_css_class("cadence-status-dot")
        status_row.append(self._status_dot)

        self._status_lbl = Gtk.Label(label="Guest mode")
        self._status_lbl.set_xalign(0.0)
        self._status_lbl.add_css_class("caption")
        self._status_lbl.add_css_class("dimmed")
        status_row.append(self._status_lbl)
        header_text.append(status_row)

        header_box.append(header_text)
        root.append(header_box)

        # Primary Sign-In CTA when signed out
        self._signin_cta = Gtk.Button(label="Sign In to YouTube Music")
        self._signin_cta.add_css_class("suggested-action")
        self._signin_cta.add_css_class("pill")
        self._signin_cta.connect(
            "clicked", lambda _b: (self._popover.popdown(), self._on_open_signin())
        )
        root.append(self._signin_cta)

        # 2. Library Shortcuts (only when signed in)
        self._library_section = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self._library_section.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))

        for section_key, label, icon_name in (
            ("liked", "Liked Songs", "emblem-favorite-symbolic"),
            ("playlists", "Playlists", "view-list-symbolic"),
            ("history", "Listening History", "document-open-recent-symbolic"),
        ):
            self._library_section.append(
                self._make_menu_item(
                    label,
                    icon_name,
                    lambda k=section_key: self._on_navigate(k),
                )
            )
        root.append(self._library_section)

        # 3. App Controls
        root.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
        app_section = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        app_section.append(
            self._make_menu_item(
                "Preferences",
                "preferences-system-symbolic",
                self._on_open_preferences,
            )
        )
        app_section.append(
            self._make_menu_item(
                "Keyboard Shortcuts",
                "preferences-desktop-keyboard-shortcuts-symbolic",
                self._on_open_shortcuts,
            )
        )
        app_section.append(
            self._make_menu_item(
                "About Cadence",
                "help-about-symbolic",
                self._on_open_about,
            )
        )
        root.append(app_section)

        # 4. Account Actions (only when signed in)
        self._account_actions = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self._account_actions.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
        self._account_actions.append(
            self._make_menu_item(
                "Switch Account…",
                "system-switch-user-symbolic",
                self._on_open_signin,
            )
        )
        sign_out_btn = self._make_menu_item(
            "Sign Out…",
            "application-exit-symbolic",
            self._confirm_sign_out,
        )
        sign_out_btn.add_css_class("error")
        self._account_actions.append(sign_out_btn)
        root.append(self._account_actions)

        self._popover.set_child(root)
        self.set_popover(self._popover)

    def _make_menu_item(
        self,
        label: str,
        icon_name: str,
        callback: Callable[[], None],
    ) -> Gtk.Button:
        btn = Gtk.Button()
        btn.add_css_class("flat")
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        box.set_margin_top(4)
        box.set_margin_bottom(4)
        box.set_margin_start(4)
        box.set_margin_end(4)

        img = Gtk.Image.new_from_icon_name(icon_name)
        box.append(img)

        lbl = Gtk.Label(label=label)
        lbl.set_xalign(0.0)
        lbl.set_hexpand(True)
        box.append(lbl)

        btn.set_child(box)
        btn.connect("clicked", lambda _b: (self._popover.popdown(), callback()))
        return btn

    def refresh_account(self, is_authenticated: bool) -> None:
        """Update button appearance and fetch YouTube Music profile info when signed in."""
        self._fetch_gen += 1
        gen = self._fetch_gen

        if not is_authenticated:
            self._account = None
            self._expected_avatar_url = None
            self._apply_signed_out_ui()
            return

        self._apply_signed_in_ui(self._account)

        def _on_loaded(info: AccountInfo | None) -> None:
            if gen != self._fetch_gen:
                return
            self._account = info
            self._apply_signed_in_ui(info)

        def _on_error(exc: Exception) -> None:
            if gen != self._fetch_gen:
                return
            logger.debug("Could not fetch account info: %s", exc)

        self._worker_pool.submit(
            self._ytm_client.get_account_info,
            on_success=_on_loaded,
            on_error=_on_error,
        )

    def _apply_signed_out_ui(self) -> None:
        self._btn_stack.set_visible_child_name("signin")
        self.remove_css_class("circular")
        self.add_css_class("pill")
        self.remove_css_class("flat")
        self.set_tooltip_text("Sign in to YouTube Music")

        self._header_avatar.set_custom_image(None)
        self._pop_avatar.set_custom_image(None)
        self._pop_avatar.set_text("Guest")
        self._pop_avatar.set_show_initials(False)
        self._pop_avatar.set_icon_name("avatar-default-symbolic")

        self._pop_name_lbl.set_text("Not Signed In")
        self._pop_sub_lbl.set_text("Connect your account to sync library")
        self._status_dot.remove_css_class("connected")
        self._status_lbl.set_text("Guest mode")

        self._signin_cta.set_visible(True)
        self._library_section.set_visible(False)
        self._account_actions.set_visible(False)

    def _apply_signed_in_ui(self, info: AccountInfo | None) -> None:
        self._btn_stack.set_visible_child_name("avatar")
        self.remove_css_class("pill")
        self.add_css_class("flat")
        self.add_css_class("circular")

        display_name = info.account_name if info and info.account_name else "YouTube Music"
        handle = info.channel_handle if info and info.channel_handle else "Connected account"
        self.set_tooltip_text(f"Account ({display_name})")

        self._header_avatar.set_text(display_name)
        self._header_avatar.set_show_initials(True)
        self._pop_avatar.set_icon_name("")
        self._pop_avatar.set_text(display_name)
        self._pop_avatar.set_show_initials(True)

        self._pop_name_lbl.set_text(display_name)
        self._pop_sub_lbl.set_text(handle)
        self._status_dot.add_css_class("connected")
        self._status_lbl.set_text("Connected")

        self._signin_cta.set_visible(False)
        self._library_section.set_visible(True)
        self._account_actions.set_visible(True)

        avatar_url = info.avatar_url if info else None
        self._expected_avatar_url = avatar_url
        if not avatar_url:
            self._header_avatar.set_custom_image(None)
            self._pop_avatar.set_custom_image(None)
            return

        cached = self._artwork_cache.get_cached_path(avatar_url)
        if cached is not None:
            self._set_avatar_from_path(cached)
            return

        self._artwork_cache.fetch(
            avatar_url,
            lambda path, url=avatar_url: self._set_avatar_from_path(path)
            if self._expected_avatar_url == url
            else None,
        )

    def _set_avatar_from_path(self, path: Path) -> None:
        expected_url = self._expected_avatar_url

        def _apply(paintable: object) -> None:
            if expected_url != self._expected_avatar_url or paintable is None:
                return
            self._header_avatar.set_custom_image(paintable)  # type: ignore[arg-type]
            self._pop_avatar.set_custom_image(paintable)  # type: ignore[arg-type]

        self._artwork_cache.load_crisp_paintable_async(path, 44, _apply, scale_factor=2)

    def _confirm_sign_out(self) -> None:
        alert = Adw.AlertDialog()
        alert.set_heading("Sign out of YouTube Music?")
        alert.set_body(
            "You'll switch back to guest browsing. Your downloaded songs will stay on this computer."
        )
        alert.add_response("cancel", "Cancel")
        alert.add_response("signout", "Sign Out")
        alert.set_response_appearance("signout", Adw.ResponseAppearance.DESTRUCTIVE)
        alert.set_default_response("cancel")
        alert.set_close_response("cancel")

        def _on_response(_dlg: Adw.AlertDialog, response: str) -> None:
            if response == "signout":
                self._on_sign_out()

        alert.connect("response", _on_response)
        root = self.get_root()
        alert.present(root if isinstance(root, Gtk.Widget) else self)
