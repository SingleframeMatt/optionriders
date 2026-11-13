import unittest
from datetime import datetime, timezone
from unittest.mock import patch
import journal_cloud as cloud


class IncrementalSyncTests(unittest.TestCase):
    def test_period_covers_gap_and_overlap_without_truncating_initial_import(self):
        now = datetime(2026, 11, 13, tzinfo=timezone.utc)
        self.assertIsNone(cloud._sync_period_days(None, now))
        self.assertEqual(cloud._sync_period_days('2026-11-10T11:05:36', now), 10)
        self.assertEqual(cloud._sync_period_days('2026-11-13T11:05:36Z', now), 7)
        self.assertEqual(cloud._sync_period_days('2026-10-13T11:05:36', now), 38)
        self.assertIsNone(cloud._sync_period_days('2024-01-01T00:00:00', now))

    def test_sync_passes_period_and_preserves_cutoff_filter(self):
        cutoff = datetime.now(timezone.utc).isoformat()
        with patch.object(cloud, '_latest_fill_datetime', return_value=cutoff), \
             patch.object(cloud.trade_journal, 'fetch_flex_report', return_value='report') as fetch, \
             patch.object(cloud, '_parse_flex_and_normalize', return_value=[{'datetime':cutoff}]), \
             patch.object(cloud, 'insert_fills', return_value={'inserted':0,'updated':0}) as insert:
            result = cloud.sync_from_ibkr('bearer','alice','report-token','123')
        self.assertTrue(result['ok'])
        self.assertEqual(fetch.call_args.kwargs['period_days'],7)
        self.assertEqual(insert.call_args.args[2],[])
