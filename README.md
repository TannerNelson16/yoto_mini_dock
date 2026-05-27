# Smart Yoto Dock Firmware

Python firmware for a custom smart Yoto Dock, integrating ST7789 display controllers, system variables trackers, and hardware inputs.

---

## 🚀 Key Features
* Tailored custom software architecture optimized for NelsonServer.
* Robust configuration models with clean environment variable fallback systems.
* Seamless integration with self-hosted bare repository networks and off-site cloud backups.

---

## 🛠️ Technology Stack
* **Core**: MicroPython / Python, ST7789 display libraries, Hardware GPIO controllers
* **Environment**: Linux Server deployment compatibility.

---

## 📦 Local Installation & Setup

1. Flash MicroPython onto your ESP32 controller.
2. Upload `main.py`, `st7789.py`, and display scripts to the board using Thonny or ampy.

---

## 📡 NelsonServer Dual-Push Deployment Configuration

This repository is configured with **automatic local & cloud synchronization**! 

* **Local bare repository**: `/srv/git/yoto_dock.git`
* **GitHub remote**: `git@github.com:TannerNelson16/yoto_dock.git`

### Secure Dual-Push
Whenever you run `git push origin`, it instantly and securely uploads your commits to **both** your local private bare repository on NelsonServer and your off-site GitHub account in a single step!

```bash
git push origin main
```
*Your secrets, `.env` config credentials, and local databases are protected locally in your `.gitignore` shield, ensuring only clean source code reaches GitHub.*
