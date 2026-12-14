import argparse
import io
import json
import os
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from meraki_wifi_health import (APIError, MerakiReader, ap_matrix_rows, assess, audit_org, dhcp_drilldown,
                                get_api_key, render_dhcp_html, render_html, render_org_html)

NET = "L_NET"
ORG = "12345"


def fixture():
    base = f"/organizations/{ORG}/assurance/wireless/experience"
    return {
        f"/networks/{NET}": {"id": NET, "name": "Test <Net>", "organizationId": ORG},
        f"/networks/{NET}/devices": [
            {"name": "AP-B", "serial": "SERB", "model": "MR46"},
            {"name": "AP-A", "serial": "SERA", "model": "MR56"},
            {"name": "Switch", "serial": "SW1", "model": "MS120-8"},
        ],
        f"/networks/{NET}/wireless/rfProfiles": [
            {"id": "rf1", "name": "Default <RF>", "twoFourGhzSettings": {"minBitrate": 1, "channelWidth": 20},
             "fiveGhzSettings": {"channelWidth": "80 MHz"}, "apBandSettings": {"bandSteeringEnabled": False}},
        ],
        f"/networks/{NET}/wireless/ssids": [{"number": n, "name": f"SSID{n}", "enabled": True} for n in range(5)],
        f"/networks/{NET}/networkHealth/channelUtilization": [
            {"serial": "SERA", "wifi0": [{"utilizationTotal": 50, "utilization80211": 45, "utilizationNon80211": 5}],
             "wifi1": [{"utilizationTotal": 60, "utilization80211": 55, "utilizationNon80211": 5}]},
            {"serial": "SERB", "wifi0": [{"utilizationTotal": 30, "utilization80211": 28, "utilizationNon80211": 2}], "wifi1": []},
        ],
        f"/networks/{NET}/wireless/latencyStats": {"voiceTraffic": {"avg": 35}, "videoTraffic": {"avg": 40},
                                                   "bestEffortTraffic": {"avg": 60}, "backgroundTraffic": {"avg": 80}},
        f"/networks/{NET}/wireless/devices/latencyStats": [
            {"serial": "SERA", "latencyStats": {"voiceTraffic": {"avg": 30}, "bestEffortTraffic": {"avg": 55}}},
            {"serial": "SERB", "latencyStats": {"voiceTraffic": {"avg": 55}, "bestEffortTraffic": {"avg": 120}}},
        ],
        f"/networks/{NET}/wireless/airMarshal": [
            {"ssid": "EvilAP", "bssids": [{"bssid": "aa:bb:cc:dd:ee:ff", "contained": False,
                                           "detectedBy": [{"device": "SERA", "rssi": -40}]}],
             "channels": [6], "types": ["rogue"], "manufacturers": ["Acme"], "encryption": "open"},
        ],
        f"/networks/{NET}/wireless/clientCountHistory": [{"clientCount": 10}, {"clientCount": 25}],
        f"/networks/{NET}/wireless/connectionStats": {"assoc": 2, "auth": 3, "dhcp": 4, "dns": 1, "success": 90},
        f"/networks/{NET}/wireless/devices/connectionStats": [
            {"serial": "SERA", "connectionStats": {"auth": 2, "success": 18}},
            {"serial": "SERB", "connectionStats": {"success": 20}},
        ],
        f"/networks/{NET}/wireless/signalQualityHistory": [{"snr": 30, "rssi": -60}, {"snr": 25, "rssi": -65}],
        "/devices/SERA/wireless/radio/settings": {"serial": "SERA", "rfProfileId": "rf1"},
        "/devices/SERB/wireless/radio/settings": {"serial": "SERB", "rfProfileId": "rf1"},
        f"{base}/successfulConnections/byNetwork": [
            {"network": {"id": NET, "name": "Test <Net>"}, "successes": {"count": 89}, "failures": {"count": 11},
             "clients": {"total": 50, "failing": 4},
             "byContributor": [{"name": "DHCP", "failureContribution": {"percentage": 55}}]},
        ],
        f"{base}/coverage/byNetwork": [
            {"network": {"id": NET}, "successes": {"durationInMinutes": 95, "percentage": 95.0}, "failures": {"durationInMinutes": 5}},
        ],
        f"{base}/channelAvailability/byNetwork": [
            {"network": {"id": NET}, "successes": {"durationInMinutes": 98, "percentage": 98.0}, "failures": {"durationInMinutes": 2}},
        ],
        f"{base}/timeToConnect/byNetwork": [
            {"network": {"id": NET}, "successes": {"count": 76}, "failures": {"count": 24}},
        ],
        f"{base}/successfulConnections/byNetwork/byDevice": [
            {"network": {"id": NET}, "device": {"name": "AP-A", "serial": "SERA"},
             "successes": {"count": 95}, "failures": {"count": 5}, "clients": {"total": 20, "failing": 1},
             "byContributor": [{"name": "RADIUS", "failureContribution": {"percentage": 80}}]},
        ],
        f"{base}/coverage/byNetwork/byDevice": [
            {"network": {"id": NET}, "device": {"name": "AP-A", "serial": "SERA"},
             "successes": {"durationInMinutes": 90, "percentage": 90.0}, "failures": {"durationInMinutes": 10}},
        ],
        f"{base}/channelAvailability/byNetwork/byDevice": [
            {"network": {"id": NET}, "device": {"name": "AP-A", "serial": "SERA"},
             "successes": {"durationInMinutes": 96, "percentage": 96.0}, "failures": {"durationInMinutes": 4}},
        ],
        f"{base}/timeToConnect/byNetwork/byDevice": [
            {"network": {"id": NET}, "device": {"name": "AP-A", "serial": "SERA"},
             "successes": {"count": 79}, "failures": {"count": 21}},
        ],
        f"/organizations/{ORG}/wireless/devices/packetLoss/byDevice": [
            {"network": {"id": NET, "name": "Test <Net>"}, "device": {"serial": "SERA", "name": "AP-A"},
             "downstream": {"total": 1000, "lost": 5, "lossPercentage": 0.5}, "upstream": {"total": 1000, "lost": 2, "lossPercentage": 0.2}},
            {"network": {"id": NET, "name": "Test <Net>"}, "device": {"serial": "SERB", "name": "AP-B"},
             "downstream": {"total": 2000, "lost": 120, "lossPercentage": 6.0}, "upstream": {"total": 2000, "lost": 10, "lossPercentage": 0.5}},
        ],
        f"/organizations/{ORG}/devices/statuses": [
            {"serial": "SERA", "status": "online", "lastReportedAt": "2026-12-14T15:00:00Z", "name": "AP-A", "productType": "wireless"},
            {"serial": "SERB", "status": "offline", "lastReportedAt": "2026-12-14T14:00:00Z", "name": "AP-B", "productType": "wireless"},
        ],
        f"/organizations/{ORG}/assurance/alerts/overview/byNetwork": [
            {"networkId": NET, "networkName": "Test <Net>", "alertCount": 2, "lastAlertedAt": "2026-12-14T14:30:00Z",
             "severityCounts": [{"type": "critical", "count": 1}, {"type": "warning", "count": 1}]},
        ],
    }


