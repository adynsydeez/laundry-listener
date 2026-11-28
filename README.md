# laundry-listener

An M5Stack Atom Lite with an Atomic Echo Base that listens for the "done" jingle from my girlfriend's dryer and washing machine. When it hears the jingle, it sends a push notification through [ntfy](https://ntfy.sh).

It works by listening for the dryer jingle's last two notes (`DRYER_TONE1` and `DRYER_TONE2`) and the washing machine's one (`WASH_TONE`) with a Goertzel filter. Goertzel is a cheap way to measure how strong a single frequency is.

## Files

| File | Runs on | Purpose |
| --- | --- | --- |
| `main.py` | Atom (UIFlow2 / MicroPython) | Listens for the jingle and sends the notification |
| `detect_beep.py` | PC | Finds the beep frequencies in a recording of your machine |
| `ntfy_secrets.example.py` | Atom | Template for your private ntfy topic |

## Setup

1. **Install the PC tools**

   ```sh
   python -m venv .venv
   .venv/bin/pip install -r requirements.txt
   ```

2. **Find your machine's tones.** Record the end-of-cycle jingle as a `.wav` file, then run:

   ```sh
   .venv/bin/python detect_beep.py recording.wav --plot
   ```

   For a jingle with different notes (like the dryer), copy its last two frequencies into `DRYER_TONE1` and `DRYER_TONE2` in `main.py`. For repeated beeps at one pitch (like the washing machine), copy that frequency into `WASH_TONE`. If the spectrogram shows a second line at exactly double the frequency, that's an overtone of the same beep, so use the lower one.

3. **Choose an ntfy topic**

   ```sh
   cp ntfy_secrets.example.py ntfy_secrets.py
   ```

   Edit `ntfy_secrets.py` and set `NTFY_TOPIC` to a long, random name. Anyone who knows the name can read the notifications. This file is gitignored. Then subscribe to the topic in the ntfy app on your phone.

4. **Flash the Atom.** It needs UIFlow2 firmware with WiFi already configured.

   ```sh
   .venv/bin/mpremote connect /dev/ttyUSB0 cp main.py :/flash/main.py + cp ntfy_secrets.py :/flash/ntfy_secrets.py
   .venv/bin/mpremote connect /dev/ttyUSB0 reset
   ```

   `main.py` starts at power-on only when the `boot_option` setting is `2`, which connects to WiFi and then runs `main.py`. If yours is set to something else, run:

   ```sh
   .venv/bin/mpremote connect /dev/ttyUSB0 exec "import esp32; n=esp32.NVS('uiflow'); n.set_u8('boot_option', 2); n.commit()"
   ```

## Usage

Power on the Atom. The LED stays off until you pick which machine to wait for. Each button press moves to the next mode:

| Presses | LED | Waits for |
| --- | --- | --- |
| 1 | Blue | Washing machine |
| 2 | Orange | Dryer |
| 3 | Purple | Both |
| 4 | Off | Nothing |

Only the machines in the current mode send a notification, so other people's loads won't ping you. When a machine finishes, the Atom sends "Washing's done!" or "Dryer's done!" and drops that machine from the mode. In "both" mode, the LED changes to the colour of the machine it's still waiting for. Once everything you picked has finished, the LED turns green. Press again to start the next load.

To watch the debug output, run `.venv/bin/mpremote connect /dev/ttyUSB0`. Set `DEBUG = True` in `main.py` to print every chunk's numbers. It slows each chunk down, so leave it off normally.

## License

MIT
