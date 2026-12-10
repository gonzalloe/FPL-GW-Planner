import unittest
from unittest.mock import patch

from chip_planner import SeasonChipPlanner, ProjectionDataUnavailable
from test_team_id_planner import context
from test_player_roles import engine, player


class ProjectionTests(unittest.TestCase):
    def planner(self, baseline):
        bootstrap,teams,players,_,fixtures,_=context()
        return SeasonChipPlanner(bootstrap=bootstrap,fixtures=fixtures,players=players,
                                 teams=teams,next_gw=9,baseline_predictions=baseline)

    def test_neutral_baseline_is_independent_of_original_fixture_count_and_difficulty(self):
        values=[]
        for points,count in [(0,0),(4,1),(8,2)]:
            baseline={'player_id':1,'position_id':1,'raw_xpts':points,'num_fixtures':count,'neutral_xpts':4}
            values.append(self.planner([baseline])._get_target_predictions(10)[0]['predicted_points'])
        self.assertEqual(values[0],values[1]);self.assertEqual(values[1],values[2])
        self.assertGreater(values[0],0)

    def test_legacy_cache_normalizes_double_gameweek_and_difficulty_once(self):
        planner=self.planner([])
        modifier=planner._position_fdr_modifier(3,2,True)
        fixture={'fdr':2,'is_home':True,'xp_adjusted':4*modifier}
        for count in [1,2]:
            base={'position_id':3,'raw_xpts':count*4*modifier,'num_fixtures':count,'fixtures':[fixture]*count}
            self.assertAlmostEqual(planner._neutral_baseline(base),4)
        with self.assertRaises(ProjectionDataUnavailable):planner._neutral_baseline({'num_fixtures':0,'raw_xpts':0})

    def test_blank_prediction_exports_role_and_neutral_points_for_future_gw(self):
        p=player();model=engine(p)
        with patch.object(model,'_neutral_fixture_xpts',return_value=4.0):
            blank=model.predict_player(1,10)
        self.assertEqual(blank['predicted_points'],0)
        self.assertEqual(blank['neutral_xpts'],4)
        self.assertEqual(blank['starter_quality']['p_start'],0)
        self.assertGreater(blank['neutral_starter_quality']['p_start'],0)
        projected=self.planner([blank])._get_target_predictions(10)[0]
        self.assertGreater(projected['predicted_points'],0)
        self.assertGreater(projected['starter_quality']['p_start'],0)
        self.assertEqual(projected['availability']['status'],'available')

    def test_actual_neutral_model_is_same_for_single_double_and_blank_gw(self):
        p=player();model=engine(p)
        from team_analysis import build_team_stats
        model.team_stats = build_team_stats([], model.teams)
        model.fixtures += [{'team_h':1,'team_a':2,'event':10,'finished':False}]*2
        points=[model.predict_player(1,gw)['neutral_xpts'] for gw in [9,10,11]]
        self.assertGreater(points[0],0)
        self.assertEqual(points[0],points[1]);self.assertEqual(points[1],points[2])

    def test_unavailable_player_does_not_gain_a_neutral_projection(self):
        p=player(status='i');baseline=engine(p).predict_player(1,9)
        self.assertEqual(baseline['neutral_xpts'],0)
        self.assertEqual(self.planner([baseline])._get_target_predictions(10)[0]['predicted_points'],0)