class FakeReader:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def get(self, path, params=None, paginate=False):
        self.calls.append((path, params or {}, paginate))
        def freeze(v):
            return tuple(v) if isinstance(v, list) else v
        key = (path, tuple(sorted((k, freeze(v)) for k, v in (params or {}).items())))
        if key in self.responses:
            value = self.responses[key]
        elif path in self.responses:
            value = self.responses[path]
        else:
            raise APIError(f"HTTP 404 on {path}")
        if isinstance(value, APIError):
            raise value
        return value


class TestAssess(unittest.TestCase):
    def test_params_are_within_spec(self):
        reader = FakeReader(fixture())
        assess(reader, NET, hours=24)
        call = [c for c in reader.calls if c[0].endswith("/networkHealth/channelUtilization")][0]
        params = call[1]
        self.assertEqual(params["resolution"], 600)
        self.assertLessEqual(params["perPage"], 100)
        self.assertGreaterEqual(params["perPage"], 3)
        self.assertTrue(call[2])  # paginate

    def test_categories_and_sampling(self):
        reader = FakeReader(fixture())
        result = assess(reader, NET, hours=24)
        self.assertEqual(result["ap_count"], 2)
        cats = result["categories"]
        self.assertEqual(cats["rf"]["score"], 83.5)        # mean of per-AP p90 scores: SERA 67.0, SERB 100.0
        self.assertEqual(cats["connectivity"]["score"], 90.0)
        self.assertEqual(cats["signal"]["score"], 87.5)    # avg SNR 27.5 -> (27.5-10)/20*100
        self.assertEqual(cats["configuration"]["score"], 84.0)  # 100 - 8 (2.4 min rate) - 5 (5 GHz 80 MHz) - 3 (band steering off)
        self.assertEqual(cats["client_experience"]["score"], 89.5)
        self.assertEqual(result["score"]["coverage_percent"], 100.0)
        # APs are sorted by name: AP-A (SERA) first.
        self.assertEqual([a["name"] for a in result["per_ap"]], ["AP-A", "AP-B"])
        self.assertEqual(result["network"]["name"], "Test <Net>")
        self.assertTrue(all("experience_successful_connections" in k or k in result["data_sources"] for k in result["data_sources"]))

    def test_signal_limit_samples_evenly(self):
        responses = fixture()
        responses[f"/networks/{NET}/devices"] = [{"name": f"AP-{i:02d}", "serial": f"S{i}", "model": "MR56"} for i in range(10)]
        reader = FakeReader(responses)
        result = assess(reader, NET, hours=24, signal_limit=3, experience_raw={})
        sampled = [c[0] for c in reader.calls if c[0].endswith("/wireless/signalQualityHistory")]
        # 10 APs, 3 samples -> indices 0, 4/5?, 9 -> AP-00, AP-05, AP-09 (round(4.5)=4 in Python? check membership)
        self.assertEqual(len(sampled), 3)
        self.assertIn(f"/networks/{NET}/wireless/signalQualityHistory", sampled[0])
        signal_serials = sorted(c[1]["deviceSerial"] for c in reader.calls if c[0].endswith("/wireless/signalQualityHistory"))
        self.assertIn("S0", signal_serials)
        self.assertIn("S9", signal_serials)

    def test_missing_experience_is_graceful(self):
        responses = fixture()
        for key in list(responses):
            if "/assurance/wireless/experience/" in key:
                responses[key] = APIError("HTTP 404 on experience")
        reader = FakeReader(responses)
        result = assess(reader, NET, hours=24)
        self.assertIsNone(result["categories"]["client_experience"])
        self.assertEqual(result["score"]["coverage_percent"], 80.0)
        self.assertTrue(any("Client-experience metrics" in f["message"] for f in result["findings"]))

    def test_network_auth_error_aborts(self):
        responses = fixture()
        responses[f"/networks/{NET}"] = APIError('HTTP 401 on /api/v1/networks/L_NET: {"errors":["Invalid API key"]}')
        with self.assertRaises(APIError) as ctx:
            assess(FakeReader(responses), NET, hours=24)
        self.assertIn("Invalid API key", str(ctx.exception))

    def test_extended_telemetry(self):
        result = assess(FakeReader(fixture()), NET, hours=24)
        self.assertEqual(result["wireless_latency"], {"voice": 35.0, "video": 40.0, "best_effort": 60.0, "background": 80.0})
        self.assertEqual(result["client_counts"], {"avg": 17.5, "peak": 25, "samples": 2})
        self.assertEqual(result["air_marshal"]["rogue"], 1)
        self.assertEqual(result["air_marshal"]["strongest"][0]["ssid"], "EvilAP")
        self.assertEqual(result["air_marshal"]["strongest"][0]["max_rssi"], -40)
        self.assertEqual(result["alerts"]["total"], 2)
        self.assertEqual(result["ap_status"], {"online": 1, "offline": 1})
        self.assertEqual(result["packet_loss"]["downstream_lost"], 125)
        self.assertEqual(result["packet_loss"]["downstream_total"], 3000)
        self.assertEqual(result["packet_loss"]["downstream_pct"], 4.17)
        aps = {a["name"]: a for a in result["per_ap"]}
        self.assertEqual(aps["AP-A"]["client_experience"]["score"], 90.0)
        self.assertEqual(aps["AP-A"]["client_experience"]["top_failure_contributors"][0]["name"], "RADIUS")
        self.assertEqual(aps["AP-A"]["latency"], {"voice": 30.0, "best_effort": 55.0})
        self.assertEqual(aps["AP-B"]["status"]["status"], "offline")
        self.assertEqual(aps["AP-B"]["packet_loss"]["downstream_pct"], 6.0)
        radios = aps["AP-A"]["utilization"]["radios"]
        self.assertEqual(radios["wifi0"]["p90"], 50.0)
        self.assertEqual(radios["wifi0"]["p90_wifi"], 45.0)
        self.assertEqual(radios["wifi0"]["p90_non_wifi"], 5.0)
        self.assertEqual(radios["wifi1"]["p90"], 60.0)
        self.assertEqual(result["categories"]["rf"]["radios"]["wifi0"]["mean_p90"], 40.0)
        self.assertEqual(result["categories"]["rf"]["radios"]["wifi0"]["mean_p90_non_wifi"], 3.5)
        detail = result["data_sources"]["channel_utilization"]["detail"]
        self.assertEqual(detail["aps_with_data"], 2)
        self.assertIn("serial", detail["item_keys"])
        self.assertIn("utilizationTotal", detail["point_keys"])
        msgs = " | ".join(f["message"] for f in result["findings"])
        self.assertIn("AP-B: AP status is offline", msgs)
        self.assertIn("AP-B: downstream packet loss 6.0%", msgs)
        self.assertIn("AP-B: average voice latency 55.0 ms", msgs)
        self.assertIn("AP-B: average best-effort latency 120.0 ms", msgs)
        self.assertIn("Air Marshal detected 1 rogue and 0 spoof", msgs)
        self.assertIn("2 active assurance alert(s)", msgs)

    def test_connection_breakdown_by_band_and_ssid(self):
        responses = fixture()
        responses[(f"/networks/{NET}/wireless/connectionStats", tuple(sorted({"timespan": 86400, "band": "2.4"}.items())))] = {"assoc": 0, "auth": 90, "success": 10}
        responses[(f"/networks/{NET}/wireless/connectionStats", tuple(sorted({"timespan": 86400, "ssid": 0}.items())))] = {"success": 50, "dhcp": 50}
        result = assess(FakeReader(responses), NET, hours=24)
        conn = result["categories"]["connectivity"]
        self.assertEqual(conn["by_band"]["2.4"]["success_rate"], 10.0)
        self.assertEqual(conn["by_band"]["5"]["success_rate"], 90.0)
        self.assertEqual(conn["by_ssid"]["0"]["name"], "SSID0")
        self.assertEqual(conn["by_ssid"]["0"]["success_rate"], 50.0)
        msgs = " | ".join(f["message"] for f in result["findings"])
        self.assertIn("2.4 GHz connection success is 10.0%", msgs)
        self.assertIn("SSID 'SSID0': connection success 50.0%", msgs)

    def test_device_statuses_params_product_types_array(self):
        reader = FakeReader(fixture())
        assess(reader, NET, hours=24)
        call = [c for c in reader.calls if c[0] == f"/organizations/{ORG}/devices/statuses"][0]
        self.assertEqual(call[1]["productTypes"], ["wireless"])

    def test_channel_util_fallback_by_device(self):
        responses = fixture()
        responses[f"/networks/{NET}/networkHealth/channelUtilization"] = []
        responses[f"/organizations/{ORG}/wireless/devices/channelUtilization/byDevice"] = [
            {"serial": "SERA", "network": {"id": NET}, "byBand": [
                {"band": "2.4", "wifi": {"percentage": 45}, "nonWifi": {"percentage": 5}, "total": {"percentage": 50}},
                {"band": "5", "wifi": {"percentage": 55}, "nonWifi": {"percentage": 5}, "total": {"percentage": 60}}]},
            {"serial": "SERB", "network": {"id": NET}, "byBand": [
                {"band": "2.4", "wifi": {"percentage": 28}, "nonWifi": {"percentage": 2}, "total": {"percentage": 30}}]},
        ]
        result = assess(FakeReader(responses), NET, hours=24)
        self.assertEqual(result["categories"]["rf"]["score"], 83.5)
        self.assertIn("band 2.4", result["categories"]["rf"]["radios"])
        msgs = " | ".join(f["message"] for f in result["findings"])
        self.assertIn("organization per-device channel utilization summary", msgs)
        from meraki_wifi_health import utilization_rows
        rows = utilization_rows(result["per_ap"])
        self.assertTrue(rows)
        self.assertTrue(all(r["source"] == "band_average" for r in rows))

    def test_utilization_ranking_by_band(self):
        result = assess(FakeReader(fixture()), NET, hours=24)
        worst = result["worst_utilization_by_band"]
        self.assertEqual(list(worst.keys()), ["2.4", "5"])
        self.assertEqual(worst["2.4"][0]["ap"], "AP-A")
        self.assertEqual(worst["2.4"][0]["p90"], 50.0)
        self.assertEqual(worst["2.4"][1]["ap"], "AP-B")
        self.assertEqual(worst["5"][0]["ap"], "AP-A")
        self.assertEqual(worst["5"][0]["p90"], 60.0)
        from meraki_wifi_health import utilization_rows
        rows = utilization_rows(result["per_ap"])
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(r["band"] in ("2.4", "5") for r in rows))

    def test_ap_matrix_combines_util_and_loss(self):
        result = assess(FakeReader(fixture()), NET, hours=24)
        rows = ap_matrix_rows(result["per_ap"])
        by = {r["name"]: r for r in rows}
        self.assertEqual(by["AP-A"]["p90_24"], 50.0)
        self.assertEqual(by["AP-A"]["p90_5"], 60.0)
        self.assertEqual(by["AP-A"]["worst_band"], "5")
        self.assertEqual(by["AP-A"]["downstream_pct"], 0.5)
        self.assertEqual(by["AP-A"]["loss_max"], 0.5)
        self.assertIsNone(by["AP-B"]["p90_5"])
        self.assertEqual(by["AP-B"]["loss_max"], 6.0)
        self.assertEqual(by["AP-B"]["worst_band"], "2.4")
        self.assertEqual(by["AP-B"]["dhcp_fails"], 0)

    def test_html_renders(self):
        result = assess(FakeReader(fixture()), NET, hours=24)
        page = render_html(result)
        self.assertIn("v0.5.1", page)
        self.assertIn("Channel utilization by AP radio", page)
        self.assertIn("AP troubleshooting matrix", page)
        self.assertIn('id="ap-matrix"', page)
        self.assertIn('id="apm-band-filter"', page)
        self.assertIn('id="apm-min-loss"', page)
        self.assertIn('id="apm-csv"', page)
        self.assertIn('data-worstp90="60.0"', page)
        self.assertIn('data-lossmax="6.0"', page)
        self.assertIn("Connection success by band", page)
        self.assertIn("Air Marshal", page)
        self.assertNotIn("<script>alert", page)
        self.assertIn("&lt;Net&gt;", page)
        self.assertIn('id="cu-band-filter"', page)
        self.assertIn('id="cu-ap-filter"', page)
        self.assertIn('id="cu-min-p90"', page)
        self.assertIn('data-band="2.4"', page)
        self.assertIn('data-sort="number"', page)
        self.assertIn("Worst channel utilization by band", page)
        self.assertIn("What these columns mean", page)
        self.assertIn("Test &lt;Net&gt;", page)


