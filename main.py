# main.py — ESP32 MicroPython
# Integrated: White-noise sound machine + WS2812B night light + ST7789 clock + Web UI + Button
#
# Hardware:
# - ESP32 (classic WROOM assumed)
# - MAX98357A I2S class-D amp (DIN/BCLK/LRCK + 5V/GND -> speaker)
# - WS2812B ring (5V + GND + DATA)
# - ST7789 240x240 SPI display (3.3V logic)
# - 1 momentary button to GND (internal pull-up)
#
# Short press: toggle light
# Long press:  toggle sound
#
# Web UI:
#   GET  /              -> control page
#   GET  /api/state     -> JSON state
#   POST /api/light/toggle
#   POST /api/light/brightness  {"brightness":0..255}
#   POST /api/light/color       {"color":"#rrggbb"}
#   POST /api/light/mode        {"mode":"solid|warm|cool|rainbow|flash"}
#   POST /api/sound/toggle
#   POST /api/sound/volume      {"volume":0..255}
#   POST /api/display/brightness {"brightness":0..255}

import time
import urandom
import network
import ujson
import uasyncio as asyncio
import gc
import usocket as socket
import ustruct as struct
from machine import Pin, I2S, PWM, SPI, RTC

# ---------------- USER CONFIG ----------------
WIFI_SSID = "Mosby2"
WIFI_PASS = "Tf2241994!"

# Timezone offset seconds. MST = UTC-7. (If you want DST, we can add it.)
TZ_OFFSET = -7 * 3600

# ---------------- PIN MAP (Seeed XIAO ESP32-C3) ----------------
# I2S -> MAX98357A
PIN_I2S_BCLK = 21  # D6
PIN_I2S_LRCK = 20  # D7
PIN_I2S_DOUT = 2   # D0 -> DIN on amp

# WS2812B ring
PIN_LED_DATA = 6   # D4

# Button
PIN_BUTTON = 7   # D5 to GND, uses internal pull-up

# ST7789 SPI
PIN_TFT_SCK  = 8   # D8 (SCL)
PIN_TFT_MOSI = 10  # D10 (SDA/MOSI)
PIN_TFT_CS   = None  # no CS pin exposed on your display
PIN_TFT_DC   = 5   # D3
PIN_TFT_RST  = 3   # D1
PIN_TFT_BL   = 4   # D2 backlight PWM

# ---------------- FEATURE CONFIG ----------------
LED_COUNT = 12          # set to match your ring
BASE_COLOR = (255, 140, 60)  # warmer by default
WARM_COLOR = (255, 140, 60)
COOL_COLOR = (200, 220, 255)
FLASH_COLOR = (255, 255, 255)

DISP_SPI_POLARITY = 1
DISP_SPI_PHASE = 1
DISP_SPI_ID = 1

SAMPLE_RATE = 16000      # lower rate = fewer underruns on C3
SAMPLES_PER_CHUNK = 2048 # larger chunks = fewer writes

DEBOUNCE_MS = 35
LONGPRESS_MS = 900
POST_LONGPRESS_LOCKOUT_MS = 400

HTTP_PORT = 80
TIME_STATE_FILE = "time.dat"
STATE_FILE = "state.json"
NTP_HOST = "129.6.15.28"
WIFI_RETRY_MS = 10000

# ---------------- STATE ----------------
state = {
    "light_on": False,
    "light_brightness": 32,    # 0..255
    "light_color": None,       # hex string like "#ffa050"
    "light_mode": "solid",     # solid | warm | cool | rainbow | flash
    "light_warmth": 200,       # 0..255 (cool -> warm)
    "sound_on": False,
    "volume": 20,              # 0..255
    "sound_tone": 200,         # 0..255 (bright -> bassy)
    "display_brightness": 40,  # 0..255
    "alarm_evening": "18:45",  # warm+sound on
    "alarm_morning": "07:00",  # light green, sound stays on
    "alarm_off": "09:30",      # auto-off
}
DEFAULT_STATE = dict(state)

# runtime
_current_vol = 0
_last_button_event_ms = 0
_lowpass = 0
_wlan = None
audio = None
_buf = None

print("boot: main.py starting")

# ---------------- LED (NeoPixel) ----------------
try:
    import neopixel
    np = neopixel.NeoPixel(Pin(PIN_LED_DATA, Pin.OUT), LED_COUNT)
except Exception as e:
    np = None

