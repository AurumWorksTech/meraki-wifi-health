# Meraki Wi-Fi Health Auditor — v0.5.1

A **read-only** Cisco Meraki Dashboard Wi-Fi health assessment tool. It inventories Meraki wireless APs and RF profiles, retrieves historical telemetry, assigns a **heuristic** 0–100 health score, and produces a browsable HTML report plus structured JSON.

- v0.2.0 added an **organization-level audit** (`audit-org`) that rolls every wireless network into one score and a **client-experience** category sourced from Meraki Assurance.
- v0.3.0 added troubleshooting telemetry: per-radio channel utilization (total / 802.11 / non-802.11), connection success by band and SSID, wireless latency by traffic class, packet loss per AP, AP online status, per-AP client experience, Air Marshal rogue/neighbor SSIDs, client-count history and active assurance alerts.
- v0.4.0 added utilization triage: **worst-AP rankings per band** (2.4 / 5 / 6 GHz) by p90 utilization, a **filterable and sortable channel-utilization table** (filter by band, AP name, minimum p90; click headers to sort), an organization-wide "worst APs per band" panel, and per-network detail reports written and linked automatically by `audit-org`. Band-labeled per-AP utilization averages from `/organizations/{orgId}/wireless/devices/channelUtilization/byDevice` are always fetched alongside the per-radio time series.
- v0.5.1: the `dhcp` drilldown now looks up each top failing client's Meraki policy (`/networks/{id}/clients/{clientId}/policy`) and client info (description/OS/manufacturer/IP) via `/networks/{id}/clients?mac=...`. The report adds a **Policy** and **Device** column to Top failing clients, shows policy/device in each client event header, and prints a prominent callout when a top client is **Blocked** — a blocked client associates/authenticates but its traffic is dropped, so it retries DHCP and every attempt is logged as a DHCP failure (usually "NO DHCP ack") without any network fault. The CLI summary also prints `policy=...` / `BLOCKED CLIENT POLICY`.
- v0.5.0 adds **troubleshooting views**: (1) a new **AP troubleshooting matrix** replaces the old AP table — one row per AP with 2.4/5/6 GHz p90 utilization, worst band, non-Wi-Fi p90, packet loss down/up, voice/best-effort latency, connection success, DHCP/auth failure counts and client experience **on the same line**, with filters (AP name, band, minimum p90, minimum loss), click-to-sort and a **Download CSV** button; (2) a new **`dhcp`** drilldown command that groups failed client connections by AP, SSID, VLAN, radio, hour and client, adds per-SSID/per-AP DHCP failure stats, and pulls DHCP `connectivityEvents` (with RSSI and duration) for the top failing clients.

Based on the MCNC share package v0.1.4. Community-created; **not** affiliated with, endorsed by, or supported by Cisco Meraki or MCNC.

## Requirements

- Python **3.10 or newer**. Standard library only — no `pip`, no virtual environment, no extra packages.
- HTTPS access to `https://api.meraki.com` (TCP 443).
- A Meraki Dashboard API key from a dedicated **read-only** account (an Observer-level account is fine if it has API access) with access to the organizations/networks being audited. Dashboard API access must be enabled for the organization, and the key is created from the user's **Profile → API access** page.
- The Meraki network **ID** (`L_...`/`N_...`) for single-network audits, or the **organization ID** for org audits.

The tool sends only **HTTP GET** requests. It never changes configuration.

## Files

| File | Purpose |
| --- | --- |
| `meraki-wifi-health.pyz` | Ready-to-run portable application (Windows/Linux/macOS) |
| `run-linux.sh` / `run-windows.cmd` | Launchers: `./run-linux.sh orgs` |
| `meraki_wifi_health.py` | Editable Python source |
| `build.py` | Rebuilds `.pyz` from source (standard library only) |
| `tests/test_scores.py` | Scoring / experience / aggregation / HTML-escaping unit tests |
| `tests/test_assess.py` | API client, pagination, retry, parameter and end-to-end assessment tests |
| `requirements.txt` | Documents that no extra packages are needed |

## Quick start — Linux / Arch

    cd <this folder>
    ./run-linux.sh orgs
    ./run-linux.sh networks --org YOUR_ORG_ID
    ./run-linux.sh audit-org --org YOUR_ORG_ID --hours 24
    ./run-linux.sh audit --network L_YOUR_NETWORK_ID --hours 168
    ./run-linux.sh dhcp --network L_YOUR_NETWORK_ID --hours 24
    ./run-linux.sh dhcp --network L_YOUR_NETWORK_ID --serial AP_SERIAL --hours 168