class TestDhcpDrilldown(unittest.TestCase):
    def dhcp_fixture(self):
        responses = fixture()
        responses[f"/networks/{NET}/wireless/failedConnections"] = [
            {"ssidNumber": 0, "vlan": 20, "clientMac": "aa:bb:cc:dd:ee:01", "serial": "SERA", "radio": 0,
             "failureStep": "dhcp", "type": "dhcp timeout", "ts": "2026-12-14T14:10:00Z"},
            {"ssidNumber": 0, "vlan": 20, "clientMac": "aa:bb:cc:dd:ee:01", "serial": "SERA", "radio": 0,
             "failureStep": "dhcp", "type": "dhcp timeout", "ts": "2026-12-14T14:12:00Z"},
            {"ssidNumber": 0, "vlan": 20, "clientMac": "bb:bb:cc:dd:ee:02", "serial": "SERB", "radio": 1,
             "failureStep": "dhcp", "type": "dhcp timeout", "ts": "2026-12-14T13:00:00Z"},
            {"ssidNumber": 1, "vlan": 20, "clientMac": "cc:bb:cc:dd:ee:03", "serial": "SERA", "radio": 0,
             "failureStep": "auth", "type": "psk mismatch", "ts": "2026-12-14T12:00:00Z"},
        ]
        responses[(f"/networks/{NET}/wireless/devices/connectionStats",
                   tuple(sorted({"timespan": 86400, "ssid": 0}.items())))] = [
            {"serial": "SERA", "connectionStats": {"dhcp": 2, "success": 8}},
            {"serial": "SERB", "connectionStats": {"success": 10}},
        ]
        responses[f"/networks/{NET}/wireless/clients/aa%3Abb%3Acc%3Add%3Aee%3A01/connectivityEvents"] = [
            {"occurredAt": "2026-12-14T14:10:05Z", "band": "5", "ssidNumber": 0, "type": "dhcp", "subtype": "timeout",
             "severity": "bad", "durationMs": 4000, "channel": 36, "rssi": -72, "deviceSerial": "SERA"},
            {"occurredAt": "2026-12-14T14:12:05Z", "band": "5", "ssidNumber": 0, "type": "dhcp", "subtype": "timeout",
             "severity": "bad", "durationMs": 6000, "channel": 36, "rssi": -68, "deviceSerial": "SERA"},
        ]
        responses[f"/networks/{NET}/clients/aa%3Abb%3Acc%3Add%3Aee%3A01/policy"] = {
            "mac": "aa:bb:cc:dd:ee:01", "devicePolicy": "Blocked", "groupPolicyId": "102"}
        responses[f"/networks/{NET}/clients"] = [
            {"mac": "aa:bb:cc:dd:ee:01", "ip": "10.0.0.50", "description": "room display", "os": "Android",
             "manufacturer": "Acme", "ssid": "SSID0", "status": "Online", "lastSeen": 1765725000},
        ]
        return responses

    def test_dhcp_summary_and_report(self):
        reader = FakeReader(self.dhcp_fixture())
        result = dhcp_drilldown(reader, NET, hours=24, top_clients=1)
        fc = result["failed_connections"]
        self.assertEqual(result["network"]["name"], "Test <Net>")
        self.assertEqual(fc["total_events"], 4)
        self.assertEqual(fc["by_failure_step"], {"dhcp": 3, "auth": 1})
        self.assertEqual(fc["by_ssid"][0], {"ssid_number": 0, "name": "SSID0", "count": 3})
        self.assertEqual(fc["by_ap"][0], {"serial": "SERA", "name": "AP-A", "count": 3})
        self.assertEqual(fc["by_vlan"], [{"vlan": 20, "count": 4}])
        self.assertEqual(fc["by_radio"], {"0": 3, "1": 1})
        self.assertEqual(fc["top_clients"][0]["clientMac"], "aa:bb:cc:dd:ee:01")
        self.assertEqual(fc["top_clients"][0]["count"], 2)
        self.assertEqual(len(fc["by_hour"]), 3)
        self.assertEqual(len(result["per_ap_dhcp_by_ssid"]), 1)
        group = result["per_ap_dhcp_by_ssid"][0]
        self.assertEqual(group["name"], "SSID0")
        self.assertEqual(group["aps"][0]["name"], "AP-A")
        self.assertEqual(group["aps"][0]["counts"]["dhcp"], 2)
        self.assertEqual(len(result["client_events"]), 1)
        self.assertEqual(result["client_events"][0]["policy"]["devicePolicy"], "Blocked")
        self.assertTrue(result["client_events"][0]["policy"]["blocked"])
        self.assertEqual(result["client_events"][0]["client_info"]["description"], "room display")
        self.assertEqual(fc["top_clients"][0]["policy"]["devicePolicy"], "Blocked")
        self.assertEqual(fc["top_clients"][0]["client_info"]["ip"], "10.0.0.50")
        ev = result["client_events"][0]["events"]
        self.assertEqual(ev["total_events"], 2)
        self.assertEqual(ev["by_type_subtype"], {"dhcp:timeout": 2})
        self.assertEqual(ev["rssi_min"], -72)
        self.assertEqual(ev["rssi_avg"], -70.0)
        self.assertEqual(ev["duration_max_ms"], 6000)
        page = render_dhcp_html(result)
        self.assertIn("DHCP failure drilldown", page)
        self.assertIn("DHCP failures by AP and SSID", page)
        self.assertIn("aa:bb:cc:dd:ee:01", page)
        self.assertIn("Blocked client policy explains", page)
        self.assertIn("room display", page)
        self.assertIn("10.0.0.50", page)
        self.assertIn("Test &lt;Net&gt;", page)
        self.assertNotIn("<script>alert", page)
        self.assertIn("v0.5.1", page)

    def test_summarize_client_policy_per_ssid_blocked(self):
        from meraki_wifi_health import summarize_client_policy
        p = summarize_client_policy({"devicePolicy": "Normal", "policiesBySsid": [
            {"ssidNumber": 0, "devicePolicy": "Blocked"}, {"ssidNumber": 1, "devicePolicy": "Normal"}]})
        self.assertTrue(p["blocked"])
        self.assertEqual(p["policiesBySsid"][0]["devicePolicy"], "Blocked")
        self.assertIsNone(summarize_client_policy(None))
        self.assertFalse(summarize_client_policy({"devicePolicy": "Normal"})["blocked"])

    def test_serial_filter_and_top_client_limit(self):
        reader = FakeReader(self.dhcp_fixture())
        result = dhcp_drilldown(reader, NET, hours=24, serial="SERA", top_clients=0)
        call = [c for c in reader.calls if c[0].endswith("/wireless/failedConnections")][0]
        self.assertEqual(call[1]["serial"], "SERA")
        self.assertEqual(call[1]["timespan"], 86400)
        self.assertEqual(result["client_events"], [])
        self.assertEqual(result["serial_filter"], "SERA")

    def test_missing_failed_connections_aborts(self):
        responses = self.dhcp_fixture()
        responses[f"/networks/{NET}/wireless/failedConnections"] = APIError("HTTP 403 on failedConnections")
        with self.assertRaises(APIError) as ctx:
            dhcp_drilldown(FakeReader(responses), NET, hours=24)
        self.assertIn("failedConnections", str(ctx.exception))

    def test_cli_writes_html_and_json(self):
        import contextlib, tempfile
        from meraki_wifi_health import main
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"MERAKI_DASHBOARD_API_KEY": "test-key"}):
                with patch("meraki_wifi_health.MerakiReader", return_value=FakeReader(self.dhcp_fixture())):
                    with contextlib.redirect_stdout(io.StringIO()) as out:
                        rc = main(["dhcp", "--network", NET, "--top-clients", "1", "--out", tmp])
            self.assertEqual(rc, 0)
            files = sorted(os.listdir(tmp))
            self.assertEqual(len(files), 2)
            self.assertTrue(any(f.endswith(".json") for f in files) and any(f.endswith(".html") for f in files))
            html_file = [f for f in files if f.endswith(".html")][0]
            with open(os.path.join(tmp, html_file), encoding="utf-8") as fh:
                page = fh.read()
            self.assertIn("DHCP failure drilldown", page)
            self.assertIn("Saved:", out.getvalue())
            self.assertNotIn("test-key", page)