def clamp_u8(x):
    try:
        x = int(x)
    except:
        x = 0
    if x < 0: return 0
    if x > 255: return 255
    return x

def set_rtc_from_epoch(epoch):
    t = time.localtime(epoch)
    # RTC expects weekday 1-7 (Mon=1). time.localtime gives 0-6.
    RTC().datetime((t[0], t[1], t[2], t[6] + 1, t[3], t[4], t[5], 0))

def load_time_from_file():
    try:
        with open(TIME_STATE_FILE, "r") as f:
            epoch = int(f.read().strip() or "0")
        if epoch > 0:
            set_rtc_from_epoch(epoch)
            print("time: restored")
    except Exception:
        pass

def save_time_to_file():
    try:
        with open(TIME_STATE_FILE, "w") as f:
            f.write(str(int(time.time())))
    except Exception:
        pass

def ntp_sync_once(timeout_s=1):
    # Minimal NTP sync with timeout to reduce audio stalls.
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(timeout_s)
        msg = bytearray(48)
        msg[0] = 0x1B
        s.sendto(msg, (NTP_HOST, 123))
        data = s.recv(48)
        s.close()
        if len(data) < 48:
            return False
        sec = struct.unpack("!I", data[40:44])[0] - 2208988800
        set_rtc_from_epoch(sec)
        save_time_to_file()
        return True
    except Exception:
        try:
            s.close()
        except Exception:
            pass
        return False

def load_state():
    try:
        with open(STATE_FILE, "r") as f:
            data = ujson.loads(f.read())
        for k in state:
            if k in data:
                state[k] = data[k]
        print("state: restored")
    except Exception:
        pass

def save_state():
    try:
        with open(STATE_FILE, "w") as f:
            f.write(ujson.dumps(state))
    except Exception:
        pass

def rgb_to_hex(rgb):
    r, g, b = rgb
    return "#{:02x}{:02x}{:02x}".format(clamp_u8(r), clamp_u8(g), clamp_u8(b))

def hex_to_rgb(s):
    if not s or len(s) != 7 or s[0] != "#":
        return BASE_COLOR
    try:
        r = int(s[1:3], 16)
        g = int(s[3:5], 16)
        b = int(s[5:7], 16)
        return (r, g, b)
    except:
        return BASE_COLOR

def scale_color(rgb, br):
    r, g, b = rgb
    r = (r * br) // 255
    g = (g * br) // 255
    b = (b * br) // 255
    return (r, g, b)

def mix_color(a, b, t):
    # t: 0..255
    t = clamp_u8(t)
    r = (a[0] * (255 - t) + b[0] * t) // 255
    g = (a[1] * (255 - t) + b[1] * t) // 255
    b = (a[2] * (255 - t) + b[2] * t) // 255
    return (r, g, b)

def wheel(pos):
    pos &= 255
    if pos < 85:
        return (pos * 3, 255 - pos * 3, 0)
    if pos < 170:
        pos -= 85
        return (255 - pos * 3, 0, pos * 3)
    pos -= 170
    return (0, pos * 3, 255 - pos * 3)

