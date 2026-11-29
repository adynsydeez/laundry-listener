import os, sys
import time
import gc
import math
import json
import esp32
import network
import machine

import M5
from M5 import *
from hardware import I2C, Pin, RGB
from base import AtomicEchoBase

import requests2

from ntfy_secrets import NTFY_TOPIC   # kept out of git, see ntfy_secrets.example.py


# ---- Notification ------------------------------------------------------------
DRYER_MESSAGE = "Dryer's done!"
WASH_MESSAGE = "Washing's done!"
NOTIFY_TRIES = 3      # attempts per notification before giving up (the last one restarts WiFi)
HTTP_TIMEOUT_S = 10   # give up on a request that hangs this long
WIFI_WAIT_S = 10      # how long to wait for WiFi to reconnect
DEBUG = False         # print every chunk's numbers (slows each chunk down, so leave off normally)
LOG = True            # save events and a per-minute summary to LOG_FILE, to check on the PC later
LOG_CHUNKS = False    # also save individual chunks, for tuning. Leave off normally: the hundreds of
                      # small entries break up memory until HTTPS can't get enough to send
                      # (notifications fail with ENOMEM)
LOG_FILE = "/flash/listen_log.txt"
PREV_LOG_FILE = "/flash/listen_log_prev.txt"   # the session before, so starting a new one doesn't lose it
LOG_EVERY_S = 15      # rewrite the log this often, so unplugging loses at most this much
CRASH_FILE = "/flash/crash_log.txt"   # tracebacks of any errors, kept across power-offs
PENDING_FILE = "/flash/pending.json"  # notification waiting to be sent after a restart
MAX_ERRORS = 5        # restart the Atom after this many errors in a row

# ---- Audio setup (fixes found by testing) ----------------------------------
RATE = 16000          # samples per second
CHANNELS = AtomicEchoBase.STEREO
BITS = 32             # the codec expects 32-bit samples; 16-bit makes it run at half speed
FRAME_BYTES = 8       # one stereo frame = 4 bytes left + 4 bytes right
CODEC = 0x18          # the codec chip's I2C address
MIC_PGA = 0x1A        # register 0x14: analog mic gain (0x10 lowest .. 0x1A max)
ADC_VOLUME = 0xBF     # register 0x17: digital gain. 0xBF = no boost; the driver's 0xFF overloads

# ---- Detection settings ------------------------------------------------------
# Dryer: a short jingle ending 6285 Hz -> 4990 Hz, with the last note held about 0.5 s.
# Its start-up chime has the same two notes, but there the 4990 Hz one is only 80 ms,
# so the detector goes by how long the last note lasts.
DRYER_TONE1 = 6285    # second-to-last note of the dryer jingle (Hz), about 145 ms long
DRYER_TONE2 = 4990    # last note of the dryer jingle (Hz), about 560 ms long
DRYER2_RUN = 2        # tone 1 then tone 2 for this many chunks in a row: detected
DRYER2_ALONE_RUN = 4  # tone 2 alone for this many chunks in a row also counts
                      # (tone 1 is short and sometimes falls between chunks)
# Washing machine: five ~0.6 s beeps at one pitch, about one per second.
# (Its 6639 Hz line in the spectrogram is just an overtone of this note.)
WASH_TONE = 3319
WASH_BEEPS = 3        # need this many separate beeps...
WASH_WINDOW_S = 5     # ...within this many seconds
BEEP_GAP_MS = 250     # silence longer than this between wash-tone chunks starts a new beep
COOLDOWN_S = 5        # after detecting a machine, ignore it this long (the rest of its jingle)

MIN_LEVEL = 60        # ignore chunks quieter than this (a quiet room measures 25-50; the washer's beeps 70-250)
MIN_STRENGTH = 0.08   # tone's share of the high-passed sound (0 to 1); real beeps score 0.6+, background under 0.03
CHUNK_MS = 50         # listen in 0.05 s pieces - tolerates about ±13 Hz of pitch wobble
HISTORY = 6           # how many recent chunks to remember for the dryer jingle

# What analyse() returns for each chunk
NONE, DRYER1, DRYER2, WASH = 0, 1, 2, 3