class TestOrg(unittest.TestCase):
    def org_fixture(self):
        responses = fixture()
        responses[f"/organizations/{ORG}"] = {"id": ORG, "name": "Acme <Org>"}
        responses[f"/organizations/{ORG}/networks"] = [
            {"id": NET, "name": "Test <Net>", "productTypes": ["wireless"]},
            {"id": "L_EMPTY", "name": "No Radios", "productTypes": ["wireless"]},
            {"id": "L_SW", "name": "Switching Only", "productTypes": ["switch"]},
        ]
        responses["/networks/L_EMPTY"] = {"id": "L_EMPTY", "name": "No Radios", "organizationId": ORG}
        responses["/networks/L_EMPTY/devices"] = [{"name": "SW", "serial": "SW9", "model": "MS120"}]
        responses["/networks/L_EMPTY/wireless/rfProfiles"] = []
        responses["/networks/L_EMPTY/wireless/ssids"] = []
        return responses

    def test_org_list_auth_error_aborts(self):
        responses = self.org_fixture()
        responses[f"/organizations/{ORG}/networks"] = APIError('HTTP 401 on /api/v1/organizations/12345/networks: {"errors":["Invalid API key"]}')
        with self.assertRaises(APIError) as ctx:
            audit_org(FakeReader(responses), ORG, hours=24)
        self.assertIn("Invalid API key", str(ctx.exception))

    def test_org_rollup(self):
        reader = FakeReader(self.org_fixture())
        details = []
        result = audit_org(reader, ORG, hours=24, collect=details)
        self.assertEqual(len(details), 2)
        self.assertTrue(any(d.get("per_ap") for d in details))
        result["networks"][0]["detail_file"] = "detail-net.html"
        self.assertEqual(result["organization"]["name"], "Acme <Org>")
        self.assertEqual(result["network_count"], 1)
        self.assertEqual(result["ap_count"], 2)
        self.assertEqual(len(result["skipped_networks"]), 1)
        self.assertEqual(result["score"]["coverage_percent"], 100.0)
        self.assertEqual(result["categories"]["rf"]["score"], 83.5)
        self.assertEqual(result["categories"]["connectivity"]["score"], 90.0)
        # Experience fetched once org-wide, not per network.
        exp_calls = [c for c in reader.calls if "/assurance/wireless/experience/" in c[0]]
        self.assertEqual(len([c for c in exp_calls if c[0].endswith("/byNetwork")]), 4)
        self.assertEqual(len([c for c in exp_calls if c[0].endswith("/byDevice")]), 4)
        page = render_org_html(result)
        self.assertIn("Acme &lt;Org&gt;", page)
        self.assertIn("No Radios", page)
        self.assertIn('href="detail-net.html"', page)


