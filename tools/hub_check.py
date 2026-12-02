"""Read-only hub check: run the DeviceHub for a few seconds and print the
device snapshot (addresses are masked by the hub). No commands are sent;
vendor modules only start for devices that are already connected.

    .venv\\Scripts\\python.exe tools\\hub_check.py [seconds]
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from wireless_limitless.hub import DeviceHub  # noqa: E402
from wireless_limitless.storage import Storage  # noqa: E402
from wireless_limitless.vendors.registry import all_plugins  # noqa: E402
from wireless_limitless.win.audio import AudioService  # noqa: E402


async def main(seconds: float) -> None:
    latest: dict = {}
    with tempfile.TemporaryDirectory() as tmp:
        storage = Storage(Path(tmp) / "s.json")
        audio = AudioService()
        hub = DeviceHub(storage, audio, latest.update, all_plugins(storage))
        await hub.start()
        await asyncio.sleep(seconds)
        await hub.stop()
        audio.close()
    for dev in latest.get("devices", []):
        vendor = dev["vendor"]
        if vendor and isinstance(vendor.get("state"), dict) and "caps" in vendor["state"]:
            vendor = {**vendor, "state": "<qcy state>"}
        print(json.dumps({**dev, "vendor": vendor}, ensure_ascii=False))
    print("ready:", latest.get("ready"), "error:", latest.get("error"))


if __name__ == "__main__":
    asyncio.run(main(float(sys.argv[1]) if len(sys.argv) > 1 else 6))
