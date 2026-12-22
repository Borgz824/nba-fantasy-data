import unittest
from datetime import timedelta
from test_player_performance import row, ASOF, BASE
from walkforward_backtest import run

class WalkForwardTests(unittest.TestCase):
    def test_prior_days_only_and_sample_guard(self):
        rows=[row(i,fgm=4,three=0) for i in range(5)]
        rows += [row(5,fgm=9,three=0,ftm=2)]
        r=run(rows,ASOF)
        self.assertEqual(r["evaluated_appearances"],1)
        self.assertEqual(r["early_sample_excluded"],5)
        self.assertEqual(r["models"]["season"]["pts"]["mae"],10)
        self.assertEqual(r["models"]["blend_50_50"]["pts"]["mae"],10)
        self.assertEqual(r["source_status"],"exploratory_corrected_history_not_point_in_time")

    def test_same_day_never_trains_on_earlier_game_same_date(self):
        rows=[row(0),row(1)]
        for j in range(2,4):
            r=row(j)
            r["game_date_utc"]=(BASE+timedelta(days=1,hours=j)).isoformat()
            rows.append(r)
        # BASE and BASE+1d at 00:00 UTC are on consecutive ET dates;
        # row(1), row(2), row(3) all lie on the same NBA calendar date.
        q=run(rows,ASOF,min_games=2)
        self.assertEqual(q["evaluated_appearances"],0)
        self.assertEqual(q["early_sample_excluded"],4)

    def test_trade_keeps_id_history_and_future_rows_excluded(self):
        rows=[row(i) for i in range(5)]+[row(5,team="LAL"),row(50)]
        q=run(rows,ASOF)
        self.assertEqual(q["evaluated_appearances"],1)
        self.assertEqual(q["source_counts"]["rows_after_cutoff_excluded"],1)

    def test_undefined_ratios_not_zero(self):
        rows=[row(i,fgm=0,fga=0,three=0,threea=0,ftm=0,fta=0) for i in range(6)]
        q=run(rows,ASOF)
        self.assertEqual(q["models"]["season"]["fg_pct"]["n"],0)
        self.assertIsNone(q["models"]["season"]["fg_pct"]["mae"])
        self.assertEqual(q["actual_undefined_ratio_counts"]["fg_pct"],1)

if __name__=="__main__":unittest.main()
