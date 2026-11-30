import unittest
from unittest.mock import patch
import journal_cloud as jc


def fills(gross=3226.542551, entry_fee=100, exit_fee=325.605953):
    base = dict(user_id="test", account="Vest test", symbol="NDX-USD-PERP", underlying="NDX",
                source="vest_csv", asset_class="PERP", multiplier=1, trade_date="2026-11-27")
    return [dict(base,id=1,quantity=2,trade_price=100,datetime="2026-11-27T09:00:00",
                 commission=-entry_fee,realized_pnl=0,open_close="O",buy_sell="BUY"),
            dict(base,id=2,quantity=-2,trade_price=110,datetime="2026-11-27T10:00:00",
                 commission=-exit_fee,realized_pnl=gross,open_close="C",buy_sell="SELL")]


class VestNetPnlTests(unittest.TestCase):
    def test_friday_all_views_include_entry_and_exit_fees(self):
        rows=fills()
        stats=jc._compute_stats_from_rows(rows)
        self.assertEqual(stats["net_pnl"],2800.94)
        self.assertEqual(stats["net_pnl_after_comm"],2800.94)
        self.assertEqual(stats["by_day"][0]["pnl"],2800.94)
        self.assertEqual(stats["by_symbol"][0]["pnl"],2800.94)
        with patch.object(jc,"fetch_fills_window",return_value=rows), patch.object(jc,"fetch_user_fills",return_value=rows):
            calendar=jc.calendar_month("test",2026,11,{"broker":"vest"})
            day=jc.day_detail("test","2026-11-27",{"broker":"vest"})
            week=jc.week_detail("test","2026-11-22",{"broker":"vest"})
            recent=jc.recent_net_trades("test",{"broker":"vest"})
            equity=jc.equity_curve("test",{"broker":"vest"})
        self.assertEqual(calendar["days"][26]["pnl"],2800.94)
        self.assertEqual(calendar["month_pnl"],2800.94)
        for result in (day,week):
            self.assertEqual(result["gross_pnl"],3226.54)
            self.assertEqual(result["commissions"],-425.61)
            self.assertEqual(result["net_pnl"],2800.94)
            self.assertEqual(result["trades"][0]["net_pnl"],2800.94)
            self.assertEqual(result["trades"][0]["net_roi"],1400.47)
        self.assertEqual(day["intraday"][-1]["equity"],2800.94)
        self.assertEqual(recent[0]["net_pnl"],2800.94)
        self.assertEqual(equity[-1]["equity"],2800.94)

    def test_fee_can_turn_gross_winner_into_net_loss(self):
        rows=fills(gross=1,entry_fee=0.75,exit_fee=0.75)
        stats=jc._compute_stats_from_rows(rows)
        self.assertEqual(stats["net_pnl"],-0.5)
        self.assertEqual((stats["wins"],stats["losses"]),(0,1))
        with patch.object(jc,"fetch_fills_window",return_value=rows):
            calendar=jc.calendar_month("test",2026,11,{"broker":"vest"})
            day=jc.day_detail("test","2026-11-27",{"broker":"vest"})
        self.assertEqual(calendar["days"][26]["win_rate"],0)
        self.assertEqual(day["wins"],0)

    def test_open_entry_fee_is_not_lost(self):
        rows=fills(entry_fee=2)[:1]
        self.assertEqual(jc._compute_stats_from_rows(rows)["net_pnl"],-2)
        with patch.object(jc,"fetch_fills_window",return_value=rows):
            cal=jc.calendar_month("test",2026,11,{"broker":"vest"})
            day=jc.day_detail("test","2026-11-27",{"broker":"vest"})
        self.assertEqual(cal["month_pnl"],-2)
        self.assertEqual(day["net_pnl"],-2)
        self.assertEqual(day["trades"][0]["net_pnl"],-2)
        self.assertEqual(day["trades"][0]["commission"],-2)

    def test_round_only_after_summing_fees(self):
        rows=fills(gross=1,entry_fee=0.004,exit_fee=0.004)
        self.assertEqual(jc._compute_stats_from_rows(rows)["net_pnl"],0.99)
        with patch.object(jc,"fetch_fills_window",return_value=rows):
            self.assertEqual(jc.day_detail("test","2026-11-27",{"broker":"vest"})["net_pnl"],0.99)

    def test_ibkr_values_unchanged(self):
        rows=fills()
        for row in rows: row["source"]="ibkr_flex"
        self.assertEqual(jc._compute_stats_from_rows(rows)["net_pnl"],3226.54)

if __name__ == "__main__": unittest.main()
