"""detect_beep.py - find steady beeps in a recording. Runs on the PC, not the Atom.

Usage:
    python detect_beep.py beeps.wav           # list the beeps it finds
    python detect_beep.py beeps.wav --plot    # also show a spectrogram (needs matplotlib)
"""
import argparse

import numpy as np
import soundfile as sf

# ---- Settings -------------------------------------------------------------
FRAME_MS = 50          # length of each analysis slice (same as the Atom's chunks)
HOP_MS = 10            # step between slices - slices overlap, so timing is smoother
MIN_FREQ = 200         # ignore rumble and hum below this
MAX_FREQ = 7900        # the Atom records at 16 kHz, so it can't hear above ~8000 Hz
TONE_SCORE_DB = 12     # how far a peak must stand out to count as a tone (in dB)
MAX_DRIFT_HZ = 40      # a beep's pitch may wobble this much and still be one beep
MAX_DROPOUT_MS = 40    # short gaps inside a beep that are bridged over
MIN_BEEP_MS = 80       # anything shorter than this is ignored
# ---------------------------------------------------------------------------


def load_mono(path):
    audio, rate = sf.read(path)
    if audio.ndim > 1:
        audio = audio.mean(axis=1)            # stereo -> mono
    return audio, rate


def spectrogram(audio, rate):
    """Chop the audio into overlapping slices and measure each frequency's strength."""
    frame = int(rate * FRAME_MS / 1000)
    hop = int(rate * HOP_MS / 1000)
    nfft = 1 << (frame * 4 - 1).bit_length()  # zero-pad to 4x -> finer frequency steps
    window = np.hanning(frame)

    starts = range(0, len(audio) - frame, hop)
    slices = np.array([audio[s:s + frame] * window for s in starts])
    power = np.abs(np.fft.rfft(slices, n=nfft, axis=1)) ** 2
    db = 10 * np.log10(power + 1e-12)         # decibels; +tiny avoids log(0)
    freqs = np.fft.rfftfreq(nfft, 1 / rate)
    times = (np.array(starts) + frame / 2) / rate   # time at the middle of each slice
    return times, freqs, db


def refine_peak(row, i, freqs):
    """Estimate the true peak frequency between FFT bins (parabolic interpolation)."""
    if i <= 0 or i >= len(row) - 1:
        return freqs[i]
    left, mid, right = row[i - 1], row[i], row[i + 1]
    denom = left - 2 * mid + right
    shift = 0.5 * (left - right) / denom if denom != 0 else 0.0
    return freqs[i] + shift * (freqs[1] - freqs[0])


def find_tonal_frames(times, freqs, db):
    """For each slice, decide whether it contains a steady tone, and at what pitch."""
    in_range = (freqs >= MIN_FREQ) & (freqs <= MAX_FREQ)

    # Background noise profile: the typical (median) strength of each frequency
    # across the whole recording. Beeps are short, so they barely affect it.
    background = np.median(db, axis=0)
    above_usual = db - background             # how much louder than usual, per frequency

    results = []                              # (time, freq or None, score)
    for t, row, excess in zip(times, db, above_usual):
        excess = excess[in_range]
        # A click or bang makes everything louder, so subtract the slice's typical
        # rise. A tone only lifts one narrow line, so it still stands out.
        score = excess - np.median(excess)
        best = np.argmax(score)
        if score[best] >= TONE_SCORE_DB:
            i = np.flatnonzero(in_range)[best]
            results.append((t, refine_peak(row, i, freqs), score[best]))
        else:
            results.append((t, None, score[best]))
    return results