class ChipStrategyTests(unittest.TestCase):
    def setUp(self):
        bootstrap, teams, players, predictions, fixtures, _ = context()
        self.owned = list(range(1, 16))
        self.selling_prices = dict.fromkeys(self.owned, 5.0)
        self.predictions = predictions[:15]
        self.upgrade = dict(predictions[16], predicted_points=8.0, price=5.2)
        players[self.upgrade["player_id"]]["now_cost"] = 52
        self.planner = SeasonChipPlanner(
            bootstrap=bootstrap, fixtures=fixtures, players=players, teams=teams, next_gw=15,
        )
        self.meta = {"is_dgw": False, "is_bgw": False, "total_fixtures": 10}

    def test_free_hit_pays_for_bench_and_uses_selling_prices(self):
        pool = self.predictions + [self.upgrade]
        prices = self.selling_prices.copy()
        prices[3] = 4.9
        low_bank = self.planner._score_fh(15, self.meta, pool, self.owned, 0.1, prices)
        self.assertEqual(low_bank[0], 0)
        high_bank = self.planner._score_fh(15, self.meta, pool, self.owned, 0.2, prices)
        self.assertEqual(high_bank[0], 50)
        self.assertEqual(high_bank[2]["fh_gain_xpts"], 10.0)
        self.assertEqual(high_bank[2]["current_xi_xpts"], 36.0)
        self.assertEqual(high_bank[2]["fh_xi_xpts"], 46.0)
        self.assertEqual(high_bank[2]["unknown_selling_prices"], 0)

    def test_free_hit_blank_bonus_cannot_create_upside(self):
        meta = dict(self.meta, is_bgw=True, bgw_team_count=4)
        score, reason, details = self.planner._score_fh(15, meta, self.predictions, self.owned)
        self.assertEqual(score, 0)
        self.assertEqual(details["unknown_selling_prices"], 15)
        self.assertIn("budget estimated", reason)

    def test_free_hit_applies_club_limit_to_15_player_squad(self):
        pool = self.predictions + [self.upgrade]
        lookup = self.planner.engine.players
        for pid in (1, 8, 13):
            lookup[pid]["team"] = 20
        lookup[self.upgrade["player_id"]]["team"] = 20
        score, _, details = self.planner._score_fh(15, self.meta, pool, self.owned, 1)
        self.assertEqual(score, 0)
        self.assertEqual(details["fh_gain_xpts"], 0)

    def test_wildcard_uses_same_budget_and_actual_horizon(self):
        pool = self.predictions + [self.upgrade]
        with patch.object(self.planner, "_get_target_predictions", return_value=pool):
            score, reason, details = self.planner._score_wc(
                37, self.meta, pool, self.owned, 0.2, self.selling_prices,
            )
        self.assertEqual(score, 36)
        self.assertEqual(details["wildcard_gain_xpts"], 20.0)
        self.assertIn("over 2 GWs", reason)

    def test_triple_captain_score_uses_final_captain_after_close_call(self):
        players = [
            dict(self.predictions[2], name="Defender", predicted_points=8.0, num_fixtures=2),
            dict(self.predictions[12], name="Forward", predicted_points=7.5, num_fixtures=1),
        ]
        score, reason, details = self.planner._score_tc(
            15, self.meta, players, [p["player_id"] for p in players],
        )
        self.assertEqual(details["best_captain"], "Forward")
        self.assertEqual(details["tc_ev_xpts"], 7.5)
        self.assertEqual(score, 69)
        self.assertIn("single fixture", reason)

    def test_free_hit_unavailable_in_gw20_if_used_in_gw19(self):
        row = self.planner._score_chip_for_gw("FH", 20, self.meta, [], self.owned, 0, {}, {19})
        self.assertIsNone(row["score"])
        self.assertEqual(row["reason_code"], "CONSECUTIVE_FREE_HITS")

    def test_available_free_hit_at_54_is_scheduled_for_gw15(self):
        weeks = dict.fromkeys(range(15, 20), self.meta)
        scores = [
            {"gameweek": gw, "score": score, "reason": "Projected gain"}
            for gw, score in zip(weeks, (54, 38, 40, 45, 41))
        ]
        schedule = self.planner._build_chip_sequence({"FH": {"all_scores": scores}}, ["FH"], weeks)
        self.assertEqual([(row["gameweek"], row["chip"]) for row in schedule], [(15, "FH")])

    def test_chip_schedule_compares_conflicting_weeks_together(self):
        weeks = dict.fromkeys((15, 16), self.meta)
        scores = {
            chip: {"all_scores": [
                {"gameweek": gw, "score": score, "reason": "Projected gain"}
                for gw, score in zip(weeks, values)
            ]}
            for chip, values in (("FH", (90, 88)), ("TC", (89, 0)))
        }
        schedule = self.planner._build_chip_sequence(scores, list(scores), weeks)
        self.assertEqual([(row["gameweek"], row["chip"]) for row in schedule], [(15, "TC"), (16, "FH")])

    def test_equal_display_scores_use_projected_gains(self):
        weeks = dict.fromkeys((15, 16), self.meta)
        scores = [
            {"gameweek": gw, "score": 100, "fh_gain_xpts": gain, "reason": "Projected gain"}
            for gw, gain in zip(weeks, (21, 24))
        ]
        schedule = self.planner._build_chip_sequence({"FH": {"all_scores": scores}}, ["FH"], weeks)
        self.assertEqual(schedule[0]["gameweek"], 16)
