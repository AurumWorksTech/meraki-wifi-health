#!/usr/bin/env python3
"""Read-only Meraki Wi-Fi health assessment. Only HTTP GET requests are issued."""
import argparse
from collections import Counter
from datetime import datetime, timezone
import getpass
import html
import json
import os
from pathlib import Path
import re
import sys
import time
from urllib.parse import urljoin, urlparse, urlencode, quote
from urllib.request import Request, build_opener, HTTPRedirectHandler
from urllib.error import HTTPError, URLError

BASE = "https://api.meraki.com/api/v1"
VERSION = "0.5.1"
WEIGHTS = {"rf": 25, "connectivity": 25, "signal": 20, "configuration": 10, "client_experience": 20}
EXPERIENCE_ENDPOINTS = {
    "successful_connections": "successfulConnections",
    "coverage": "coverage",
    "channel_availability": "channelAvailability",
    "time_to_connect": "timeToConnect",
}


class APIError(RuntimeError):
    pass


class NoRedirect(HTTPRedirectHandler):
    """Do not follow redirects; keep credential scoped to api.meraki.com."""
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        return None


def api_id(value):
    """Quote an identifier for safe use as a single URL path segment."""
    return quote(str(value), safe="")


class MerakiReader:
    def __init__(self, api_key, timeout=25, min_interval=0.125):
        self.headers = {"Authorization": f"Bearer {api_key.strip()}", "Accept": "application/json", "User-Agent": f"meraki-wifi-health/{VERSION}"}
        self.timeout = timeout
        self.opener = build_opener(NoRedirect())
        # Meraki allows ~10 requests/second per organization; pace requests below that.
        self.min_interval = max(0.0, float(min_interval))
        self._next_request = 0.0

    def _throttle(self):
        if self.min_interval <= 0:
            return
        now = time.monotonic()
        if now < self._next_request:
            time.sleep(self._next_request - now)
        self._next_request = max(time.monotonic(), now) + self.min_interval

    def get(self, path, params=None, paginate=False):
        url = BASE + path if path.startswith("/") else path
        if params:
            url += ("&" if "?" in url else "?") + encode_query(params)
        results = []
        for _ in range(100):
            if urlparse(url).scheme != "https" or urlparse(url).hostname != "api.meraki.com":
                raise APIError("Rejected URL outside api.meraki.com")
            data = None
            headers = {}
            for attempt in range(6):
                status = None
                try:
                    self._throttle()
                    request = Request(url, headers=self.headers, method="GET")
                    with self.opener.open(request, timeout=self.timeout) as response:
                        status = response.status
                        headers = dict(response.headers)
                        raw = response.read()
                except HTTPError as e:
                    status = e.code
                    headers = dict(e.headers)
                    raw = e.read()
                    e.close()
                except (URLError, OSError) as e:
                    if attempt == 5:
                        raise APIError(f"Network error: {e}") from e
                    time.sleep(min(2 ** attempt, 16))
                    continue
                if status in (429, 500, 502, 503, 504) and attempt < 5:
                    retry = headers.get("Retry-After", headers.get("Retry-after", ""))
                    try:
                        delay = min(float(retry), 60)
                    except (ValueError, TypeError):
                        delay = min(2 ** attempt, 16)
                    time.sleep(max(0, delay))
                    continue
                if not (200 <= status < 300):
                    raise APIError(f"HTTP {status} on {urlparse(url).path}: {raw[:240].decode('utf-8', errors='replace')}")
                try:
                    data = json.loads(raw)
                except (ValueError, UnicodeDecodeError) as e:
                    raise APIError("Meraki returned invalid JSON") from e
                break
            if data is None:
                raise APIError("No API response")
            if not paginate:
                return data
            # Paginated endpoints return either a bare list or {"items": [...], "meta": {...}}.
            if isinstance(data, list):
                results.extend(data)
            elif isinstance(data, dict) and isinstance(data.get("items"), list):
                results.extend(data["items"])
            else:
                raise APIError("Expected paginated list")
            nxt = None
            for part in headers.get("Link", "").split(","):
                if 'rel="next"' in part or 'rel=next' in part:
                    match = re.search(r"<([^>]+)>", part)
                    if match:
                        nxt = urljoin(url, match.group(1))
            if not nxt:
                return results
            if urlparse(nxt).scheme != "https" or urlparse(nxt).hostname != "api.meraki.com":
                raise APIError("Rejected cross-domain pagination link")
            url = nxt
        raise APIError("Pagination exceeded 100 pages; report incomplete")


def read(reader, diagnostics, name, path, *, params=None, paginate=False, default=None):
    try:
        result = reader.get(path, params=params, paginate=paginate)
        diagnostics[name] = {"status": "ok", "items": len(result) if isinstance(result, list) else None}
        return result
    except APIError as e:
        diagnostics[name] = {"status": "unavailable", "reason": str(e)}
        return default


def clamp(value):
    return max(0, min(100, float(value)))


def avg(values):
    return sum(values) / len(values) if values else None


def pct(values, quantile):
    if not values:
        return None
    v = sorted(values)
    return v[round((len(v) - 1) * quantile)]


