#!/usr/bin/env bash
# open-gopro pairs by driving `bluetoothctl` and waits for a "#" prompt. BlueZ >= 5.8x prints ">",
# so the first connect hangs at "Pairing with bluetoothctl". This makes it accept both.
# Only pairing uses this code; re-run after reinstalling/upgrading open-gopro.
set -euo pipefail
PY=${1:-.venv/bin/python}
F=$("$PY" -c "import open_gopro,os;print(os.path.dirname(open_gopro.__file__))")/network/ble/adapters/bleak_wrapper.py
if grep -q 'bluetoothctl.expect(r"\\\]\[#>\] ")' "$F"; then echo "already patched: $F"; exit 0; fi
sed -i 's|bluetoothctl.expect(r"#")|bluetoothctl.expect(r"\\][#>] ")|' "$F"
grep -q 'bluetoothctl.expect(r"\\\]\[#>\] ")' "$F" && echo "patched: $F" || { echo "patch FAILED: $F"; exit 1; }