async def draw_text_scaled(text, x, y, scale):
    if tft is None or tft_font is None:
        return
    if scale < 1:
        scale = 1
    font = tft_font
    bytes_per_row = font.WIDTH // 8
    bytes_per_char = bytes_per_row * font.HEIGHT
    import st7789
    fg = st7789.WHITE

    for ch in text:
        code = ord(ch)
        if code < font.FIRST or code >= font.LAST:
            x += font.WIDTH * scale
            continue
        base = (code - font.FIRST) * bytes_per_char
        for row in range(font.HEIGHT):
            row_idx = base + row * bytes_per_row
            for col in range(font.WIDTH):
                byte = font.FONT[row_idx + (col // 8)]
                bit = 7 - (col % 8)
                if byte & (1 << bit):
                    tft.fill_rect(
                        x + col * scale,
                        y + row * scale,
                        scale,
                        scale,
                        fg
                    )
            if (row & 3) == 3:
                await asyncio.sleep_ms(0)
        x += font.WIDTH * scale

if state["light_color"] is None:
    state["light_color"] = rgb_to_hex(BASE_COLOR)

def apply_light():
    if np is None:
        return
    if not state["light_on"]:
        for i in range(LED_COUNT):
            np[i] = (0, 0, 0)
        np.write()
        return

    br = clamp_u8(state["light_brightness"])
    mode = state.get("light_mode", "solid")
    if mode == "warm":
        warmth = clamp_u8(state.get("light_warmth", 200))
        warmth = (warmth * warmth) // 255
        base = mix_color(COOL_COLOR, WARM_COLOR, warmth)
        r, g, b = scale_color(base, br)
    elif mode == "cool":
        r, g, b = scale_color(COOL_COLOR, br)
    elif mode == "solid":
        color = state.get("light_color") or rgb_to_hex(BASE_COLOR)
        r, g, b = scale_color(hex_to_rgb(color), br)
    else:
        return
    for i in range(LED_COUNT):
        np[i] = (r, g, b)
    np.write()

# ---------------- DISPLAY (ST7789) ----------------
tft = None
tft_font = None
bl_pwm = None

def apply_display_brightness():
    global bl_pwm
    if bl_pwm is None:
        return
    br = clamp_u8(state["display_brightness"])  # 0..255
    # PWM duty on ESP32 MicroPython is typically 0..1023
    duty = (br * 1023) // 255
    bl_pwm.duty(duty)

def init_display():
    global tft, tft_font, bl_pwm

    # Backlight PWM
    try:
        bl_pwm = PWM(Pin(PIN_TFT_BL, Pin.OUT), freq=1000, duty=0)
        apply_display_brightness()
    except:
        bl_pwm = None

    spi = SPI(
        DISP_SPI_ID,
        baudrate=40_000_000,
        polarity=DISP_SPI_POLARITY,
        phase=DISP_SPI_PHASE,
        sck=Pin(PIN_TFT_SCK),
        mosi=Pin(PIN_TFT_MOSI),
        miso=None
    )

    import st7789
    # Pick a font you upload. vga1_16x32 is a good “clock font”.
    try:
        import vga1_16x32 as font
    except Exception:
        tft = None
        tft_font = None
        return

    cs_pin = Pin(PIN_TFT_CS, Pin.OUT) if PIN_TFT_CS is not None else None

    tft = st7789.ST7789(
        spi,
        240,
        240,
        reset=Pin(PIN_TFT_RST, Pin.OUT),
        dc=Pin(PIN_TFT_DC, Pin.OUT),
        cs=cs_pin,
        rotation=3
    )
    tft_font = font
    tft.fill(st7789.BLACK)
    print("display: init ok")

def localtime_with_tz():
    # time.time() uses UTC after ntptime.settime(). Apply offset.
    return time.localtime(time.time() + TZ_OFFSET)

async def draw_time(time_str: str, ampm: str):
    # Update the full screen time display
    if tft is None or tft_font is None:
        return
    import st7789
    w = getattr(tft, "width", 240)
    h = getattr(tft, "height", 240)
    scale = 3
    text_w = len(time_str) * tft_font.WIDTH * scale
    text_h = tft_font.HEIGHT * scale
    x = max(0, (w - text_w) // 2)
    y = max(0, (h - text_h) // 2)
    tft.fill_rect(x, y, text_w, text_h, st7789.BLACK)
    await draw_text_scaled(time_str, x, y, scale)
    if ampm:
        am_w = len(ampm) * tft_font.WIDTH
        am_h = tft_font.HEIGHT
        am_x = max(0, w - am_w - 8)
        am_y = max(0, h - am_h - 8)
        tft.fill_rect(am_x, am_y, am_w, am_h, st7789.BLACK)
        tft.text(tft_font, ampm, am_x, am_y, st7789.WHITE, st7789.BLACK)

# ---------------- AUDIO (I2S -> MAX98357A) ----------------
def init_audio():
    global audio, _buf
    try:
        audio = I2S(
            0,
            sck=Pin(PIN_I2S_BCLK),
            ws=Pin(PIN_I2S_LRCK),
            sd=Pin(PIN_I2S_DOUT),
            mode=I2S.TX,
            bits=16,
            format=I2S.MONO,
            rate=SAMPLE_RATE,
            ibuf=SAMPLES_PER_CHUNK * 6,  # bytes; balance DMA heap vs buffering
        )
        _buf = bytearray(SAMPLES_PER_CHUNK * 2)  # 16-bit mono
        return True
    except Exception:
        audio = None
        _buf = None
        return False

def fill_noise(buf: bytearray, vol: int):
    global _lowpass
    vol = clamp_u8(vol)
    tone = clamp_u8(state.get("sound_tone", 200))
    lp_alpha = 1 + (tone * 7) // 255
    for i in range(0, len(buf), 2):
        x = urandom.getrandbits(16) - 32768
        # Low-pass to emphasize lower frequencies (airplane-like noise).
        _lowpass = int((_lowpass * (lp_alpha - 1) + x) / lp_alpha)
        x = _lowpass
        x = (x * vol) // 255
        buf[i] = x & 0xFF
        buf[i + 1] = (x >> 8) & 0xFF

async def audio_task():
    global _current_vol
    while audio is None:
        if init_audio():
            break
        await asyncio.sleep(2)
    while True:
        if state["sound_on"]:
            target = clamp_u8(state["volume"])

            # Gentle ramp to target
            if _current_vol < target:
                _current_vol += 1
            elif _current_vol > target:
                _current_vol -= 2

            fill_noise(_buf, _current_vol)
            audio.write(_buf)
        else:
            # Ramp down to avoid pop
            if _current_vol > 0:
                _current_vol = max(0, _current_vol - 4)
                fill_noise(_buf, _current_vol)
                audio.write(_buf)
            else:
                # quiet idle (avoid blocking I2S writes)
                await asyncio.sleep_ms(20)
                continue

        await asyncio.sleep_ms(1)

# ---------------- LED PATTERNS ----------------
async def led_task():
    rainbow_offset = 0
    flash_on = False
    while True:
        if np is None:
            await asyncio.sleep(1)
            continue
        if not state["light_on"]:
            await asyncio.sleep_ms(200)
            continue

        mode = state.get("light_mode", "solid")
        if mode == "rainbow":
            br = clamp_u8(state["light_brightness"])
            for i in range(LED_COUNT):
                color = wheel((i * 256 // LED_COUNT + rainbow_offset) & 255)
                np[i] = scale_color(color, br)
            np.write()
            rainbow_offset = (rainbow_offset + 2) & 255
            await asyncio.sleep_ms(50)
            continue
        if mode == "flash":
            br = clamp_u8(state["light_brightness"])
            if flash_on:
                color = scale_color(FLASH_COLOR, br)
                for i in range(LED_COUNT):
                    np[i] = color
            else:
                for i in range(LED_COUNT):
                    np[i] = (0, 0, 0)
            np.write()
            flash_on = not flash_on
            await asyncio.sleep_ms(250)
            continue

        await asyncio.sleep_ms(200)

# ---------------- ALARM SCHEDULE ----------------
def _parse_hhmm(s):
    try:
        parts = s.split(":")
        if len(parts) != 2:
            return None
        h = int(parts[0])
        m = int(parts[1])
        if 0 <= h <= 23 and 0 <= m <= 59:
            return (h, m)
    except:
        pass
    return None

async def alarm_task():
    last_hhmm = None
    while True:
        lt = localtime_with_tz()
        hhmm = "{:02d}:{:02d}".format(lt[3], lt[4])
        if hhmm != last_hhmm:
            last_hhmm = hhmm
            if hhmm == state.get("alarm_evening"):
                global _current_vol
                state["light_on"] = True
                state["light_mode"] = "warm"
                apply_light()
                state["sound_on"] = True
                _current_vol = 0
                save_state()
            elif hhmm == state.get("alarm_morning"):
                state["light_on"] = True
                state["light_mode"] = "solid"
                state["light_color"] = "#00ff00"
                apply_light()
                save_state()
            elif hhmm == state.get("alarm_off"):
                state["light_on"] = False
                state["sound_on"] = False
                apply_light()
                save_state()
        await asyncio.sleep(10)

# ---------------- BUTTON ----------------
btn = Pin(PIN_BUTTON, Pin.IN, Pin.PULL_UP)

async def button_task():
    global _last_button_event_ms, _current_vol

    while True:
        if btn.value() == 1:
            await asyncio.sleep_ms(10)
            continue

        now = time.ticks_ms()
        if time.ticks_diff(now, _last_button_event_ms) < POST_LONGPRESS_LOCKOUT_MS:
            # ignore immediate re-triggers
            await asyncio.sleep_ms(20)
            continue

        # debounce
        t0 = time.ticks_ms()
        while time.ticks_diff(time.ticks_ms(), t0) < DEBOUNCE_MS:
            if btn.value() == 1:
                break
            await asyncio.sleep_ms(5)
        else:
            pressed_at = time.ticks_ms()
            long_fired = False

            while btn.value() == 0:
                if (not long_fired) and time.ticks_diff(time.ticks_ms(), pressed_at) >= LONGPRESS_MS:
                    long_fired = True
                    _last_button_event_ms = time.ticks_ms()
                    state["sound_on"] = not state["sound_on"]
                    if state["sound_on"]:
                        _current_vol = 0
                await asyncio.sleep_ms(10)

            _last_button_event_ms = time.ticks_ms()

            if not long_fired:
                state["light_on"] = not state["light_on"]
                apply_light()
                save_state()

        await asyncio.sleep_ms(50)

# ---------------- WIFI + NTP ----------------
async def wifi_task():
    global _wlan
    gc.collect()
    while _wlan is None:
        try:
            _wlan = network.WLAN(network.STA_IF)
        except Exception:
            print("wifi: init failed, retrying")
            await asyncio.sleep(2)
            continue
    try:
        if not _wlan.active():
            _wlan.active(True)
    except Exception:
        await asyncio.sleep(2)
    last_log_ms = 0
    last_attempt_ms = 0
    print("wifi: task start")

    while True:
        try:
            if _wlan is None:
                await asyncio.sleep(2)
                continue
            if _wlan.isconnected():
                await asyncio.sleep(5)
                continue

            now = time.ticks_ms()
            if time.ticks_diff(now, last_attempt_ms) < WIFI_RETRY_MS:
                await asyncio.sleep(1)
                continue
            last_attempt_ms = now
            if time.ticks_diff(now, last_log_ms) > 5000:
                last_log_ms = now
                try:
                    print("wifi: connecting (status {})".format(_wlan.status()))
                except:
                    print("wifi: connecting")

            _wlan.connect(WIFI_SSID, WIFI_PASS)
            # Wait up to ~20 seconds
            for _ in range(100):
                if _wlan.isconnected():
                    break
                await asyncio.sleep_ms(200)

            if not _wlan.isconnected():
                try:
                    _wlan.disconnect()
                except:
                    pass
                try:
                    print("wifi: connect failed (status {})".format(_wlan.status()))
                except:
                    print("wifi: connect failed")
            else:
                try:
                    print("wifi: connected", _wlan.ifconfig()[0])
                except:
                    print("wifi: connected")
        except (OSError, RuntimeError):
            # WiFi stack can occasionally throw internal errors; back off and retry.
            print("wifi: internal error, retrying")
            await asyncio.sleep(5)

async def ntp_task():
    last_sync = 0
    # Try at boot, then daily
    while True:
        try:
            if _wlan is None:
                await asyncio.sleep(5)
                continue
            if _wlan.isconnected():
                now = time.time()
                if last_sync == 0 or (now - last_sync) >= (20 * 60):
                    if ntp_sync_once():
                        last_sync = time.time()
                        print("ntp: sync ok")
                    else:
                        print("ntp: sync failed")
            else:
                print("ntp: wifi not connected")
        except:
            print("ntp: sync failed")

        await asyncio.sleep(60)

# ---------------- DISPLAY LOOP ----------------
async def display_task():
    last_hhmm = None
    last_ampm = None
    # update once per second; only redraw if HH:MM changed
    while True:
        try:
            if tft is not None and tft_font is not None:
                lt = localtime_with_tz()
                hour = lt[3]
                ampm = "AM" if hour < 12 else "PM"
                hour12 = hour % 12
                if hour12 == 0:
                    hour12 = 12
                hhmm = "{}:{:02d}".format(hour12, lt[4])
                if hhmm != last_hhmm or ampm != last_ampm:
                    await draw_time(hhmm, ampm)
                    last_hhmm = hhmm
                    last_ampm = ampm
        except Exception:
            pass
        await asyncio.sleep(1)

# ---------------- WEB UI ----------------
_HTML = """<!doctype html>
<html>
<head>
  <meta name="viewport" content="width=device-width,initial-scale=1"/>
  <title>Dock Night Light</title>
  <style>
    body{font-family:system-ui;margin:16px;max-width:560px}
    .card{padding:14px;border:1px solid #ddd;border-radius:14px;margin:12px 0}
    .row{display:flex;align-items:center;justify-content:space-between;gap:10px}
    input[type=range]{width:100%}
    button{padding:10px 12px;border-radius:12px;border:1px solid #ccc;background:#f7f7f7}
    button.mode{flex:1;font-size:13px;padding:8px}
    button.mode.active{background:#222;color:#fff;border-color:#222}
    .small{color:#666;font-size:14px;margin-top:6px}
  </style>
</head>
<body>
  <h2>Dock Night Light</h2>

  <div class="card">
    <div class="row">
      <strong>Light</strong>
      <button id="lightBtn">Off</button>
    </div>
    <div class="small">Mode: <span id="lmode">solid</span></div>
    <div class="row">
      <button class="mode" data-mode="warm">Warm</button>
      <button class="mode" data-mode="cool">Cool</button>
      <button class="mode" data-mode="rainbow">Rainbow</button>
      <button class="mode" data-mode="flash">Flash</button>
    </div>
    <div class="small">Color</div>
    <input id="lcolor" type="color" value="#ffa050"/>
    <div class="small">Warmth</div>
    <input id="lwarm" type="range" min="0" max="255" value="200"/>
    <div class="small"><span id="wval">200</span></div>
    <div class="small">Brightness</div>
    <input id="bright" type="range" min="0" max="255" value="32"/>
    <div class="small"><span id="bval">32</span></div>
  </div>

  <div class="card">
    <div class="row">
      <strong>Sound</strong>
      <button id="soundBtn">Off</button>
    </div>
    <div class="small">Tone (bassy)</div>
    <input id="stone" type="range" min="0" max="255" value="200"/>
    <div class="small"><span id="tval">200</span></div>
    <div class="small">Volume</div>
    <input id="vol" type="range" min="0" max="255" value="40"/>
    <div class="small"><span id="vval">40</span></div>
  </div>

  <div class="card">
    <div class="row">
      <strong>Display</strong>
      <span class="small">Clock backlight</span>
    </div>
    <div class="small">Brightness</div>
    <input id="dbr" type="range" min="0" max="255" value="40"/>
    <div class="small"><span id="dval">40</span></div>
  </div>

  <div class="card">
    <div class="row">
      <strong>Schedule</strong>
      <span class="small">Daily</span>
    </div>
    <div class="small">Evening on (warm + sound)</div>
    <input id="al_on" type="time" value="18:45"/>
    <div class="small">Morning green (sound stays on)</div>
    <input id="al_green" type="time" value="07:00"/>
    <div class="small">Auto off</div>
    <input id="al_off" type="time" value="09:30"/>
  </div>

  <div class="card">
    <div class="row">
      <strong>System</strong>
      <button id="resetBtn">Reset Settings</button>
    </div>
    <div class="small">Restores defaults and re-saves state.</div>
  </div>

<script>
async function api(path, obj){
  const r = await fetch(path, {method:"POST", headers:{"Content-Type":"application/json"}, body: JSON.stringify(obj||{})});
  return await r.json();
}
async function refresh(){
  const s = await (await fetch("/api/state")).json();
  document.getElementById("lightBtn").textContent = s.light_on ? "On" : "Off";
  document.getElementById("soundBtn").textContent = s.sound_on ? "On" : "Off";
  if (s.light_color) document.getElementById("lcolor").value = s.light_color;
  if (s.light_mode) document.getElementById("lmode").textContent = s.light_mode;
  if (s.light_warmth !== undefined) {
    document.getElementById("lwarm").value = s.light_warmth;
    document.getElementById("wval").textContent = s.light_warmth;
  }
  if (s.sound_tone !== undefined) {
    document.getElementById("stone").value = s.sound_tone;
    document.getElementById("tval").textContent = s.sound_tone;
  }
  document.getElementById("bright").value = s.light_brightness;
  document.getElementById("vol").value = s.volume;
  document.getElementById("dbr").value = s.display_brightness;
  if (s.alarm_evening) document.getElementById("al_on").value = s.alarm_evening;
  if (s.alarm_morning) document.getElementById("al_green").value = s.alarm_morning;
  if (s.alarm_off) document.getElementById("al_off").value = s.alarm_off;
  document.getElementById("bval").textContent = s.light_brightness;
  document.getElementById("vval").textContent = s.volume;
  document.getElementById("dval").textContent = s.display_brightness;

  document.querySelectorAll("button.mode").forEach(btn=>{
    btn.classList.toggle("active", btn.dataset.mode === s.light_mode);
  });
}
document.getElementById("lightBtn").onclick = async()=>{ await api("/api/light/toggle"); refresh(); };
document.getElementById("soundBtn").onclick = async()=>{ await api("/api/sound/toggle"); refresh(); };

const bright = document.getElementById("bright");
bright.oninput = ()=> document.getElementById("bval").textContent = bright.value;
bright.onchange = async()=>{ await api("/api/light/brightness", {brightness: parseInt(bright.value)}); };

const lcolor = document.getElementById("lcolor");
lcolor.onchange = async()=>{ await api("/api/light/color", {color: lcolor.value}); refresh(); };

const lwarm = document.getElementById("lwarm");
lwarm.oninput = ()=> document.getElementById("wval").textContent = lwarm.value;
lwarm.onchange = async()=>{ await api("/api/light/warmth", {warmth: parseInt(lwarm.value)}); refresh(); };

document.querySelectorAll("button.mode").forEach(btn=>{
  btn.onclick = async()=>{ await api("/api/light/mode", {mode: btn.dataset.mode}); refresh(); };
});

const vol = document.getElementById("vol");
vol.oninput = ()=> document.getElementById("vval").textContent = vol.value;
vol.onchange = async()=>{ await api("/api/sound/volume", {volume: parseInt(vol.value)}); };

const stone = document.getElementById("stone");
stone.oninput = ()=> document.getElementById("tval").textContent = stone.value;
stone.onchange = async()=>{ await api("/api/sound/tone", {tone: parseInt(stone.value)}); refresh(); };

const dbr = document.getElementById("dbr");
dbr.oninput = ()=> document.getElementById("dval").textContent = dbr.value;
dbr.onchange = async()=>{ await api("/api/display/brightness", {brightness: parseInt(dbr.value)}); };

const al_on = document.getElementById("al_on");
const al_green = document.getElementById("al_green");
const al_off = document.getElementById("al_off");
al_on.onchange = async()=>{ await api("/api/alarm", {evening: al_on.value, morning: al_green.value, off: al_off.value}); refresh(); };
al_green.onchange = async()=>{ await api("/api/alarm", {evening: al_on.value, morning: al_green.value, off: al_off.value}); refresh(); };
al_off.onchange = async()=>{ await api("/api/alarm", {evening: al_on.value, morning: al_green.value, off: al_off.value}); refresh(); };

document.getElementById("resetBtn").onclick = async()=>{
  if (!confirm("Reset all settings to defaults?")) return;
  await api("/api/state/reset");
  refresh();
};

refresh();
</script>
</body>
</html>
"""
_HTML_BYTES = _HTML.encode()
_HTML_HEADER = "HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nConnection: close\r\n\r\n"

def http_resp(status="200 OK", ctype="application/json", body="{}"):
    return "HTTP/1.1 {}\r\nContent-Type: {}\r\nConnection: close\r\n\r\n{}".format(status, ctype, body)

async def read_request(reader):
    line = await reader.readline()
    if not line:
        return None, None, None
    parts = line.decode().strip().split()
    if len(parts) < 2:
        return None, None, None
    method, path = parts[0], parts[1]

    content_len = 0
    while True:
        h = await reader.readline()
        if not h or h == b"\r\n":
            break
        hs = h.decode().strip().lower()
        if hs.startswith("content-length:"):
            try:
                content_len = int(hs.split(":")[1].strip())
            except:
                content_len = 0

    body = b""
    if content_len > 0:
        body = await reader.readexactly(content_len)
    return method, path, body

def parse_json(body: bytes):
    if not body:
        return {}
    try:
        return ujson.loads(body.decode())
    except:
        return {}

async def http_handler(reader, writer):
    method, path, body = await read_request(reader)
    if method is None:
        await writer.aclose()
        return

    # UI
    if method == "GET" and path == "/":
        gc.collect()
        await writer.awrite(_HTML_HEADER)
        await writer.awrite(_HTML_BYTES)
        await writer.aclose()
        return

    # State
    if method == "GET" and path == "/api/state":
        await writer.awrite(http_resp("200 OK", "application/json", ujson.dumps(state)))
        await writer.aclose()
        return

    # Light controls
    if method == "POST" and path == "/api/light/toggle":
        state["light_on"] = not state["light_on"]
        apply_light()
        save_state()
        await writer.awrite(http_resp(body=ujson.dumps(state)))
        await writer.aclose()
        return

    if method == "POST" and path == "/api/light/brightness":
        data = parse_json(body)
        if "brightness" in data:
            state["light_brightness"] = clamp_u8(data["brightness"])
            apply_light()
            save_state()
        await writer.awrite(http_resp(body=ujson.dumps(state)))
        await writer.aclose()
        return

    if method == "POST" and path == "/api/light/color":
        data = parse_json(body)
        if "color" in data:
            state["light_color"] = data["color"]
            state["light_mode"] = "solid"
            state["light_on"] = True
            apply_light()
            save_state()
        await writer.awrite(http_resp(body=ujson.dumps(state)))
        await writer.aclose()
        return

    if method == "POST" and path == "/api/light/mode":
        data = parse_json(body)
        mode = data.get("mode")
        if mode in ("solid", "warm", "cool", "rainbow", "flash"):
            state["light_mode"] = mode
            state["light_on"] = True
            apply_light()
            save_state()
        await writer.awrite(http_resp(body=ujson.dumps(state)))
        await writer.aclose()
        return

    if method == "POST" and path == "/api/light/warmth":
        data = parse_json(body)
        if "warmth" in data:
            state["light_warmth"] = clamp_u8(data["warmth"])
            apply_light()
            save_state()
        await writer.awrite(http_resp(body=ujson.dumps(state)))
        await writer.aclose()
        return

    # Sound controls
    if method == "POST" and path == "/api/sound/toggle":
        state["sound_on"] = not state["sound_on"]
        global _current_vol
        if state["sound_on"]:
            _current_vol = 0
        save_state()
        await writer.awrite(http_resp(body=ujson.dumps(state)))
        await writer.aclose()
        return

    if method == "POST" and path == "/api/sound/volume":
        data = parse_json(body)
        if "volume" in data:
            state["volume"] = clamp_u8(data["volume"])
            save_state()
        await writer.awrite(http_resp(body=ujson.dumps(state)))
        await writer.aclose()
        return

    if method == "POST" and path == "/api/sound/tone":
        data = parse_json(body)
        if "tone" in data:
            state["sound_tone"] = clamp_u8(data["tone"])
            save_state()
        await writer.awrite(http_resp(body=ujson.dumps(state)))
        await writer.aclose()
        return

    # Display controls
    if method == "POST" and path == "/api/display/brightness":
        data = parse_json(body)
        if "brightness" in data:
            state["display_brightness"] = clamp_u8(data["brightness"])
            apply_display_brightness()
            save_state()
        await writer.awrite(http_resp(body=ujson.dumps(state)))
        await writer.aclose()
        return

    if method == "POST" and path == "/api/alarm":
        data = parse_json(body)
        eve = data.get("evening")
        mor = data.get("morning")
        off = data.get("off")
        if _parse_hhmm(eve):
            state["alarm_evening"] = eve
        if _parse_hhmm(mor):
            state["alarm_morning"] = mor
        if _parse_hhmm(off):
            state["alarm_off"] = off
        save_state()
        await writer.awrite(http_resp(body=ujson.dumps(state)))
        await writer.aclose()
        return

    if method == "POST" and path == "/api/state/reset":
        state.clear()
        state.update(DEFAULT_STATE)
        apply_light()
        apply_display_brightness()
        save_state()
        await writer.awrite(http_resp(body=ujson.dumps(state)))
        await writer.aclose()
        return

    # 404
    await writer.awrite("HTTP/1.1 404 Not Found\r\nConnection: close\r\n\r\n")
    await writer.aclose()

async def web_task():
    while _wlan is None or not _wlan.isconnected():
        await asyncio.sleep(1)
    await asyncio.start_server(http_handler, "0.0.0.0", HTTP_PORT)
    last_ip = None
    while True:
        try:
            if _wlan is not None and _wlan.isconnected():
                ip = _wlan.ifconfig()[0]
                if ip != last_ip:
                    print("web: http://{}".format(ip))
                    last_ip = ip
        except Exception:
            pass
        await asyncio.sleep(5)

# ---------------- MAIN ----------------
async def main():
    load_state()
    load_time_from_file()
    # Bring up UI bits first
    apply_light()
    print("boot: light ready")

    # WiFi connect (so web + ntp work)
    asyncio.create_task(wifi_task())
    print("boot: wifi task started")

    # Init display (after WiFi is fine too, either order is okay)
    try:
        init_display()
        apply_display_brightness()
        print("boot: display ready")
    except Exception as e:
        # Display not critical; device should still function
        print("boot: display init failed", e)
        pass

    # Start tasks
    asyncio.create_task(button_task())
    asyncio.create_task(web_task())
    asyncio.create_task(ntp_task())
    asyncio.create_task(display_task())
    asyncio.create_task(led_task())
    asyncio.create_task(alarm_task())
    asyncio.create_task(audio_task())
    print("boot: tasks running")

    while True:
        await asyncio.sleep(3600)

if __name__ == "__main__":
    asyncio.run(main())
