"""Keep a GoPro RTMP livestream running from the PC, with timeouts, retries and a watchdog.

Usage:
  python gopro_live.py --ssid <wifi> --url rtmp://<PC-IP>:1935/live/gopro --id 1234
  Wi-Fi password: env GOPRO_WIFI_PASS, or the file ~/.config/gopro/wifi_pass (chmod 600).
  Ctrl-C stops the stream cleanly (shutter off, camera leaves the Wi-Fi).

Each attempt: BLE connect -> release any old network -> join Wi-Fi -> configure livestream ->
wait READY -> shutter on -> wait STREAMING -> watchdog. Any step that times out or fails tears the
attempt down and starts again after a short pause. The SDK's own start_stream() waits forever for
READY (seen stuck in CONFIG on 2026-12-04), so this script does those steps itself.
"""

import argparse
import asyncio
import os
import signal
import time
from pathlib import Path

from open_gopro import WirelessGoPro
from open_gopro.models import proto
from open_gopro.models.constants import Toggle

S = proto.EnumLiveStreamStatus
LIVE = {"LIVE_STREAM_STATE_STREAMING"}
RECOVERING = {"LIVE_STREAM_STATE_RECONNECTING"}


def sname(st) -> str:
    """State name; the SDK returns its own enum objects, not protobuf ints (compare by name)."""
    if isinstance(st, int) and not hasattr(st, "name"):
        return S.Name(st)
    return getattr(st, "name", str(st)).split(".")[-1]


def log(msg: str) -> None:
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def wifi_password() -> str:
    if pw := os.environ.get("GOPRO_WIFI_PASS"):
        return pw
    f = Path.home() / ".config/gopro/wifi_pass"
    if f.exists():
        return f.read_text().strip()
    raise SystemExit("set GOPRO_WIFI_PASS or write the password to ~/.config/gopro/wifi_pass")


async def status(g: WirelessGoPro):
    """One livestream status query (live_stream_status, live_stream_error)."""
    # A query can never return (2026-12-04, 2026-12-08). asyncio.wait_for() would hang too: it cancels
    # and then waits for the cancel, which the SDK swallows. asyncio.wait() gives up without waiting.
    task = asyncio.ensure_future(g.ble_command.register_livestream_status(register=[]))
    done, _ = await asyncio.wait({task}, timeout=5)
    if not done:
        task.cancel()
        raise asyncio.TimeoutError
    d = task.result().data
    return sname(d.live_stream_status), d.live_stream_error


async def wait_status(g: WirelessGoPro, want: set, timeout: float, what: str) -> None:
    end = time.monotonic() + timeout
    last = None
    while time.monotonic() < end:
        try:
            st, err = await status(g)
        except asyncio.TimeoutError:
            log("  status query timed out, asking again")
            continue
        if st != last:
            log(f"  camera: {st}  error: {err}")
            last = st
        if st in want:
            return
        if st == "LIVE_STREAM_STATE_FAILED_STAY_ON":
            raise RuntimeError(f"camera reports FAILED while waiting for {what} (error {err})")
        await asyncio.sleep(1.0)
    raise TimeoutError(f"no {what} within {timeout:.0f} s (last state {last})")


async def one_attempt(a: argparse.Namespace, pw: str, stop: asyncio.Event) -> None:
    log("BLE connect ...")
    async with WirelessGoPro(a.id, enable_wifi=False, interfaces={WirelessGoPro.Interface.BLE}) as g:
        try:
            await g.ble_command.set_shutter(shutter=Toggle.DISABLE)
            await g.ble_command.release_network()  # clear a join left over from an earlier run
            await asyncio.sleep(2)

            log(f"camera joining Wi-Fi {a.ssid} ...")
            await asyncio.wait_for(g.access_point.connect(a.ssid, pw), timeout=a.join_timeout)

            log(f"configuring livestream -> {a.url}")
            r = await g.ble_command.set_livestream_mode(
                url=a.url, window_size=a.resolution, lens=a.fov,
                minimum_bitrate=a.bitrate, maximum_bitrate=a.bitrate, starting_bitrate=a.bitrate,
                encode=a.encode,
            )
            if not r.ok:
                raise RuntimeError(f"set_livestream_mode refused: {r.status}")
            await wait_status(g, {"LIVE_STREAM_STATE_READY"}, a.ready_timeout, "READY")

            await asyncio.sleep(2)
            await g.ble_command.set_shutter(shutter=Toggle.ENABLE)
            await wait_status(g, LIVE, 30, "STREAMING")
            log("STREAMING")

            bad_since = None
            misses = 0
            while not stop.is_set():  # watchdog
                try:
                    st, err = await status(g)
                    misses = 0
                except asyncio.TimeoutError:
                    misses += 1
                    log(f"  watchdog: status query timed out ({misses}/3)")
                    if misses >= 3:
                        raise RuntimeError("camera stopped answering status queries")
                    continue
                if st in LIVE:
                    bad_since = None
                else:
                    bad_since = bad_since or time.monotonic()
                    log(f"  watchdog: {st} error {err}")
                    if st not in RECOVERING or time.monotonic() - bad_since > a.recover_s:
                        raise RuntimeError(f"stream lost ({st}, {err})")
                try:
                    await asyncio.wait_for(stop.wait(), timeout=a.poll_s)
                except asyncio.TimeoutError:
                    pass
        finally:
            log("teardown: shutter off, leave Wi-Fi")
            for cmd in (lambda: g.ble_command.set_shutter(shutter=Toggle.DISABLE),
                        lambda: g.ble_command.release_network()):
                try:
                    await asyncio.wait_for(cmd(), timeout=10)
                except Exception as e:  # best effort
                    log(f"  teardown step failed: {e!r}")


async def main(a: argparse.Namespace) -> None:
    pw = wifi_password()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    attempt = 0
    while not stop.is_set():
        attempt += 1
        log(f"--- attempt {attempt}")
        try:
            await one_attempt(a, pw, stop)
        except Exception as e:
            log(f"attempt {attempt} failed: {e!r}")
        if stop.is_set() or (a.max_attempts and attempt >= a.max_attempts):
            break
        delay = min(5 * attempt, 30)
        log(f"retry in {delay} s")
        try:
            await asyncio.wait_for(stop.wait(), timeout=delay)
        except asyncio.TimeoutError:
            pass
    log("stopped")


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--ssid", required=True)
    p.add_argument("--url", required=True, help="rtmp://host:1935/path")
    p.add_argument("--id", default=None, help="last 4 digits of the camera serial, as in its Bluetooth name")
    p.add_argument("--bitrate", type=int, default=4000, help="kbps")
    p.add_argument("--resolution", type=int, default=None, help="proto.EnumWindowSize value (4=480p, 7=720p, 12=1080p)")
    p.add_argument("--fov", type=int, default=None, help="proto.EnumLens value (0 wide, 4 linear, 3 superview)")
    p.add_argument("--encode", action=argparse.BooleanOptionalAction, default=False, help="also record to SD")
    p.add_argument("--join-timeout", type=float, default=60)
    p.add_argument("--ready-timeout", type=float, default=45)
    p.add_argument("--recover-s", type=float, default=20, help="how long RECONNECTING may last")
    p.add_argument("--poll-s", type=float, default=5)
    p.add_argument("--max-attempts", type=int, default=0, help="0 = keep trying forever")
    asyncio.run(main(p.parse_args()))
