#!/usr/bin/env python3
"""Render a crisp 15s 1280x720 30fps Apple-style launch clip for Cadence."""

from __future__ import annotations

import math
import os
import struct
import subprocess
import wave
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

ROOT = Path("/home/thespian/Desktop/Gnome-music")
OUT_DIR = ROOT / "brag-output-2026-12-25"
WORK_DIR = OUT_DIR / "work"
FRAMES_DIR = WORK_DIR / "frames"

W, H = 1280, 720
FPS = 30
DURATION = 15.0
TOTAL_FRAMES = int(FPS * DURATION)  # 450 frames
SAMPLE_RATE = 44100

FONT_EXTRABOLD = "/usr/share/fonts/abattis-cantarell-fonts/Cantarell-ExtraBold.otf"
FONT_BOLD = "/usr/share/fonts/abattis-cantarell-fonts/Cantarell-Bold.otf"
FONT_REGULAR = "/usr/share/fonts/abattis-cantarell-fonts/Cantarell-Regular.otf"
FONT_MONO = "/usr/share/fonts/adwaita-mono-fonts/AdwaitaMono-Regular.ttf"

SVG_ICON = ROOT / "data/icons/hicolor/scalable/apps/io.github.cadence_music.Cadence.svg"
ICON_PNG = WORK_DIR / "cadence-icon-256.png"


def ease_out_cubic(t: float) -> float:
    t = max(0.0, min(1.0, t))
    return 1.0 - (1.0 - t) ** 3


def ease_in_out_cubic(t: float) -> float:
    t = max(0.0, min(1.0, t))
    if t < 0.5:
        return 4.0 * t * t * t
    return 1.0 - ((-2.0 * t + 2.0) ** 3) / 2.0


def lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def lerp_color(c1: tuple[int, int, int], c2: tuple[int, int, int], t: float) -> tuple[int, int, int]:
    t = max(0.0, min(1.0, t))
    return (
        int(round(lerp(c1[0], c2[0], t))),
        int(round(lerp(c1[1], c2[1], t))),
        int(round(lerp(c1[2], c2[2], t))),
    )


def round_mask(size: tuple[int, int], radius: int) -> Image.Image:
    mask = Image.new("L", size, 0)
    draw = ImageDraw.Draw(mask)
    draw.rounded_rectangle((0, 0, size[0] - 1, size[1] - 1), radius=radius, fill=255)
    return mask


def make_card(img: Image.Image, target_w: int, target_h: int, radius: int = 18, shadow_pad: int = 36, shadow_alpha: int = 150) -> Image.Image:
    resized = img.convert("RGBA").resize((target_w, target_h), Image.Resampling.LANCZOS)
    mask = round_mask((target_w, target_h), radius)
    rounded = Image.new("RGBA", (target_w, target_h), (0, 0, 0, 0))
    rounded.paste(resized, (0, 0), mask)

    canvas = Image.new("RGBA", (target_w + shadow_pad * 2, target_h + shadow_pad * 2), (0, 0, 0, 0))
    shadow = Image.new("RGBA", (target_w, target_h), (0, 0, 0, shadow_alpha))
    shadow_layer = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    shadow_layer.paste(shadow, (shadow_pad, shadow_pad + 12), mask)
    shadow_layer = shadow_layer.filter(ImageFilter.GaussianBlur(radius=22))
    canvas.alpha_composite(shadow_layer)
    canvas.alpha_composite(rounded, (shadow_pad, shadow_pad))
    return canvas


