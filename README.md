# GoPro RTMP livestream from a Linux PC (Open GoPro Python SDK)

> For humans and coding agents. An agent can follow this file top to bottom.
> Tested 2026-12-04: Ubuntu, BlueZ 5.85, Python 3.12, open-gopro 0.22.0, GoPro HERO13 Black, MediaMTX in Docker.
> Pairing, Bluetooth control and streaming to MediaMTX (H264 + AAC audio, viewed with ffplay) all worked.

## What this does

The PC controls the GoPro over **Bluetooth (BLE) only**. The camera itself joins a Wi-Fi network and
pushes an **RTMP** stream to a server. The PC's own Wi-Fi is never switched. No phone app is needed.

```
PC --BLE commands--> GoPro --Wi-Fi/RTMP--> RTMP server (MediaMTX, e.g. on the PC) --> ffplay / ffmpeg / OpenCV
```

## Inputs the agent must ask the user for

| Input | Example | Notes |
| --- | --- | --- |
| Camera id | `1234` | Last 4 digits in the camera's Bluetooth name "GoPro 1234" (a BLE scan shows it) |
| Wi-Fi SSID | `MyOfficeWiFi` | Network the **camera** joins; must reach the RTMP server. Prefer 2.4 GHz if 5 GHz fails |
| Wi-Fi password | (secret) | Store in `~/.config/gopro/wifi_pass` (chmod 600). Never put it in commands, logs, commits or docs |
| RTMP URL | `rtmp://<PC-IP>:1935/live/gopro` | `<PC-IP>` = the PC's address on that network (`ip -4 -br addr`) |

## Rules for agents

- The user must do two physical steps: turn the **phone's Bluetooth off / close GoPro Quik**, and put the camera in
  **pairing mode** (only for the first connect from a PC). Ask, then wait for confirmation.
- Do **not** pair from the desktop Bluetooth settings or with `bluetoothctl pair` by hand; the SDK pairs itself.
- Only one RTMP server can own port 1935. Check for an existing one before starting another.
- Starting a stream takes the camera over: ask first if the user may be streaming from the phone.
- The SDK's `gopro.streaming.start_stream()` can wait **forever** (camera stuck in `CONFIG`). Use `gopro_live.py`
  in this repo, which has timeouts, retries and a watchdog.

## 1. One-time setup

```bash
git clone https://github.com/subutayGD/gopro-livestream.git && cd gopro-livestream
python3.12 -m venv .venv            # 3.11-3.13; open-gopro does NOT support Python 3.14
.venv/bin/pip install -r requirements.txt
./patch_bluez.sh                    # needed with BlueZ >= 5.8x (check: bluetoothctl --version); safe to re-run
```

`patch_bluez.sh`: the SDK pairs by driving `bluetoothctl` and waits for a `#` prompt; new BlueZ prints `>`, so the
first connect hangs at "Pairing with bluetoothctl". Only pairing uses this code. Re-run it after reinstalling or
upgrading `open-gopro`.

**RTMP server** (skip if streaming to an existing server, e.g. YouTube):

```bash
docker ps | grep -i mediamtx || ss -ltn | grep 1935      # already running? then reuse it
docker run -d --name gopro-rtmp --restart unless-stopped -p 1935:1935 -p 8554:8554 bluenviron/mediamtx
```

**Wi-Fi password file** (the user types it; it is not echoed):

```bash
mkdir -p ~/.config/gopro
(umask 077; read -rsp 'Wi-Fi password: ' P; echo "$P" > ~/.config/gopro/wifi_pass)
```

## 2. Pair the camera (once per PC)

1. Phone: Bluetooth off, or GoPro Quik closed.
2. Camera: swipe down -> Preferences -> Connections -> Connect Device -> GoPro Quik. Keep that screen open.
3. Optional check: the camera's BLE advertisement (manufacturer id 754 / 0x02F2) has a status byte (2nd byte of the
   data). Bit 2 set (e.g. `05`) = pairing mode; `01` = not pairing, a new PC will be refused.
4. Connect once:

