# 🧸 Smart Yoto Mini Dock MicroPython Firmware

MicroPython firmware driving a custom 3D-printed smart docking station for the Yoto Mini audio player. Combines white-noise generation, a WS2812B NeoPixel night light, an ST7789 clock screen, and an offline web control interface.

---

## 🔬 Core Features & Architecture
### 🔌 Display & Hardware Driver Details
* **ST7789 SPI Screen Core**: Renders clean diagnostic clocks and parameters, styled with high-contrast custom pixel fonts (`vga1_16x32.py`).
* **I2S DAC White-Noise Synthesizer**: Connects directly to a **MAX98357A I2S amplifier** to generate soothing white-noise audio streams.
* **WS2812B NeoPixel Animations**: Drives custom night-light color settings (warm, cool, rainbow, flashes) over a WS2812B ring.
* **Smart Double-Action Button**: Momentary button that toggles lights on a short press and sound playbacks on a long press.

---

## 🛠️ Technology Stack & Environment
* **Core Technologies**: MicroPython (ESP32), ST7789 SPI driver, MAX98357A I2S DAC, WS2812B Night Light, Web UI
* **Deployment Workspace**: NelsonServer private self-hosted infrastructure.

---

## 📦 Setup & Local Installation
1. Flash standard MicroPython to your ESP32 controller.
2. Configure your local Wi-Fi credentials in `main.py`:
   * `WIFI_SSID` & `WIFI_PASS`
   * Adjust `TZ_OFFSET` (MST = `-7 * 3600`)
3. Upload `main.py`, `st7789.py`, `vga1_16x32.py`, and other assets to the ESP32 using Thonny or ampy.
4. Access the offline controller UI by visiting the device's assigned local IP address.

---

## 📡 NelsonServer Dual-Push Configuration

This repository is permanently configured with a dual-remote pipeline:
* **Local Bare Server Repository**: `/srv/git/yoto_mini_dock.git`
* **GitHub Repository**: `git@github.com:TannerNelson16/yoto_mini_dock.git`

### Unified Push
Whenever you make commits, a single:
```bash
git push origin main
```
instantly synchronizes your codebase with **both** your local private server and your GitHub account at the same time!

*All private configuration credentials (`.env`), databases, and large media files are completely isolated locally via `.gitignore` shields, ensuring only pristine source code reaches GitHub.*
