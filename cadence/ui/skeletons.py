"""Reusable smooth animated skeleton placeholders for cards, shelves, lists, and detail pages."""

from __future__ import annotations

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk


def _skeleton_block(width: int, height: int, *extra_classes: str) -> Gtk.Box:
    box = Gtk.Box()
    box.set_size_request(width, height)
    box.set_halign(Gtk.Align.START if width > 0 else Gtk.Align.FILL)
    box.set_valign(Gtk.Align.CENTER)
    box.add_css_class("skeleton-box")
    for cls in extra_classes:
        box.add_css_class(cls)
    return box


def make_card_skeleton(art_size: int = 152, *, circular: bool = False) -> Gtk.Box:
    """Create a single animated card skeleton (artwork + title + subtitle lines)."""
    card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    card.add_css_class("cadence-skeleton-card")
    card.set_halign(Gtk.Align.START)
    card.set_valign(Gtk.Align.START)
    card.set_hexpand(False)
    card.set_size_request(art_size + 12, -1)

    art = _skeleton_block(
        art_size,
        art_size,
        *(("skeleton-circle",) if circular else ()),
    )
    art.set_halign(Gtk.Align.CENTER)
    card.append(art)

    title_w = max(72, int(art_size * 0.78))
    sub_w = max(52, int(art_size * 0.52))
    title_line = _skeleton_block(title_w, 13, "skeleton-line")
    sub_line = _skeleton_block(sub_w, 10, "skeleton-line")
    if circular:
        title_line.set_halign(Gtk.Align.CENTER)
        sub_line.set_halign(Gtk.Align.CENTER)
    card.append(title_line)
    card.append(sub_line)
    return card


def make_shelf_skeleton(
    *,
    shelves: int = 2,
    cards_per_shelf: int = 6,
    art_size: int = 152,
) -> list[Gtk.Widget]:
    """Create animated horizontal shelf skeletons for Home / Explore feeds."""
    widgets: list[Gtk.Widget] = []
    for _ in range(shelves):
        section = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        section.append(_skeleton_block(180, 20, "skeleton-line"))

        h_scroll = Gtk.ScrolledWindow()
        h_scroll.set_policy(Gtk.PolicyType.EXTERNAL, Gtk.PolicyType.NEVER)
        h_scroll.set_propagate_natural_width(False)
        h_scroll.set_propagate_natural_height(True)
        h_scroll.set_hexpand(True)

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        for _card in range(cards_per_shelf):
            row.append(make_card_skeleton(art_size))
        h_scroll.set_child(row)
        section.append(h_scroll)
        widgets.append(section)
    return widgets


def make_card_grid_skeleton(
    *,
    count: int = 10,
    art_size: int = 152,
    circular: bool = False,
) -> Gtk.FlowBox:
    """Create a responsive FlowBox of animated card skeletons."""
    flow = Gtk.FlowBox()
    flow.add_css_class("cadence-card-grid")
    flow.set_selection_mode(Gtk.SelectionMode.NONE)
    flow.set_activate_on_single_click(False)
    flow.set_homogeneous(True)
    flow.set_column_spacing(10)
    flow.set_row_spacing(14)
    flow.set_min_children_per_line(2)
    flow.set_max_children_per_line(8)
    flow.set_valign(Gtk.Align.START)

    for _ in range(count):
        child = Gtk.FlowBoxChild()
        child.set_focusable(False)
        child.set_halign(Gtk.Align.START)
        child.set_valign(Gtk.Align.START)
        child.set_hexpand(False)
        child.set_child(make_card_skeleton(art_size, circular=circular))
        flow.append(child)
    return flow


def make_track_list_skeleton(*, rows: int = 8) -> Gtk.Box:
    """Create animated track row skeletons for Liked Songs, History, Search, and Detail."""
    container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
    for idx in range(rows):
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        row.set_margin_top(4)
        row.set_margin_bottom(4)
        row.set_margin_start(8)
        row.set_margin_end(8)

        row.append(_skeleton_block(42, 42))

        text_col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        text_col.set_hexpand(True)
        text_col.set_valign(Gtk.Align.CENTER)
        title_w = 180 + (idx % 3) * 45
        sub_w = 120 + (idx % 2) * 35
        text_col.append(_skeleton_block(title_w, 13, "skeleton-line"))
        text_col.append(_skeleton_block(sub_w, 10, "skeleton-line"))
        row.append(text_col)

        row.append(_skeleton_block(36, 12, "skeleton-line"))
        container.append(row)
    return container


def make_detail_skeleton() -> Gtk.Box:
    """Create an animated hero + tracklist skeleton for Album, Artist, and Playlist views."""
    root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=22)

    hero = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=20)
    hero.set_margin_top(8)
    hero.append(_skeleton_block(176, 176))

    meta = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
    meta.set_valign(Gtk.Align.CENTER)
    meta.set_hexpand(True)
    meta.append(_skeleton_block(240, 24, "skeleton-line"))
    meta.append(_skeleton_block(160, 14, "skeleton-line"))

    pills = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
    pills.set_margin_top(6)
    pills.append(_skeleton_block(104, 34, "skeleton-pill"))
    pills.append(_skeleton_block(92, 34, "skeleton-pill"))
    meta.append(pills)

    hero.append(meta)
    root.append(hero)
    root.append(make_track_list_skeleton(rows=6))
    return root