```bash
.venv/bin/python -c "
import asyncio
from open_gopro import WirelessGoPro
async def m():
    async with WirelessGoPro('1234', enable_wifi=False, interfaces={WirelessGoPro.Interface.BLE}) as g:
        print('battery %:', (await g.ble_status.internal_battery_percentage.get_value()).data)
asyncio.run(m())"
```

Success = a battery percentage, and `bluetoothctl info <MAC>` shows `Paired: yes`, `Bonded: yes`.
A trailing "Error disconnecting in bleak wrapper: EOFError()" is harmless. Later runs need no pairing mode.

## 3. Start, watch, stop

```bash
.venv/bin/python -u gopro_live.py --ssid "<camera Wi-Fi>" --url rtmp://<PC-IP>:1935/live/gopro --id 1234
```

Expected log: `BLE connect` -> `camera joining Wi-Fi` -> `configuring livestream` -> camera
`IDLE`/`CONFIG` -> `READY` -> `STREAMING`. Ctrl-C (SIGINT/SIGTERM) stops: shutter off, camera leaves the Wi-Fi.
For agents: run it in the background; the stream lives only while the script runs.

| Task | Command |
| --- | --- |
| Is the server receiving? | `docker logs --since 5m gopro-rtmp` -> "is publishing to path 'live/gopro'" |
| Watch | `ffplay -fflags nobuffer -flags low_delay rtmp://localhost/live/gopro` |
| Grab one frame | `ffmpeg -y -i rtmp://localhost/live/gopro -frames:v 1 frame.jpg` |
| Record on the PC | `ffmpeg -i rtmp://localhost/live/gopro -c copy gopro_$(date +%F_%H%M).mp4` |
| Python frames | `cv2.VideoCapture("rtmp://localhost/live/gopro")` |

Options: `--resolution 12` (1080p; 7 = 720p, 4 = 480p, default 480p), `--fov 4` (Linear; 0 Wide, 3 SuperView),
`--bitrate 4000` (kbps), `--encode` (also record to SD; off by default), `--max-attempts N` (0 = forever).
RTMP adds 1-3 s of delay; for low latency into code, USB webcam mode (`WiredGoPro`) is better.

## 4. Troubleshooting (all seen 2026-12-04)

| Symptom | Cause | Fix |
| --- | --- | --- |
| `ConnectFailed: BLE connection failed ... after 5 retries` | Camera not in pairing mode, or phone holds it | Phone BT off, camera in Connect Device, retry |
| Hangs at "Pairing with bluetoothctl" | BlueZ 5.8x prompt `>` vs SDK's `#` | Apply the patch (setup) |
| pip/import errors | Python 3.14 | venv with 3.11-3.13 |
| Hangs at "joining Wi-Fi" | Camera still joined from an interrupted run | Script calls `release_network()` first |
| Stuck in `CONFIG`, never `READY` | Camera did not finish the setup | Script times out (45 s) and retries |
| A status query never returns | BLE response lost | Script: 5 s timeout per query, restarts after 3 misses |
| `LIVE_STREAM_ERROR_SD_CARD_FULL` | `--encode` on with a full card | Leave `--encode` off or empty the card |
| MediaMTX `listen udp :8000: bind: address already in use` | Another MediaMTX already runs | Reuse it (`docker ps`) |
| Cannot connect after a crash | PC still holds the BLE link | `bluetoothctl disconnect <MAC>` |
| Black picture | Lens covered / facing something dark | Point the camera; stream is fine |

References: https://gopro.github.io/OpenGoPro/python_sdk/ ·
https://github.com/gopro/OpenGoPro (demos/python/sdk_wireless_camera_control/open_gopro/demos/gui/livestream.py) ·
https://github.com/bluenviron/mediamtx

## Files

| File | Purpose |
| --- | --- |
| `gopro_live.py` | Supervisor: BLE connect, Wi-Fi join, livestream start, watchdog, retries, clean stop |
| `patch_bluez.sh` | One-line fix to open-gopro's pairing for BlueZ >= 5.8x |
| `requirements.txt` | Pinned `open-gopro` version that was tested |