# ---- Modes: each button press moves to the next one --------------------------
# Only the machines in the current mode send a notification, so someone else's load
# finishing doesn't ping you. A machine drops out of the mode once it has finished.
WASHER, DRYER = "washer", "dryer"
MESSAGES = {WASHER: WASH_MESSAGE, DRYER: DRYER_MESSAGE}
MODES = [(), (WASHER,), (DRYER,), (WASHER, DRYER)]
COLOURS = {
    (): 0x000000,                # off: not listening
    (WASHER,): 0x0000FF,         # blue: waiting for the washer
    (DRYER,): 0xFF6000,          # orange: waiting for the dryer
    (WASHER, DRYER): 0x8000FF,   # purple: waiting for both
}
DONE_COLOUR = 0x00FF00           # green: everything you were waiting for has finished

rgb = None
echo = None
i2c1 = None
last = (0, 0.0, 0.0, 0.0)  # (level, dryer1, dryer2, wash) strengths of the most recent chunk
armed = ()                 # the machines we're currently waiting for (one of MODES)
log = None                 # Log for the current listening session
recent = []                # last few chunk results, for the dryer jingle
dryer2_run = 0             # how many chunks in a row have had dryer tone 2
dryer_last = None          # when (ms) the dryer was last detected, for the cooldown
wash_beeps = []            # when (ms) each recent washer beep started
wash_last = None           # when (ms) the wash tone was last heard
wash_detected = None       # when (ms) the washer was last detected, for the cooldown
chunk_count = 0            # chunks heard so far, for spacing out gc.collect()


def to_int16(lo, hi):
    v = lo | (hi << 8)
    if v >= 32768:
        v -= 65536
    return v


def make_coeff(freq):
    # Sets the "swing's" natural rhythm for this frequency
    omega = 2 * math.pi * freq / RATE
    return 2 * math.cos(omega)

COEFF1 = make_coeff(DRYER_TONE1)
COEFF2 = make_coeff(DRYER_TONE2)
COEFF3 = make_coeff(WASH_TONE)


def analyse(buf):
    # Returns DRYER1, DRYER2 or WASH for whichever tone is present, NONE for anything else
    global last
    t0 = time.ticks_ms()
    a1 = b1 = 0.0
    a2 = b2 = 0.0
    a3 = b3 = 0.0
    energy = 0.0        # energy of the high-passed sound (used for strength)
    raw_energy = 0      # energy of the original sound (used for level)
    n = 0
    prev_raw = to_int16(buf[2], buf[3])   # start from the first sample

    # Each 32-bit sample is 4 bytes; the real audio is in the top 2 (positions +2 and +3).
    # Left and right are identical, so only the left one is used.
    for i in range(0, len(buf) - FRAME_BYTES + 1, FRAME_BYTES):
        raw = to_int16(buf[i + 2], buf[i + 3])
        x = raw - prev_raw          # high-pass: keep only the change since the last sample
        prev_raw = raw

        s = x + COEFF1 * a1 - b1
        b1 = a1
        a1 = s
        s = x + COEFF2 * a2 - b2
        b2 = a2
        a2 = s
        s = x + COEFF3 * a3 - b3
        b3 = a3
        a3 = s

        energy += x * x
        raw_energy += raw * raw
        n += 1

    if energy == 0:
        last = (0, 0.0, 0.0, 0.0)
        return NONE

    scale = energy * n / 2
    strength1 = (a1**2 + b1**2 - COEFF1 * a1 * b1) / scale
    strength2 = (a2**2 + b2**2 - COEFF2 * a2 * b2) / scale
    strength3 = (a3**2 + b3**2 - COEFF3 * a3 * b3) / scale
    level = int(math.sqrt(raw_energy / n))
    last = (level, strength1, strength2, strength3)

    took = time.ticks_diff(time.ticks_ms(), t0)
    if DEBUG:
        print("level", level, "d1 %.2f" % strength1, "d2 %.2f" % strength2,
              "w %.2f" % strength3, "took", took, "ms")

    if level < MIN_LEVEL:
        return NONE                  # too quiet to be a beep
    best = max(strength1, strength2, strength3)
    if best <= MIN_STRENGTH:
        return NONE
    if best == strength1:
        return DRYER1
    if best == strength2:
        return DRYER2
    return WASH