If `MERAKI_DASHBOARD_API_KEY` is not already set in the environment, the tool prompts for the key with a hidden (no-echo) input on an interactive terminal. The key is held only in memory for that run and is never written to reports. For scripts, cron or other non-interactive runs, set the environment variable first so no prompt appears:

    read -rsp 'Meraki API key: ' MERAKI_DASHBOARD_API_KEY; echo
    export MERAKI_DASHBOARD_API_KEY
    ./run-linux.sh audit-org --org YOUR_ORG_ID --hours 24
    unset MERAKI_DASHBOARD_API_KEY

The key is never accepted as a command-line argument. Reports are written to `./reports` (or `--out DIR`) as one `.html` and one `.json` each. `audit-org` also writes a detailed per-network HTML/JSON report for every network with APs and links it from the network name in the organization table.

## CLI reference

    orgs                                            List accessible organizations
    networks --org ORG_ID                           List wireless-capable networks
    audit --network NETWORK_ID [--hours 24|168] [--signal-limit N] [--out DIR]
    audit-org --org ORG_ID [--hours 24|168] [--signal-limit N] [--out DIR]
    dhcp --network NETWORK_ID [--serial AP_SERIAL] [--hours 24|168] [--top-clients N] [--out DIR]

- `dhcp` produces a focused **connection-failure drilldown** report (`dhcp-<network>-<timestamp>.html/.json`) for one network: failed connection events grouped by AP, SSID, failure step and type (assoc/auth/dhcp/dns), client VLAN, radio, hour (UTC), and top failing clients with each client's Meraki **policy** (Blocked/Normal/…) and description/OS/IP; per-AP DHCP failures for each affected SSID; and recent DHCP `connectivityEvents` (subtype, severity, band, channel, RSSI, duration) for the top failing client MACs. A blocked client is flagged with a callout explaining that its repeated DHCP failures are policy-denials, not a network/DHCP fault. Use `--serial` to scope to one AP and `--top-clients N` (default 5) to control how many clients get policy/event lookups. Read-only; same key handling as other commands.
- `--hours`: lookback, **24** or **168** (7 days). Meraki's Assurance wireless-experience endpoints accept at most a 14-day lookback, so 168 is safe. Other endpoints accept up to 31 days.
- `--signal-limit`: maximum APs per network sampled for `signalQualityHistory`; **0 = all APs (default)**. When set, APs are sorted by name and sampled evenly across the list so a cap does not always pick the same first N APs.
- `--out`: report directory (default `reports`).
- `audit-org` audits every network whose `productTypes` includes `wireless`; networks with zero APs are listed as skipped, and networks that error are listed as failed instead of aborting the run.

## Data sources

Per network:

- `/networks/{id}`, `/networks/{id}/devices` (MR and CW models count as APs)
- `/networks/{id}/wireless/rfProfiles`, `/networks/{id}/wireless/ssids`
- `/networks/{id}/networkHealth/channelUtilization` (timespan, resolution 600, perPage 100) — per AP and per radio (wifi0/wifi1/wifi2): mean/p90/peak total utilization plus p90 802.11 and p90 non-802.11 (interference)
- `/networks/{id}/wireless/connectionStats` overall, plus `?band=2.4|5|6` and `?ssid=N` for each enabled SSID
- `/networks/{id}/wireless/devices/connectionStats`
- `/networks/{id}/wireless/latencyStats` and `/wireless/devices/latencyStats` — average voice/video/best-effort/background latency in ms (max 7-day timespan)
- `/networks/{id}/wireless/airMarshal` — nearby/rogue SSIDs, strongest 10 with channels, RSSI, manufacturer, detection source
- `/networks/{id}/wireless/clientCountHistory` (resolution 3600) — avg/peak client count
- `/devices/{serial}/wireless/radio/settings` (one call per AP)
- `/networks/{id}/wireless/signalQualityHistory?deviceSerial=...` (one call per sampled AP)

Organization scope (fetched once per org in `audit-org`, or filtered with `networkIds` in `audit`):