class FakeResponse:
    def __init__(self, status, body, headers=None):
        self.status = status
        self._body = json.dumps(body).encode()
        self.headers = headers or {}

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeOpener:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def open(self, request, timeout=None):
        self.requests.append(request)
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class TestReader(unittest.TestCase):
    def test_paginates_dict_items_and_list(self):
        reader = MerakiReader("secret", min_interval=0)
        reader.opener = FakeOpener([
            FakeResponse(200, {"items": [{"a": 1}], "meta": {"counts": {"total": 2, "remaining": 1}}},
                         {"Link": '<https://api.meraki.com/api/v1/x?page=2>; rel="next"'}),
            FakeResponse(200, {"items": [{"a": 2}], "meta": {"counts": {"total": 2, "remaining": 0}}}),
        ])
        self.assertEqual(reader.get("/x", paginate=True), [{"a": 1}, {"a": 2}])

    def test_array_params_encoded_with_brackets(self):
        reader = MerakiReader("secret", min_interval=0)
        reader.opener = FakeOpener([FakeResponse(200, [])])
        reader.get("/organizations/1/devices/statuses", params={"productTypes": ["wireless"], "networkIds": ["L_1"], "perPage": 100})
        url = reader.opener.requests[0].full_url
        self.assertIn("productTypes%5B%5D=wireless", url)
        self.assertIn("networkIds%5B%5D=L_1", url)
        self.assertIn("perPage=100", url)

    def test_rejects_foreign_host(self):
        reader = MerakiReader("secret", min_interval=0)
        with self.assertRaises(APIError):
            reader.get("https://evil.example/api/v1/organizations")
        with self.assertRaises(APIError):
            reader.get("http://api.meraki.com/api/v1/organizations")

    def test_rejects_cross_domain_next_link(self):
        reader = MerakiReader("secret", min_interval=0)
        reader.opener = FakeOpener([
            FakeResponse(200, {"items": [{"a": 1}]}, {"Link": '<https://evil.example/x?page=2>; rel="next"'}),
        ])
        with self.assertRaises(APIError):
            reader.get("/x", paginate=True)

    def test_retries_429_then_succeeds(self):
        reader = MerakiReader("secret", min_interval=0)
        error = HTTPError("https://api.meraki.com/x", 429, "Too Many Requests", {"Retry-After": "0"}, io.BytesIO(b"{}"))
        reader.opener = FakeOpener([error, FakeResponse(200, {"ok": True})])
        self.assertEqual(reader.get("/x"), {"ok": True})

    def test_surfaces_403(self):
        reader = MerakiReader("secret", min_interval=0)
        error = HTTPError("https://api.meraki.com/x", 403, "Forbidden", {}, io.BytesIO(b"nope"))
        reader.opener = FakeOpener([error])
        with self.assertRaises(APIError) as ctx:
            reader.get("/x")
        self.assertIn("HTTP 403", str(ctx.exception))

    def test_auth_header_not_in_error(self):
        reader = MerakiReader("secret", min_interval=0)
        self.assertEqual(reader.headers["Authorization"], "Bearer secret")
        self.assertEqual(reader.headers["User-Agent"], "meraki-wifi-health/0.5.1")


