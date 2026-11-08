import os, sys, io
import time
import gc

import M5
from M5 import *
from hardware import I2C, Pin, RGB
from base import AtomicEchoBase


RATE = 16000        # samples per second
CHANNELS = AtomicEchoBase.STEREO
TONE1 = 4000        # pitch of the first beep (Hz)
TONE2 = 1000        # pitch of the final beep (Hz)
TOLERANCE = 100     # how far off (Hz) still counts as a match
MIN_LEVEL = 300     # ignore anything quieter than this - set from your logger readings
CHUNK_MS = 100      # listen in 0.1 second pieces
HISTORY = 4         # how many recent chunks to remember

rgb = None
echo = None


def to_int16(lo, hi):
    v = lo | (hi << 8)
    if v >= 32768:
        v -= 65536
    return v


def analyse(buf):
    # Returns 1 for tone 1, 2 for tone 2, 0 for anything else
    total = 0
    crossings = 0
    prev = 0
    frames = 0
    for i in range(0, len(buf) - 3, 4):
        v = to_int16(buf[i], buf[i + 1]) + to_int16(buf[i + 2], buf[i + 3])
        total += abs(v)
        if (v >= 0) != (prev >= 0):
            crossings += 1
        prev = v
        frames += 1
    level = total // frames
    pitch = crossings * 1000 // (2 * CHUNK_MS)

    if level < MIN_LEVEL:
        return 0                     # too quiet to be a beep
    if abs(pitch - TONE1) <= TOLERANCE:
        print("tone 1 - pitch", pitch, "level", level)
        return 1
    if abs(pitch - TONE2) <= TOLERANCE:
        print("tone 2 - pitch", pitch, "level", level)
        return 2
    return 0


def listen():
    # Keeps listening until tone 1 is followed by tone 2
    recent = []                      # created fresh every time listen() runs
    while True:
        gc.collect()
        echo.record(rate=RATE, bits=16, channel=CHANNELS, duration=CHUNK_MS)
        recent.append(analyse(echo.pcm_buffer))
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