def _num(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def encode_query(params):
    """Encode query params; array values use Meraki's bracket notation (key[]=a&key[]=b).

    Meraki rejects a bare scalar for array-typed parameters with errors like
    "'networkIds' must be an array" / "'productTypes' must be an array".
    """
    pairs = []
    for key, value in (params or {}).items():
        if isinstance(value, (list, tuple)):
            for item in value:
                pairs.append((f"{key}[]", item))
        elif value is not None:
            pairs.append((key, value))
    return urlencode(pairs)


def connection_assessment(stats):
    if not isinstance(stats, dict):
        return None
    keys = ("assoc", "auth", "dhcp", "dns", "success")
    if not any(k in stats for k in keys):
        return None
    counts = {k: max(0, int(stats.get(k) or 0)) for k in keys}
    total = sum(counts.values())
    if total == 0:
        return None
    rate = counts["success"] / total * 100
    return {"score": round(clamp(rate), 1), "success_rate": round(rate, 1), "total_attempts": total, "counts": counts}


def utilization_assessment(sample):
    values = []
    other = []
    radios = {}
    for radio in ("wifi0", "wifi1", "wifi2"):
        totals, wifi, non_wifi = [], [], []
        for point in (sample.get(radio) if isinstance(sample, dict) else None) or []:
            if not isinstance(point, dict):
                continue
            # Meraki's live channelUtilization payload uses snake_case point keys
            # (utilization / wifi / non_wifi) while the OpenAPI docs show camelCase
            # (utilizationTotal / utilization80211 / utilizationNon80211); accept both.
            total = next((v for v in (_num(point.get(k)) for k in ("utilizationTotal", "utilization", "total")) if v is not None), None)
            if total is None:
                continue
            totals.append(total)
            values.append(total)
            wifi_value = next((v for v in (_num(point.get(k)) for k in ("utilization80211", "wifi")) if v is not None), None)
            other_value = next((v for v in (_num(point.get(k)) for k in ("utilizationNon80211", "non_wifi", "nonWifi")) if v is not None), None)
            if wifi_value is not None:
                wifi.append(wifi_value)
            if other_value is not None:
                non_wifi.append(other_value)
                other.append(other_value)
        if totals:
            radios[radio] = {
                "samples": len(totals),
                "mean": round(avg(totals), 1),
                "p90": round(pct(totals, .90), 1),
                "peak": round(max(totals), 1),
                "mean_wifi": round(avg(wifi), 1) if wifi else None,
                "p90_wifi": round(pct(wifi, .90), 1) if wifi else None,
                "mean_non_wifi": round(avg(non_wifi), 1) if non_wifi else None,
                "p90_non_wifi": round(pct(non_wifi, .90), 1) if non_wifi else None,
            }
    if not values:
        return None
    p90 = pct(values, .90)
    # Sustained high utilization reduces score; no penalty below 40% p90.
    score = clamp(100 - max(0, p90 - 40) * 1.65)
    return {"score": round(score, 1), "mean": round(avg(values), 1), "p90": round(p90, 1), "peak": round(max(values), 1),
            "non_wifi_mean": round(avg(other), 1) if other else None, "samples": len(values), "radios": radios}


def signal_assessment(samples):
    snrs = [x.get("snr") for x in samples if isinstance(x, dict) and isinstance(x.get("snr"), (int, float))]
    rssis = [x.get("rssi") for x in samples if isinstance(x, dict) and isinstance(x.get("rssi"), (int, float))]
    if not snrs and not rssis:
        return None
    # SNR is preferred; RSSI fallback is an approximation, not a measurement of interference.
    if snrs:
        score = clamp((avg(snrs) - 10) / 20 * 100)
    else:
        score = clamp((avg(rssis) + 85) / 25 * 100)
    return {"score": round(score, 1), "avg_snr": round(avg(snrs), 1) if snrs else None, "avg_rssi": round(avg(rssis), 1) if rssis else None, "samples": max(len(snrs), len(rssis))}


def normalize_width(value):
    text = str(value if value is not None else "").lower().replace(" ", "")
    return text[:-3] if text.endswith("mhz") else text


def config_assessment(profiles, ssids):
    # Configuration uses advisory-based points: no claim that a preference is universally correct.
    issues = []
    penalty = 0
    if not profiles and not ssids:
        return None, issues
    for profile in profiles or []:
        label = profile.get("name") or profile.get("id") or "Unnamed profile"
        two = profile.get("twoFourGhzSettings") or {}
        five = profile.get("fiveGhzSettings") or {}
        bitrate = two.get("minBitrate")
        if isinstance(bitrate, (int, float)) and bitrate <= 2:
            issues.append({"severity": "review", "message": f"RF profile '{label}' allows legacy 2.4 GHz minimum bitrate ({bitrate} Mbps)."})
            penalty += 8
        width = normalize_width(five.get("channelWidth"))
        if width in ("80", "160"):
            issues.append({"severity": "review", "message": f"RF profile '{label}' uses {width} MHz 5 GHz channel width; assess channel reuse in dense rooms."})
            penalty += 5
        width24 = normalize_width(two.get("channelWidth"))
        if width24 in ("40", "80"):
            issues.append({"severity": "review", "message": f"RF profile '{label}' uses {width24} MHz on 2.4 GHz; only 20 MHz avoids overlapping channels."})
            penalty += 4
        band = profile.get("apBandSettings") or {}
        if band.get("bandSteeringEnabled") is False:
            issues.append({"severity": "review", "message": f"RF profile '{label}' has band steering disabled; dual-band clients may stay on 2.4 GHz."})
            penalty += 3
    enabled = [s for s in ssids or [] if s.get("enabled")]
    if len(enabled) >= 6:
        issues.append({"severity": "review", "message": f"{len(enabled)} enabled SSIDs: review beacon overhead and whether all are necessary."})
        penalty += 8
    return {"score": round(clamp(100 - penalty), 1), "enabled_ssids": len(enabled), "rf_profile_count": len(profiles or [])}, issues


def _count_rate(item):
    """Percentage success from Meraki Assurance items that carry successes/failures counts."""
    if not isinstance(item, dict):
        return None
    ok = item.get("successes") if isinstance(item.get("successes"), dict) else {}
    bad = item.get("failures") if isinstance(item.get("failures"), dict) else {}
    good, failed = _num(ok.get("count")), _num(bad.get("count"))
    if good is None or failed is None or good + failed <= 0:
        return None
    return round(good / (good + failed) * 100, 1)


def _minutes_rate(item):
    """Percentage success from Meraki Assurance items measured in minutes."""
    if not isinstance(item, dict):
        return None
    ok = item.get("successes") if isinstance(item.get("successes"), dict) else {}
    bad = item.get("failures") if isinstance(item.get("failures"), dict) else {}
    good, failed = _num(ok.get("durationInMinutes")), _num(bad.get("durationInMinutes"))
    if good is not None and failed is not None and good + failed > 0:
        return round(good / (good + failed) * 100, 1)
    percentage = _num(ok.get("percentage"))
    return round(clamp(percentage), 1) if percentage is not None else None


def experience_assessment(raw):
    """Score client experience from Meraki Assurance wireless-experience records.

    raw maps metric name -> the per-network item returned by the byNetwork endpoint.
    Each component is already a 0-100 success rate; the category score is their mean.
    """
    if not isinstance(raw, dict):
        return None
    components = {
        "connection_success": _count_rate(raw.get("successful_connections")),
        "coverage": _minutes_rate(raw.get("coverage")),
        "channel_availability": _minutes_rate(raw.get("channel_availability")),
        "time_to_connect": _count_rate(raw.get("time_to_connect")),
    }
    available = {k: v for k, v in components.items() if v is not None}
    if not available:
        return None
    clients = None
    for key in ("successful_connections", "coverage"):
        item = raw.get(key)
        if isinstance(item, dict) and isinstance(item.get("clients"), dict):
            total = _num(item["clients"].get("total"))
            failing = _num(item["clients"].get("failing"))
            if total is not None:
                clients = {"total": int(total), "failing": int(failing) if failing is not None else None}
                break
    contributors = []
    for metric in EXPERIENCE_ENDPOINTS:
        item = raw.get(metric)
        if not isinstance(item, dict):
            continue
        for contributor in item.get("byContributor") or []:
            if not isinstance(contributor, dict):
                continue
            name = contributor.get("name")
            fc = contributor.get("failureContribution") if isinstance(contributor.get("failureContribution"), dict) else {}
            share = _num(fc.get("percentage"))
            if name and share:
                contributors.append({"metric": metric, "name": str(name), "share": round(share, 1)})
    contributors.sort(key=lambda c: -c["share"])
    return {"score": round(avg(list(available.values())), 1), "components": components, "clients": clients, "top_failure_contributors": contributors[:5]}


def fetch_experience(reader, diagnostics, org_id, hours, network_id=None):
    """Fetch the four Meraki Assurance wireless-experience metrics (organization scope)."""
    seconds = hours * 3600
    base = f"/organizations/{api_id(org_id)}/assurance/wireless/experience"
    raw = {}
    for metric, endpoint in EXPERIENCE_ENDPOINTS.items():
        params = {"timespan": seconds, "perPage": 100}
        if network_id:
            params["networkIds"] = [network_id]
        raw[metric] = read(reader, diagnostics, f"experience_{metric}", f"{base}/{endpoint}/byNetwork", params=params, paginate=True, default=None)
    return raw


def experience_by_network(raw_by_metric):
    mapping = {}
    for metric, items in (raw_by_metric or {}).items():
        for item in items or []:
            if not isinstance(item, dict):
                continue
            nid = (item.get("network") or {}).get("id")
            if nid:
                mapping.setdefault(str(nid), {})[metric] = item
    return mapping


def fetch_experience_by_device(reader, diagnostics, org_id, hours, network_id=None):
    """Per-AP client-experience records (Meraki Assurance, organization scope)."""
    seconds = hours * 3600
    base = f"/organizations/{api_id(org_id)}/assurance/wireless/experience"
    raw = {}
    for metric, endpoint in EXPERIENCE_ENDPOINTS.items():
        params = {"timespan": seconds, "perPage": 1000}
        if network_id:
            params["networkIds"] = [network_id]
        raw[metric] = read(reader, diagnostics, f"experience_device_{metric}", f"{base}/{endpoint}/byNetwork/byDevice", params=params, paginate=True, default=None)
    return raw


def experience_by_device_serial(raw_by_metric):
    mapping = {}
    for metric, items in (raw_by_metric or {}).items():
        for item in items or []:
            if not isinstance(item, dict):
                continue
            serial = (item.get("device") or {}).get("serial")
            if serial:
                mapping.setdefault(str(serial), {})[metric] = item
    return mapping


def latency_summary(stats):
    """Average latency in ms per traffic class from a Meraki latencyStats object."""
    if not isinstance(stats, dict):
        return None
    labels = {"voiceTraffic": "voice", "videoTraffic": "video", "bestEffortTraffic": "best_effort", "backgroundTraffic": "background"}
    out = {}
    for key, label in labels.items():
        traffic = stats.get(key)
        if isinstance(traffic, dict):
            value = _num(traffic.get("avg"))
            if value is not None:
                out[label] = round(value, 1)
                raw = traffic.get("rawDistribution")
                if isinstance(raw, dict):
                    counts = [_num(v) for v in raw.values()]
                    counts = [c for c in counts if c is not None]
                    if counts:
                        out[label + "_samples"] = int(sum(counts))
    return out or None


def packet_loss_summary(item):
    if not isinstance(item, dict):
        return None
    down = item.get("downstream") if isinstance(item.get("downstream"), dict) else {}
    up = item.get("upstream") if isinstance(item.get("upstream"), dict) else {}
    down_pct, up_pct = _num(down.get("lossPercentage")), _num(up.get("lossPercentage"))
    if down_pct is None and up_pct is None:
        return None
    return {"downstream_pct": round(down_pct, 2) if down_pct is not None else None,
            "upstream_pct": round(up_pct, 2) if up_pct is not None else None,
            "downstream_lost": down.get("lost"), "downstream_total": down.get("total"),
            "upstream_lost": up.get("lost"), "upstream_total": up.get("total")}


def packet_loss_by_serial(items):
    mapping = {}
    for item in items or []:
        if not isinstance(item, dict):
            continue
        serial = (item.get("device") or {}).get("serial")
        summary = packet_loss_summary(item)
        if serial and summary:
            mapping[str(serial)] = summary
    return mapping


def packet_loss_aggregate(items):
    down_lost = down_total = up_lost = up_total = 0.0
    for item in items or []:
        if not isinstance(item, dict):
            continue
        down = item.get("downstream") if isinstance(item.get("downstream"), dict) else {}
        up = item.get("upstream") if isinstance(item.get("upstream"), dict) else {}
        dl, dt = _num(down.get("lost")), _num(down.get("total"))
        ul, ut = _num(up.get("lost")), _num(up.get("total"))
        if dl is not None and dt:
            down_lost += dl
            down_total += dt
        if ul is not None and ut:
            up_lost += ul
            up_total += ut
    if not down_total and not up_total:
        return None
    return {"downstream_pct": round(down_lost / down_total * 100, 2) if down_total else None,
            "upstream_pct": round(up_lost / up_total * 100, 2) if up_total else None,
            "downstream_lost": int(down_lost), "downstream_total": int(down_total),
            "upstream_lost": int(up_lost), "upstream_total": int(up_total)}


def air_marshal_summary(items):
    """Summarize Air Marshal scan results: counts by type and the strongest 10 SSIDs."""
    if not isinstance(items, list):
        return None
    rogue = spoof = other = 0
    strongest = []
    for item in items:
        if not isinstance(item, dict):
            continue
        types = [str(t).lower() for t in (item.get("types") or [])]
        if "rogue" in types:
            rogue += 1
        elif "spoof" in types:
            spoof += 1
        else:
            other += 1
        best = None
        for bssid in item.get("bssids") or []:
            if not isinstance(bssid, dict):
                continue
            for detector in bssid.get("detectedBy") or []:
                if not isinstance(detector, dict):
                    continue
                rssi = _num(detector.get("rssi"))
                if rssi is None:
                    continue
                if best is None or rssi > best[0]:
                    best = (rssi, bssid.get("bssid"), detector.get("device"), bool(bssid.get("contained")))
        if best:
            strongest.append({"ssid": item.get("ssid") or "(hidden)", "bssid": best[1], "max_rssi": int(best[0]),
                              "detected_by": best[2], "contained": best[3],
                              "channels": item.get("channels") or [], "types": types,
                              "manufacturers": item.get("manufacturers") or [], "encryption": item.get("encryption")})
    strongest.sort(key=lambda entry: -entry["max_rssi"])
    return {"total_ssids": len(items), "rogue": rogue, "spoof": spoof, "other": other, "strongest": strongest[:10]}


def client_count_summary(points):
    counts = [_num(p.get("clientCount")) for p in points or [] if isinstance(p, dict)]
    counts = [c for c in counts if c is not None]
    if not counts:
        return None
    return {"avg": round(avg(counts), 1), "peak": int(max(counts)), "samples": len(counts)}


def _top_stage(conn):
    failures = {k: v for k, v in (conn.get("counts") or {}).items() if k != "success"}
    if not failures:
        return None
    return max(failures, key=failures.get)


def fetch_connection_breakdown(reader, diagnostics, prefix, seconds, ssids):
    """Connection success broken down by band and by enabled SSID."""
    by_band = {}
    for band in ("2.4", "5", "6"):
        stats = read(reader, diagnostics, f"connection_stats_band_{band}", prefix + "/wireless/connectionStats",
                     params={"timespan": seconds, "band": band}, default=None)
        result = connection_assessment(stats)
        if result:
            by_band[band] = result
    by_ssid = {}
    for ssid in ssids or []:
        if not isinstance(ssid, dict) or not ssid.get("enabled"):
            continue
        number = ssid.get("number")
        if not isinstance(number, int):
            continue
        stats = read(reader, diagnostics, f"connection_stats_ssid_{number}", prefix + "/wireless/connectionStats",
                     params={"timespan": seconds, "ssid": number}, default=None)
        result = connection_assessment(stats)
        if result:
            result["name"] = ssid.get("name") or f"SSID {number}"
            by_ssid[str(number)] = result
    return {"by_band": by_band, "by_ssid": by_ssid}


def fetch_packet_loss(reader, diagnostics, org_id, hours, network_id=None):
    params = {"timespan": hours * 3600, "perPage": 1000}
    if network_id:
        params["networkIds"] = [network_id]
    return read(reader, diagnostics, "packet_loss_by_device", f"/organizations/{api_id(org_id)}/wireless/devices/packetLoss/byDevice",
                params=params, paginate=True, default=None)


def fetch_device_statuses(reader, diagnostics, org_id, network_id=None):
    # Meraki requires array-typed params as arrays (encoded with [] brackets).
    params = {"productTypes": ["wireless"], "perPage": 1000}
    if network_id:
        params["networkIds"] = [network_id]
    return read(reader, diagnostics, "device_statuses", f"/organizations/{api_id(org_id)}/devices/statuses",
                params=params, paginate=True, default=None)


def fetch_channel_utilization_by_device(reader, diagnostics, org_id, hours, network_id=None):
    """Org-wide per-device channel utilization summary (fallback when the per-network time series fails)."""
    params = {"timespan": hours * 3600, "perPage": 1000}
    if network_id:
        params["networkIds"] = [network_id]
    return read(reader, diagnostics, "channel_utilization_by_device",
                f"/organizations/{api_id(org_id)}/wireless/devices/channelUtilization/byDevice",
                params=params, paginate=True, default=None)


def utilization_from_bands(item):
    """Fallback utilization summary from an org byDevice item (byBand avg percentages, no time series)."""
    if not isinstance(item, dict):
        return None
    totals = []
    wifi_values, non_wifi_values = [], []
    radios = {}
    for band in item.get("byBand") or []:
        if not isinstance(band, dict):
            continue
        band_name = str(band.get("band") or "?")
        total = _num((band.get("total") or {}).get("percentage"))
        if total is None:
            continue
        wifi_value = _num((band.get("wifi") or {}).get("percentage"))
        non_wifi = _num((band.get("nonWifi") or {}).get("percentage"))
        totals.append(total)
        if wifi_value is not None:
            wifi_values.append(wifi_value)
        if non_wifi is not None:
            non_wifi_values.append(non_wifi)
        radios[f"band {band_name}"] = {
            "samples": None, "mean": round(total, 1), "p90": round(total, 1), "peak": round(total, 1),
            "mean_wifi": round(wifi_value, 1) if wifi_value is not None else None,
            "p90_wifi": round(wifi_value, 1) if wifi_value is not None else None,
            "mean_non_wifi": round(non_wifi, 1) if non_wifi is not None else None,
            "p90_non_wifi": round(non_wifi, 1) if non_wifi is not None else None,
        }
    if not totals:
        return None
    p90 = pct(totals, .90)
    score = clamp(100 - max(0, p90 - 40) * 1.65)
    return {"score": round(score, 1), "mean": round(avg(totals), 1), "p90": round(p90, 1), "peak": round(max(totals), 1),
            "non_wifi_mean": round(avg(non_wifi_values), 1) if non_wifi_values else None,
            "samples": None, "radios": radios, "source": "org_byDevice"}


def utilization_by_serial_from_bands(items):
    mapping = {}
    for item in items or []:
        if isinstance(item, dict) and item.get("serial"):
            summary = utilization_from_bands(item)
            if summary:
                mapping[str(item["serial"])] = summary
    return mapping


BAND_ORDER = {"2.4": 0, "5": 1, "6": 2}


def band_utilization_from_items(items):
    """Map serial -> [{band, total_pct, wifi_pct, non_wifi_pct}] from org byDevice records."""
    mapping = {}
    for item in items or []:
        if not isinstance(item, dict) or not item.get("serial"):
            continue
        rows = []
        for band in item.get("byBand") or []:
            if not isinstance(band, dict):
                continue
            total = _num((band.get("total") or {}).get("percentage"))
            if total is None:
                continue
            wifi = _num((band.get("wifi") or {}).get("percentage"))
            non_wifi = _num((band.get("nonWifi") or {}).get("percentage"))
            rows.append({"band": str(band.get("band") or "?"), "total_pct": round(total, 1),
                         "wifi_pct": round(wifi, 1) if wifi is not None else None,
                         "non_wifi_pct": round(non_wifi, 1) if non_wifi is not None else None})
        if rows:
            mapping[str(item["serial"])] = rows
    return mapping


def _band_sort_key(band):
    return (BAND_ORDER.get(str(band), 99), str(band))


def utilization_rows(per_ap):
    """Flatten per-AP channel utilization into one row per AP per band for ranking/filtering."""
    rows = []
    radio_band = {"wifi0": "2.4", "wifi1": "5", "wifi2": "6"}
    for ap in per_ap or []:
        serial = ap.get("serial")
        avgs = {}
        for entry in ap.get("band_utilization") or []:
            if isinstance(entry, dict) and entry.get("band") is not None:
                avgs[str(entry["band"])] = entry
        radios = (ap.get("utilization") or {}).get("radios") or {}
        seen = set()
        for radio, detail in radios.items():
            if str(radio).startswith("band "):
                band = str(radio)[5:].strip()
                if band not in avgs and band not in seen:
                    seen.add(band)
                    rows.append({"ap": ap.get("name"), "serial": serial, "band": band, "radio": None,
                                 "samples": None, "mean": detail.get("mean"), "p90": detail.get("p90"),
                                 "p90_wifi": detail.get("p90_wifi"), "p90_non_wifi": detail.get("p90_non_wifi"),
                                 "peak": None, "band_avg_total": avgs.get(band, {}).get("total_pct"),
                                 "band_avg_non_wifi": avgs.get(band, {}).get("non_wifi_pct"),
                                 "source": "band_average"})
                continue
            band = radio_band.get(radio) or str(radio).replace("band ", "").replace(" GHz", "")
            avg = avgs.get(band, {})
            seen.add(band)
            rows.append({"ap": ap.get("name"), "serial": serial, "band": band, "radio": radio,
                         "samples": detail.get("samples"), "mean": detail.get("mean"), "p90": detail.get("p90"),
                         "p90_wifi": detail.get("p90_wifi"), "p90_non_wifi": detail.get("p90_non_wifi"),
                         "peak": detail.get("peak"), "band_avg_total": avg.get("total_pct"),
                         "band_avg_non_wifi": avg.get("non_wifi_pct"), "source": "time_series"})
        for band, avg in avgs.items():
            if band in seen:
                continue
            rows.append({"ap": ap.get("name"), "serial": serial, "band": band, "radio": None, "samples": None,
                         "mean": avg.get("total_pct"), "p90": avg.get("total_pct"), "p90_wifi": avg.get("wifi_pct"),
                         "p90_non_wifi": avg.get("non_wifi_pct"), "peak": None,
                         "band_avg_total": avg.get("total_pct"), "band_avg_non_wifi": avg.get("non_wifi_pct"),
                         "source": "band_average"})
    return rows


def worst_by_band(per_ap, limit=10):
    """Worst APs per band by p90 total utilization (falling back to band average)."""
    grouped = {}
    for row in utilization_rows(per_ap):
        grouped.setdefault(row["band"], []).append(row)
    result = {}
    for band in sorted(grouped, key=_band_sort_key):
        ranked = sorted(grouped[band], key=lambda r: (-(r["p90"] if r["p90"] is not None else -1), str(r["ap"])))
        result[band] = ranked[:limit]
    return result


def _parse_iso(value):
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _hour_bucket(value):
    parsed = _parse_iso(value)
    if parsed is None:
        return str(value)[:13] if value else "unknown"
    return parsed.strftime("%Y-%m-%d %H:00")


def ap_matrix_rows(per_ap):
    """One row per AP combining per-band p90 utilization with packet loss and other telemetry."""
    util_by = {}
    for row in utilization_rows(per_ap):
        key = str(row.get("serial") or row.get("ap"))
        bucket = util_by.setdefault(key, {})
        existing = bucket.get(row["band"])
        if existing is None or (existing.get("source") != "time_series" and row.get("source") == "time_series"):
            bucket[row["band"]] = row
    matrix = []
    for ap in per_ap or []:
        bands = util_by.get(str(ap.get("serial") or ap.get("name")), {})
        present = [(b, (bands.get(b) or {}).get("p90")) for b in ("2.4", "5", "6") if (bands.get(b) or {}).get("p90") is not None]
        worst_band, worst_p90 = max(present, key=lambda item: item[1]) if present else (None, None)
        non_wifi = [(bands.get(b) or {}).get("p90_non_wifi") for b in ("2.4", "5", "6") if (bands.get(b) or {}).get("p90_non_wifi") is not None]
        loss = ap.get("packet_loss") or {}
        conn = ap.get("connectivity") or {}
        counts = conn.get("counts") or {}
        lat = ap.get("latency") or {}
        exp = ap.get("client_experience") or {}
        down, up = loss.get("downstream_pct"), loss.get("upstream_pct")
        loss_values = [v for v in (down, up) if v is not None]
        matrix.append({
            "name": ap.get("name"), "serial": ap.get("serial"), "model": ap.get("model"),
            "status": (ap.get("status") or {}).get("status") or "unknown",
            "p90_24": (bands.get("2.4") or {}).get("p90"), "p90_5": (bands.get("5") or {}).get("p90"),
            "p90_6": (bands.get("6") or {}).get("p90"),
            "worst_band": worst_band, "worst_p90": worst_p90,
            "p90_non_wifi_max": max(non_wifi) if non_wifi else None,
            "downstream_pct": down, "upstream_pct": up, "loss_max": max(loss_values) if loss_values else None,
            "voice": lat.get("voice"), "best_effort": lat.get("best_effort"),
            "conn_success": conn.get("success_rate"), "attempts": conn.get("total_attempts"),
            "dhcp_fails": counts.get("dhcp", 0), "auth_fails": counts.get("auth", 0),
            "client_experience": exp.get("score"),
            "top_stage": _top_stage(conn) if conn else None,
            "health_score": ap.get("health_score"),
        })
    matrix.sort(key=lambda row: (-(row["worst_p90"] if row["worst_p90"] is not None else -1), str(row["name"])))
    return matrix


def fetch_failed_connections(reader, diagnostics, prefix, hours, serial=None):
    params = {"timespan": hours * 3600}
    if serial:
        params["serial"] = serial
    return read(reader, diagnostics, "failed_connections", prefix + "/wireless/failedConnections",
                params=params, paginate=True, default=None)


def summarize_failed_connections(events, ssids=None, ap_names=None):
    ssids = ssids or []
    ap_names = ap_names or {}
    ssid_names = {}
    for ssid in ssids:
        if isinstance(ssid, dict) and isinstance(ssid.get("number"), int):
            ssid_names[ssid["number"]] = ssid.get("name") or f"SSID {ssid['number']}"
    events = [e for e in (events or []) if isinstance(e, dict)]
    step_counts, type_counts, ssid_counts, ap_counts = Counter(), Counter(), Counter(), Counter()
    vlan_counts, radio_counts, hour_counts = Counter(), Counter(), Counter()
    clients = {}
    for event in events:
        step = str(event.get("failureStep") or "unknown")
        failure_type = str(event.get("type") or "unknown")
        step_counts[step] += 1
        type_counts[f"{step}:{failure_type}"] += 1
        ssid_no = event.get("ssidNumber")
        ssid_counts[ssid_no if ssid_no is not None else "unknown"] += 1
        serial = str(event.get("serial") or "unknown")
        ap_counts[serial] += 1
        vlan = event.get("vlan")
        vlan_counts[vlan if vlan is not None else "unknown"] += 1
        radio = event.get("radio")
        radio_counts[radio if radio is not None else "unknown"] += 1
        hour_counts[_hour_bucket(event.get("ts"))] += 1
        mac = str(event.get("clientMac") or "unknown")
        client = clients.setdefault(mac, {"clientMac": mac, "count": 0, "ssids": Counter(), "aps": Counter(),
                                          "steps": Counter(), "last_ts": None})
        client["count"] += 1
        client["ssids"][ssid_no] += 1
        client["aps"][serial] += 1
        client["steps"][step] += 1
        ts = str(event.get("ts") or "")
        if ts and (client["last_ts"] is None or ts > client["last_ts"]):
            client["last_ts"] = ts

    def label_ssid(number):
        if isinstance(number, int):
            return ssid_names.get(number, f"SSID {number}")
        return str(number)

    top_clients = []
    for client in sorted(clients.values(), key=lambda c: -c["count"])[:20]:
        top_clients.append({"clientMac": client["clientMac"], "count": client["count"],
                            "ssids": [label_ssid(k) for k, _ in client["ssids"].most_common()],
                            "aps": [ap_names.get(str(k), str(k)) for k, _ in client["aps"].most_common()],
                            "steps": dict(client["steps"]), "last_ts": client["last_ts"]})
    recent_sorted = sorted(events, key=lambda e: str(e.get("ts") or ""), reverse=True)[:200]
    recent_out = [{"ts": e.get("ts"), "ap": ap_names.get(str(e.get("serial")), e.get("serial")),
                   "serial": e.get("serial"), "ssid": label_ssid(e.get("ssidNumber")),
                   "ssidNumber": e.get("ssidNumber"), "vlan": e.get("vlan"), "clientMac": e.get("clientMac"),
                   "radio": e.get("radio"), "failureStep": e.get("failureStep"), "type": e.get("type")}
                  for e in recent_sorted]
    return {"total_events": len(events),
            "by_failure_step": dict(step_counts.most_common()),
            "by_type": dict(type_counts.most_common()),
            "by_ssid": [{"ssid_number": k, "name": label_ssid(k) if isinstance(k, int) else str(k), "count": v}
                        for k, v in ssid_counts.most_common()],
            "by_ap": [{"serial": k, "name": ap_names.get(str(k), str(k)), "count": v} for k, v in ap_counts.most_common()],
            "by_vlan": [{"vlan": k, "count": v} for k, v in vlan_counts.most_common()],
            "by_radio": {str(k): v for k, v in radio_counts.most_common()},
            "by_hour": [{"hour": k, "count": v} for k, v in sorted(hour_counts.items())],
            "top_clients": top_clients, "recent_events": recent_out}


def summarize_connectivity_events(events):
    events = [e for e in (events or []) if isinstance(e, dict)]
    if not events:
        return None
    by_subtype, by_severity, bands = Counter(), Counter(), Counter()
    rssi, durations = [], []
    for event in events:
        by_subtype[f"{event.get('type', '?')}:{event.get('subtype', '?')}"] += 1
        by_severity[str(event.get("severity", "unknown"))] += 1
        if event.get("band") is not None:
            bands[str(event["band"])] += 1
        rssi_value = _num(event.get("rssi"))
        if rssi_value is not None:
            rssi.append(rssi_value)
        duration = _num(event.get("durationMs"))
        if duration is not None:
            durations.append(duration)
    sample = []
    for event in sorted(events, key=lambda x: str(x.get("occurredAt") or ""), reverse=True)[:25]:
        sample.append({"occurredAt": event.get("occurredAt"), "type": event.get("type"), "subtype": event.get("subtype"),
                       "severity": event.get("severity"), "band": event.get("band"), "channel": event.get("channel"),
                       "rssi": event.get("rssi"), "durationMs": event.get("durationMs"),
                       "deviceSerial": event.get("deviceSerial")})
    return {"total_events": len(events), "by_type_subtype": dict(by_subtype.most_common()),
            "by_severity": dict(by_severity), "by_band": dict(bands),
            "rssi_avg": round(avg(rssi), 1) if rssi else None, "rssi_min": min(rssi) if rssi else None,
            "rssi_max": max(rssi) if rssi else None,
            "duration_avg_ms": round(avg(durations), 1) if durations else None,
            "duration_max_ms": max(durations) if durations else None,
            "recent_events": sample}


def summarize_client_policy(raw):
    """Normalize /networks/{id}/clients/{clientId}/policy into a small summary with a 'blocked' flag."""
    if not isinstance(raw, dict):
        return None
    device_policy = raw.get("devicePolicy") or raw.get("policy")
    per_ssid = []
    for item in raw.get("policiesBySsid") or []:
        if isinstance(item, dict):
            per_ssid.append({"ssidNumber": item.get("ssidNumber"), "devicePolicy": item.get("devicePolicy"),
                             "groupPolicyId": item.get("groupPolicyId")})
    blocked = str(device_policy or "").lower() == "blocked" or any(
        str(x.get("devicePolicy") or "").lower() == "blocked" for x in per_ssid)
    return {"devicePolicy": device_policy, "groupPolicyId": raw.get("groupPolicyId"),
            "policiesBySsid": per_ssid, "blocked": blocked}


def dhcp_drilldown(reader, network_id, hours=24, serial=None, top_clients=5):
    d = {}
    prefix = f"/networks/{api_id(network_id)}"
    network = read(reader, d, "network", prefix, default={}) or {}
    if d["network"]["status"] != "ok":
        raise APIError(f"Cannot read network {network_id}: {d['network']['reason']}")
    ssids = read(reader, d, "ssids", prefix + "/wireless/ssids", default=[]) or []
    devices = read(reader, d, "devices", prefix + "/devices", paginate=True, default=[]) or []
    ap_names = {str(x.get("serial")): (x.get("name") or x.get("serial")) for x in devices if isinstance(x, dict)}
    events = fetch_failed_connections(reader, d, prefix, hours, serial=serial)
    if d["failed_connections"]["status"] != "ok":
        raise APIError(f"Cannot read failed connections for network {network_id}: {d['failed_connections']['reason']}")
    events = events or []
    summary = summarize_failed_connections(events, ssids, ap_names)
    dhcp_ssids = sorted({e.get("ssidNumber") for e in events
                         if isinstance(e, dict) and str(e.get("failureStep", "")).lower() == "dhcp"
                         and isinstance(e.get("ssidNumber"), int)})
    per_ssid_ap = []
    for number in dhcp_ssids[:6]:
        stats = read(reader, d, f"connection_stats_ssid_{number}", prefix + "/wireless/devices/connectionStats",
                     params={"timespan": hours * 3600, "ssid": number}, default=[]) or []
        rows = []
        for item in stats:
            if not isinstance(item, dict):
                continue
            conn = connection_assessment(item.get("connectionStats"))
            if conn and conn["counts"].get("dhcp", 0) > 0:
                serial_key = str(item.get("serial"))
                rows.append({"serial": item.get("serial"), "name": ap_names.get(serial_key, serial_key),
                             "attempts": conn["total_attempts"], "success_rate": conn["success_rate"],
                             "counts": conn["counts"]})
        rows.sort(key=lambda r: -r["counts"]["dhcp"])
        ssid_name = next((s.get("name") for s in ssids if isinstance(s, dict) and s.get("number") == number), f"SSID {number}")
        per_ssid_ap.append({"ssid_number": number, "name": ssid_name, "aps": rows})
    client_events = []
    for client in summary["top_clients"][:max(0, top_clients)]:
        mac = client["clientMac"]
        params = {"timespan": hours * 3600, "types": ["dhcp"], "perPage": 1000, "sortOrder": "descending"}
        if serial:
            params["deviceSerial"] = serial
        raw = read(reader, d, f"connectivity_events_{mac}",
                   f"{prefix}/wireless/clients/{api_id(mac)}/connectivityEvents",
                   params=params, paginate=False, default=None)
        policy = summarize_client_policy(read(reader, d, f"client_policy_{mac}",
                                              f"{prefix}/clients/{api_id(mac)}/policy", default=None))
        info_raw = read(reader, d, f"client_info_{mac}", prefix + "/clients",
                        params={"timespan": hours * 3600, "mac": mac, "perPage": 50}, default=None)
        info = None
        if isinstance(info_raw, list):
            match = next((x for x in info_raw if isinstance(x, dict)
                          and str(x.get("mac", "")).lower() == mac.lower()), None)
            if match:
                info = {k: match.get(k) for k in ("mac", "ip", "description", "os", "manufacturer",
                                                  "ssid", "status", "lastSeen")}
        client["policy"] = policy
        client["client_info"] = info
        client_events.append({"clientMac": mac, "failed_connections": client["count"], "policy": policy,
                              "client_info": info,
                              "events": summarize_connectivity_events(raw) if isinstance(raw, list) else None})
    return {"generated_at": datetime.now(timezone.utc).isoformat(),
            "network": {"id": network_id, "name": network.get("name", network_id), "organizationId": network.get("organizationId")},
            "window_hours": hours, "serial_filter": serial, "failed_connections": summary,
            "per_ap_dhcp_by_ssid": per_ssid_ap, "client_events": client_events, "data_sources": d}


def device_status_map(items):
    mapping = {}
    for item in items or []:
        if not isinstance(item, dict):
            continue
        serial = item.get("serial")
        if serial:
            mapping[str(serial)] = {"status": item.get("status"), "last_reported_at": item.get("lastReportedAt"), "name": item.get("name")}
    return mapping


def fetch_alerts_overview(reader, diagnostics, org_id, network_id=None):
    params = {"perPage": 1000}
    if network_id:
        params["networkId"] = network_id
    return read(reader, diagnostics, "alerts_overview", f"/organizations/{api_id(org_id)}/assurance/alerts/overview/byNetwork",
                params=params, paginate=True, default=None)


def alerts_by_network(items):
    mapping = {}
    for item in items or []:
        if not isinstance(item, dict):
            continue
        nid = item.get("networkId")
        if not nid:
            continue
        counts = {}
        for entry in item.get("severityCounts") or []:
            if isinstance(entry, dict) and entry.get("type") is not None:
                counts[str(entry["type"])] = entry.get("count")
        mapping[str(nid)] = {"total": item.get("alertCount") or 0, "by_severity": counts, "last_alerted_at": item.get("lastAlertedAt")}
    return mapping


def score_categories(categories):
    available = [(key, WEIGHTS[key], value["score"]) for key, value in categories.items() if value is not None and key in WEIGHTS and value.get("score") is not None]
    coverage = round(sum(weight for _, weight, _ in available), 1)
    if not available:
        return {"score": None, "coverage_percent": 0, "status": "insufficient data"}
    score = round(sum(weight * score for _, weight, score in available) / coverage)
    status = "excellent" if score >= 90 else "needs attention" if score >= 75 else "poor" if score >= 50 else "critical"
    # Categories without data are excluded and the remaining weights are renormalized.
    return {"score": score, "coverage_percent": coverage, "status": status}


def _even_sample(items, limit):
    if not limit or limit <= 0 or len(items) <= limit:
        return items
    total = len(items)
    if limit == 1:
        return [items[0]]
    indices = sorted({round(i * (total - 1) / (limit - 1)) for i in range(limit)})
    return [items[i] for i in indices]


METHODOLOGY = {
    "weights": WEIGHTS,
    "missing_data": "Exclude unavailable categories and renormalize; show coverage.",
    "client_experience": "Mean of available Meraki Assurance wireless-experience success rates (connection success, coverage, channel availability, time to connect) from the organization byNetwork endpoints, 14-day maximum lookback. Heuristic aggregation, not a Cisco official index.",
    "score_type": "heuristic, not Cisco official",
}


def assess(reader, network_id, hours=24, signal_limit=0, *, organization_id=None, experience_raw=None,
           experience_device_raw=None, packet_loss_items=None, device_statuses_items=None, alerts_items=None,
           channel_utilization_by_device_items=None):
    d = {}
    prefix = f"/networks/{api_id(network_id)}"
    network = read(reader, d, "network", prefix, default={}) or {}
    if d["network"]["status"] != "ok":
        raise APIError(f"Cannot read network {network_id}: {d['network']['reason']}")
    devices = read(reader, d, "devices", prefix + "/devices", paginate=True, default=[]) or []
    aps = [x for x in devices if str(x.get("model", "")).upper().startswith(("MR", "CW"))]
    aps_sorted = sorted(aps, key=lambda a: (str(a.get("name") or ""), str(a.get("serial") or "")))
    profiles = read(reader, d, "rf_profiles", prefix + "/wireless/rfProfiles", default=[]) or []
    ssids = read(reader, d, "ssids", prefix + "/wireless/ssids", default=[]) or []
    seconds = hours * 3600
    # API constraints verified against the Meraki OpenAPI spec: resolution supports only 600
    # and perPage accepts 3-100 for this endpoint.
    channel = read(reader, d, "channel_utilization", prefix + "/networkHealth/channelUtilization",
                   params={"timespan": seconds, "resolution": 600, "perPage": 100}, paginate=True, default=[]) or []
    stats = read(reader, d, "connection_stats", prefix + "/wireless/connectionStats", params={"timespan": seconds}, default=None)
    per_ap_stats = read(reader, d, "per_ap_connection_stats", prefix + "/wireless/devices/connectionStats", params={"timespan": seconds}, default=[]) or []
    channels = {a.get("serial"): utilization_assessment(a) for a in channel if isinstance(a, dict)}
    connections = {a.get("serial"): connection_assessment(a.get("connectionStats")) for a in per_ap_stats if isinstance(a, dict)}
    if isinstance(channel, list) and channel and d.get("channel_utilization", {}).get("status") == "ok":
        first_item = next((a for a in channel if isinstance(a, dict)), None)
        if first_item is not None:
            wifi0 = first_item.get("wifi0")
            detail = {"items": len(channel), "aps_with_data": sum(1 for v in channels.values() if v),
                      "item_keys": sorted(first_item.keys()), "wifi0_type": type(wifi0).__name__,
                      "wifi0_len": len(wifi0) if isinstance(wifi0, list) else None}
            if isinstance(wifi0, list) and wifi0 and isinstance(wifi0[0], dict):
                detail["point_keys"] = sorted(wifi0[0].keys())
            d["channel_utilization"]["detail"] = detail

    breakdown = fetch_connection_breakdown(reader, d, prefix, seconds, ssids)
    network_latency = latency_summary(read(reader, d, "network_latency", prefix + "/wireless/latencyStats",
                                           params={"timespan": seconds}, default=None))
    per_ap_latency_raw = read(reader, d, "per_ap_latency", prefix + "/wireless/devices/latencyStats",
                              params={"timespan": seconds}, default=[]) or []
    latency_by_serial = {}
    for item in per_ap_latency_raw:
        if isinstance(item, dict) and item.get("serial"):
            summary = latency_summary(item.get("latencyStats"))
            if summary:
                latency_by_serial[str(item["serial"])] = summary
    air_marshal = air_marshal_summary(read(reader, d, "air_marshal", prefix + "/wireless/airMarshal",
                                           params={"timespan": seconds}, default=None))
    client_counts = client_count_summary(read(reader, d, "client_count_history", prefix + "/wireless/clientCountHistory",
                                              params={"timespan": seconds, "resolution": 3600}, default=[]) or [])

    org_id = organization_id or network.get("organizationId")
    band_items = channel_utilization_by_device_items
    if org_id and band_items is None:
        band_items = fetch_channel_utilization_by_device(reader, d, org_id, hours, network_id=network_id)
    band_by_serial = utilization_by_serial_from_bands(band_items)
    band_rows_by_serial = band_utilization_from_items(band_items)
    rf_fallback_used = False
    if not any(channels.values()) and band_by_serial:
        # Fallback for networks where the per-AP channelUtilization time series returns no usable
        # samples: use the organization per-device summary (per-band average percentages).
        rf_fallback_used = True
        for ap in aps_sorted:
            channels[ap.get("serial")] = band_by_serial.get(str(ap.get("serial")))
    if experience_raw is None:
        if org_id:
            fetched = fetch_experience(reader, d, org_id, hours, network_id=network_id)
            experience_raw = experience_by_network(fetched).get(str(network_id), {})
        else:
            experience_raw = {}
            d["experience_metrics"] = {"status": "unavailable", "reason": "network has no organizationId"}
    experience = experience_assessment(experience_raw)

    if org_id:
        if experience_device_raw is None:
            experience_device_raw = fetch_experience_by_device(reader, d, org_id, hours, network_id=network_id)
        if packet_loss_items is None:
            packet_loss_items = fetch_packet_loss(reader, d, org_id, hours, network_id=network_id)
        if device_statuses_items is None:
            device_statuses_items = fetch_device_statuses(reader, d, org_id, network_id=network_id)
        if alerts_items is None:
            alerts_items = fetch_alerts_overview(reader, d, org_id, network_id=network_id)
    experience_by_serial = experience_by_device_serial(experience_device_raw)
    loss_by_serial = packet_loss_by_serial(packet_loss_items)
    status_by_serial = device_status_map(device_statuses_items)
    network_alerts = alerts_by_network(alerts_items).get(str(network_id))

    per_ap = []
    for ap in aps_sorted:
        serial = ap.get("serial")
        serial_key = str(serial)
        wireless = read(reader, d, f"radio_{serial}", f"/devices/{api_id(serial)}/wireless/radio/settings", default=None)
        raw_experience = experience_by_serial.get(serial_key)
        device_experience = experience_assessment(raw_experience) if raw_experience else None
        per_ap.append({"name": ap.get("name") or serial, "serial": serial, "model": ap.get("model"),
                       "rf_profile_id": (wireless or {}).get("rfProfileId") if isinstance(wireless, dict) else None,
                       "radio_settings": wireless, "utilization": channels.get(serial), "connectivity": connections.get(serial),
                       "band_utilization": band_rows_by_serial.get(serial_key),
                       "status": status_by_serial.get(serial_key), "latency": latency_by_serial.get(serial_key),
                       "packet_loss": loss_by_serial.get(serial_key), "client_experience": device_experience})
    # Signal-quality telemetry is device-scoped. Sample evenly across the AP list (sorted by
    # name) so a cap does not always favour the same first N APs.
    sampled = _even_sample(per_ap, signal_limit)
    signal_by_ap = {}
    for ap in sampled:
        serial = ap["serial"]
        samples = read(reader, d, f"signal_{serial}", prefix + "/wireless/signalQualityHistory",
                       params={"timespan": seconds, "resolution": 3600, "deviceSerial": serial}, default=None)
        signal_by_ap[serial] = signal_assessment(samples) if isinstance(samples, list) else None
    for ap in per_ap:
        ap["signal"] = signal_by_ap.get(ap["serial"])
        values = [ap[k]["score"] for k in ("utilization", "connectivity", "signal") if ap.get(k)]
        ap["health_score"] = round(avg(values)) if values else None

    config, issues = config_assessment(profiles, ssids)
    rf_values = [x["score"] for x in channels.values() if x]
    radio_stats = {}
    radio_names = []
    for ap in per_ap:
        for name in ((ap.get("utilization") or {}).get("radios") or {}):
            if name not in radio_names:
                radio_names.append(name)
    for radio in radio_names:
        p90s, non_wifi_p90s = [], []
        for ap in per_ap:
            detail = ((ap.get("utilization") or {}).get("radios") or {}).get(radio)
            if detail:
                p90s.append(detail["p90"])
                if detail.get("p90_non_wifi") is not None:
                    non_wifi_p90s.append(detail["p90_non_wifi"])
        if p90s:
            radio_stats[radio] = {"aps": len(p90s), "mean_p90": round(avg(p90s), 1),
                                  "mean_p90_non_wifi": round(avg(non_wifi_p90s), 1) if non_wifi_p90s else None}
    signal_values = [x["score"] for x in signal_by_ap.values() if x]
    net_conn = connection_assessment(stats)
    if net_conn is not None:
        net_conn["by_band"] = breakdown["by_band"]
        net_conn["by_ssid"] = breakdown["by_ssid"]
    categories = {
        "rf": {"score": round(avg(rf_values), 1), "sampled_aps": len(rf_values), "radios": radio_stats} if rf_values else None,
        "connectivity": net_conn,
        "signal": {"score": round(avg(signal_values), 1), "sampled_aps": len(signal_values)} if signal_values else None,
        "configuration": config,
        "client_experience": experience,
    }
    final = score_categories(categories)
    for ap in per_ap:
        util = ap.get("utilization")
        if util and util["p90"] >= 70:
            issues.append({"severity": "warning", "message": f"{ap['name']}: 90th percentile channel utilization is {util['p90']}%."})
        conn = ap.get("connectivity")
        if conn and conn["total_attempts"] >= 15 and conn["success_rate"] < 85:
            issues.append({"severity": "warning", "message": f"{ap['name']}: connection success {conn['success_rate']}% ({conn['total_attempts']} attempts); most failures at {_top_stage(conn)} stage."})
        status = ap.get("status") or {}
        if status.get("status") in ("offline", "alerting", "dormant"):
            issues.append({"severity": "warning" if status.get("status") == "offline" else "review",
                           "message": f"{ap['name']}: AP status is {status.get('status')} (last reported {status.get('last_reported_at') or 'unknown'})."})
        loss = ap.get("packet_loss") or {}
        for key, label in (("downstream_pct", "downstream"), ("upstream_pct", "upstream")):
            loss_pct = loss.get(key)
            if loss_pct is not None and loss_pct >= 2.0:
                issues.append({"severity": "warning" if loss_pct >= 5 else "review",
                               "message": f"{ap['name']}: {label} packet loss {loss_pct}%."})
        lat = ap.get("latency") or {}
        voice, voice_samples = lat.get("voice"), lat.get("voice_samples")
        if voice is not None and voice > 50 and (voice_samples is None or voice_samples >= 20):
            issues.append({"severity": "warning", "message": f"{ap['name']}: average voice latency {voice} ms (>50 ms, {voice_samples if voice_samples is not None else 'unknown'} samples)."})
        best, best_samples = lat.get("best_effort"), lat.get("best_effort_samples")
        if best is not None and best > 100 and (best_samples is None or best_samples >= 20):
            issues.append({"severity": "review", "message": f"{ap['name']}: average best-effort latency {best} ms (>100 ms, {best_samples if best_samples is not None else 'unknown'} samples)."})
        ap_experience = ap.get("client_experience")
        if ap_experience and ap_experience["score"] < 85:
            issues.append({"severity": "review", "message": f"{ap['name']}: client-experience score {ap_experience['score']}/100."})
    net_conn = categories["connectivity"] or {}
    if net_conn.get("total_attempts", 0) >= 30 and net_conn.get("success_rate", 100) < 85:
        issues.append({"severity": "warning", "message": f"Network connection success is {net_conn['success_rate']}% in the selected window."})
    for band, band_conn in breakdown["by_band"].items():
        if band_conn.get("total_attempts", 0) >= 30 and band_conn.get("success_rate", 100) < 85:
            issues.append({"severity": "warning", "message": f"{band} GHz connection success is {band_conn['success_rate']}% over {band_conn['total_attempts']} attempts; most failures at {_top_stage(band_conn)} stage."})
    for ssid_conn in breakdown["by_ssid"].values():
        if ssid_conn.get("total_attempts", 0) >= 30 and ssid_conn.get("success_rate", 100) < 85:
            issues.append({"severity": "review", "message": f"SSID '{ssid_conn.get('name')}': connection success {ssid_conn['success_rate']}% over {ssid_conn['total_attempts']} attempts; most failures at {_top_stage(ssid_conn)} stage."})
    if experience:
        if experience["score"] < 85:
            issues.append({"severity": "warning", "message": f"Client-experience score is {experience['score']}/100 across Meraki Assurance metrics; review the component breakdown."})
        for contributor in experience["top_failure_contributors"][:2]:
            if contributor["share"] >= 20:
                issues.append({"severity": "review", "message": f"Client-experience failure contributor: {contributor['name']} ({contributor['metric']}, {contributor['share']}% of failures)."})
    else:
        issues.append({"severity": "info", "message": "Client-experience metrics (Meraki Assurance wireless experience) were not available for this network; category excluded and remaining weights renormalized."})
    worst_util = worst_by_band(per_ap, 10)
    for band, band_rows in worst_util.items():
        if band_rows:
            top = band_rows[0]
            issues.append({"severity": "info", "message": f"Worst {band} GHz channel utilization: {top['ap']} p90 total {top['p90']}% (802.11 {top['p90_wifi']}%, non-802.11 {top['p90_non_wifi']}%, peak {top['peak']}%)."})
    if air_marshal and (air_marshal.get("rogue") or air_marshal.get("spoof")):
        issues.append({"severity": "review", "message": f"Air Marshal detected {air_marshal['rogue']} rogue and {air_marshal['spoof']} spoof SSID(s) in the window; see the Air Marshal section."})
    if rf_fallback_used:
        issues.append({"severity": "info", "message": "Primary channelUtilization endpoint returned no usable per-AP time series; RF scores use the organization per-device channel utilization summary (per-band averages, not time series)."})
    if categories["rf"] is None:
        cu = d.get("channel_utilization", {})
        extra = ""
        if cu.get("status") == "ok":
            det = cu.get("detail") or {}
            extra = (f" Endpoint returned {cu.get('items')} AP records; usable APs: {det.get('aps_with_data')}; "
                     f"item keys: {det.get('item_keys')}; wifi0 length: {det.get('wifi0_len')}; point keys: {det.get('point_keys')}.")
        issues.append({"severity": "warning", "message": "RF utilization category unavailable: no channel utilization data was used (see Unavailable data sources)." + extra})
    if network_alerts and (network_alerts.get("total") or 0) > 0:
        severity_text = ", ".join(f"{k} {v}" for k, v in (network_alerts.get("by_severity") or {}).items()) or "no severity breakdown"
        issues.append({"severity": "review", "message": f"{network_alerts['total']} active assurance alert(s) for this network ({severity_text})."})
    if len(per_ap) > len(sampled):
        issues.append({"severity": "info", "message": f"Signal-quality sampling limited to {len(sampled)} of {len(per_ap)} APs (evenly distributed by name); use --signal-limit 0 for all APs."})
    if final["coverage_percent"] < 70:
        issues.append({"severity": "warning", "message": f"Limited score coverage: {final['coverage_percent']}% of category weights have data; interpret cautiously."})
    ap_status_counts = dict(Counter(((ap.get("status") or {}).get("status") or "unknown") for ap in per_ap))
    return {"generated_at": datetime.now(timezone.utc).isoformat(),
            "network": {"id": network_id, "name": network.get("name", network_id), "organizationId": org_id},
            "window_hours": hours, "ap_count": len(aps), "score": final, "categories": categories,
            "findings": issues,
            "per_ap": sorted(per_ap, key=lambda x: (x["health_score"] is None, x["health_score"] or 0)),
            "wireless_latency": network_latency, "packet_loss": packet_loss_aggregate(packet_loss_items),
            "client_counts": client_counts, "air_marshal": air_marshal, "alerts": network_alerts,
            "ap_status": ap_status_counts, "worst_utilization_by_band": worst_util,
            "rf_profiles": profiles, "ssids": ssids, "data_sources": d,
            "methodology": METHODOLOGY}


def aggregate_categories(results):
    """AP-weighted mean of network category scores; networks with no APs do not contribute."""
    aggregated = {}
    for key in WEIGHTS:
        pairs = []
        for result in results:
            category = (result.get("categories") or {}).get(key)
            ap_count = result.get("ap_count") or 0
            if isinstance(category, dict) and category.get("score") is not None and ap_count > 0:
                pairs.append((float(category["score"]), ap_count))
        weight = sum(w for _, w in pairs)
        aggregated[key] = {"score": round(sum(s * w for s, w in pairs) / weight, 1), "weighted_aps": weight} if weight > 0 else None
    return aggregated


def audit_org(reader, org_id, hours=24, signal_limit=0, collect=None):
    d = {}
    org_id = str(org_id)
    organization = read(reader, d, "organization", f"/organizations/{api_id(org_id)}", default={}) or {}
    networks = read(reader, d, "org_networks", f"/organizations/{api_id(org_id)}/networks", params={"perPage": 1000}, paginate=True, default=[]) or []
    if d["org_networks"]["status"] != "ok":
        # Never write a report that implies "0 networks" when the real cause is a bad key or
        # missing access: abort loudly instead.
        raise APIError(f"Cannot list networks for organization {org_id}: {d['org_networks']['reason']}")
    wireless = [n for n in networks if "wireless" in (n.get("productTypes") or [])]
    raw_experience = fetch_experience(reader, d, org_id, hours) if wireless else {}
    experience_map = experience_by_network(raw_experience)
    experience_device_raw = fetch_experience_by_device(reader, d, org_id, hours) if wireless else {}
    packet_loss_items = fetch_packet_loss(reader, d, org_id, hours) if wireless else []
    device_statuses_items = fetch_device_statuses(reader, d, org_id) if wireless else []
    alerts_items = fetch_alerts_overview(reader, d, org_id) if wireless else []
    channel_utilization_by_device_items = fetch_channel_utilization_by_device(reader, d, org_id, hours) if wireless else []
    results, skipped, failed = [], [], []
    for net in wireless:
        nid = str(net.get("id"))
        name = net.get("name") or nid
        try:
            result = assess(reader, nid, hours, signal_limit, organization_id=org_id, experience_raw=experience_map.get(nid, {}),
                            experience_device_raw=experience_device_raw, packet_loss_items=packet_loss_items,
                            device_statuses_items=device_statuses_items, alerts_items=alerts_items,
                            channel_utilization_by_device_items=channel_utilization_by_device_items)
        except APIError as e:
            failed.append({"network": name, "id": nid, "reason": str(e)})
            d[f"network_{nid}"] = {"status": "unavailable", "reason": str(e)}
            continue
        results.append(result)
        if result["ap_count"] == 0:
            skipped.append({"network": name, "id": nid})
    active = [r for r in results if r["ap_count"] > 0]
    aggregated = aggregate_categories(active)
    final = score_categories(aggregated)
    findings = [{"severity": "info", "message": f"Organization score is the AP-weighted mean of {len(active)} wireless network(s) with APs ({sum(r['ap_count'] for r in active)} APs); category scores use the same weights as the per-network assessment."}]
    if skipped:
        findings.append({"severity": "info", "message": f"{len(skipped)} wireless network(s) have no APs and were excluded: " + ", ".join(s["network"] for s in skipped[:10]) + ("..." if len(skipped) > 10 else "")})
    if failed:
        findings.append({"severity": "warning", "message": f"{len(failed)} network(s) could not be audited: " + "; ".join(f"{f['network']} ({f['reason']})" for f in failed[:5])})
    for result in active:
        for finding in result["findings"]:
            if finding["severity"] in ("warning", "review"):
                findings.append({"severity": finding["severity"], "message": f"[{result['network']['name']}] {finding['message']}"})
    missing = [r["network"]["name"] for r in active if not (r.get("categories") or {}).get("client_experience")]
    if active and len(missing) == len(active):
        findings.append({"severity": "info", "message": "Client-experience metrics were unavailable for every network (Meraki Assurance wireless-experience endpoints returned no data); category excluded and weights renormalized."})
    elif missing:
        findings.append({"severity": "info", "message": f"Client-experience metrics were unavailable for {len(missing)} network(s): " + ", ".join(missing[:10]) + ("..." if len(missing) > 10 else "")})
    if final["coverage_percent"] < 70:
        findings.append({"severity": "warning", "message": f"Limited score coverage: {final['coverage_percent']}% of category weights have data; interpret cautiously."})
    summaries = [{"id": r["network"]["id"], "name": r["network"]["name"], "ap_count": r["ap_count"], "score": r["score"],
                  "categories": r["categories"], "findings": r["findings"], "ap_status": r.get("ap_status"),
                  "packet_loss": r.get("packet_loss"), "wireless_latency": r.get("wireless_latency"),
                  "alerts": r.get("alerts"), "client_counts": r.get("client_counts"),
                  "air_marshal": r.get("air_marshal"), "data_sources": r.get("data_sources"),
                  "worst_utilization": {band: rows[:3] for band, rows in worst_by_band(r.get("per_ap") or [], 3).items()}} for r in results]
    if collect is not None:
        collect.extend(results)
    return {"generated_at": datetime.now(timezone.utc).isoformat(),
            "organization": {"id": org_id, "name": organization.get("name") or org_id},
            "window_hours": hours, "network_count": len(active), "ap_count": sum(r["ap_count"] for r in active),
            "score": final, "categories": aggregated, "findings": findings, "networks": summaries,
            "skipped_networks": skipped, "failed_networks": failed, "data_sources": d, "methodology": METHODOLOGY}


CSS = """body{font:15px system-ui,Arial;background:#f4f6fa;color:#1a2434;margin:0;padding:30px}main{max-width:1050px;margin:auto}header,.panel{background:white;border:1px solid #e1e5ed;border-radius:12px;padding:22px;margin-bottom:18px}h1{margin:4px 0}h2{margin:0 0 16px}.sub{color:#667085}.score{font-size:46px;font-weight:750}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:10px}.stat{border:1px solid #e1e5ed;border-radius:10px;padding:14px}.stat b{font-size:23px}table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:10px;border-bottom:1px solid #eee}th{background:#f8f9fb}.warning{color:#9b4e00}.review{color:#785700}pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#f8f9fb;padding:12px;border-radius:8px}small{color:#667085} .bar{background:#e5e7eb;height:9px;border-radius:10px;overflow:hidden;margin-top:8px}.fill{height:100%;background:#2563eb}.rf-card{padding:18px;border:1px solid #e1e5ed;border-radius:12px;margin-top:18px}.rf-heading{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}.rf-heading h3{margin:0 0 5px}.rf-pill{background:#e8f1ff;color:#174b91;border-radius:999px;padding:5px 10px;font-size:13px;font-weight:650}.rf-overview{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:10px;margin:18px 0}.rf-fact{background:#f8f9fb;border-radius:8px;padding:11px}.rf-fact span{display:block;color:#667085;font-size:12px;margin-bottom:5px}.rf-fact strong{font-size:14px}h4{margin:20px 0 9px}.table-scroll{overflow-x:auto}.rf-card table{font-size:13px}.rf-card td,.rf-card th{vertical-align:top}.raw-data{margin-top:16px}.raw-data summary{cursor:pointer;color:#2563eb;padding:10px}.raw-data pre{max-height:520px;overflow:auto;font-size:12px}@media print{body{background:white;padding:0}header,.panel{break-inside:avoid}.raw-data{display:none}}.controls{display:flex;gap:10px;flex-wrap:wrap;align-items:center;margin-bottom:10px}.controls input,.controls select{padding:5px 7px;border:1px solid #cbd5e1;border-radius:6px;font:inherit}.legend{margin:10px 0;padding:10px 14px;background:#f8f9fb;border-radius:8px;font-size:13px}.legend summary{cursor:pointer;font-weight:650}.legend ul{margin:8px 0 0 18px;padding:0}.legend li{margin:4px 0}.controls button{padding:5px 10px;border:1px solid #cbd5e1;border-radius:6px;background:#fff;cursor:pointer;font:inherit}.controls button:hover{background:#f1f5f9}"""


def _category_cards(categories):
    def card(label, value):
        score = value.get("score") if isinstance(value, dict) else None
        width = clamp(score) if score is not None else 0
        return f'<div class="stat"><div>{html.escape(label.replace("_", " ").title())}</div><b>{html.escape(str(score)) if score is not None else "N/A"}</b><small> / 100</small><div class="bar"><div class="fill" style="width:{width}%"></div></div></div>'
    return "".join(card(k, v) for k, v in categories.items())


def _methodology_html(methodology):
    weights = ", ".join(f"{k.replace('_', ' ')} {v}%" for k, v in methodology["weights"].items())
    return (f"<p>Heuristic score, not an official Cisco/Meraki measurement. Category weights: {html.escape(weights)}. "
            f"{html.escape(methodology.get('missing_data', ''))} {html.escape(methodology.get('client_experience', ''))} "
            "Interpret the score alongside measurements and coverage. Do not use alone for contractual quality claims.</p>")


def render_rf_profiles(profiles, per_ap=None):
    """Readable RF configuration summary; raw API data remains in JSON export."""
    esc = lambda value: html.escape(str(value), quote=True)
    def yesno(value):
        return 'Enabled' if value is True else 'Disabled' if value is False else 'Not specified'
    def display(value, unit=''):
        return esc(str(value) + unit) if value is not None else 'Not specified'
    def get_band(profile, key):
        return profile.get(key) or {}
    def table_row(label, first, second):
        return f'<tr><th scope="row">{esc(label)}</th><td>{first}</td><td>{second}</td></tr>'
    per_ap = per_ap or []
    ap_counts = Counter(str(a.get('rf_profile_id')) for a in per_ap if a.get('rf_profile_id') is not None)
    if not profiles:
        return '<p class="sub">No RF profile data available from the API.</p>'
    cards = []
    for profile in profiles:
        if not isinstance(profile, dict):
            continue
        name = esc(profile.get('name') or 'Unnamed profile')
        profile_id = str(profile.get('id', ''))
        count = ap_counts.get(profile_id, 0)
        flags = []
        if profile.get('isIndoorDefault'): flags.append('Indoor default')
        if profile.get('isOutdoorDefault'): flags.append('Outdoor default')
        if profile.get('isMixedDefault'): flags.append('Mixed default')
        if not flags: flags.append('Custom / standard')
        bands = (profile.get('apBandSettings') or {}).get('bands') or {}
        enabled_bands = bands.get('enabled') or []
        overview = [
            ('Profile type', ', '.join(flags)),
            ('Assigned APs', str(count)),
            ('Enabled bands', ', '.join(enabled_bands) if enabled_bands else 'Not specified'),
            ('Band steering', yesno((profile.get('apBandSettings') or {}).get('bandSteeringEnabled'))),
            ('Client balancing', yesno(profile.get('clientBalancingEnabled'))),
            ('Minimum bitrate mode', profile.get('minBitrateType') or 'Not specified'),
        ]
        overview_html = ''.join(f'<div class="rf-fact"><span>{esc(label)}</span><strong>{esc(value)}</strong></div>' for label, value in overview)
        b24 = get_band(profile, 'twoFourGhzSettings')
        b5 = get_band(profile, 'fiveGhzSettings')
        band_rows = ''.join([
            table_row('Minimum TX power', display(b24.get('minPower'), ' dBm'), display(b5.get('minPower'), ' dBm')),
            table_row('Maximum TX power', display(b24.get('maxPower'), ' dBm'), display(b5.get('maxPower'), ' dBm')),
            table_row('Minimum bitrate', display(b24.get('minBitrate'), ' Mbps'), display(b5.get('minBitrate'), ' Mbps')),
            table_row('Channel width', display(b24.get('channelWidth'), ' MHz'), display(b5.get('channelWidth'), ' MHz') if str(b5.get('channelWidth', '')).isdigit() else display(b5.get('channelWidth'))),
            table_row('Allowed channels', esc(', '.join(map(str, b24.get('validAutoChannels') or [])) or 'Not specified'), esc(', '.join(map(str, b5.get('validAutoChannels') or [])) or 'Not specified')),
            table_row('802.11ax', esc(yesno((b24.get('dot11ax') or {}).get('enabled', b24.get('axEnabled')))), esc(yesno((b5.get('dot11ax') or {}).get('enabled')))),
            table_row('RX-SOP', display(b24.get('rxsop')), display(b5.get('rxsop'))),
        ])
        ssid_entries = profile.get('perSsidSettings') or {}
        ssid_rows = []
        for number, ssid in sorted(ssid_entries.items(), key=lambda entry: int(entry[0]) if str(entry[0]).isdigit() else 9999):
            if not isinstance(ssid, dict) or str(ssid.get('name', '')).startswith('Unconfigured SSID'):
                continue
            ssid_bands = ', '.join((ssid.get('bands') or {}).get('enabled') or []) or 'Not specified'
            ssid_rows.append('<tr>' + ''.join(f'<td>{esc(x)}</td>' for x in [number, ssid.get('name', ''), ssid_bands, str(ssid.get('minBitrate')) + ' Mbps' if ssid.get('minBitrate') is not None else 'Not specified', yesno(ssid.get('bandSteeringEnabled'))]) + '</tr>')
        ssid_table = ('<h4>SSID-specific settings <small>(configured entries only)</small></h4><div class="table-scroll"><table><thead><tr><th>Slot</th><th>SSID</th><th>Bands</th><th>Minimum bitrate</th><th>Band steering</th></tr></thead><tbody>' + ''.join(ssid_rows) + '</tbody></table></div>') if ssid_rows else '<p class="sub">No configured per-SSID overrides reported.</p>'
        cards.append(f'<article class="rf-card"><div class="rf-heading"><div><h3>{name}</h3><small>Profile ID: {esc(profile_id)}</small></div><span class="rf-pill">{count} APs assigned</span></div><div class="rf-overview">{overview_html}</div><h4>Radio configuration</h4><div class="table-scroll"><table><thead><tr><th>Setting</th><th>2.4 GHz</th><th>5 GHz</th></tr></thead><tbody>{band_rows}</tbody></table></div>{ssid_table}</article>')
    return ''.join(cards) + '<details class="raw-data"><summary>Show raw RF profile JSON (advanced)</summary><pre>' + esc(json.dumps(profiles, indent=2)) + '</pre></details>'


def _html_table(headers, rows, *, table_id=None, sortable=False, numeric_cols=(), row_attrs=None):
    esc = lambda v: html.escape(str(v))
    def header_cell(index, label):
        if sortable:
            kind = "number" if index in numeric_cols else "text"
            return f'<th data-sort="{kind}" style="cursor:pointer" title="Click to sort">{esc(label)}</th>'
        return f"<th>{esc(label)}</th>"
    head = "".join(header_cell(index, label) for index, label in enumerate(headers))
    body = []
    for index, row in enumerate(rows):
        attrs = ""
        if row_attrs and index < len(row_attrs) and row_attrs[index]:
            attrs = "".join(f' data-{key}="{esc(value)}"' for key, value in row_attrs[index].items())
        body.append(f"<tr{attrs}>" + "".join(f"<td>{esc(cell)}</td>" for cell in row) + "</tr>")
    id_attr = f' id="{esc(table_id)}"' if table_id else ""
    return f'<div style="overflow:auto"><table{id_attr}><thead><tr>{head}</tr></thead><tbody>{"".join(body)}</tbody></table></div>'


def _show(value, suffix=""):
    if value is None:
        return "N/A"
    if isinstance(value, float):
        return f"{round(value, 2)}{suffix}"
    return f"{value}{suffix}"


REPORT_JS = """<script>
(function () {
  function cellValue(row, idx) {
    var c = row.children[idx];
    if (!c) return '';
    var v = c.getAttribute('data-value');
    return v !== null ? v : c.textContent.trim();
  }
  document.addEventListener('click', function (ev) {
    var th = ev.target.closest('th[data-sort]');
    if (!th) return;
    var table = th.closest('table');
    if (!table || !table.tBodies.length) return;
    var idx = Array.prototype.indexOf.call(th.parentNode.children, th);
    var numeric = th.getAttribute('data-sort') === 'number';
    var asc = th.dataset.dir !== 'asc';
    Array.prototype.forEach.call(th.parentNode.children, function (x) { x.removeAttribute('data-dir'); });
    th.dataset.dir = asc ? 'asc' : 'desc';
    var tbody = table.tBodies[0];
    var rows = Array.prototype.slice.call(tbody.rows);
    rows.sort(function (a, b) {
      var x = cellValue(a, idx), y = cellValue(b, idx);
      if (numeric) {
        x = parseFloat(x); y = parseFloat(y);
        if (isNaN(x)) x = -Infinity;
        if (isNaN(y)) y = -Infinity;
        return asc ? x - y : y - x;
      }
      return asc ? x.localeCompare(y) : y.localeCompare(x);
    });
    rows.forEach(function (r) { tbody.appendChild(r); });
  });
  var bandSel = document.getElementById('cu-band-filter');
  var apInput = document.getElementById('cu-ap-filter');
  var minInput = document.getElementById('cu-min-p90');
  var countEl = document.getElementById('cu-count');
  function applyFilter() {
    var table = document.getElementById('cu-table');
    if (!table || !table.tBodies.length) return;
    var band = bandSel ? bandSel.value : '';
    var ap = apInput ? apInput.value.trim().toLowerCase() : '';
    var min = minInput ? parseFloat(minInput.value) : NaN;
    var shown = 0, total = table.tBodies[0].rows.length;
    Array.prototype.forEach.call(table.tBodies[0].rows, function (r) {
      var ok = (!band || r.dataset.band === band) &&
               (!ap || (r.dataset.ap || '').indexOf(ap) !== -1) &&
               (isNaN(min) || parseFloat(r.dataset.p90 || '-1') >= min);
      r.style.display = ok ? '' : 'none';
      if (ok) shown++;
    });
    if (countEl) countEl.textContent = shown + ' of ' + total + ' rows shown';
  }
  if (bandSel) {
    bandSel.addEventListener('change', applyFilter);
    if (apInput) apInput.addEventListener('input', applyFilter);
    if (minInput) minInput.addEventListener('input', applyFilter);
    applyFilter();
  }
  var apmAp = document.getElementById('apm-ap-filter');
  var apmBand = document.getElementById('apm-band-filter');
  var apmMinP = document.getElementById('apm-min-p90');
  var apmMinL = document.getElementById('apm-min-loss');
  var apmCount = document.getElementById('apm-count');
  function applyApMatrixFilter() {
    var table = document.getElementById('ap-matrix');
    if (!table || !table.tBodies.length) return;
    var ap = apmAp ? apmAp.value.trim().toLowerCase() : '';
    var band = apmBand ? apmBand.value : '';
    var minP = apmMinP ? parseFloat(apmMinP.value) : NaN;
    var minL = apmMinL ? parseFloat(apmMinL.value) : NaN;
    var shown = 0, total = table.tBodies[0].rows.length;
    Array.prototype.forEach.call(table.tBodies[0].rows, function (r) {
      var p90 = NaN;
      if (band === '2.4') p90 = parseFloat(r.dataset.p9024);
      else if (band === '5') p90 = parseFloat(r.dataset.p905);
      else if (band === '6') p90 = parseFloat(r.dataset.p906);
      else p90 = parseFloat(r.dataset.worstp90);
      var loss = parseFloat(r.dataset.lossmax);
      var ok = (!ap || (r.dataset.ap || '').indexOf(ap) !== -1) &&
               (isNaN(minP) || (!isNaN(p90) && p90 >= minP)) &&
               (isNaN(minL) || (!isNaN(loss) && loss >= minL));
      r.style.display = ok ? '' : 'none';
      if (ok) shown++;
    });
    if (apmCount) apmCount.textContent = shown + ' of ' + total + ' APs shown';
  }
  if (apmAp) {
    apmAp.addEventListener('input', applyApMatrixFilter);
    if (apmBand) apmBand.addEventListener('change', applyApMatrixFilter);
    if (apmMinP) apmMinP.addEventListener('input', applyApMatrixFilter);
    if (apmMinL) apmMinL.addEventListener('input', applyApMatrixFilter);
    applyApMatrixFilter();
  }
  var csvBtn = document.getElementById('apm-csv');
  if (csvBtn) {
    csvBtn.addEventListener('click', function () {
      var table = document.getElementById('ap-matrix');
      if (!table || !table.tBodies.length) return;
      var rows = Array.prototype.slice.call(table.tHead.rows).concat(Array.prototype.slice.call(table.tBodies[0].rows));
      var csv = rows.map(function (row) {
        return Array.prototype.map.call(row.cells, function (cell) {
          var text = cell.textContent.trim().replace(/"/g, '""');
          return '"' + text + '"';
        }).join(',');
      }).join(String.fromCharCode(13, 10));
      var blob = new Blob([csv], {type: 'text/csv;charset=utf-8'});
      var a = document.createElement('a');
      a.href = URL.createObjectURL(blob);
      a.download = 'ap-troubleshooting-matrix.csv';
      document.body.appendChild(a);
      a.click();
      setTimeout(function () { URL.revokeObjectURL(a.href); a.remove(); }, 0);
    });
  }
})();
</script>"""


def render_dhcp_html(result):
    esc = lambda v: html.escape(str(v))
    fc = result.get("failed_connections") or {}
    network = result.get("network") or {}

    def table(headers, rows, **kwargs):
        if not rows:
            return '<p class="sub">No rows.</p>'
        return _html_table(headers, rows, sortable=True, **kwargs)

    facts = []

    def fact(label, value):
        facts.append(f'<div class="rf-fact"><span>{esc(label)}</span><strong>{esc(value)}</strong></div>')

    fact("Failed connection events", fc.get("total_events", 0))
    fact("Window", f"{result.get('window_hours')} hours")
    if result.get("serial_filter"):
        fact("AP serial filter", result["serial_filter"])
    step_items = list((fc.get("by_failure_step") or {}).items())
    if step_items:
        fact("Failure steps", ", ".join(f"{k}: {v}" for k, v in step_items))
    ssid_items = fc.get("by_ssid") or []
    if ssid_items:
        fact("Top SSID", f"{ssid_items[0]['name']} ({ssid_items[0]['count']})")
    ap_items = fc.get("by_ap") or []
    if ap_items:
        fact("Top AP", f"{ap_items[0]['name']} ({ap_items[0]['count']})")
    client_items = fc.get("top_clients") or []
    if client_items:
        fact("Top client", f"{client_items[0]['clientMac']} ({client_items[0]['count']})")
    snapshot = f'<div class="rf-overview">{"".join(facts)}</div>'

    ap_table = table(["AP", "Serial", "Failed events"], [[a.get("name"), a.get("serial"), a.get("count")] for a in ap_items], numeric_cols={2})
    ssid_table = table(["SSID", "SSID #", "Failed events"], [[s.get("name"), s.get("ssid_number"), s.get("count")] for s in ssid_items], numeric_cols={2})
    step_table = table(["Failure step", "Count"], [[k, v] for k, v in step_items], numeric_cols={1})
    type_table = table(["Failure step:type", "Count"], [[k, v] for k, v in (fc.get("by_type") or {}).items()], numeric_cols={1})
    vlan_table = table(["Client VLAN", "Failed events"], [[v.get("vlan"), v.get("count")] for v in (fc.get("by_vlan") or [])], numeric_cols={1})
    radio_table = table(["Radio", "Failed events"], [[k, v] for k, v in (fc.get("by_radio") or {}).items()], numeric_cols={1})
    hour_table = table(["Hour (UTC)", "Failed events"], [[h.get("hour"), h.get("count")] for h in (fc.get("by_hour") or [])], numeric_cols={1})
    client_rows = []
    for c in client_items:
        steps = ", ".join(f"{k}: {v}" for k, v in (c.get("steps") or {}).items())
        pol = c.get("policy") or {}
        policy_text = pol.get("devicePolicy") or ("Blocked" if pol.get("blocked") else "N/A")
        blocked_ssids = [str(x.get("ssidNumber")) for x in (pol.get("policiesBySsid") or [])
                         if str(x.get("devicePolicy") or "").lower() == "blocked"]
        if blocked_ssids and str(policy_text).lower() != "blocked":
            policy_text = f"{policy_text}; blocked on SSID {', '.join(blocked_ssids)}"
        info = c.get("client_info") or {}
        ident = " · ".join(str(x) for x in (info.get("description"), info.get("os") or info.get("manufacturer"),
                                            info.get("ip")) if x)
        client_rows.append([c.get("clientMac"), c.get("count"), policy_text, ident,
                            ", ".join(c.get("ssids") or []), ", ".join(c.get("aps") or []), steps,
                            c.get("last_ts") or ""])
    client_table = table(["Client MAC", "Failed events", "Policy", "Device (description / OS / IP)", "SSIDs", "APs",
                          "By step", "Last event (UTC)"], client_rows, numeric_cols={1})

    blocked_clients = [c for c in client_items if (c.get("policy") or {}).get("blocked")]
    blocked_note = ""
    if blocked_clients:
        blocked_total = sum(int(c.get("count") or 0) for c in blocked_clients)
        parts = []
        for c in blocked_clients:
            pol = c.get("policy") or {}
            blocked_ssids = [str(x.get("ssidNumber")) for x in (pol.get("policiesBySsid") or [])
                             if str(x.get("devicePolicy") or "").lower() == "blocked"]
            detail = pol.get("devicePolicy") or "Blocked"
            if blocked_ssids and str(detail).lower() != "blocked":
                detail = f"{detail}; blocked on SSID {', '.join(blocked_ssids)}"
            parts.append(f"{c.get('clientMac')} — {c.get('count')} events, policy: {detail}")
        blocked_note = ('<div class="legend" style="border-left:4px solid #9b4e00">'
                        '<b>Blocked client policy explains these failures.</b> A client set to <b>Blocked</b> in Dashboard can still '
                        'associate/authenticate, but the AP drops its traffic, so it keeps retrying DHCP and every attempt is logged as a '
                        f'DHCP failure (commonly "NO DHCP ack"). Blocked top client(s): {esc("; ".join(parts))} ({blocked_total} of '
                        f'{fc.get("total_events", 0)} events). Fix or unblock the client, or ignore these events — they inflate AP/SSID '
                        'connection-failure statistics without indicating a network fault.</div>')
    recent_rows = []
    for e in fc.get("recent_events") or []:
        recent_rows.append([e.get("ts") or "", e.get("ap") or "", e.get("ssid") or "", e.get("vlan"),
                            e.get("clientMac") or "", e.get("radio"), e.get("failureStep") or "", e.get("type") or ""])
    recent_table = table(["Time (UTC)", "AP", "SSID", "VLAN", "Client MAC", "Radio", "Failure step", "Type"], recent_rows)

    per_ssid_html = []
    for group in result.get("per_ap_dhcp_by_ssid") or []:
        rows = []
        for row in group.get("aps") or []:
            counts = row.get("counts") or {}
            rows.append([row.get("name"), row.get("serial"), row.get("attempts"),
                         _show(row.get("success_rate"), "%"), counts.get("assoc", 0), counts.get("auth", 0),
                         counts.get("dhcp", 0), counts.get("dns", 0)])
        per_ssid_html.append(f'<h4>{esc(group.get("name"))} (SSID {esc(group.get("ssid_number"))}) — APs with DHCP failures</h4>' +
                             table(["AP", "Serial", "Attempts", "Success %", "Assoc fail", "Auth fail", "DHCP fail", "DNS fail"],
                                   rows, numeric_cols={2, 3, 4, 5, 6, 7}))
    per_ssid_ap_html = "".join(per_ssid_html) if per_ssid_html else '<p class="sub">No per-SSID AP DHCP failures reported.</p>'

    client_events_html = []
    for item in result.get("client_events") or []:
        ev = item.get("events")
        pol = item.get("policy") or {}
        info = item.get("client_info") or {}
        meta = []
        if pol:
            meta.append("policy: " + str(pol.get("devicePolicy") or ("Blocked" if pol.get("blocked") else "unknown")))
        ident = " · ".join(str(x) for x in (info.get("description"), info.get("os") or info.get("manufacturer"),
                                            info.get("ip")) if x)
        if ident:
            meta.append(ident)
        header = (f'<h4>{esc(item.get("clientMac"))} — {esc(item.get("failed_connections"))} failed connection event(s)'
                  + (f' · {esc(" · ".join(meta))}' if meta else '') + '</h4>')
        if not ev:
            client_events_html.append(header + '<p class="sub">No DHCP connectivity events returned for this client.</p>')
            continue
        summary_bits = [f"DHCP events: {ev.get('total_events')}",
                        "Types: " + (", ".join(f"{k} ({v})" for k, v in (ev.get("by_type_subtype") or {}).items()) or "N/A"),
                        "Severity: " + (", ".join(f"{k} ({v})" for k, v in (ev.get("by_severity") or {}).items()) or "N/A"),
                        "Bands: " + (", ".join(f"{k} GHz ({v})" for k, v in (ev.get("by_band") or {}).items()) or "N/A"),
                        f"RSSI avg/min/max: {_show(ev.get('rssi_avg'))} / {_show(ev.get('rssi_min'))} / {_show(ev.get('rssi_max'))} dBm",
                        f"Duration avg/max: {_show(ev.get('duration_avg_ms'))} / {_show(ev.get('duration_max_ms'))} ms"]
        rows = []
        for e in ev.get("recent_events") or []:
            rows.append([e.get("occurredAt") or "", e.get("type") or "", e.get("subtype") or "", e.get("severity") or "",
                         e.get("band") or "", e.get("channel"), e.get("rssi"), e.get("durationMs"), e.get("deviceSerial") or ""])
        body = (f'<p class="sub">{esc(" · ".join(summary_bits))}</p>' +
                table(["Occurred at", "Type", "Subtype", "Severity", "Band", "Channel", "RSSI dBm", "Duration ms", "AP serial"],
                      rows, numeric_cols={5, 6, 7}))
        client_events_html.append(header + body)
    client_events_section = "".join(client_events_html) if client_events_html else '<p class="sub">No client connectivity events pulled.</p>'

    missing = "".join(f"<li>{esc(name)}: {esc(val.get('reason', 'unavailable'))}</li>"
                      for name, val in (result.get("data_sources") or {}).items()
                      if isinstance(val, dict) and val.get("status") != "ok")
    return f'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>DHCP failure drilldown — {esc(network.get('name', ''))}</title><style>{CSS}</style></head><body><main><header><small>MERAKI CONNECTION FAILURE DRILLDOWN • DHCP / AUTH / ASSOC STAGES • READ-ONLY • v{VERSION}</small><h1>{esc(network.get('name', 'Network'))}</h1><div class="sub">{esc(result.get('generated_at'))} • {result.get('window_hours')}h window • network {esc(network.get('id'))}</div></header><section class="panel"><h2>Snapshot</h2>{snapshot}{blocked_note}</section><section class="panel"><h2>Failed connection events by AP</h2><p class="sub">From Meraki /wireless/failedConnections: one event per client onboarding failure. failureStep is assoc, auth, dhcp or dns.</p>{ap_table}</section><section class="panel"><h2>By SSID</h2>{ssid_table}</section><section class="panel"><h2>By failure step and type</h2><div class="grid" style="grid-template-columns:1fr 1fr;gap:18px"><div>{step_table}</div><div>{type_table}</div></div></section><section class="panel"><h2>By VLAN, radio and hour</h2><div class="grid" style="grid-template-columns:1fr 1fr;gap:18px"><div>{vlan_table}</div><div>{radio_table}</div></div><h4>Failures by hour (UTC)</h4>{hour_table}</section><section class="panel"><h2>Top failing clients</h2>{client_table}</section><section class="panel"><h2>DHCP failures by AP and SSID</h2><p class="sub">Per-AP connectionStats filtered to SSIDs that had DHCP failures in this window. This shows whether failures are isolated to one AP/SSID or spread across the network.</p>{per_ssid_ap_html}</section><section class="panel"><h2>DHCP connectivity events for top clients</h2><p class="sub">Most recent DHCP-stage events from /wireless/clients/{{clientId}}/connectivityEvents for the top failing client MACs. RSSI is the client signal at the AP when the event occurred — weak RSSI points to air/coverage loss, good RSSI with DHCP timeout points to the server/relay/switch path.</p>{client_events_section}</section><section class="panel"><h2>Recent failed connection events (up to 200)</h2>{recent_table}</section><section class="panel"><h2>Unavailable data sources</h2><ul>{missing or '<li>None reported.</li>'}</ul></section><section class="panel"><h2>Methodology</h2><p class="sub">Read-only GET requests. failedConnections gives one record per failed onboarding attempt with ssidNumber, vlan, clientMac, serial, radio, failureStep, type and ts. Per-SSID AP breakdown comes from devices/connectionStats filtered with ssid=N. Client connectivityEvents are pulled for the top N failing client MACs (default 5) with types=dhcp. Timestamps are UTC. VLAN is the client LAN reported by Meraki for the failed attempt.</p></section></main>{REPORT_JS}</body></html>'''


def render_html(result):
    esc = lambda v: html.escape(str(v))
    score = result["score"]["score"]
    cats = result["categories"]
    cat = _category_cards(cats)
    findings = "".join(f'<li class="{esc(f["severity"])}">{esc(f["message"])}</li>' for f in result["findings"])
    per_ap = result.get("per_ap") or []

    def signal_text(ap):
        signal = ap.get("signal") or {}
        if signal.get("avg_snr") is not None:
            return f"{signal['avg_snr']} dB SNR"
        if signal.get("avg_rssi") is not None:
            return f"{signal['avg_rssi']} dBm RSSI"
        return "N/A"

    def radio_pair(util, key):
        radios = (util or {}).get("radios") or {}
        values = [(_show(radios[r].get(key)) if r in radios else None) for r in ("wifi0", "wifi1", "wifi2")]
        values = [v for v in values if v is not None]
        return " / ".join(values) if values else "N/A"

    matrix = ap_matrix_rows(per_ap)
    apm_rows, apm_attrs = [], []
    for row in matrix:
        apm_rows.append([
            row["name"], row["model"] or "", row["status"],
            _show(row["p90_24"], "%"), _show(row["p90_5"], "%"), _show(row["p90_6"], "%"),
            row["worst_band"] or "N/A", _show(row["worst_p90"], "%"), _show(row["p90_non_wifi_max"], "%"),
            _show(row["downstream_pct"], "%"), _show(row["upstream_pct"], "%"),
            _show(row["voice"]), _show(row["best_effort"]),
            _show(row["conn_success"], "%"), _show(row["attempts"]),
            row["dhcp_fails"], row["auth_fails"], _show(row["client_experience"]),
            row["top_stage"] or "N/A", _show(row["health_score"])])
        apm_attrs.append({
            "ap": str(row["name"]).lower(),
            "p9024": row["p90_24"] if row["p90_24"] is not None else -1,
            "p905": row["p90_5"] if row["p90_5"] is not None else -1,
            "p906": row["p90_6"] if row["p90_6"] is not None else -1,
            "worstp90": row["worst_p90"] if row["worst_p90"] is not None else -1,
            "lossmax": row["loss_max"] if row["loss_max"] is not None else -1,
        })
    apm_controls = ('<div class="controls">AP name <input id="apm-ap-filter" type="search" placeholder="filter AP"> '
                    'Band <select id="apm-band-filter"><option value="">Any (worst band)</option>'
                    '<option value="2.4">2.4 GHz</option><option value="5">5 GHz</option><option value="6">6 GHz</option></select> '
                    'Min p90 % <input id="apm-min-p90" type="number" min="0" max="100" step="1" style="width:90px"> '
                    'Min loss % <input id="apm-min-loss" type="number" min="0" max="100" step="0.5" style="width:90px"> '
                    '<button type="button" id="apm-csv">Download CSV</button> '
                    '<span id="apm-count" class="sub"></span></div>')
    apm_table = (_html_table(["AP", "Model", "Status", "2.4 GHz p90 %", "5 GHz p90 %", "6 GHz p90 %", "Worst band",
                              "Worst p90 %", "Non-WiFi p90 %", "Loss down %", "Loss up %", "Voice ms", "Best effort ms",
                              "Conn success %", "Attempts", "DHCP fails", "Auth fails", "Client exp.",
                              "Top failure stage", "Score*"],
                             apm_rows, table_id="ap-matrix", sortable=True,
                             numeric_cols={3, 4, 5, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 19},
                             row_attrs=apm_attrs) if apm_rows else '<p class="sub">No per-AP telemetry available.</p>')

    util_rows = utilization_rows(per_ap)
    row_order = sorted(util_rows, key=lambda r: (_band_sort_key(r["band"]), -(r["p90"] if r["p90"] is not None else -1), str(r["ap"])))
    bands_present = sorted({r["band"] for r in util_rows}, key=_band_sort_key)
    cu_rows, cu_attrs = [], []
    for r in row_order:
        cu_rows.append([r["ap"], f"{r['band']} GHz", r["radio"] or "band avg", _show(r["samples"]),
                        _show(r["mean"], "%"), _show(r["p90"], "%"), _show(r["p90_wifi"], "%"),
                        _show(r["p90_non_wifi"], "%"), _show(r["peak"], "%"), _show(r["band_avg_total"], "%"),
                        _show(r["band_avg_non_wifi"], "%"), r["source"]])
        cu_attrs.append({"band": r["band"], "ap": str(r["ap"]).lower(), "p90": r["p90"] if r["p90"] is not None else -1})
    band_options = "".join(f'<option value="{esc(b)}">{esc(b)} GHz</option>' for b in bands_present)
    cu_controls = (f'<div class="controls">Band <select id="cu-band-filter"><option value="">All bands</option>{band_options}</select> '
                   f'AP name <input id="cu-ap-filter" type="search" placeholder="filter AP"> '
                   f'Min p90 % <input id="cu-min-p90" type="number" min="0" max="100" step="1" style="width:90px"> '
                   f'<span id="cu-count" class="sub"></span></div>')
    cu_table = (_html_table(["AP", "Band", "Radio", "Samples", "Mean %", "p90 total %", "p90 802.11 %",
                             "p90 non-802.11 %", "Peak %", "Window avg total %", "Window avg non-802.11 %", "Source"],
                            cu_rows, table_id="cu-table", sortable=True, numeric_cols={3, 4, 5, 6, 7, 8, 9, 10},
                            row_attrs=cu_attrs) if cu_rows else '<p class="sub">No channel utilization detail available.</p>')

    worst_parts = []
    for band in sorted(worst_by_band(per_ap, 10), key=_band_sort_key):
        band_rows = worst_by_band(per_ap, 10)[band]
        table_rows = [[r["ap"], _show(r["p90"], "%"), _show(r["p90_wifi"], "%"), _show(r["p90_non_wifi"], "%"),
                       _show(r["peak"], "%"), _show(r["samples"]), _show(r["band_avg_total"], "%"),
                       r["radio"] or "band avg"] for r in band_rows]
        worst_parts.append(f'<h4>{esc(band)} GHz — worst APs by p90 utilization</h4>' + _html_table(
            ["AP", "p90 total %", "p90 802.11 %", "p90 non-802.11 %", "Peak %", "Samples", "Window avg total %", "Source"],
            table_rows, sortable=True, numeric_cols={1, 2, 3, 4, 5, 6}))
    worst_html = "".join(worst_parts) if worst_parts else '<p class="sub">No channel utilization detail available.</p>'
    util_legend = ('<details class="legend" open><summary>What these columns mean</summary><ul>'
                   '<li><b>All utilization percentages are percent of time the radio\'s channel is busy</b> — any energy it hears on the channel (Wi-Fi frames, retries, other networks, non-Wi-Fi interference). They are not percent of maximum throughput. Higher busy-time = clients wait longer for airtime.</li>'
                   '<li><b>Samples</b> — number of 10-minute channel-utilization measurements in the window (144 per radio for 24 h, 1008 for 7 days). N/A means only a window average was available.</li>'
                   '<li><b>Mean %</b> — average total channel utilization across those samples.</li>'
                   '<li><b>p90 total %</b> — 90th percentile: total utilization was at or below this value in 90% of samples; the busiest 10% were higher. Read it as typical busy-period load, not the absolute peak.</li>'
                   '<li><b>p90 802.11 %</b> — Wi-Fi-frame share of channel time at that p90 sample. This is your own (and any decoded) Wi-Fi traffic.</li>'
                   '<li><b>p90 non-802.11 %</b> — non-Wi-Fi share at the p90 sample: energy the AP hears but cannot decode as 802.11 (interference, other radio systems, microwave, etc.).</li>'
                   '<li><b>Peak %</b> — highest single 10-minute sample.</li>'
                   '<li><b>Window avg total % / Window avg non-802.11 %</b> — whole-window average for that AP\'s band from Meraki\'s per-device summary (band 2.4 / 5 / 6). Used to label the band and to rank when no time-series samples exist.</li>'
                   '<li><b>Source</b> — time_series (computed from 10-minute samples) or band_average (only the window average was available; p90 and peak then equal the average).</li>'
                   '</ul></details>')

    conn = cats.get("connectivity") or {}
    band_rows = []
    for band, bc in (conn.get("by_band") or {}).items():
        counts = bc.get("counts") or {}
        band_rows.append([f"{band} GHz", bc.get("total_attempts"), _show(bc.get("success_rate"), "%"),
                          counts.get("assoc"), counts.get("auth"), counts.get("dhcp"), counts.get("dns"), counts.get("success")])
    band_table = _html_table(["Band", "Attempts", "Success %", "Assoc fail", "Auth fail", "DHCP fail", "DNS fail", "Success"], band_rows) if band_rows else '<p class="sub">No per-band connection data available.</p>'
    ssid_rows = []
    for number, sc in (conn.get("by_ssid") or {}).items():
        counts = sc.get("counts") or {}
        ssid_rows.append([number, sc.get("name") or "", sc.get("total_attempts"), _show(sc.get("success_rate"), "%"),
                          counts.get("assoc"), counts.get("auth"), counts.get("dhcp"), counts.get("dns"), counts.get("success")])
    ssid_table = _html_table(["SSID #", "SSID", "Attempts", "Success %", "Assoc fail", "Auth fail", "DHCP fail", "DNS fail", "Success"], ssid_rows) if ssid_rows else '<p class="sub">No per-SSID connection data available.</p>'

    ll_rows = []
    for ap in per_ap:
        lat = ap.get("latency") or {}
        loss = ap.get("packet_loss") or {}
        if not lat and not loss:
            continue
        ll_rows.append([ap.get("name"), _show(lat.get("voice")), _show(lat.get("video")), _show(lat.get("best_effort")),
                        _show(lat.get("background")), _show(loss.get("downstream_pct"), "%"),
                        _show(loss.get("upstream_pct"), "%"),
                        f"{loss.get('downstream_lost', 'N/A')}/{loss.get('downstream_total', 'N/A')}"])
    ll_table = _html_table(["AP", "Voice ms", "Video ms", "Best effort ms", "Background ms", "Downstream loss %",
                            "Upstream loss %", "Down lost/total"], ll_rows) if ll_rows else '<p class="sub">No per-AP latency or packet-loss data available.</p>'

    ce_rows = []
    for ap in per_ap:
        exp_ap = ap.get("client_experience")
        if not exp_ap:
            continue
        comp = exp_ap.get("components") or {}
        clients = exp_ap.get("clients") or {}
        top = (exp_ap.get("top_failure_contributors") or [{}])[0]
        ce_rows.append([ap.get("name"), exp_ap.get("score"), _show(comp.get("connection_success")),
                        _show(comp.get("coverage")), _show(comp.get("channel_availability")),
                        _show(comp.get("time_to_connect")),
                        f"{clients.get('failing', 'N/A')}/{clients.get('total', 'N/A')}",
                        f"{top.get('name')} ({top.get('share')}%)" if top.get("name") else ""])
    ce_table = _html_table(["AP", "Score", "Conn. success", "Coverage", "Channel avail.", "Time to connect",
                            "Clients failing/total", "Top failure contributor"], ce_rows) if ce_rows else '<p class="sub">No per-AP client-experience data available.</p>'

    air = result.get("air_marshal")
    if air is None:
        air_html = '<p class="sub">Air Marshal data unavailable or not returned.</p>'
    else:
        air_rows = [[s.get("ssid"), s.get("bssid"), s.get("max_rssi"), ", ".join(map(str, s.get("channels") or [])),
                     ", ".join(s.get("types") or []), s.get("encryption") or "", s.get("detected_by") or "",
                     "yes" if s.get("contained") else "no"] for s in (air.get("strongest") or [])]
        air_html = (f'<p class="sub">Detected {esc(air.get("total_ssids", 0))} SSIDs: {esc(air.get("rogue", 0))} rogue, '
                    f'{esc(air.get("spoof", 0))} spoof, {esc(air.get("other", 0))} other/neighbor.</p>')
        if air_rows:
            air_html += _html_table(["SSID", "BSSID", "Max RSSI dBm", "Channels", "Types", "Encryption",
                                     "Detected by", "Contained"], air_rows)

    alerts = result.get("alerts")
    if alerts and alerts.get("total"):
        severity_text = ", ".join(f"{k}: {v}" for k, v in (alerts.get("by_severity") or {}).items()) or "no severity breakdown"
        alerts_html = f'<p>{esc(alerts.get("total"))} active alert(s): {esc(severity_text)}</p>'
    else:
        alerts_html = '<p class="sub">No active assurance alerts reported for this network.</p>'

    facts = []
    def fact(label, value):
        facts.append(f'<div class="rf-fact"><span>{esc(label)}</span><strong>{esc(value)}</strong></div>')
    network_latency = result.get("wireless_latency") or {}
    if network_latency:
        fact("Avg latency voice / video ms", f"{_show(network_latency.get('voice'))} / {_show(network_latency.get('video'))}")
        fact("Avg latency best-effort / background ms", f"{_show(network_latency.get('best_effort'))} / {_show(network_latency.get('background'))}")
    loss_net = result.get("packet_loss") or {}
    if loss_net:
        fact("Packet loss down / up %", f"{_show(loss_net.get('downstream_pct'), '%')} / {_show(loss_net.get('upstream_pct'), '%')}")
    counts = result.get("client_counts")
    if counts:
        fact("Clients avg / peak", f"{_show(counts.get('avg'))} / {_show(counts.get('peak'))}")
    if air is not None:
        fact("Air Marshal SSIDs (rogue / spoof)", f"{air.get('total_ssids', 0)} ({air.get('rogue', 0)} / {air.get('spoof', 0)})")
    status_counts = result.get("ap_status") or {}
    if status_counts:
        fact("AP status counts", ", ".join(f"{k}: {v}" for k, v in status_counts.items()))
    snapshot = f'<div class="rf-overview">{"".join(facts)}</div>' if facts else ""

    experience = cats.get("client_experience")
    exp_html = ""
    if experience:
        comp = " · ".join(f"{esc(k.replace('_', ' '))}: {esc(v) if v is not None else 'N/A'}" for k, v in experience["components"].items())
        exp_html = f'<p class="sub">{comp}</p>'
        if experience.get("clients"):
            exp_html += f'<p class="sub">Clients: {esc(experience["clients"]["total"])} total, {esc(experience["clients"].get("failing"))} failing</p>'
    radio_stats = (cats.get("rf") or {}).get("radios") or {}
    rf_note = ""
    if radio_stats:
        rf_note = '<p class="sub">' + esc(" · ".join(
            f"{radio}: {info.get('aps')} APs, mean p90 {info.get('mean_p90')}% total, "
            f"{_show(info.get('mean_p90_non_wifi'), '%')} non-802.11" for radio, info in radio_stats.items())) + "</p>"

    profile_html = render_rf_profiles(result.get("rf_profiles") or [], per_ap)
    missing = "".join(f"<li>{esc(name)}: {esc(val.get('reason', 'unavailable'))}</li>" for name, val in (result.get("data_sources") or {}).items() if val.get("status") != "ok")
    return f'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Wi-Fi health — {esc(result['network']['name'])}</title><style>{CSS}</style></head><body><main><header><small>MERAKI WI-FI HEALTH • READ-ONLY ASSESSMENT • v{VERSION}</small><h1>{esc(result['network']['name'])}</h1><div class="sub">{esc(result['generated_at'])} • {result['window_hours']}h window • {result['ap_count']} APs</div><div class="score">{esc(score if score is not None else 'N/A')} / 100</div><strong>{esc(result['score']['status'].title())}</strong><div class="sub">Scoring coverage: {result['score']['coverage_percent']}%</div></header><section class="panel"><h2>Health categories</h2><div class="grid">{cat}</div>{rf_note}{exp_html}</section><section class="panel"><h2>Wireless telemetry snapshot</h2>{snapshot or '<p class="sub">No additional telemetry returned.</p>'}</section><section class="panel"><h2>Findings</h2><ul>{findings or '<li>No automated findings.</li>'}</ul></section><section class="panel"><h2>AP troubleshooting matrix — channel utilization + packet loss on one line</h2><p class="sub">One row per AP. p90 utilization per band comes from 10-minute samples (percent of time the channel is busy — not throughput). Packet loss is over the air: down = AP→client packets that did not reach the client, up = client→AP packets that did not reach the AP. Click any header to sort; filter by AP name, band, minimum p90, or minimum loss; Download CSV exports this table. N/A = no data (e.g. 6 GHz on non-6E APs or dormant APs). *Score is the mean of available per-AP subscores.</p>{apm_controls}{apm_table}</section><section class="panel"><h2>Worst channel utilization by band</h2><p class="sub">Ranked by p90 total utilization (worst first). Band labels come from Meraki's per-device channel-utilization summary; p90 / 802.11 / non-802.11 / peak come from the per-radio time series where available, otherwise the band average is used.</p>{worst_html}</section><section class="panel"><h2>Channel utilization by AP radio — filter and sort</h2><p class="sub">Click any column header to sort. Filter by band, AP name, or minimum p90. Meraki radio names wifi0/wifi1/wifi2 are conventionally 2.4/5/6 GHz; "band avg" rows use the organization per-device summary only (no time series).</p>{util_legend}{cu_controls}{cu_table}</section><section class="panel"><h2>Connection success by band</h2>{band_table}</section><section class="panel"><h2>Connection success by SSID</h2>{ssid_table}</section><section class="panel"><h2>Wireless latency and packet loss by AP</h2>{ll_table}</section><section class="panel"><h2>Client experience by AP</h2>{ce_table}</section><section class="panel"><h2>Air Marshal / nearby SSIDs</h2>{air_html}</section><section class="panel"><h2>Active assurance alerts</h2>{alerts_html}</section><section class="panel"><h2>RF profile configuration</h2><p class="sub">Human-readable API snapshot. Use the JSON export for full machine-readable settings.</p>{profile_html}</section><section class="panel"><h2>Unavailable data sources</h2><ul>{missing or '<li>None reported.</li>'}</ul></section><section class="panel"><h2>Methodology</h2>{_methodology_html(result['methodology'])}</section></main>{REPORT_JS}</body></html>'''


def render_org_html(result):
    esc = lambda v: html.escape(str(v))
    score = result["score"]["score"]
    cat = _category_cards(result["categories"])
    findings = "".join(f'<li class="{esc(f["severity"])}">{esc(f["message"])}</li>' for f in result["findings"])
    rows = []
    for net in result["networks"]:
        cats = net.get("categories") or {}
        def cat_score(key):
            value = cats.get(key)
            return value["score"] if isinstance(value, dict) and value.get("score") is not None else "N/A"
        status_counts = net.get("ap_status") or {}
        ap_issues = "N/A" if status_counts and set(status_counts) == {"unknown"} else sum(v for k, v in status_counts.items() if k in ("offline", "alerting", "dormant"))
        loss = net.get("packet_loss") or {}
        lat = net.get("wireless_latency") or {}
        counts = net.get("client_counts") or {}
        alerts = net.get("alerts") or {}
        cells = [net["name"], net["id"], net["ap_count"], ap_issues,
                 net["score"]["score"] if net["score"].get("score") is not None else "N/A",
                 net["score"].get("coverage_percent", "N/A"), cat_score("rf"), cat_score("connectivity"),
                 cat_score("signal"), cat_score("configuration"), cat_score("client_experience"),
                 _show(loss.get("downstream_pct"), "%"), _show(loss.get("upstream_pct"), "%"),
                 _show(lat.get("voice")), counts.get("peak", "N/A"), alerts.get("total", 0)]
        name_html = esc(net["name"])
        if net.get("detail_file"):
            name_html = f'<a href="{esc(net["detail_file"])}">{esc(net["name"])}</a>'
        rows.append("<tr><td>" + name_html + "</td>" + "".join(f"<td>{esc(cell)}</td>" for cell in cells[1:]) + "</tr>")
    missing_items = [f"{name}: {val.get('reason', 'unavailable')}" for name, val in (result.get("data_sources") or {}).items() if val.get("status") != "ok"]
    for net in result.get("networks") or []:
        for name, val in (net.get("data_sources") or {}).items():
            if val.get("status") != "ok":
                missing_items.append(f"[{net.get('name')}] {name}: {val.get('reason', 'unavailable')}")
    missing = "".join(f"<li>{esc(item)}</li>" for item in missing_items)
    org_worst = {}
    for net in result.get("networks") or []:
        for band, band_rows in (net.get("worst_utilization") or {}).items():
            for row in band_rows or []:
                entry = dict(row)
                entry["network"] = net.get("name")
                org_worst.setdefault(str(band), []).append(entry)
    worst_parts = []
    for band in sorted(org_worst, key=_band_sort_key):
        ranked = sorted(org_worst[band], key=lambda r: (-(r.get("p90") if r.get("p90") is not None else -1), str(r.get("ap"))))[:5]
        table_rows = [[r.get("network"), r.get("ap"), _show(r.get("p90"), "%"), _show(r.get("p90_wifi"), "%"),
                       _show(r.get("p90_non_wifi"), "%"), _show(r.get("peak"), "%"), _show(r.get("samples")),
                       r.get("radio") or "band avg"] for r in ranked]
        worst_parts.append(f'<h4>{esc(band)} GHz — worst APs</h4>' + _html_table(
            ["Network", "AP", "p90 total %", "p90 802.11 %", "p90 non-802.11 %", "Peak %", "Samples", "Source"],
            table_rows, sortable=True, numeric_cols={2, 3, 4, 5, 6}))
    org_worst_html = "".join(worst_parts) if worst_parts else '<p class="sub">No per-AP utilization summary available. Open a network detail report for the full tables.</p>'
    return f'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Wi-Fi health — {esc(result['organization']['name'])}</title><style>{CSS}</style></head><body><main><header><small>MERAKI WI-FI HEALTH • ORGANIZATION ASSESSMENT • READ-ONLY • v{VERSION}</small><h1>{esc(result['organization']['name'])}</h1><div class="sub">Org {esc(result['organization']['id'])} • {esc(result['generated_at'])} • {result['window_hours']}h window • {result['network_count']} network(s) • {result['ap_count']} APs</div><div class="score">{esc(score if score is not None else 'N/A')} / 100</div><strong>{esc(result['score']['status'].title())}</strong><div class="sub">Scoring coverage: {result['score']['coverage_percent']}%</div></header><section class="panel"><h2>Health categories</h2><div class="grid">{cat}</div></section><section class="panel"><h2>Findings</h2><ul>{findings or '<li>No automated findings.</li>'}</ul></section><section class="panel"><h2>Networks</h2><div style="overflow:auto"><table><thead><tr><th>Network</th><th>ID</th><th>APs</th><th>AP issues</th><th>Score</th><th>Coverage %</th><th>RF</th><th>Connectivity</th><th>Signal</th><th>Config</th><th>Client exp.</th><th>Down loss %</th><th>Up loss %</th><th>Voice ms</th><th>Clients peak</th><th>Alerts</th></tr></thead><tbody>{''.join(rows) or '<tr><td colspan="16">No wireless networks with APs were assessed.</td></tr>'}</tbody></table></div></section><section class="panel"><h2>Worst channel utilization across the organization</h2>{org_worst_html}</section><section class="panel"><h2>Unavailable data sources</h2><ul>{missing or '<li>None reported.</li>'}</ul></section><section class="panel"><h2>Methodology</h2>{_methodology_html(result['methodology'])}</section></main>{REPORT_JS}</body></html>'''


def get_api_key(parser):
    """Return the API key from the environment, or prompt for it on an interactive terminal.

    Keys are never accepted as command-line arguments (they leak into shell history and
    process listings) and the prompt does not echo them.
    """
    key = (os.getenv("MERAKI_DASHBOARD_API_KEY") or "").strip()
    if key:
        return key
    if sys.stdin.isatty():
        try:
            key = getpass.getpass("Meraki API key (hidden): ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            parser.error("No API key entered")
        if not key:
            parser.error("No API key entered")
        return key
    parser.error("No API key: set MERAKI_DASHBOARD_API_KEY or run in an interactive terminal to be prompted (keys are never accepted as CLI arguments)")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Read-only Meraki wireless health audit (GET requests only)")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("orgs", help="List organizations visible to API key")
    networks = sub.add_parser("networks", help="List wireless-capable networks in an organization")
    networks.add_argument("--org", required=True)
    audit = sub.add_parser("audit", help="Audit one Meraki network")
    audit.add_argument("--network", required=True)
    audit.add_argument("--hours", type=int, choices=[24, 168], default=24)
    audit.add_argument("--signal-limit", type=int, default=0, help="Max APs to sample for signal telemetry (0 = all, default)")
    audit.add_argument("--out", default="reports")
    org_parser = sub.add_parser("audit-org", help="Audit every wireless network in an organization and roll up an organization score")
    org_parser.add_argument("--org", required=True)
    org_parser.add_argument("--hours", type=int, choices=[24, 168], default=24)
    org_parser.add_argument("--signal-limit", type=int, default=0, help="Max APs per network sampled for signal telemetry (0 = all, default)")
    org_parser.add_argument("--out", default="reports")
    dhcp_parser = sub.add_parser("dhcp", help="Drill into failed client connections (DHCP/auth/assoc stages) for one network")
    dhcp_parser.add_argument("--network", required=True)
    dhcp_parser.add_argument("--serial", help="Filter to one AP serial")
    dhcp_parser.add_argument("--hours", type=int, choices=[24, 168], default=24)
    dhcp_parser.add_argument("--top-clients", type=int, default=5,
                             help="How many top failing clients to pull DHCP connectivity events for (default 5)")
    dhcp_parser.add_argument("--out", default="reports")
    args = parser.parse_args(argv)
    key = get_api_key(parser)
    reader = MerakiReader(key)
    try:
        if args.command == "orgs":
            for x in reader.get("/organizations", paginate=True):
                print(f"{x.get('id')}\t{x.get('name')}")
        elif args.command == "networks":
            for x in reader.get(f"/organizations/{api_id(args.org)}/networks", paginate=True, params={"perPage": 1000}):
                if "wireless" in x.get("productTypes", []):
                    print(f"{x.get('id')}\t{x.get('name')}")
        elif args.command == "audit":
            if args.signal_limit < 0:
                parser.error("--signal-limit must be nonnegative")
            print("Collecting Meraki telemetry using GET requests only...", file=sys.stderr)
            result = assess(reader, args.network, args.hours, args.signal_limit)
            directory = Path(args.out)
            directory.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            stem = f"wifi-health-{re.sub(r'[^a-zA-Z0-9_-]', '_', args.network)}-{stamp}"
            jsonpath, htmlpath = directory / (stem + ".json"), directory / (stem + ".html")
            jsonpath.write_text(json.dumps(result, indent=2), encoding="utf-8")
            htmlpath.write_text(render_html(result), encoding="utf-8")
            print(f"Network: {result['network']['name']} | APs: {result['ap_count']}")
            print(f"Health: {result['score']['score']}/100 ({result['score']['status']}) | Coverage: {result['score']['coverage_percent']}%")
            for k, v in result["categories"].items():
                print(f"  {k:18} {str(v['score']) if v else 'N/A'}")
            for band, band_rows in (result.get("worst_utilization_by_band") or {}).items():
                for row in band_rows[:3]:
                    print(f"  worst {band:>3} GHz: {row['ap']}  p90 {row['p90']}% (802.11 {row['p90_wifi']}%, non-802.11 {row['p90_non_wifi']}%, peak {row['peak']}%, {row['source']})")
            print(f"Saved: {jsonpath}\nSaved: {htmlpath}")
        elif args.command == "dhcp":
            if args.top_clients < 0:
                parser.error("--top-clients must be nonnegative")
            print("Collecting connection-failure drilldown using GET requests only...", file=sys.stderr)
            result = dhcp_drilldown(reader, args.network, args.hours, args.serial, args.top_clients)
            directory = Path(args.out)
            directory.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            stem = f"dhcp-{re.sub(r'[^a-zA-Z0-9_-]', '_', args.network)}-{stamp}"
            jsonpath, htmlpath = directory / (stem + ".json"), directory / (stem + ".html")
            jsonpath.write_text(json.dumps(result, indent=2), encoding="utf-8")
            htmlpath.write_text(render_dhcp_html(result), encoding="utf-8")
            fc = result["failed_connections"]
            net = result.get("network") or {}
            print(f"Network: {net.get('name')} | failed connection events: {fc.get('total_events', 0)} | window: {args.hours}h")
            if args.serial:
                print(f"AP filter: {args.serial}")
            print("By failure step: " + (", ".join(f"{k} {v}" for k, v in (fc.get("by_failure_step") or {}).items()) or "none"))
            print("By SSID: " + (", ".join(f"{x.get('name')} {x.get('count')}" for x in (fc.get("by_ssid") or [])[:6]) or "none"))
            print("Top APs: " + (", ".join(f"{x.get('name')} {x.get('count')}" for x in (fc.get("by_ap") or [])[:8]) or "none"))
            print("By VLAN: " + (", ".join(f"VLAN {x.get('vlan')} x{x.get('count')}" for x in (fc.get("by_vlan") or [])[:6]) or "none"))
            print("Top clients: " + (", ".join(f"{x.get('clientMac')} x{x.get('count')}" for x in (fc.get("top_clients") or [])[:5]) or "none"))
            for group in result.get("per_ap_dhcp_by_ssid") or []:
                parts = ", ".join(f"{row.get('name')}={row['counts'].get('dhcp', 0)}" for row in (group.get("aps") or [])[:8])
                print(f"  DHCP fails on {group.get('name')} (SSID {group.get('ssid_number')}): {parts or 'none'}")
            for item in result.get("client_events") or []:
                ev = item.get("events") or {}
                pol = item.get("policy") or {}
                suffix = ""
                if pol.get("devicePolicy"):
                    suffix += f" | policy={pol.get('devicePolicy')}"
                if pol.get("blocked"):
                    suffix += " | BLOCKED CLIENT POLICY (DHCP failures expected)"
                print(f"  client {item.get('clientMac')}: {item.get('failed_connections')} failed events; "
                      f"DHCP events {ev.get('total_events', 0)}; types {ev.get('by_type_subtype') or {}}; "
                      f"RSSI avg/min/max {ev.get('rssi_avg')}/{ev.get('rssi_min')}/{ev.get('rssi_max')} dBm{suffix}")
            print(f"Saved: {jsonpath}\nSaved: {htmlpath}")
        else:
            if args.signal_limit < 0:
                parser.error("--signal-limit must be nonnegative")
            print("Collecting Meraki organization telemetry using GET requests only...", file=sys.stderr)
            details = []
            result = audit_org(reader, args.org, args.hours, args.signal_limit, collect=details)
            directory = Path(args.out)
            directory.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            stem = f"wifi-health-org-{re.sub(r'[^a-zA-Z0-9_-]', '_', str(args.org))}-{stamp}"
            # Write a detailed per-network HTML/JSON report for each network with APs and link it
            # from the organization table so the org report is not just a one-line summary.
            for detail in details:
                if detail.get("ap_count", 0) <= 0:
                    continue
                safe_id = re.sub(r'[^a-zA-Z0-9_-]', '_', str(detail["network"]["id"]))
                detail_html = f"{stem}-{safe_id}.html"
                (directory / f"{stem}-{safe_id}.json").write_text(json.dumps(detail, indent=2), encoding="utf-8")
                (directory / detail_html).write_text(render_html(detail), encoding="utf-8")
                for summary in result["networks"]:
                    if summary["id"] == detail["network"]["id"]:
                        summary["detail_file"] = detail_html
            jsonpath, htmlpath = directory / (stem + ".json"), directory / (stem + ".html")
            jsonpath.write_text(json.dumps(result, indent=2), encoding="utf-8")
            htmlpath.write_text(render_org_html(result), encoding="utf-8")
            print(f"Org: {result['organization']['name']} | Networks: {result['network_count']} | APs: {result['ap_count']}")
            print(f"Health: {result['score']['score']}/100 ({result['score']['status']}) | Coverage: {result['score']['coverage_percent']}%")
            for k, v in result["categories"].items():
                print(f"  {k:18} {str(v['score']) if v else 'N/A'}")
            for net in result["networks"]:
                net_score = net["score"].get("score")
                print(f"  {str(net_score if net_score is not None else 'N/A'):>4}  {net['ap_count']:>3} APs  {net['name']}")
            print(f"Saved: {jsonpath}\nSaved: {htmlpath}")
    except APIError as e:
        print(f"API error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
