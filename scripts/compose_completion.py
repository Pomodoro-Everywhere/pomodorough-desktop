"""Render the original completion music with python scripts/compose_completion.py.

First Light, in D major. Twelve bars of 4/4 at 96 bpm. The application ships
the resulting PCM recording and never runs the synthesizer.
"""

import sys
import wave
from array import array
from math import exp, pi, sin, tanh, tau
from pathlib import Path

RATE = 48_000
BEAT = 60 / 96
BAR = 4 * BEAT
FRAMES = RATE * 30
RESOURCE = Path(__file__).resolve().parents[1] / "src/pomodorough/resources/completion.wav"

# Each treble entry gives the beat, MIDI pitch and accent. The rising fourth
# returns over B minor, with the last answer resolving an octave lower.
MELODY = (
    ((0, 69, .90), (.5, 74, .81), (1, 78, .99), (2.5, 76, .74), (3, 74, .79)),
    ((0, 73, .84), (1, 76, .73), (1.5, 69, .68), (3, 71, .61), (3.5, 73, .69)),
    ((0, 74, .86), (.5, 78, .77), (1.5, 81, .90), (2.75, 78, .68), (3, 76, .64)),
    ((0, 74, .78), (1.5, 71, .71), (2, 69, .57), (3.5, 66, .50)),
    ((0, 67, .68), (.5, 71, .67), (1, 74, .79), (2, 78, .84), (3.5, 76, .65)),
    ((0, 74, .74), (1.5, 69, .71), (2, 74, .81), (2.5, 78, .81), (3, 81, .86)),
    ((0, 83, .93), (1.5, 81, .81), (2, 78, .73), (3, 74, .79), (3.5, 76, .65)),
    ((0, 74, .77), (1, 71, .65), (1.5, 73, .73), (2.5, 76, .73), (3, 81, .83)),
    ((0, 69, .79), (.5, 74, .72), (1, 78, .89), (2.5, 76, .70), (3, 74, .72)),
    ((0, 71, .73), (1.5, 69, .63), (2, 67, .58), (3, 71, .64), (3.5, 74, .66)),
    ((0, 76, .74), (1, 74, .66), (2, 73, .65), (3, 69, .57)),
    ((0, 62, .74), (.5, 69, .48), (1, 74, .55)),
)

# Bass, bowed harmony and the pianist's right hand in eighths (0 = rest).
HARMONY = (
    (38, (57, 64, 66), (0, 57, 62,  0, 66, 64, 62, 57)),  # Dadd9
    (37, (57, 61, 64), (0, 52, 57, 64, 66, 64, 57,  0)),  # A6/C#
    (35, (54, 57, 62), (0, 54, 59, 62, 66, 62, 57, 54)),  # Bm7
    (31, (55, 59, 66), (0, 50, 55, 57, 59, 62, 66,  0)),  # Gmaj9
    (40, (55, 59, 62), (0, 59, 62, 67,  0, 62, 59, 55)),  # Em7
    (42, (57, 62, 66), (0, 57, 62, 64, 66, 62, 57, 54)),  # D/F#
    (43, (59, 62, 69), (0, 55, 59, 62, 67, 66, 62, 59)),  # Gadd9
    (33, (52, 57, 64), (0, 52, 57, 62, 61, 57, 52, 49)),  # Asus4 → A
    (35, (54, 57, 62), (0, 54, 59,  0, 66, 62, 59, 54)),  # Bm7
    (31, (55, 59, 64), (0, 50, 55, 59, 62, 64, 62, 59)),  # G6
    (33, (52, 57, 64), (0, 52, 57, 62, 61, 57,  0,  0)),  # Asus4 → A
    (38, (54, 57, 62), (0, 54, 57, 64, 66,  0,  0,  0)),  # Dadd9
)

