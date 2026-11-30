import csv
import io
import json
import unittest
from unittest.mock import patch, Mock

import trade_journal as tj
import journal_cloud as jc


def export(*changes):
    base = dict(id="order1", account_id="account1", symbol="NDX-USD-PERP", side="buy",
                executed_quantity="2.5", execution_price="100", executed_at="2026-11-30T11:00:00.123Z",
                fee="0.5", realized_pnl="0", position_order_type="open", status="filled")
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=list(base))
    writer.writeheader()
    for change in changes:
        writer.writerow({**base, **change})
    return out.getvalue()


class VestImportTests(unittest.TestCase):
    def test_long_roundtrip_uses_executed_data_and_fees(self):
        rows, ignored = tj.parse_vest_csv(export({}, dict(id="close", side="sell",
            execution_price="110", realized_pnl="25", position_order_type="close",
            executed_at="2026-11-30T11:10:00Z")), "owner")
        self.assertEqual(ignored, 0)
        self.assertEqual(rows[0]["datetime"], "2026-11-30T06:00:00.123")
        self.assertEqual(rows[0]["user_id"], "owner")
        self.assertEqual(rows[1]["quantity"], -2.5)
        trade = tj._build_trades(rows)[0]
        self.assertEqual(trade["net_pnl"], 24)
        self.assertEqual(trade["commission"], -1)

    def test_short_roundtrip_and_accounts(self):
        rows, _ = tj.parse_vest_csv(export(dict(side="sell"), dict(id="close", side="buy",
            realized_pnl="-25", position_order_type="close", executed_at="2026-11-30T12:00:00Z"),
            dict(account_id="account2")), "owner")
        self.assertEqual(len({r["trade_id"] for r in rows}), 3)
        self.assertEqual(tj._build_trades(rows)[0]["net_pnl"], -26)

    def test_unfilled_and_duplicate_rows(self):
        rows, ignored = tj.parse_vest_csv("\ufeff" + export({}, {}, dict(id="c",status="cancelled",
            executed_quantity="0", execution_price="",executed_at="")), "owner")
        self.assertEqual((len(rows), ignored), (1,2))

    def test_cancelled_order_with_execution_is_included(self):
        rows, _ = tj.parse_vest_csv(export(dict(status="cancelled",executed_quantity="0.2")), "owner")
        self.assertEqual(rows[0]["quantity"], 0.2)

    def test_invalid_data_rejected_before_storage(self):
        for change in (dict(execution_price="nan"), dict(executed_at=""), dict(side="wrong"),
                       dict(fee=""), dict(status="partially_filled")):
            with self.subTest(change=change), self.assertRaises(ValueError):
                tj.parse_vest_csv(export({},change), "owner")
        with self.assertRaises(ValueError):
            tj.parse_vest_csv("symbol,quantity\nSPX,1", "owner")

    def test_reimport_and_concurrent_duplicate_counts(self):
        rows, _ = tj.parse_vest_csv(export({}), "owner")
        with patch.object(jc, "_paginated_get", return_value=[{"trade_id": rows[0]["trade_id"]}]), \
             patch.object(jc.requests,"post") as post:
            result = jc.import_vest_csv("token", "owner", export({}))
            self.assertEqual((result["inserted"],result["skipped"]),(0,1))
            post.assert_not_called()
        response=Mock(status_code=201)
        response.json.return_value=[]
        with patch.object(jc,"_paginated_get",return_value=[]), patch.object(jc.requests,"post",return_value=response) as post:
            result=jc.import_vest_csv("token", "owner", export({}))
            self.assertEqual((result["inserted"],result["skipped"]),(0,1))
            self.assertIn("ignore-duplicates",post.call_args.kwargs["headers"]["Prefer"])

    def test_http_import_validation_and_identity(self):
        import test_journal_security as harness
        with patch.object(harness.fake_cloud, "import_vest_csv", create=True, return_value={"ok":True,"inserted":1}) as importer, patch.object(harness.security,"rate_limit"):
            status, body, _ = harness.request(action="import-vest",body=export({}).encode())
            self.assertEqual(status,200)
            self.assertEqual(importer.call_args.args[:2],("valid","alice"))
            importer.side_effect=ValueError("Choose Vest's Order History CSV export.")
            status, body, _ = harness.request(action="import-vest",body=b"wrong")
            self.assertEqual(status,400)
            self.assertIn("Order History",body["error"])

    def test_broker_views_do_not_mix_currency_sources(self):
        rows=[{"source":"vest_csv"},{"source":"ibkr_flex"},{"source":None}]
        self.assertEqual(len(jc._broker_rows(rows,{"broker":"vest"})),1)
        self.assertEqual(len(jc._broker_rows(rows,{"broker":"ibkr"})),2)
        with patch.object(jc,"_paginated_get",return_value=[]) as get:
            jc.fetch_user_fills("token",{"broker":"vest"})
            self.assertIn(("source","eq.vest_csv"),get.call_args.args[1])

if __name__ == "__main__":
    unittest.main()
