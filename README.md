# Meraki Wi-Fi Health Auditor

Read-only Wi-Fi health and troubleshooting reports for Cisco Meraki networks. It pulls historical telemetry from the Meraki Dashboard API (GET requests only), scores a network or whole organization, and writes browsable HTML plus JSON reports.

Built for school and small-team Wi-Fi: Python standard library only, no installs, one portable `.pyz`.

## What you get

- **Network audit (`audit`)** — 0–100 heuristic score across RF utilization, connectivity, signal, configuration and client experience, with findings and scoring coverage. 
- **AP troubleshooting matrix** — one row per AP with 2.4 / 5 / 6 GHz p90 channel utilization, worst band, non-Wi-Fi interference, packet loss down/up, voice and best-effort latency, connection success, DHCP/auth failures and client experience. Filter by AP, band, minimum p90 or minimum loss; click headers to sort; download the table as CSV.
- **Connection-failure drilldown (`dhcp`)** — groups failed client connections by AP, SSID, failure step and type (assoc/auth/dhcp/dns), VLAN, radio, hour and client. Adds per-AP DHCP failures for each SSID, pulls DHCP `connectivityEvents` (including RSSI and duration) for the top failing clients, looks up each client's policy and device info, and flags **Blocked** clients (a blocked device retries DHCP forever and looks like a DHCP outage).
- **Organization audit (`audit-org`)** — rolls every wireless network into one score, links per-network detail reports, and shows the worst channel utilization across the org.
- Also included: Air Marshal nearby/rogue SSIDs, active assurance alerts, client-count history, per-AP status and client experience, RF profile and SSID settings snapshot.

## Requirements

- Python 3.10 or newer. No packages to install.
- A Meraki Dashboard **API key from a read-only / Observer account** that can see the organization. API access must be enabled for the org; create the key under your profile → API access.
- Your organization ID (from `orgs`) or network ID (`L_...`, from `networks`).
- HTTPS access to `api.meraki.com`.

The tool sends **GET requests only** and never changes Meraki configuration.

## Quick start

Linux / macOS:

```
cd meraki-wifi-health
./run-linux.sh orgs
./run-linux.sh networks --org YOUR_ORG_ID
./run-linux.sh audit-org --org YOUR_ORG_ID --hours 24
```

Windows (Command Prompt / PowerShell):

```
run-windows.cmd orgs
run-windows.cmd audit --network L_YOUR_NETWORK_ID --hours 24
```

Or run the portable archive directly: `python3 meraki-wifi-health.pyz audit --network L_YOUR_NETWORK_ID`

### API key

If `MERAKI_DASHBOARD_API_KEY` is set, it is used. Otherwise the tool prompts for the key with hidden (no-echo) input. The key is never accepted as a command-line argument and is never written to reports.

```
read -rsp 'Meraki API key: ' MERAKI_DASHBOARD_API_KEY; echo
export MERAKI_DASHBOARD_API_KEY
./run-linux.sh audit-org --org YOUR_ORG_ID --hours 24
unset MERAKI_DASHBOARD_API_KEY
```

Reports are written to `reports/` (or `--out DIR`) as one `.html` and one `.json` per run. `audit-org` also writes a detail report for each network with APs and links it from the organization table.

## Commands

```
orgs                                           List accessible organizations
networks --org ORG_ID                          List wireless networks in an org
audit --network NETWORK_ID [--hours 24|168] [--signal-limit N] [--out DIR]
audit-org --org ORG_ID [--hours 24|168] [--signal-limit N] [--out DIR]
dhcp --network NETWORK_ID [--serial AP_SERIAL] [--hours 24|168] [--top-clients N] [--out DIR]
```

- `--hours`: lookback window, `24` (default) or `168` (7 days).
- `--signal-limit`: max APs sampled for signal-quality history; `0` = all APs (default).
- `--serial`: limit the `dhcp` drilldown to one AP.
- `--top-clients`: how many failing clients get connectivity-event, policy and device lookups in the `dhcp` report (default 5).
- `--out`: report directory (default `reports`).

## Typical troubleshooting workflows

**Which APs are busy or having trouble?**
Run `audit-org` and open the network detail report. In the AP troubleshooting matrix, sort by **Worst p90 %**, **Loss down %** or **Loss up %**, or filter by minimum p90 / loss. Click **Download CSV** to share the table.

**One AP seems flaky.**
```
./run-linux.sh dhcp --network L_YOUR_NETWORK --serial AP_SERIAL --hours 168
```
The Top failing clients table shows whether one device is driving most failures, with its Policy and device info. Look at the client event table for band, channel, RSSI and failure type.

**Lots of DHCP failures on the network.**
```
./run-linux.sh dhcp --network L_YOUR_NETWORK --hours 168
```
Check top clients, APs and SSIDs. If a top client shows **Policy: Blocked**, its DHCP failures are policy denials, not a DHCP server issue.

## Reading the numbers

- **Utilization %** is percent of time the radio's channel is busy (all energy heard), not throughput. For p90: under 40% is usually comfortable, 40–70% busy, over 70% congested.
- **Packet loss is over the air**: down = AP → client packets that did not reach the client; up = client → AP packets that did not reach the AP. It is not wired-uplink loss.
- **A blocked client** can still associate/authenticate, but the AP drops its traffic, so it repeatedly fails DHCP with `NO DHCP ack`. The `dhcp` report calls this out; ignore or resolve the block before blaming DHCP.
- **Health score is heuristic**, not an official Cisco Meraki rating. Check scoring coverage % and findings before acting on the number.
- **Privacy**: reports contain customer names, SSIDs, AP serials, and in `dhcp` reports client MAC/IP/description/OS. Treat them as sensitive; `reports/` is git-ignored.

## Files

| File | Purpose |
| --- | --- |
| `meraki-wifi-health.pyz` | Ready-to-run portable app |
| `run-linux.sh`, `run-windows.cmd` | Launchers |
| `meraki_wifi_health.py` | Source code (Python standard library only) |
| `build.py` | Rebuilds the `.pyz` after source changes |
| `tests/` | Unit tests |
| `docs/REFERENCE.md` | Detailed field definitions, scoring, API notes and changelog |

## Development

```
python3 -m unittest discover -s tests
python3 build.py
```

## Limitations

- Not an RF site survey; it summarizes Meraki's own telemetry.
- Client-experience metrics depend on Meraki Assurance being available for your license/role. Missing sources are listed in the report and scoring coverage drops.
- An invalid key or missing API access exits with the API error and does not write an empty report.

Based on the MCNC `meraki-wifi-health` v0.1.4 package. Community project; not affiliated with, endorsed by, or supported by Cisco Meraki or MCNC.

## License

MIT — see [LICENSE](LICENSE).