# Frequency ratio, strength and decay time of each partial. Upper partials
# fade first. A slightly flat unison gives the bell a slow beating tail.
BELL = (
    (1, .78, .62), (.9984, .22, .57), (2.002, .26, .39), (3.009, .13, .27),
    (4.12, .09, .105), (5.367, .12, .086), (7.08, .055, .046),
)
PIANO = (
    (1, .78, .72), (1.002, .22, .63), (2.001, .34, .47), (3.002, .18, .32),
    (4.007, .08, .19), (5.015, .04, .10), (7.037, .03, .05),
)
BASS = ((1, .72, 1.32), (2, .56, 1.06), (3, .24, .7), (4, .13, .41))
STRINGS = ((.997, .5, 4), (1.003, .5, 4), (2, .23, 3), (3.002, .11, 2))


def strike(track, start, pitch, gain, partials, *, attack, length, release):
    first = round(start * RATE)
    count = round(length * RATE)
    tone = array("d", [0]) * count
    step = tau * 440 * 2 ** ((pitch - 69) / 12) / RATE
    for ratio, strength, decay in partials:
        phase = step * ratio
        amplitude = gain * strength
        falloff = exp(-1 / (decay * RATE))
        for i in range(count):
            tone[i] += amplitude * sin(phase * i)
            amplitude *= falloff
    for i, sample in enumerate(tone[:FRAMES - first]):
        edge = min(1, i / (attack * RATE), (count - i - 1) / (release * RATE))
        track[first + i] += sample * sin(.5 * pi * edge) ** 2


def play_bar(number, tracks):
    bell, piano, bass, left, right = tracks
    start = number * BAR
    root, chord, arpeggio = HARMONY[number]
    swell = (.76, .81, .94, .78, .86, 1, 1.07, .97, .89, .78, .73, .66)[number]
    strike(bass, start + .017, root, .54 * swell, BASS, attack=.024, length=2.8, release=.40)
    for i, note in enumerate(chord):
        strike(left if i % 2 else right, start + .042 * i, note, .24 * swell,
               STRINGS, attack=.53, length=3.15, release=.91)
    for i, note in enumerate(arpeggio):
        if note:
            strength = (.32, .32, .40, .29, .45, .31, .34, .27)[i]
            onset = start + i * BEAT / 2 + (.016 if i % 2 else .003)
            strike(piano, onset, note, strength * swell, PIANO,
                   attack=.009, length=1.54, release=.42)
    for i, (beat, note, gain) in enumerate(MELODY[number]):
        onset = start + beat * BEAT + (.012, .006, .022, .019, .008)[i]
        strike(bell, onset, note, gain, BELL, attack=.006, length=1.97, release=.58)


def room(signal, delays):
    # Parallel feedback delays with damped high frequencies in the reflections.
    wet = array("d", [0]) * FRAMES
    for delay in delays:
        line = array("d", [0]) * delay
        tail = 0
        for i, dry in enumerate(signal):
            j = i % delay
            tail = .63 * line[j] + .37 * tail
            line[j] = dry + .68 * tail
            wet[i] += .10 * tail
    return wet


def render():
    tracks = [array("d", [0]) * FRAMES for _ in range(5)]
    for number in range(len(MELODY)):
        play_bar(number, tracks)
    bell, piano, bass, left, right = tracks
    for i in range(FRAMES):
        centre = bell[i] + bass[i]
        left[i], right[i] = (centre + piano[i] + left[i] + .52 * right[i],
                              centre + .71 * piano[i] + .52 * left[i] + right[i])
    for channel, delays in ((left, (1877, 2347, 3137)), (right, (2017, 2677, 3253))):
        for i, reflection in enumerate(room(channel, delays)):
            fade = min(1, (FRAMES - 1 - i) / (1.35 * RATE))
            channel[i] = tanh((channel[i] + reflection) * .25) * sin(.5 * pi * fade) ** 2
    peak = max(max(map(abs, left)), max(map(abs, right)))
    scale = 16384 / peak  # Leave 6 dB of peak headroom.
    return array("h", (round(scale * value) for frame in zip(left, right) for value in frame))


def write_music(destination):
    samples = render()
    if sys.byteorder == "big":
        samples.byteswap()
    with wave.open(str(destination), "wb") as output:
        output.setparams((2, samples.itemsize, RATE, FRAMES, "NONE", ""))
        output.writeframes(samples.tobytes())


if __name__ == "__main__":
    write_music(RESOURCE)