- `dhcp` command only: `/networks/{id}/wireless/failedConnections` (params `timespan`, optional `serial`), `/networks/{id}/wireless/devices/connectionStats?ssid=N` for SSIDs with DHCP failures, `/networks/{id}/wireless/clients/{clientId}/connectivityEvents?types[]=dhcp&perPage=1000&sortOrder=descending` for the top failing clients, `/networks/{id}/clients/{clientId}/policy` (devicePolicy / policiesBySsid; a Blocked policy explains DHCP failures because the AP drops the client's traffic), and `/networks/{id}/clients?mac=...` for description/OS/manufacturer/IP. `failedConnections` returns one event per failed onboarding attempt with `ssidNumber`, `vlan`, `clientMac`, `serial`, `radio`, `failureStep`, `type`, `ts`; `vlan` is often `-1` for untagged bridge SSIDs.

- `/organizations/{orgId}/assurance/wireless/experience/{successfulConnections,coverage,channelAvailability,timeToConnect}/byNetwork` — network client-experience metrics
- the same four endpoints ending `/byNetwork/byDevice` — per-AP client experience
- `/organizations/{orgId}/wireless/devices/packetLoss/byDevice` — per-AP downstream/upstream loss
- `/organizations/{orgId}/devices/statuses?productTypes[]=wireless` — AP online/alerting/offline status
- `/organizations/{orgId}/assurance/alerts/overview/byNetwork` — active assurance alert counts by severity
- `/organizations/{orgId}/wireless/devices/channelUtilization/byDevice` — per-AP, per-band (2.4/5/6 GHz) average utilization split into wifi / non-wifi / total; used for band-labeled rankings and as RF fallback when the per-radio time series has no usable samples

Every request is recorded in `data_sources`; failures (401/403/404/429 etc. after retries) are reported in the HTML under **Unavailable data sources** and the affected category is omitted. Requests are paced at 8 per second, below Meraki's 10 rps per-organization limit, and 429/5xx responses honour `Retry-After`.

### Fixes from v0.1.4

- `networkHealth/channelUtilization` was called with `resolution=3600` and `perPage=1000`; the Meraki OpenAPI spec allows only `resolution=600` and `perPage` 3–100 for that endpoint. Both are now valid, so the RF category can actually be fetched.
- Meraki array-typed query parameters must be encoded in bracket form (`networkIds[]=L_...`, `productTypes[]=wireless`); a plain single value is rejected with HTTP 400 "'…' must be an array". `encode_query()` now does this for all list parameters.
- When the per-network `channelUtilization` response yields no usable per-AP samples, the tool records the response shape (item keys, wifi0 length, point keys) in the report and falls back to the organization `wireless/devices/channelUtilization/byDevice` summary.
- `audit-org` writes and links per-network detail reports, and includes per-network data-source diagnostics in the org report.
- Identifiers are URL-quoted before being inserted into paths.
- Pagination now handles both bare-list responses and `{"items": [...], "meta": ...}` responses (the Assurance endpoints use the latter).
- Retry-After is honoured for 429/5xx with a 60 s cap; rate limiting is built into the client.
- Config checks now normalise channel-width strings (e.g. `"80 MHz"`), and add advisory checks for 2.4 GHz width above 20 MHz and for band steering disabled.

## How to interpret the health score

The 0–100 score is **experimental and heuristic**, **not** an official Meraki/Cisco health rating. Category weights: RF utilization 25, connectivity 25, signal 20, configuration 10, client experience 20. A category with no usable data is excluded and the remaining weights are renormalized; the report shows **scoring coverage** so a high score from thin data is visible.

- **RF**: per-AP p90 of channel utilization across radios; no penalty below 40%, score falls 1.65 points per point of p90. Network RF is the mean of per-AP scores.
- **Connectivity**: network-wide `success / (assoc + auth + dhcp + dns + success)` from `connectionStats`.
- **Signal**: mean SNR sampled per AP; `(avg_snr - 10) / 20 * 100`, RSSI fallback `(avg_rssi + 85) / 25 * 100`.
- **Configuration**: advisory deductions — 2.4 GHz min bitrate ≤ 2 Mbps (−8), 5 GHz width 80/160 MHz (−5), 2.4 GHz width 40/80 MHz (−4), band steering disabled (−3), 6+ enabled SSIDs (−8).
- **Client experience** (new in 0.2.0, replaces the never-measured "roaming" slot): mean of the available Meraki Assurance success rates — connection success, coverage minutes, channel availability minutes, time-to-connect — each already a 0–100 percentage. Top failure contributors are listed in findings and JSON. Assurance is a licensed feature on some orgs; if the endpoints return 403/404 the category is simply omitted and coverage drops to 80% maximum.

**Org score** (`audit-org`): for each category, the AP-count-weighted mean of the per-network category scores (networks with zero APs excluded), then combined with the same weights. The per-network table in the HTML/JSON shows each network's score, coverage and category scores. The HTML and JSON include the full methodology.

**Troubleshooting telemetry (v0.3.0, reported but not part of the score):**

- **AP troubleshooting matrix** (v0.5.0, replaces the old AP table) — one row per AP combining everything needed for triage: 2.4/5/6 GHz p90 utilization, worst band and worst p90, worst non-Wi-Fi p90, packet loss down/up (over-the-air: down = AP→client, up = client→AP), voice and best-effort latency, connection success %, attempts, DHCP fails, auth fails, client experience score, top failure stage and per-AP score. Filter by AP name, band (p90 column used for the minimum filter), minimum p90 and minimum loss; click headers to sort; **Download CSV** exports the full table. N/A appears for bands the AP doesn't have or dormant APs.
- **Channel utilization by AP radio** — per AP per radio: samples, mean, p90 total, p90 802.11, p90 non-802.11, peak, plus band-labeled window averages. Meraki labels radios wifi0/wifi1/wifi2 (first/second/third radio; conventionally 2.4/5/6 GHz, not stated in the API). The report's **Worst channel utilization by band** panel ranks APs worst-first per band; the main table supports click-to-sort and filters for band, AP name and minimum p90, and includes an on-page column legend. The JSON holds `worst_utilization_by_band` and per-AP `band_utilization`. The single-network `audit` command also prints the worst three APs per band to the terminal.

  Field definitions: **Samples** = number of 10-minute measurements in the window (144 per radio for 24 h). **Mean %** = average total utilization. **p90 total %** = 90th percentile of the 10-minute samples (utilization was at or below this for 90% of the time; the busiest 10% were higher) — typical busy-period load, not peak. **p90 802.11 %** = Wi-Fi-frame share at that percentile. **p90 non-802.11 %** = non-Wi-Fi/interference share. **Peak %** = highest 10-minute sample. **Window avg total % / Window avg non-802.11 %** = whole-window average for the AP's band from `/organizations/{orgId}/wireless/devices/channelUtilization/byDevice` (also used to label the band and as fallback when no time series exists). **Source** = `time_series` or `band_average` (only the window average was available, so p90 = peak = average and Samples is N/A).

  Meraki's live `networkHealth/channelUtilization` payload uses snake_case point keys (`utilization`, `wifi`, `non_wifi`, `start_ts`, `end_ts`) even though the OpenAPI spec shows camelCase (`utilizationTotal`, `utilization80211`, `utilizationNon80211`); the parser accepts both.
- **Connection success by band and by SSID** — attempts, success %, and failure counts per assoc/auth/DHCP/DNS stage, with a failure-stage finding when attempts ≥ 30 and success < 85%.
- **Latency and packet loss by AP** — average latency in ms for voice, video, best-effort and background traffic; downstream/upstream packet loss % and lost/total counts.
- **AP status and client experience by AP** — online/alerting/offline from device statuses; per-AP client-experience score, four component success rates, failing/total clients and top failure contributor.
- **Air Marshal** — counts of rogue/spoof/other SSIDs and the strongest 10 nearby SSIDs with RSSI, channels, type and encryption.
- **Client counts and alerts** — avg/peak clients in the window and active assurance alert counts by severity.

Additional advisory findings from these sources: AP offline/alerting/dormant, packet loss ≥ 2% (warning at ≥ 5%), average voice latency > 50 ms, best-effort latency > 100 ms, per-AP client-experience score < 85, band/SSID connection success < 85%, rogue/spoof SSIDs detected, active assurance alerts.

**Important:** a report can show `100/100` while coverage is only 55–80%. Review findings, per-network rows, unavailable sources and the sampling limits before drawing conclusions. This is not an RF site survey.

## Status and validation

- Unit tests: 48 tests pass (`python3 -m unittest discover -s tests`), covering scoring, experience parsing, org aggregation, HTML escaping, key prompting and environment fallback, parameter validity, array query encoding, pagination shapes, 429 retry, host/redirect rejection, band rankings, AP matrix combination, DHCP failure summarization/report rendering/CLI output, client-policy blocked detection and end-to-end assessment with a fake API (including the v0.3.x telemetry, fallbacks and findings). The AP matrix filter/sort/CSV JS was exercised in a browser against the live-format report JSON.
- An invalid key or missing access aborts with the API error instead of writing an empty report: if the organization/network lookup itself fails (e.g. HTTP 401 "Invalid API key", 403, 404), no report file is produced. Reports are only written once the network list was read successfully.
- v0.2.0 was confirmed against a live Meraki organization. **v0.3.0's additional endpoints are validated against the Meraki OpenAPI schema and the unit tests, but have not yet been run against live data.** If an endpoint is unavailable (licensing, role, older API support) it appears under **Unavailable data sources** and the corresponding panel is empty; the score still renormalizes over available categories.

## Privacy, distribution, and support

- Treat the **API key as a secret**: don't email it, paste it in tickets, commit it to Git, or embed it in shared scripts. Use a separate read-only key per customer organization.
- HTML/JSON reports contain **customer names, AP serials, SSIDs, network settings and (in `dhcp` reports) client MAC addresses, IPs, descriptions and OS**. Review/redact before sharing with MCNC or any third party; obtain customer authorization where needed.
- The tool does not upload anything; reports stay local.
- No explicit software license has been chosen yet; add one before broad redistribution.

## Development

    python3 build.py
    python3 -m unittest discover -s tests -v