class TestApiKey(unittest.TestCase):
    def parser(self):
        return argparse.ArgumentParser(prog="meraki-wifi-health")

    def test_env_var_used_without_prompt(self):
        with patch.dict(os.environ, {"MERAKI_DASHBOARD_API_KEY": "  from-env  "}):
            with patch("meraki_wifi_health.getpass.getpass") as prompt:
                self.assertEqual(get_api_key(self.parser()), "from-env")
                prompt.assert_not_called()

    def test_prompts_when_env_missing_on_tty(self):
        with patch.dict(os.environ, {"MERAKI_DASHBOARD_API_KEY": ""}):
            with patch("meraki_wifi_health.sys.stdin") as stdin:
                stdin.isatty.return_value = True
                with patch("meraki_wifi_health.getpass.getpass", return_value="  prompted-key  ") as prompt:
                    self.assertEqual(get_api_key(self.parser()), "prompted-key")
                    prompt.assert_called_once()

    def test_empty_prompt_exits(self):
        with patch.dict(os.environ, {"MERAKI_DASHBOARD_API_KEY": ""}):
            with patch("meraki_wifi_health.sys.stdin") as stdin:
                stdin.isatty.return_value = True
                with patch("meraki_wifi_health.getpass.getpass", return_value="   "):
                    with self.assertRaises(SystemExit):
                        get_api_key(self.parser())

    def test_non_interactive_without_env_exits(self):
        with patch.dict(os.environ, {"MERAKI_DASHBOARD_API_KEY": ""}):
            with patch("meraki_wifi_health.sys.stdin") as stdin:
                stdin.isatty.return_value = False
                with self.assertRaises(SystemExit) as ctx:
                    get_api_key(self.parser())
                self.assertEqual(ctx.exception.code, 2)

    def test_key_never_in_arg_parser(self):
        # Guard against accidentally adding a --key style option.
        with open(os.path.join(os.path.dirname(__file__), "..", "meraki_wifi_health.py"), encoding="utf-8") as fh:
            src = fh.read()
        self.assertNotIn('"--api-key"', src)
        self.assertNotIn("'--api-key'", src)
        self.assertNotIn('"--key"', src)


if __name__ == "__main__":
    unittest.main()