def draw_centered_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    y: int,
    font: ImageFont.FreeTypeFont,
    fill: tuple[int, int, int, int],
    cx: int = W // 2,
) -> int:
    bbox = draw.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    draw.text((cx - tw // 2, y), text, font=font, fill=fill)
    return th


def paste_centered(base: Image.Image, overlay: Image.Image, cx: int, cy: int, opacity: float = 1.0) -> None:
    if opacity <= 0.0:
        return
    src = overlay
    if opacity < 0.999:
        r, g, b, a = overlay.split()
        a = a.point(lambda px: int(px * opacity))
        src = Image.merge("RGBA", (r, g, b, a))
    x = int(round(cx - src.width / 2))
    y = int(round(cy - src.height / 2))
    base.alpha_composite(src, (x, y))


def generate_audio(path: Path) -> None:
    """Generate a warm, minimal 120 BPM ambient chord progression (15.0s stereo)."""
    total_samples = int(SAMPLE_RATE * DURATION)
    chords = [
        (0.0, 3.5, [174.61, 220.00, 261.63, 329.63]),   # Fmaj7
        (3.5, 7.0, [146.83, 174.61, 220.00, 261.63]),   # Dm7
        (7.0, 11.0, [110.00, 164.81, 196.00, 246.94]),  # Am7 (with gentle lift on wipe)
        (11.0, 15.0, [130.81, 196.00, 246.94, 329.63]), # Cmaj7
    ]
    cut_times = [2.5, 6.0, 7.25, 9.0, 11.5]

    left = [0.0] * total_samples
    right = [0.0] * total_samples

    two_pi = 2.0 * math.pi
    for i in range(total_samples):
        t = i / SAMPLE_RATE
        sample_l = 0.0
        sample_r = 0.0

        # Master fade in/out
        master = 1.0
        if t < 0.18:
            master = t / 0.18
        elif t > DURATION - 1.1:
            master = max(0.0, (DURATION - t) / 1.1)

        # Soft warm pad chords
        for start, end, freqs in chords:
            if start <= t <= end + 0.6:
                local = t - start
                dur = end - start
                env = min(1.0, local / 0.35)
                if t > end:
                    env *= max(0.0, 1.0 - (t - end) / 0.6)
                elif local > dur - 0.15:
                    env *= 1.0
                for idx, f in enumerate(freqs):
                    # Very subtle stereo detune
                    s_l = math.sin(two_pi * (f - 0.18) * t) + 0.18 * math.sin(two_pi * f * 2.0 * t)
                    s_r = math.sin(two_pi * (f + 0.18) * t) + 0.18 * math.sin(two_pi * f * 2.0 * t)
                    gain = 0.055 if idx > 0 else 0.085
                    pan = 0.8 + 0.2 * (idx % 2)
                    sample_l += s_l * gain * env * pan
                    sample_r += s_r * gain * env * (1.8 - pan)

        # Gentle 120 BPM pulse (soft low thump every 0.5s starting at 2.5s)
        if 2.5 <= t < 13.8:
            beat_pos = (t - 2.5) % 0.5
            if beat_pos < 0.18:
                f_kick = 55.0 + 70.0 * math.exp(-beat_pos * 28.0)
                k = math.sin(two_pi * f_kick * beat_pos) * math.exp(-beat_pos * 18.0) * 0.12
                sample_l += k
                sample_r += k

        # Soft harmonic chime ping on scene transitions (same key: C major / A minor)
        ping_freqs = [523.25, 659.25, 783.99, 587.33, 523.25]
        for ct, pf in zip(cut_times, ping_freqs):
            if ct <= t < ct + 0.85:
                dt = t - ct
                env = (1.0 - math.exp(-dt * 60.0)) * math.exp(-dt * 5.2)
                tone = math.sin(two_pi * pf * dt) * 0.075 * env
                sample_l += tone * 0.92
                sample_r += tone

        left[i] = max(-0.92, min(0.92, sample_l * master))
        right[i] = max(-0.92, min(0.92, sample_r * master))

    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        frames = bytearray()
        for l_val, r_val in zip(left, right):
            frames.extend(struct.pack("<hh", int(l_val * 32767), int(r_val * 32767)))
        wf.writeframes(frames)


def export_icon() -> None:
    if ICON_PNG.exists():
        return
    subprocess.run(
        [
            "inkscape",
            str(SVG_ICON),
            "--export-type=png",
            f"--export-filename={ICON_PNG}",
            "--export-width=256",
            "--export-height=256",
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def main() -> None:
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    FRAMES_DIR.mkdir(parents=True, exist_ok=True)
    for old in FRAMES_DIR.glob("frame_*.png"):
        old.unlink()

    export_icon()

    print("Generating ambient soundtrack...")
    audio_path = WORK_DIR / "audio.wav"
    generate_audio(audio_path)

    print("Loading screenshots and fonts...")
    icon_lg = Image.open(ICON_PNG).convert("RGBA").resize((104, 104), Image.Resampling.LANCZOS)
    icon_md = Image.open(ICON_PNG).convert("RGBA").resize((84, 84), Image.Resampling.LANCZOS)

    img_np = Image.open(ROOT / "assets/preview-now-playing.png").convert("RGBA")
    img_home = Image.open(ROOT / "assets/preview-home.png").convert("RGBA")
    img_light = Image.open(ROOT / "assets/preview-light.png").convert("RGBA")
    img_artist = Image.open(ROOT / "assets/preview-artist.png").convert("RGBA")
    img_album = Image.open(ROOT / "assets/preview-album.png").convert("RGBA")

    card_np = make_card(img_np, 900, 570, radius=18, shadow_pad=40, shadow_alpha=180)
    card_home_dark = make_card(img_home, 860, 545, radius=18, shadow_pad=38, shadow_alpha=170)
    card_home_light = make_card(img_light, 860, 545, radius=18, shadow_pad=38, shadow_alpha=90)
    card_artist = make_card(img_artist, 550, 348, radius=16, shadow_pad=32, shadow_alpha=165)
    card_album = make_card(img_album, 550, 348, radius=16, shadow_pad=32, shadow_alpha=165)

    f_hero = ImageFont.truetype(FONT_EXTRABOLD, 68)
    f_h2 = ImageFont.truetype(FONT_EXTRABOLD, 46)
    f_brand = ImageFont.truetype(FONT_EXTRABOLD, 64)
    f_sub = ImageFont.truetype(FONT_REGULAR, 26)
    f_caption = ImageFont.truetype(FONT_BOLD, 24)
    f_pill = ImageFont.truetype(FONT_BOLD, 19)
    f_url = ImageFont.truetype(FONT_MONO, 21)

    DARK = (0, 0, 0)
    LIGHT = (245, 245, 247)
    WHITE = (245, 245, 247)
    MUTED_DARK = (166, 166, 172)
    INK_LIGHT = (29, 29, 31)
    ACCENT = (225, 29, 72)

    print(f"Rendering {TOTAL_FRAMES} frames...")
    for idx in range(TOTAL_FRAMES):
        t = idx / FPS

        # Determine background color (smooth light flip in scene 3)
        bg = DARK
        if 7.05 <= t < 9.0:
            if t < 7.55:
                bg = lerp_color(DARK, LIGHT, ease_in_out_cubic((t - 7.05) / 0.5))
            elif t < 8.65:
                bg = LIGHT
            else:
                bg = lerp_color(LIGHT, DARK, ease_in_out_cubic((t - 8.65) / 0.35))

        frame = Image.new("RGBA", (W, H), (*bg, 255))
        draw = ImageDraw.Draw(frame, "RGBA")

        # ── SCENE 1: 0.0 – 2.5s (Hook) ─────────────────────────
        if t < 2.5:
            in_p = ease_out_cubic(t / 0.55)
            out_p = 1.0 - ease_in_out_cubic((t - 2.15) / 0.35) if t >= 2.15 else 1.0
            alpha = int(255 * in_p * out_p)
            y_shift = int(lerp(26, 0, in_p) - lerp(0, 18, 1.0 - out_p))

            paste_centered(frame, icon_lg, W // 2, 195 + y_shift, opacity=in_p * out_p)
            draw_centered_text(draw, "YouTube Music,", 285 + y_shift, f_hero, (*WHITE, alpha))
            draw_centered_text(draw, "finally native.", 365 + y_shift, f_hero, (*WHITE, alpha))
            sub_in = ease_out_cubic((t - 0.35) / 0.45)
            draw_centered_text(
                draw,
                "No Electron. No browser tabs.",
                475 + int(lerp(14, 0, sub_in)) - int(lerp(0, 14, 1.0 - out_p)),
                f_sub,
                (*MUTED_DARK, int(255 * sub_in * out_p)),
            )

        # ── SCENE 2: 2.5 – 6.0s (Now Playing) ──────────────────
        elif t < 6.0:
            local = t - 2.5
            in_p = ease_out_cubic(local / 0.55)
            out_p = 1.0 - ease_in_out_cubic((local - 3.15) / 0.35) if local >= 3.15 else 1.0
            op = in_p * out_p

            # Subtle drift zoom
            zoom = lerp(0.95, 1.0, in_p) * lerp(1.0, 1.025, min(1.0, local / 3.5))
            cw = int(card_np.width * zoom)
            ch = int(card_np.height * zoom)
            scaled = card_np.resize((cw, ch), Image.Resampling.BILINEAR)
            y_off = int(lerp(56, 0, in_p))
            paste_centered(frame, scaled, W // 2, 338 + y_off, opacity=op)

            cap_in = ease_out_cubic((local - 0.25) / 0.4)
            draw_centered_text(
                draw,
                "Now Playing  /  Ambient art & synced lyrics",
                650,
                f_caption,
                (*WHITE, int(255 * cap_in * out_p)),
            )

        # ── SCENE 3: 6.0 – 9.0s (Dark -> Light Wipe) ───────────
        elif t < 9.0:
            local = t - 6.0
            in_p = ease_out_cubic(local / 0.45)
            out_p = 1.0 - ease_in_out_cubic((local - 2.65) / 0.35) if local >= 2.65 else 1.0
            op = in_p * out_p
            y_off = int(lerp(36, 0, in_p))

            # Wipe progress starts at t=7.10 (local=1.10) for 0.65s
            wipe_p = ease_in_out_cubic((local - 1.1) / 0.65) if local >= 1.1 else 0.0

            cx, cy = W // 2, 336 + y_off
            if wipe_p <= 0.001:
                paste_centered(frame, card_home_dark, cx, cy, opacity=op)
            elif wipe_p >= 0.999:
                paste_centered(frame, card_home_light, cx, cy, opacity=op)
            else:
                comp = card_home_dark.copy()
                split_x = int(card_home_light.width * wipe_p)
                crop_light = card_home_light.crop((0, 0, split_x, card_home_light.height))
                comp.paste(crop_light, (0, 0))
                paste_centered(frame, comp, cx, cy, opacity=op)

            text_color = lerp_color(WHITE, INK_LIGHT, wipe_p)
            draw_centered_text(
                draw,
                "Dark, Light, or OLED True Black.",
                648,
                f_caption,
                (*text_color, int(255 * op)),
            )

        # ── SCENE 4: 9.0 – 11.5s (Artist & Album) ──────────────
        elif t < 11.5:
            local = t - 9.0
            in_l = ease_out_cubic(local / 0.5)
            in_r = ease_out_cubic((local - 0.14) / 0.5)
            out_p = 1.0 - ease_in_out_cubic((local - 2.15) / 0.35) if local >= 2.15 else 1.0

            title_in = ease_out_cubic(local / 0.4)
            draw_centered_text(
                draw,
                "Built for albums. Zero bloat.",
                78 + int(lerp(18, 0, title_in)),
                f_h2,
                (*WHITE, int(255 * title_in * out_p)),
            )

            paste_centered(
                frame,
                card_artist,
                345 + int(lerp(-60, 0, in_l)),
                405 + int(lerp(28, 0, in_l)),
                opacity=in_l * out_p,
            )
            paste_centered(
                frame,
                card_album,
                935 + int(lerp(60, 0, in_r)),
                405 + int(lerp(28, 0, in_r)),
                opacity=in_r * out_p,
            )

        # ── SCENE 5: 11.5 – 15.0s (Outro / CTA) ────────────────
        else:
            local = t - 11.5
            in_p = ease_out_cubic(local / 0.55)
            y_shift = int(lerp(24, 0, in_p))

            paste_centered(frame, icon_md, W // 2, 182 + y_shift, opacity=in_p)
            draw_centered_text(draw, "Cadence", 242 + y_shift, f_brand, (*WHITE, int(255 * in_p)))

            # 4 crisp borderless pills
            pills = ["Free", "Ad-free", "No sign-in", "Zero telemetry"]
            pill_in = ease_out_cubic((local - 0.25) / 0.45)
            pill_heights = 42
            pad_x = 22
            gap = 14
            widths = []
            for label in pills:
                bb = draw.textbbox((0, 0), label, font=f_pill)
                widths.append((bb[2] - bb[0]) + pad_x * 2)
            total_w = sum(widths) + gap * (len(pills) - 1)
            px = (W - total_w) // 2
            py = 358 + int(lerp(18, 0, pill_in))
            for i, (label, pw) in enumerate(zip(pills, widths)):
                fill_bg = (*ACCENT, int(255 * pill_in)) if i == 0 else (34, 34, 38, int(255 * pill_in))
                draw.rounded_rectangle((px, py, px + pw, py + pill_heights), radius=21, fill=fill_bg)
                bb = draw.textbbox((0, 0), label, font=f_pill)
                tw = bb[2] - bb[0]
                th = bb[3] - bb[1]
                draw.text(
                    (px + (pw - tw) // 2, py + (pill_heights - th) // 2 - 2),
                    label,
                    font=f_pill,
                    fill=(*WHITE, int(255 * pill_in)),
                )
                px += pw + gap

            url_in = ease_out_cubic((local - 0.5) / 0.45)
            draw_centered_text(
                draw,
                "github.com/aayush010904/cadence",
                455 + int(lerp(12, 0, url_in)),
                f_url,
                (*WHITE, int(255 * url_in)),
            )
            draw_centered_text(
                draw,
                "aayush010904.github.io/cadence",
                495 + int(lerp(12, 0, url_in)),
                f_url,
                (*MUTED_DARK, int(255 * url_in)),
            )

        out_path = FRAMES_DIR / f"frame_{idx:04d}.png"
        frame.convert("RGB").save(out_path, format="PNG")

    # Save crisp settled poster frame (Now Playing settled at t=4.2s -> frame 126)
    poster_src = FRAMES_DIR / "frame_0126.png"
    poster_dst = OUT_DIR / "brag.jpg"
    Image.open(poster_src).save(poster_dst, format="JPEG", quality=92)
    # Bake poster as frame 0 so platform thumbnails look razor sharp
    Image.open(poster_src).save(FRAMES_DIR / "frame_0000.png", format="PNG")

    # Encode MP4 with ffmpeg (Twitter/X friendly H.264 + AAC)
    mp4_path = OUT_DIR / "brag.mp4"
    print("Encoding brag.mp4...")
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-framerate", str(FPS),
            "-i", str(FRAMES_DIR / "frame_%04d.png"),
            "-i", str(audio_path),
            "-c:v", "libx264",
            "-preset", "medium",
            "-crf", "20",
            "-pix_fmt", "yuv420p",
            "-movflags", "+faststart",
            "-c:a", "aac",
            "-b:a", "160k",
            "-shortest",
            str(mp4_path),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    print(f"Done: {mp4_path}")


if __name__ == "__main__":
    main()
