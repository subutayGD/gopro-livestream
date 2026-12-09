"""Read and change GoPro camera settings over Bluetooth.

  python gopro_settings.py --id 1234                      # show the common settings
  python gopro_settings.py --id 1234 --all                # show every setting the camera reports
  python gopro_settings.py --id 1234 options video_lens   # values this camera accepts right now
  python gopro_settings.py --id 1234 set auto_power_down=NEVER anti_flicker=NUM_50HZ

Names are the SDK's (gopro.ble_setting.<name>), values the enum member names it prints.
Allowed values depend on the camera model and on the other settings (e.g. fps depends on resolution).
Stream-only options (stream resolution, lens, bitrate) are gopro_live.py flags, not camera settings.
"""

import argparse
import asyncio
import inspect
import re

from open_gopro import WirelessGoPro
from open_gopro.api.ble_settings import BleSettings
from open_gopro.models.constants import settings as S

COMMON = [
    "video_resolution", "frames_per_second", "video_lens", "hypersmooth", "video_bit_rate",
    "anti_flicker", "auto_power_down", "led", "gps", "wireless_band",
]

# setting name -> enum class, read from the SDK source (BleSetting does not expose its enum)
ENUMS = {
    name: getattr(S, cls)
    for name, cls in re.findall(r"self\.([a-z_0-9]+): BleSetting\[settings\.([A-Za-z_0-9]+)\]",
                                inspect.getsource(BleSettings))
    if hasattr(S, cls)
}


def show(v) -> str:
    return getattr(v, "name", str(v))


async def main(a: argparse.Namespace) -> None:
    async with WirelessGoPro(a.id, enable_wifi=False, interfaces={WirelessGoPro.Interface.BLE}) as g:
        if a.cmd == "set":
            for pair in a.args:
                name, _, value = pair.partition("=")
                if name not in ENUMS:
                    raise SystemExit(f"unknown setting {name!r}; known: {', '.join(sorted(ENUMS))}")
                enum = ENUMS[name]
                if value not in enum.__members__:
                    raise SystemExit(f"{name}: {value!r} is not one of {', '.join(enum.__members__)}")
                r = await getattr(g.ble_setting, name).set(enum[value])
                await asyncio.sleep(1.5)  # an immediate read still returns the old value (seen 2026-12-09)
                now = (await getattr(g.ble_setting, name).get_value()).data
                print(f"{name} = {value}: {'OK' if r.ok else f'REFUSED ({r.status})'}  -> now {show(now)}")
        elif a.cmd == "options":
            for name in a.args:
                r = await getattr(g.ble_setting, name).get_capabilities_values()
                vals = [show(v) for v in r.data] if r.ok else f"query refused ({r.status})"
                print(f"{name}: {vals}")
        else:
            names = sorted(ENUMS) if a.all else COMMON
            for name in names:
                try:
                    r = await asyncio.wait_for(getattr(g.ble_setting, name).get_value(), timeout=5)
                    print(f"{name:32s} {show(r.data) if r.ok else '-'}")
                except Exception:
                    print(f"{name:32s} - (not on this camera)")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--id", default=None, help="last 4 digits of the camera serial, as in its Bluetooth name")
    p.add_argument("--all", action="store_true", help="show every setting, not just the common ones")
    p.add_argument("cmd", nargs="?", default="show", choices=["show", "set", "options"])
    p.add_argument("args", nargs="*", help="set: name=VALUE ...   options: name ...")
    asyncio.run(main(p.parse_args()))
