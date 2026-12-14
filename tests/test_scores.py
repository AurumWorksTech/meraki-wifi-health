import unittest
from meraki_wifi_health import (METHODOLOGY, aggregate_categories, config_assessment, connection_assessment,
                                experience_assessment, render_html, render_org_html, score_categories,
                                signal_assessment, utilization_assessment)


class ScoreTests(unittest.TestCase):
    def test_connectivity(self):
        s = connection_assessment({'success': 90, 'auth': 5, 'dhcp': 5})
        self.assertEqual(s['success_rate'], 90)
        self.assertEqual(s['total_attempts'], 100)

    def test_no_attempts(self):
        self.assertIsNone(connection_assessment({'success': 0}))

    def test_rf(self):
        s = utilization_assessment({'wifi0': [{'utilizationTotal': 80, 'utilizationNon80211': 20}]})
        self.assertEqual(s['p90'], 80)
        self.assertEqual(s['non_wifi_mean'], 20)
        self.assertLess(s['score'], 50)

    def test_rf_string_numbers(self):
        s = utilization_assessment({'wifi0': [{'utilizationTotal': '80', 'utilizationNon80211': '20'}]})
        self.assertEqual(s['p90'], 80.0)
        self.assertEqual(s['non_wifi_mean'], 20.0)

    def test_rf_snake_case_points(self):
        s = utilization_assessment({'wifi0': [
            {'start_ts': 'a', 'end_ts': 'b', 'utilization': 40, 'wifi': 36, 'non_wifi': 4},
            {'start_ts': 'c', 'end_ts': 'd', 'utilization': '60', 'wifi': '55', 'non_wifi': '5'},
        ]})
        self.assertEqual(s['radios']['wifi0']['samples'], 2)
        self.assertEqual(s['radios']['wifi0']['p90'], 60.0)
        self.assertEqual(s['radios']['wifi0']['p90_wifi'], 55.0)
        self.assertEqual(s['radios']['wifi0']['p90_non_wifi'], 5.0)

    def test_empty_signal(self):
        self.assertIsNone(signal_assessment([]))

    def test_config(self):
        s, issues = config_assessment([{'name': 'X', 'twoFourGhzSettings': {'minBitrate': 1}}], [])
        self.assertLess(s['score'], 100)
        self.assertTrue(issues)

    def test_config_width_with_unit(self):
        s, issues = config_assessment([{'name': 'X', 'fiveGhzSettings': {'channelWidth': '80 MHz'}}], [])
        self.assertEqual(s['score'], 95)
        self.assertTrue(any('80 MHz' in i['message'] for i in issues))

    def test_config_band_steering(self):
        s, issues = config_assessment([{'name': 'X', 'apBandSettings': {'bandSteeringEnabled': False}}], [])
        self.assertEqual(s['score'], 97)
        self.assertTrue(any('band steering' in i['message'].lower() for i in issues))

    def test_missing_renormalized(self):
        summary = score_categories({'rf': {'score': 50}, 'connectivity': {'score': 100}, 'signal': None, 'configuration': None, 'roaming': None})
        self.assertEqual(summary['score'], 75)
        self.assertEqual(summary['coverage_percent'], 50)

    def test_client_experience_category(self):
        summary = score_categories({'rf': {'score': 50}, 'connectivity': {'score': 100}, 'signal': None, 'configuration': None, 'client_experience': {'score': 100}})
        self.assertEqual(summary['coverage_percent'], 70)
        self.assertEqual(summary['score'], 82)

    def test_html_escaped(self):
        result = {'score': {'score': None, 'status': 'insufficient data', 'coverage_percent': 0}, 'network': {'name': '<script>alert(1)</script>'}, 'generated_at': 'now', 'window_hours': 24, 'ap_count': 0, 'categories': {'rf': None, 'client_experience': None}, 'findings': [], 'per_ap': [], 'rf_profiles': [], 'data_sources': {}, 'methodology': METHODOLOGY}
        page = render_html(result)
        self.assertNotIn('<script>alert(1)</script>', page)
        self.assertIn('&lt;script&gt;', page)

    def test_org_html_escaped(self):
        result = {'organization': {'id': '1', 'name': '<b>Org</b>'}, 'generated_at': 'now', 'window_hours': 24, 'network_count': 1, 'ap_count': 1, 'score': {'score': 80, 'status': 'needs attention', 'coverage_percent': 80}, 'categories': {'rf': {'score': 80}, 'connectivity': None, 'signal': None, 'configuration': None, 'client_experience': None}, 'findings': [], 'networks': [{'id': 'N1', 'name': '<i>Net</i>', 'ap_count': 1, 'score': {'score': 80, 'coverage_percent': 25}, 'categories': {'rf': {'score': 80}}, 'findings': []}], 'data_sources': {}, 'methodology': METHODOLOGY}
        page = render_org_html(result)
        self.assertNotIn('<b>Org</b>', page)
        self.assertNotIn('<i>Net</i>', page)
        self.assertIn('&lt;b&gt;Org&lt;/b&gt;', page)


class ExperienceTests(unittest.TestCase):
    def raw(self):
        return {
            'successful_connections': {'successes': {'count': 89}, 'failures': {'count': 11},
                                       'clients': {'total': 200, 'failing': 12},
                                       'byContributor': [{'name': 'DHCP', 'failureContribution': {'percentage': 60}}]},
            'coverage': {'successes': {'durationInMinutes': 95, 'percentage': 95.0}, 'failures': {'durationInMinutes': 5, 'percentage': 5.0}},
            'channel_availability': {'successes': {'durationInMinutes': 98, 'percentage': 98.0}, 'failures': {'durationInMinutes': 2}},
            'time_to_connect': {'successes': {'count': 76}, 'failures': {'count': 24}},
        }

    def test_all_components(self):
        s = experience_assessment(self.raw())
        self.assertEqual(s['components'], {'connection_success': 89.0, 'coverage': 95.0, 'channel_availability': 98.0, 'time_to_connect': 76.0})
        self.assertEqual(s['score'], 89.5)
        self.assertEqual(s['clients'], {'total': 200, 'failing': 12})
        self.assertEqual(s['top_failure_contributors'][0], {'metric': 'successful_connections', 'name': 'DHCP', 'share': 60.0})

    def test_partial_components(self):
        s = experience_assessment({'coverage': {'successes': {'durationInMinutes': 80}, 'failures': {'durationInMinutes': 20}}})
        self.assertEqual(s['score'], 80.0)
        self.assertIsNone(s['components']['connection_success'])

    def test_no_data(self):
        self.assertIsNone(experience_assessment({}))
        self.assertIsNone(experience_assessment(None))


class AggregationTests(unittest.TestCase):
    def test_ap_weighted(self):
        results = [
            {'ap_count': 10, 'categories': {'rf': {'score': 50}, 'connectivity': None}},
            {'ap_count': 30, 'categories': {'rf': {'score': 90}, 'connectivity': {'score': 100}}},
            {'ap_count': 0, 'categories': {'rf': {'score': 0}, 'connectivity': {'score': 0}}},
        ]
        agg = aggregate_categories(results)
        self.assertEqual(agg['rf']['score'], 80.0)
        self.assertEqual(agg['rf']['weighted_aps'], 40)
        self.assertEqual(agg['connectivity']['score'], 100.0)
        self.assertIsNone(agg['signal'])


if __name__ == '__main__':
    unittest.main()
