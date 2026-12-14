#!/usr/bin/env python3
"""Rebuild the portable .pyz from the checked-in source with no external packages."""
from pathlib import Path
from tempfile import TemporaryDirectory
import shutil
import zipapp

root = Path(__file__).resolve().parent
with TemporaryDirectory() as temp:
    package = Path(temp)
    shutil.copy2(root / "meraki_wifi_health.py", package / "__main__.py")
    zipapp.create_archive(package, root / "meraki-wifi-health.pyz", interpreter="/usr/bin/env python3", compressed=True)
print("Built:", root / "meraki-wifi-health.pyz")
