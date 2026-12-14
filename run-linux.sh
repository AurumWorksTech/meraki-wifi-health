#!/bin/sh
# Launch portable Python archive from any current directory.
exec python3 "$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)/meraki-wifi-health.pyz" "$@"
