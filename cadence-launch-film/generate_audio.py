#!/usr/bin/env python3
"""Generate a rich, studio-mixed 20.0s 120 BPM Apple-keynote minimal electronic soundtrack."""

from __future__ import annotations

import math
import random
import struct
import wave
from pathlib import Path

OUT = Path("/home/thespian/Desktop/Gnome-music/cadence-launch-film/assets/soundtrack.wav")
SR = 44100
DUR = 20.0
N = int(SR * DUR)


def soft_clip(x: float) -> float:
    return math.tanh(x * 1.15) / math.tanh(1.15)


def main() -> None:
    rng = random.Random(42)
    # Pre-generate deterministic noise buffer for crisp hats & smooth risers
    noise = [rng.uniform(-1.0, 1.0) for _ in range(N)]

    left = [0.0] * N
    right = [0.0] * N
    two_pi = 2.0 * math.pi

    # Musical progression (key of F major / D minor — warm, cinematic, modern)
    # (start_s, end_s, bass_hz, chord_hzs, brightness)
    bars = [
        (0.0, 3.0, 87.31, [174.61, 220.00, 261.63, 329.63], 0.35),   # Fmaj7 (Hook - intimate)
        (3.0, 7.5, 73.42, [146.83, 174.61, 220.00, 329.63], 0.65),   # Dm9 (Now Playing - lush)
        (7.5, 9.5, 55.00, [110.00, 164.81, 220.00, 261.63], 0.55),   # Am7 (Home Dark)
        (9.5, 12.0, 65.41, [130.81, 196.00, 246.94, 329.63], 0.92),  # Cmaj7 (Adwaita Light - bright!)
        (12.0, 15.0, 87.31, [174.61, 220.00, 261.63, 392.00], 0.78), # Fmaj9 (Albums - expansive)
        (15.0, 17.0, 73.42, [146.83, 220.00, 261.63, 329.63], 0.85), # Dm9 (Rapid 4-beat climax)
        (17.0, 20.0, 87.31, [174.61, 220.00, 261.63, 329.63], 0.50), # Fmaj7 resolve (End card)
    ]

    # Exact scene/interaction audio cues
    click_times = [7.15, 9.50]            # Crisp tactile UI click on cursor press
    impact_times = [3.0, 9.5, 12.0, 15.0, 15.5, 16.0, 16.5, 17.0]
    riser_targets = [3.0, 9.5, 15.0]

    # Simple 1-pole lowpass state for pad warmth
    lp_l = 0.0
    lp_r = 0.0
    hp_prev = 0.0

    for i in range(N):
        t = i / SR

        # Master envelope
        master = 1.0
        if t < 0.08:
            master = t / 0.08
        elif t > DUR - 1.35:
            master = max(0.0, (DUR - t) / 1.35) ** 1.3

        # Quarter-note sidechain pump (120 BPM -> 0.5s beats) during active groove (3.0s - 17.0s)
        beat_phase = t % 0.5
        sidechain = 1.0
        if 3.0 <= t < 17.0:
            sidechain = 0.55 + 0.45 * min(1.0, (beat_phase / 0.18) ** 0.7)

        # 1. Warm analog-style chords + deep sub bass
        pad_l = 0.0
        pad_r = 0.0
        sub = 0.0
        bright = 0.5
        for start, end, bass_f, freqs, b_lvl in bars:
            if start <= t < end + 0.55:
                local = t - start
                env = min(1.0, local / 0.22)
                if t >= end:
                    env *= max(0.0, 1.0 - (t - end) / 0.55)
                bright = max(bright, b_lvl * env)

                # Pure smooth sub + warm 2nd harmonic
                sub += (math.sin(two_pi * bass_f * t) * 0.22 + math.sin(two_pi * bass_f * 2.0 * t) * 0.05) * env * sidechain

                for idx, f in enumerate(freqs):
                    det = 0.28 + idx * 0.07
                    # Soft Rhodes-like harmonic blend
                    w_l = (
                        math.sin(two_pi * (f - det) * t)
                        + 0.26 * b_lvl * math.sin(two_pi * (f - det) * 2.0 * t)
                        + 0.09 * b_lvl * math.sin(two_pi * (f - det) * 3.0 * t)
                    )
                    w_r = (
                        math.sin(two_pi * (f + det) * t)
                        + 0.26 * b_lvl * math.sin(two_pi * (f + det) * 2.0 * t)
                        + 0.09 * b_lvl * math.sin(two_pi * (f + det) * 3.0 * t)
                    )
                    gain = 0.068 * env * sidechain
                    pad_l += w_l * gain
                    pad_r += w_r * gain

        # Smooth low-pass filter on pads
        alpha = 0.08 + 0.22 * bright
        lp_l += alpha * (pad_l - lp_l)
        lp_r += alpha * (pad_r - lp_r)

        # 2. Modern minimal kick & off-beat crisp hat/rim groove (3.0s - 17.0s)
        perc_l = 0.0
        perc_r = 0.0
        if 3.0 <= t < 17.0:
            # Punchy tight kick on every 0.5s beat
            if beat_phase < 0.16:
                fk = 48.0 + 95.0 * math.exp(-beat_phase * 34.0)
                kick = math.sin(two_pi * fk * beat_phase) * math.exp(-beat_phase * 22.0) * 0.28
                perc_l += kick
                perc_r += kick

            # Subtle crisp high-hat tick on 16th/8th off-beats
            sub_phase = (t + 0.25) % 0.5
            if sub_phase < 0.045:
                hp = noise[i] - hp_prev
                hp_prev = noise[i] * 0.85
                hat = hp * math.exp(-sub_phase * 85.0) * 0.055
                perc_l += hat * 0.85
                perc_r += hat * 1.15

            # Crisp rim-snap on beats 2 & 4 (every 1.0s offset by 0.5s)
            snare_phase = (t - 0.5) % 1.0
            if t >= 3.5 and snare_phase < 0.075:
                snap = (
                    math.sin(two_pi * 1180.0 * snare_phase) * 0.045
                    + (noise[i] - hp_prev) * 0.06
                ) * math.exp(-snare_phase * 65.0)
                perc_l += snap
                perc_r += snap * 0.9

        # 3. Smooth breathy swoosh risers into major drops
        riser = 0.0
        for rt in riser_targets:
            if rt - 0.65 <= t < rt:
                p = (t - (rt - 0.65)) / 0.65
                riser += (noise[i] * 0.07 + math.sin(two_pi * (240.0 + 480.0 * p) * t) * 0.025) * (p ** 2.4)

        # 4. Crisp tactile Apple-style UI click on cursor presses
        click = 0.0
        for ct in click_times:
            if ct <= t < ct + 0.04:
                dt = t - ct
                click += (math.sin(two_pi * 1650.0 * dt) * 0.18 + math.sin(two_pi * 3200.0 * dt) * 0.08) * math.exp(-dt * 140.0)

        # 5. Deep sub drop + shimmering harmonic chime on key impacts
        imp_l = 0.0
        imp_r = 0.0
        chime_notes = [523.25, 659.25, 587.33, 698.46, 783.99, 880.00, 1046.50, 523.25]
        for idx, it in enumerate(impact_times):
            if it <= t < it + 0.9:
                dt = t - it
                # Sub punch
                if dt < 0.28:
                    sf = 44.0 + 62.0 * math.exp(-dt * 24.0)
                    s_hit = math.sin(two_pi * sf * dt) * math.exp(-dt * 12.0) * 0.20
                    imp_l += s_hit
                    imp_r += s_hit
                # Delicate bell overtone
                cf = chime_notes[idx % len(chime_notes)]
                bell = math.sin(two_pi * cf * dt) * (1.0 - math.exp(-dt * 90.0)) * math.exp(-dt * 5.5) * 0.07
                imp_l += bell * 0.92
                imp_r += bell * 1.08

        mix_l = soft_clip((lp_l + sub + perc_l + riser + click + imp_l) * master * 0.95)
        mix_r = soft_clip((lp_r + sub + perc_r + riser + click + imp_r) * master * 0.95)
        left[i] = mix_l
        right[i] = mix_r

    OUT.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(OUT), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(SR)
        buf = bytearray()
        for l_v, r_v in zip(left, right):
            buf.extend(struct.pack("<hh", int(l_v * 32767), int(r_v * 32767)))
        wf.writeframes(buf)
    print(f"Wrote {OUT} ({OUT.stat().st_size // 1024} KB)")


if __name__ == "__main__":
    main()
