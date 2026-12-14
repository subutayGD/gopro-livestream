"""Keep a GoPro RTMP livestream running from the PC, with timeouts, retries and a watchdog.

Usage:
  python gopro_live.py --ssid <wifi> --url rtmp://<PC-IP>:1935/live/gopro --id 1234
  Wi-Fi password: env GOPRO_WIFI_PASS, or the file ~/.config/gopro/wifi_pass (chmod 600).
  Ctrl-C stops the stream cleanly (shutter off, camera leaves the Wi-Fi).

Each attempt: BLE connect -> release any old network -> join Wi-Fi -> configure livestream ->
wait READY -> shutter on -> wait STREAMING -> watchdog. Any step that times out or fails tears the
attempt down and starts again after a short pause. The SDK's own start_stream() waits forever for
READY (seen stuck in CONFIG on 2026-12-04), so this script does those steps itself.

Watchdog: the RTMP server is the source of truth. Every --poll-s seconds ffprobe reads --check-url
(default: --url); if no video arrives for --stall-s seconds the attempt is torn down and the stream
restarted. Camera status over BLE is only a hint, because BLE calls can hang (2026-12-10: the shutter
command never returned while the camera streamed, and the old watchdog never ran).
"""

import argparse
import asyncio
import os
import shutil
import signal
import time
from pathlib import Path

from open_gopro import WirelessGoPro
from open_gopro.models import proto
from open_gopro.models.constants import Toggle

S = proto.EnumLiveStreamStatus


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


async def bounded(aw, timeout: float):
    """Await an SDK call, giving up after timeout (raises asyncio.TimeoutError).

    SDK calls can never return (2026-12-04, 2026-12-08, 2026-12-10). asyncio.wait_for() would hang too:
    it cancels and then waits for the cancel, which the SDK swallows. asyncio.wait() gives up without
    waiting, so every BLE call in this script goes through here.
    """
    task = asyncio.ensure_future(aw)
    done, _ = await asyncio.wait({task}, timeout=timeout)
    if not done:
        task.cancel()
        raise asyncio.TimeoutError
    return task.result()


async def status(g: WirelessGoPro):
    """One livestream status query (live_stream_status, live_stream_error)."""
    d = (await bounded(g.ble_command.register_livestream_status(register=[]), 5)).data
    return sname(d.live_stream_status), d.live_stream_error


async def stream_ok(url: str) -> bool:
    """True if the RTMP server currently delivers video at url (one short ffprobe read)."""
    try:
        p = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error", "-rw_timeout", "8000000", "-show_entries", "stream=codec_type",
            "-of", "csv=p=0", url, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    except OSError:
        return False
    try:
        out, _ = await asyncio.wait_for(p.communicate(), timeout=15)
    except asyncio.TimeoutError:
        p.kill()
        await p.wait()
        return False
    return p.returncode == 0 and b"video" in out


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