def group_into_beeps(results):
    """Join neighbouring tonal slices with a similar pitch into single beeps."""
    beeps, current, last_seen = [], None, None
    max_gap = MAX_DROPOUT_MS / 1000 + HOP_MS / 1000

    for t, freq, score in results:
        if freq is None:
            continue
        same_beep = (
            current is not None
            and t - last_seen <= max_gap
            and abs(freq - np.median(current["freqs"])) <= MAX_DRIFT_HZ
        )
        if not same_beep:
            if current is not None:
                beeps.append(current)
            current = {"start": t, "freqs": [], "scores": []}
        current["freqs"].append(freq)
        current["scores"].append(score)
        last_seen = t
    if current is not None:
        beeps.append(current)

    for b in beeps:
        b["end"] = b["start"] + len(b["freqs"]) * HOP_MS / 1000
        b["duration_ms"] = (b["end"] - b["start"]) * 1000
        b["freq"] = float(np.median(b["freqs"]))
        b["spread"] = float(np.max(b["freqs"]) - np.min(b["freqs"]))
        b["score"] = float(np.median(b["scores"]))
    return [b for b in beeps if b["duration_ms"] >= MIN_BEEP_MS]


def summarise(beeps):
    print(f"\nFound {len(beeps)} beep(s).")
    if not beeps:
        print("Try lowering TONE_SCORE_DB, or check the beeps are audible in the recording.")
        return
    print()
    print("  start    end   length    pitch    wobble   stands out by")
    for b in beeps:
        print(f"{b['start']:6.2f}s {b['end']:6.2f}s {b['duration_ms']:6.0f} ms "
              f"{b['freq']:7.0f} Hz  ±{b['spread'] / 2:4.0f} Hz   {b['score']:4.0f} dB")

    if len(beeps) > 1:
        print("\nGaps between beeps:")
        for a, b in zip(beeps, beeps[1:]):
            print(f"  {a['freq']:5.0f} Hz -> {b['freq']:5.0f} Hz : {(b['start'] - a['end']) * 1000:5.0f} ms")

    # Group beeps that share a pitch, to see which distinct tones the machine uses
    groups = []
    for b in beeps:
        for g in groups:
            if abs(g["freq"] - b["freq"]) <= MAX_DRIFT_HZ:
                g["members"].append(b)
                g["freq"] = float(np.median([m["freq"] for m in g["members"]]))
                break
        else:
            groups.append({"freq": b["freq"], "members": [b]})

    print("\nDistinct tones (use these for TONE1 / TONE2 on the Atom):")
    for g in sorted(groups, key=lambda g: g["members"][0]["start"]):
        lengths = [m["duration_ms"] for m in g["members"]]
        print(f"  {g['freq']:6.0f} Hz  heard {len(g['members'])}x, "
              f"typically {np.median(lengths):.0f} ms long")


def plot(times, freqs, db, beeps):
    import matplotlib.pyplot as plt
    keep = freqs <= MAX_FREQ
    plt.figure(figsize=(12, 5))
    plt.pcolormesh(times, freqs[keep], db[:, keep].T, shading="auto", cmap="magma")
    for b in beeps:
        plt.hlines(b["freq"], b["start"], b["end"], colors="cyan", linewidth=2)
        plt.text(b["start"], b["freq"] + 80, f"{b['freq']:.0f} Hz", color="cyan")
    plt.xlabel("time (s)")
    plt.ylabel("frequency (Hz)")
    plt.title("Steady tones show up as flat horizontal lines")
    plt.colorbar(label="strength (dB)")
    plt.tight_layout()
    plt.show()


def main():
    parser = argparse.ArgumentParser(description="Find steady beeps in a WAV file.")
    parser.add_argument("wav", help="the recording to analyse")
    parser.add_argument("--plot", action="store_true", help="show a spectrogram")
    args = parser.parse_args()

    audio, rate = load_mono(args.wav)
    print(f"{args.wav}: {len(audio) / rate:.1f} s at {rate} Hz")
    times, freqs, db = spectrogram(audio, rate)
    beeps = group_into_beeps(find_tonal_frames(times, freqs, db))
    summarise(beeps)
    if args.plot:
        plot(times, freqs, db, beeps)


if __name__ == "__main__":
    main()