class Log:
    # Remembers what the mic heard during one listen() so the thresholds can be tuned
    # from real numbers. Everything is kept small because the Atom has little memory.
    HINT = 0.03          # a chunk with a tone stronger than this is worth noting
    KEEP = 150           # how many noteworthy chunks to keep (the newest ones)
    TOP = 20             # also keep this many of the strongest chunks, so noise can't push them out

    def __init__(self):
        try:
            os.rename(LOG_FILE, PREV_LOG_FILE)   # keep the last session's log
        except OSError:
            pass                                 # no log yet
        self.start = time.ticks_ms()
        self.chunks = 0
        self.minutes = []            # per minute: [chunks, max level, max d1, max d2, max w]
        self.hints = []              # newest noteworthy chunks: (seconds, level, d1, d2, w, result)
        self.top = []                # strongest chunks so far, same layout
        self.events = []             # mode changes and detections, as text
        self.last_write = self.start

    def event(self, text):
        secs = time.ticks_diff(time.ticks_ms(), self.start) / 1000
        self.events.append("%.0f s: %s" % (secs, text))
        self.write("listening")

    def add(self, result):
        level, s1, s2, s3 = last
        secs = time.ticks_diff(time.ticks_ms(), self.start) / 1000
        self.chunks += 1
        minute = int(secs // 60)
        while len(self.minutes) <= minute:
            self.minutes.append([0, 0, 0.0, 0.0, 0.0])
        m = self.minutes[minute]
        m[0] += 1
        m[1] = max(m[1], level)
        m[2] = max(m[2], s1)
        m[3] = max(m[3], s2)
        m[4] = max(m[4], s3)
        best = max(s1, s2, s3)
        if LOG_CHUNKS and (best > self.HINT or result):
            entry = (secs, level, s1, s2, s3, result)
            self.hints.append(entry)
            if len(self.hints) > self.KEEP:
                self.hints.pop(0)
            if len(self.top) < self.TOP:
                self.top.append(entry)
            else:
                weakest = min(range(self.TOP), key=lambda i: max(self.top[i][2:5]))
                if best > max(self.top[weakest][2:5]):
                    self.top[weakest] = entry
        if time.ticks_diff(time.ticks_ms(), self.last_write) > LOG_EVERY_S * 1000:
            self.write("listening")

    def write(self, status):
        self.last_write = time.ticks_ms()
        secs = time.ticks_diff(self.last_write, self.start) / 1000
        row = "%.2f %d %.2f %.2f %.2f %d\n"
        try:
            with open(LOG_FILE, "w") as f:
                f.write("status %s after %.0f s, %d chunks\n" % (status, secs, self.chunks))
                f.write("settings MIN_LEVEL %d MIN_STRENGTH %.2f DRYER_TONE1 %d DRYER_TONE2 %d "
                        "DRYER2_RUN %d/%d WASH_TONE %d WASH_BEEPS %d in %d s\n"
                        % (MIN_LEVEL, MIN_STRENGTH, DRYER_TONE1, DRYER_TONE2, DRYER2_RUN,
                           DRYER2_ALONE_RUN, WASH_TONE, WASH_BEEPS, WASH_WINDOW_S))
                f.write("result codes: 1 dryer tone 1, 2 dryer tone 2, 3 wash tone\n")
                f.write("\n# events\n")
                for e in self.events:
                    f.write(e + "\n")
                f.write("\n# per minute: minute chunks max_level max_d1 max_d2 max_w\n")
                for i, m in enumerate(self.minutes):
                    f.write("%d %d %d %.2f %.2f %.2f\n" % (i, m[0], m[1], m[2], m[3], m[4]))
                if not LOG_CHUNKS:
                    return
                f.write("\n# strongest chunks: seconds level d1 d2 w result\n")
                for h in sorted(self.top):
                    f.write(row % h)
                f.write("\n# newest chunks with a tone over %.2f: seconds level d1 d2 w result\n" % self.HINT)
                for h in self.hints:
                    f.write(row % h)
        except OSError as e:
            print("log write failed:", e)


def hear():
    # Listens to one chunk; returns WASHER or DRYER if that machine just finished, else None
    global recent, dryer2_run, dryer_last, wash_beeps, wash_last, wash_detected, chunk_count
    chunk_count += 1
    if chunk_count % 10 == 0:
        gc.collect()             # not every chunk: it's slow, and audio is missed meanwhile
    # echo.mic reads the next chunk from the already-running mic, without
    # re-configuring the codec each time (which caused silent gaps)
    echo.mic.record(rate=RATE, bits=BITS, channel=CHANNELS, duration=CHUNK_MS)
    result = analyse(echo.mic.pcm_buffer)
    if log:
        log.add(result)

    # Dryer: tone 1 then tone 2 held for a couple of chunks, or tone 2 held longer on its own
    now = time.ticks_ms()
    recent.append(result)
    if len(recent) > HISTORY:
        recent.pop(0)
    dryer2_run = dryer2_run + 1 if result == DRYER2 else 0
    with_tone1 = dryer2_run >= DRYER2_RUN and DRYER1 in recent[:-dryer2_run]
    if (with_tone1 or dryer2_run >= DRYER2_ALONE_RUN) and (
            dryer_last is None or time.ticks_diff(now, dryer_last) > COOLDOWN_S * 1000):
        recent = []
        dryer2_run = 0
        dryer_last = now
        return DRYER

    # Washing machine: enough separate beeps within the last few seconds.
    # Counting beeps rather than chunks means it doesn't matter how fast the loop runs.
    if result == WASH:
        if wash_last is None or time.ticks_diff(now, wash_last) > BEEP_GAP_MS:
            wash_beeps.append(now)   # tone came back after a gap: a new beep
        wash_last = now
    while wash_beeps and time.ticks_diff(now, wash_beeps[0]) > WASH_WINDOW_S * 1000:
        wash_beeps.pop(0)
    if len(wash_beeps) >= WASH_BEEPS and (
            wash_detected is None or time.ticks_diff(now, wash_detected) > COOLDOWN_S * 1000):
        wash_beeps = []
        wash_last = None
        wash_detected = now
        return WASHER
    return None


def notify(which, remaining):
    # HTTPS needs a ~17 KB unbroken block of the chip's memory, and after a while of
    # listening there's rarely one left (notifications failed with ENOMEM). So instead of
    # sending now, save what to send and restart; send_pending() sends it right after
    # boot, while memory is fresh, then carries on waiting for any remaining machines.
    print(MESSAGES[which], "- restarting to send")
    with open(PENDING_FILE, "w") as f:
        f.write(json.dumps({"notify": which, "armed": list(remaining)}))
    if log:
        log.event(which + " finished - restarting to send")
        log.write("restarting to send")
    if echo is not None:
        echo.deinit()
    machine.reset()


def take_pending():
    # Returns the notification saved by notify() before the restart, or None.
    # The file is removed before sending, so a crash while sending can't cause a restart loop.
    try:
        with open(PENDING_FILE) as f:
            pending = json.loads(f.read())
        os.remove(PENDING_FILE)
        return pending
    except (OSError, ValueError):
        return None


def send_pending(pending):
    # Runs at boot, before the mic starts, so HTTPS has plenty of memory
    global log
    which = pending["notify"]
    if LOG:
        log = Log()                      # moves the pre-restart log to PREV_LOG_FILE
        log.event("restarted to send: " + which)
    rgb.fill_color(COLOURS[(which,)])
    send(MESSAGES[which])


def send(message):
    for attempt in range(1, NOTIFY_TRIES + 1):
        # last try: switch the WiFi radio off and on first, in case it's stuck
        wifi = check_wifi(restart=attempt == NOTIFY_TRIES)
        gc.collect()
        free = idf_free()
        try:
            r = requests2.post("https://ntfy.sh/" + NTFY_TOPIC, data=message,
                               timeout=HTTP_TIMEOUT_S)
            status = r.status_code
            r.close()
            if log:
                log.event("notified (try %d, status %d, %d bytes free, wifi %s)"
                          % (attempt, status, free, wifi))
            return
        except Exception as e:
            # keep listening for any other machine even if this notification failed
            text = "notification failed (try %d, %d bytes free, wifi %s): %s %s" % (
                attempt, free, wifi, type(e).__name__, e)
            print(text)
            if log:
                log.event(text)
            time.sleep_ms(1000)


def check_wifi(restart=False):
    # Makes sure WiFi is connected, reconnecting with the saved settings if not.
    # Returns a short description for the log.
    w = network.WLAN(network.STA_IF)
    try:
        if restart:
            w.active(False)
            time.sleep_ms(500)
            w.active(True)
        if not w.isconnected():
            w.connect()
            start = time.ticks_ms()
            while not w.isconnected() and time.ticks_diff(time.ticks_ms(), start) < WIFI_WAIT_S * 1000:
                time.sleep_ms(200)
    except OSError as e:
        return "error %s" % e
    if w.isconnected():
        return ("restarted, " if restart else "") + "signal %d dBm" % w.status("rssi")
    return "not connected (status %d)" % w.status()


def idf_free():
    # Free bytes in the chip's own memory, which is what HTTPS uses
    return sum(b[1] for b in esp32.idf_heap_info(esp32.HEAP_DATA))


def set_gains():
    i2c1.writeto_mem(CODEC, 0x14, bytes([MIC_PGA]))       # override the driver's max gains
    i2c1.writeto_mem(CODEC, 0x17, bytes([ADC_VOLUME]))


def set_mode(mode, finished=False):
    # Switches to a new mode (a tuple from MODES) and shows it on the LED
    global armed, log, recent, dryer2_run, dryer_last, wash_beeps, wash_last, wash_detected
    was_listening = bool(armed)
    armed = mode
    rgb.fill_color(DONE_COLOUR if finished and not mode else COLOURS[mode])
    if mode and not was_listening:
        recent, wash_beeps = [], []          # start fresh, nothing from before counts
        dryer2_run, dryer_last, wash_last, wash_detected = 0, None, None, None
        if log is None:                      # (after a send-restart, send_pending() made one)
            log = Log() if LOG else None
    if log:
        log.event("mode: " + (" + ".join(mode) if mode else "off"))
        if not mode:
            log.write("finished" if finished else "turned off")
            log = None
    print("Mode:", " + ".join(mode) if mode else "off")


def loop():
    M5.update()
    if BtnA.wasPressed():
        set_mode(MODES[(MODES.index(armed) + 1) % len(MODES)])
    if not armed:
        time.sleep_ms(20)
        return
    which = hear()
    if which is None:
        return
    if which in armed:
        notify(which, tuple(m for m in armed if m != which))   # restarts the Atom
    elif log:
        log.event(which + " finished - not in this mode, ignored")


def setup():
    global rgb, echo, i2c1
    M5.begin()
    rgb = RGB()
    rgb.set_brightness(30)
    pending = take_pending()
    if pending:
        send_pending(pending)            # before the mic starts, while memory is fresh
    i2c1 = I2C(1, scl=Pin(21), sda=Pin(25), freq=100_000)
    echo = AtomicEchoBase(i2c1, address=0x18, i2s_port=1, sample_rate=RATE,
                          i2s_sck=33, i2s_ws=19, i2s_di=23, i2s_do=22)
    echo.set_volume(0)
    set_gains()
    # One full record() sets everything up once: mutes the speaker, configures the
    # codec's clock and starts the mic
    echo.record(rate=RATE, bits=BITS, channel=CHANNELS, duration=CHUNK_MS)
    if pending:
        # carry on with whatever was still armed before the restart (green if nothing)
        remaining = tuple(m for m in (WASHER, DRYER) if m in pending["armed"])
        set_mode(remaining, finished=True)
    else:
        rgb.fill_color(COLOURS[()])
    print("Ready - press the button to pick which machine to wait for")


def log_crash(e):
    # Saves an error's full traceback, since nobody sees the console when on wall power
    try:
        mode = "a"
        try:
            if os.stat(CRASH_FILE)[6] > 8000:
                mode = "w"               # start over rather than fill the flash
        except OSError:
            pass
        with open(CRASH_FILE, mode) as f:
            f.write("--- %d s after power-on, mode %s\n" % (time.ticks_ms() // 1000, armed))
            sys.print_exception(e, f)
    except OSError:
        pass


def run():
    errors = 0                           # errors in a row
    while True:
        try:
            loop()
            errors = 0
        except KeyboardInterrupt:
            raise
        except Exception as e:
            # Keep listening instead of dying with the LED stuck on its last colour
            sys.print_exception(e)
            log_crash(e)
            if log:
                log.event("error: %s %s" % (type(e).__name__, e))
            errors += 1
            if errors >= MAX_ERRORS:
                machine.reset()          # something is badly stuck; start fresh
            time.sleep_ms(500)


def main():
    # Called by main.py at power-on
    try:
        setup()
        run()
    except (Exception, KeyboardInterrupt) as e:
        if not isinstance(e, KeyboardInterrupt):
            log_crash(e)                 # setup() itself failed
        if echo is not None:
            echo.deinit()            # release the mic and speaker for the next run
        try:
            from utility import print_error_msg
            print_error_msg(e)
        except ImportError:
            print("please update to latest firmware")
