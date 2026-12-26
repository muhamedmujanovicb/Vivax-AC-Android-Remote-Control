# Phone Remote for a Vivax Air Conditioner

Turns a spare Android phone with an infrared (IR) blaster into a Wi-Fi remote for a Vivax air conditioner. The spare phone stays in the room and sends the IR signals. Any other phone on the same Wi-Fi opens the control page in its browser and uses it like an app.

I built it because my air conditioner has no Wi-Fi, and I wanted a modern interface for it without buying extra hardware. An old Redmi Note 9 Pro already had everything it needed. I did the setup and tried it on my own air conditioner.

![The Klima interface while cooling, while heating, and in dark mode](Klima%20preview.png)

---

## Features

**Climate control**
- Temperature from 17 to 30 °C, set by dragging the colored area or with the + and − buttons
- Five modes: Auto, Cool, Dry, Heat and Fan
- Fan speed: Auto, Low, Medium and High (always Auto in the Auto and Dry modes)
- Buttons for swing, louver position, turbo, sleep and the display light on the unit

**Timer**
- Turns the air conditioner on or off after 30 minutes, or after 1, 2, 4, 8 or 12 hours
- Saved to a file, so it is kept if the program is restarted
- Cancelled automatically if the same change is made by hand first

**Interface**
- The color shows the mode and the fill height shows the temperature
- Light and dark theme, following the phone's setting
- Several phones can be used at the same time and stay in sync
- Clear messages when the signal can't be sent or the spare phone can't be reached

---

## How it works

1. **The control page** opens on any phone on the same Wi-Fi. Quick changes are grouped, so dragging the temperature sends one signal and not ten.
2. **The program** runs in Termux on the spare phone. It checks the request, works out the full state of the air conditioner and builds the matching IR signal.
3. **The IR blaster** sends the signal through the Termux:API add-on. The new state is saved only if the signal was sent without an error.

```mermaid
sequenceDiagram
    participant P as Any phone (browser)
    participant S as Spare phone (klima.py)
    participant A as Air conditioner
    P->>S: Cool, 22 °C, fan on Auto
    S->>S: Check the values and build the signal
    S->>A: IR signal at 38 kHz
    A-->>A: Beeps and applies the settings
    S-->>P: New state, or what went wrong
```

### Signals
An air conditioner remote doesn't send "one degree warmer". Every normal press sends the complete state: mode, temperature and fan speed. It does the same, so the next change in the app always sets everything again.

Midea-type units use one of two signals, and the program supports both:

- **Signal A (Coolix):** 24 bits. Every byte is followed by its inverse, and the message is sent twice.
- **Signal B (Midea):** 48 bits with a checksum. The whole message is followed by its inverse.

The app starts with Signal A and asks if the air conditioner beeped. If it didn't, it switches to the other signal and tries again.

```mermaid
stateDiagram-v2
    direction LR
    [*] --> SignalA: first signal is sent
    SignalA --> Saved: it beeped
    SignalA --> SignalB: no beep
    SignalB --> Saved: it beeped
    SignalB --> CheckAim: no beep
    CheckAim --> SignalA: try again
```

The signals were compared with the output of the IRremoteESP8266 library for all 392 combinations of signal type, mode, fan speed and temperature, and the pulses match.

---

## Compatibility

**Tested with**
- **Air conditioner:** Vivax ACP-12CH35AEX
- **Original remote:** RG57B/BGE
- **Spare phone:** Xiaomi Redmi Note 9 Pro
- **Control phone:** Samsung Galaxy S21 5G

Other Midea-based units may work too, because many brands use the same signals. A quick way to check is the Mi Remote app on a Xiaomi phone: if the air conditioner reacts to a Midea remote there, it is worth trying it.

---

## Technologies
- **Backend:** Python 3, standard library only (`http.server`, `threading`, `subprocess`, `json`)
- **Frontend:** HTML, CSS and JavaScript without a framework, served from the same file
- **Storage:** one small JSON file on the spare phone
- **Platform:** Termux and Termux:API on Android

---

## Structure
The whole project is one file, so it can be copied to a phone and started with one command.

```
klima.py
├── Infrared signals   Codes and timings for Signal A and Signal B
├── State              Current settings, validation, saving and loading
├── Timers             Background thread that turns the unit on or off
├── Web page           The interface, with the font and icon built in
└── Web server         Serves the page and handles the requests
```

### Requests
- `GET /api/state` returns the current settings
- `POST /api/set` changes power, mode, temperature or fan speed
- `POST /api/action` sends swing, louver, turbo, sleep or display
- `POST /api/timer` sets or cancels the timer
- `POST /api/signal` chooses Signal A or Signal B

---

## Getting started
Requirements: an Android phone with an IR blaster that can stay in the room, and Wi-Fi.

1. On the spare phone, install **Termux** and **Termux:API** from [F-Droid](https://f-droid.org). Both must come from the same source.
2. Download `klima.py` to the phone's Downloads folder.
3. Open Termux and run these commands one at a time:

```bash
pkg update
pkg install python termux-api

termux-setup-storage
cp ~/storage/downloads/klima.py ~/

python ~/klima.py
```

4. Termux shows an address such as `http://192.168.x.x:8080`. Open it on any phone on the same Wi-Fi.
5. Point the top edge of the spare phone at the air conditioner, press **Turn on** and answer the question about the beep.

The storage permission is only needed to copy the file. It can be turned off in the Android settings afterwards.

### Keeping it running
- Leave the spare phone on a charger, connected to Wi-Fi and with a clear view of the air conditioner.
- Set the battery saver to **No restrictions** for Termux and Termux:API. Xiaomi phones may close them otherwise.
- The screen can be off, but Termux has to stay open in the background.
- To stop the program, press Ctrl+C in Termux.

---

## Limitations
- IR works in one direction. If someone uses the original remote, the app doesn't know about it until the next change is made in the app.
- Swing, turbo, sleep and display are simple button presses, so the app can't show if they are currently on.
- The control page works only on the home Wi-Fi.
- The program has to be started again after the spare phone restarts.

**Security:** the control page has no password, so anyone on the same Wi-Fi who knows the address can control the air conditioner. Use it only on a home network and don't open the port to the internet.

---

## Credits
- Signal codes and timings are based on [IRremoteESP8266](https://github.com/crankyoldgit/IRremoteESP8266) (LGPL-2.1)
- The font is Sofia Sans (SIL Open Font License 1.1)

This is a personal project and is not connected with Vivax, Midea or Xiaomi.