async def one_attempt(a: argparse.Namespace, pw: str, stop: asyncio.Event, live: asyncio.Event) -> None:
    log("BLE connect ...")
    async with WirelessGoPro(a.id, enable_wifi=False, interfaces={WirelessGoPro.Interface.BLE}) as g:
        try:
            await bounded(g.ble_command.set_shutter(shutter=Toggle.DISABLE), 10)
            await bounded(g.ble_command.release_network(), 10)  # clear a join left over from an earlier run
            await asyncio.sleep(2)

            log(f"camera joining Wi-Fi {a.ssid} ...")
            await bounded(g.access_point.connect(a.ssid, pw), a.join_timeout)

            log(f"configuring livestream -> {a.url}")
            r = await bounded(g.ble_command.set_livestream_mode(
                url=a.url, window_size=a.resolution, lens=a.fov,
                minimum_bitrate=a.bitrate, maximum_bitrate=a.bitrate, starting_bitrate=a.bitrate,
                encode=a.encode,
            ), 15)
            if not r.ok:
                raise RuntimeError(f"set_livestream_mode refused: {r.status}")
            await wait_status(g, {"LIVE_STREAM_STATE_READY"}, a.ready_timeout, "READY")

            await asyncio.sleep(2)
            try:
                await bounded(g.ble_command.set_shutter(shutter=Toggle.ENABLE), 10)
            except asyncio.TimeoutError:
                log("  shutter command did not answer; checking the server instead")

            # STREAMING = the server receives video (the camera's own status may never arrive)
            end = time.monotonic() + a.start_timeout
            while not await stream_ok(a.check_url):
                if stop.is_set():
                    return
                if time.monotonic() > end:
                    raise TimeoutError(f"no video at {a.check_url} within {a.start_timeout:.0f} s")
                await asyncio.sleep(2)
            log(f"STREAMING (server receives video at {a.check_url})")
            live.set()

            last_ok = time.monotonic()
            last_st = None
            while not stop.is_set():  # watchdog
                if await stream_ok(a.check_url):
                    if time.monotonic() - last_ok > a.poll_s * 2:
                        log("  watchdog: video is back")
                    last_ok = time.monotonic()
                else:
                    gone = time.monotonic() - last_ok
                    log(f"  watchdog: no video at the server for {gone:.0f} s")
                    if gone > a.stall_s:
                        raise RuntimeError(f"stream lost: no video for {gone:.0f} s")
                try:  # camera status: log changes only, never decides on its own
                    st, err = await status(g)
                    if st != last_st:
                        log(f"  camera: {st}  error: {err}")
                        last_st = st
                except Exception:
                    pass
                try:
                    await asyncio.wait_for(stop.wait(), timeout=a.poll_s)
                except asyncio.TimeoutError:
                    pass
        finally:
            log("teardown: shutter off, leave Wi-Fi")
            for cmd in (lambda: g.ble_command.set_shutter(shutter=Toggle.DISABLE),
                        lambda: g.ble_command.release_network()):
                try:
                    await bounded(cmd(), 10)
                except Exception as e:  # best effort
                    log(f"  teardown step failed: {e!r}")


async def main(a: argparse.Namespace) -> None:
    if not shutil.which("ffprobe"):
        raise SystemExit("ffprobe (from ffmpeg) is needed for the watchdog")
    pw = wifi_password()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    attempt = fails = 0
    while not stop.is_set():
        attempt += 1
        log(f"--- attempt {attempt}")
        live = asyncio.Event()
        task = asyncio.ensure_future(one_attempt(a, pw, stop, live))
        stopper = asyncio.ensure_future(stop.wait())
        await asyncio.wait({task, stopper}, return_when=asyncio.FIRST_COMPLETED)
        if not task.done():  # stop requested: let the attempt tear down, but never hang on it
            done, _ = await asyncio.wait({task}, timeout=30)
            if not done:
                log("teardown did not finish within 30 s; exiting anyway (camera may still stream)")
                task.cancel()
                break
        stopper.cancel()
        if not task.cancelled() and task.exception():
            log(f"attempt {attempt} failed: {task.exception()!r}")
        fails = 0 if live.is_set() else fails + 1  # a stream that ran restarts quickly
        if stop.is_set() or (a.max_attempts and attempt >= a.max_attempts):
            break
        delay = min(5 * max(fails, 1), 30)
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
    p.add_argument("--bitrate", type=int, default=6000, help="kbps")
    p.add_argument("--resolution", type=int, default=12, help="proto.EnumWindowSize value (4=480p, 7=720p, 12=1080p, the default)")
    p.add_argument("--fov", type=int, default=None, help="proto.EnumLens value (0 wide, 4 linear, 3 superview)")
    p.add_argument("--encode", action=argparse.BooleanOptionalAction, default=False, help="also record to SD")
    p.add_argument("--join-timeout", type=float, default=60)
    p.add_argument("--ready-timeout", type=float, default=45)
    p.add_argument("--check-url", default=None, help="where the watchdog reads the stream (default: --url)")
    p.add_argument("--start-timeout", type=float, default=45, help="wait this long for video after shutter on")
    p.add_argument("--stall-s", type=float, default=30, help="restart after this long without video")
    p.add_argument("--poll-s", type=float, default=10)
    p.add_argument("--max-attempts", type=int, default=0, help="0 = keep trying forever")
    args = p.parse_args()
    args.check_url = args.check_url or args.url
    asyncio.run(main(args))
