import os, sys, io
import time
import gc
import math

import M5
from M5 import *
from hardware import I2C, Pin, RGB
from base import AtomicEchoBase

# --- Audio Setup

RATE = 16000        # samples per second
CHANNELS = AtomicEchoBase.STEREO
TONE1 = 6285        # pitch of the first beep (Hz)   
TONE2 = 4990        # pitch of the final beep (Hz)
MIN_LEVEL = 300     # ignore anything quieter than this - set from your logger readings
MIN_STRENGTH = 0.15  # share of the sound that must be at the tone (0 to 1)
CHUNK_MS = 50       # listen in 0.1 second pieces
HISTORY = 6         # how many recent chunks to remember

rgb = None
echo = None


def to_int16(lo, hi):
    v = lo | (hi << 8)
    if v >= 32768:
        v -= 65536
    return v


def make_coeff(freq):
    # Sets the rhythm for this frequency
    omega = 2 * math.pi * freq / RATE
    return 2 * math.cos(omega)

COEFF1 = make_coeff(TONE1)
COEFF2 = make_coeff(TONE2)

def analyse(buf):
    t0 = time.ticks_ms()
    a1 = b1 = 0.0
    a2 = b2 = 0.0
    energy = 0.0
    raw_energy = 0
    n = 0
    prev_raw = to_int16(buf[0], buf[1]) + to_int16(buf[2], buf[3])

    for i in range(0, len(buf) - 3, 4):
        raw = to_int16(buf[i], buf[i + 1]) + to_int16(buf[i + 2], buf[i + 3])
        x = raw - prev_raw
        prev_raw = raw

        s = x + COEFF1 * a1 - b1
        b1 = a1
        a1 = s
        s = x + COEFF2 * a2 - b2
        b2 = a2
        a2 = s

        energy += x**2
        raw_energy += raw**2
        n += 1

    if energy == 0:
        return 0

    strength1 = (a1**2 + b1**2 - COEFF1 * a1 * b1) / (energy * n / 2)
    strength2 = (a2**2 + b2**2 - COEFF2 * a2 * b2) / (energy * n / 2)
    level = int(math.sqrt(raw_energy / n))

    took = time.ticks_diff(time.ticks_ms(), t0)
    print("level", level, "s1 %.2f" % strength1, "s2 %.2f" % strength2, "took", took, "ms")

    if level < MIN_LEVEL:
        return 0                     # too quiet to be a beep
    if strength1 > MIN_STRENGTH:
        return 1
    if strength2 > MIN_STRENGTH:
        return 2
    return 0


def listen():
    # Keeps listening until tone 1 is followed by tone 2
    recent = []                      # created fresh every time listen() runs
    while True:
        gc.collect()
        echo.mic.record(rate=RATE, bits=16, channel=CHANNELS, duration=CHUNK_MS)
        recent.append(analyse(echo.mic.pcm_buffer))
        if len(recent) > HISTORY:
            recent.pop(0)
        if recent[-1] == 2 and 1 in recent[:-1]:
            return


def setup():
    global rgb, echo
    M5.begin()
    rgb = RGB()
    rgb.set_brightness(30)
    i2c1 = I2C(1, scl=Pin(21), sda=Pin(25), freq=100_000)
    echo = AtomicEchoBase(i2c1, address=0x18, i2s_port=1, sample_rate=RATE,
                          i2s_sck=33, i2s_ws=19, i2s_di=23, i2s_do=22)
    echo.record(rate=RATE, bits=16, channel=CHANNELS, duration=500)   # one-time setup
    echo.set_volume(0)
    rgb.fill_color(0x000000)
    print("Ready - press button to begin listening")


def loop():
    M5.update()
    if BtnA.wasPressed():
        rgb.fill_color(0xFF0000)     # red = listening
        print("Listening...")
        listen()
        print("Laundry done!")
        rgb.fill_color(0x00FF00)     # green = done
    time.sleep_ms(20)

if __name__ == '__main__':
    try:
        setup()
        while True:
            loop()
    except (Exception, KeyboardInterrupt) as e:
        try:
            from utility import print_error_msg
            print_error_msg(e)
        except ImportError:
            print("please update to latest firmware")