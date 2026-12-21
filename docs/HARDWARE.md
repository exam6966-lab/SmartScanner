# Hardware & Wiring Guide

## Components Used

1. **Raspberry Pi Zero 2 W**
   - Quad-core ARM Cortex-A53 @ 1.0 GHz, 512 MB LPDDR2 RAM (~425 MB usable)
   - Wi-Fi 2.4 GHz (802.11 b/g/n) + Bluetooth 4.2
   - Mini CSI-2 camera connector (requires Pi Zero ribbon cable)
   - Micro-USB power (5V)
2. **Arducam 64MP Hawkeye Camera Module**
   - Autofocus VCM actuator controlled via `picamera2` / `libcamera`
   - FOV ~84 deg (well suited for handheld A4 documents)
   - Boot overlay in `/boot/firmware/config.txt`:
     - `camera_auto_detect=0`
     - `dtoverlay=arducam-64mp`
3. **Power Supply**
   - **5V DC / 2.5A - 3.0A** regulated adapter (prevents `under-voltage` flags)
4. **microSD Card**
   - **64 GB** (Class 10 / A1 / A2) with 512 MB Swap enabled
5. **PiSugar 2 / 2 Pro (Optional Battery / UPS Module)**
   - Connected over I2C bus 1 (`dtparam=i2c_arm=on`). Identify the exact model first: `sudo i2cdetect -y 1`
     - PiSugar 2 and 2 Pro answer at `0x75` (battery chip) and `0x32` (RTC).
     - PiSugar 3 answers at `0x57`.
   - **Readings come from `pisugar-server`** (TCP port `8423`), which supports PiSugar 2, 2 Pro and 3.
     Install it with `INSTALL_PISUGAR=1 sudo ./install.sh` (choose your model when asked) or run the official script
     `curl http://cdn.pisugar.com/release/pisugar-power-manager.sh | sudo bash`.
   - Without `pisugar-server` the app shows "Battery n/a" and explains that the chip was detected on I2C.
     The direct `i2cget` fallback only knows the PiSugar 3 register map (`0x57`).
   - Set `BATTERY_CAPACITY_MAH` in `/etc/smartscanner/config.env` (PiSugar 2 = 1200, PiSugar 2 Pro = 5000) for the runtime estimate.
   - Service user must belong to the `i2c` group (verified by `doctor.sh`).
   - Optional RTC support once configured in `pisugar-server`.

## Power-off and full power cut

The Pi Zero 2 W has no power button. Software shutdown halts the system but the board stays powered.

- **Web shutdown:** Settings or the red button (admin only, double confirmation). The page then says
  "Shutting down - safe to unplug when the green LED stops blinking" and switches to "Powered off".
- **Full power cut:** unplug the charger, or use the PiSugar power switch after the green LED stops blinking.
- **Optional physical button (GPIO3):** add `dtoverlay=gpio-shutdown` to `/boot/firmware/config.txt`
  and wire a momentary button between GPIO3 (pin 5) and GND (pin 6). A press shuts the system down safely
  and, once halted, a press wakes the board again.
- **Auto-start:** the Pi boots by itself when power is connected. With PiSugar keep its switch ON.
  The web service starts without waiting for Wi-Fi, so the interface is reachable on the `SmartScanner-Setup` hotspot.
- Verify permissions with `sudo ./doctor.sh` (checks `sudo -n shutdown`).

## Handling Tips (Handheld Use)

- Always disconnect power before attaching or removing the CSI ribbon cable.
- Place the device inside a lightweight protective shell/case for handheld use to protect the delicate ribbon cable and exposed GPIO pins.
- For best A4 scan results, shoot in even room light on a darker matte surface to help Auto-Crop detect paper edges accurately.
