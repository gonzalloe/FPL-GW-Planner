import copy
import os
import unittest
from unittest.mock import Mock, patch

import gw_planner
from my_team import calculate_free_transfers, fetch_my_team as fetch_public_team
with patch.dict(os.environ, {"SUPABASE_URL": "", "SUPABASE_KEY": ""}):
    import server


def context():
    bootstrap = {'events': [{'id':8,'is_current':True,'is_next':False},
                            {'id':9,'is_current':False,'is_next':True}]}
    teams = {i: {'id':i,'name':str(i),'short_name':str(i)} for i in range(1,21)}
    bootstrap["teams"] = list(teams.values())
    positions = [1]*2 + [2]*5 + [3]*5 + [4]*3 + [1,2,3,4]
    players, predictions = {}, []
    for pid, pos in enumerate(positions, 1):
        team = (pid - 1) % 10 + 1
        players[pid] = {'id':pid,'team':team,'element_type':pos,'position_id':pos,
                        'now_cost':50,'web_name':str(pid),'form':3}
        predictions.append({'player_id':pid,'team_id':team,'team':str(team),'name':str(pid),
                            'position_id':pos,'position':str(pos),'price':5,
                            'predicted_points':3 if pid <= 15 else 5,'raw_xpts':3,
                            'starter_quality':{'tier':'nailed'}})
    fixtures = [{'event':gw,'team_h':i,'team_a':i+1,'team_h_difficulty':3,'team_a_difficulty':3}
                for gw in range(9,18) for i in range(1,21,2)]
    team = {'error':None,'team_id':101,'info':{'name':'Public team'},
            'picks':[{'element':i,'position':i} for i in range(1,16)],
            'chips':[{'name':'wildcard','event':6},{'name':'bboost','event':1},{'name':'3xc','event':3}],
            'free_transfers':1,'starting_free_transfers':1,'free_transfers_remaining':None,
            'gw_summary':{'bank':2.2,'value':100}}
    return bootstrap, teams, players, predictions, fixtures, team


class TeamIDPlannerTests(unittest.TestCase):
    def test_chips_preserve_bank_without_extra_transfer(self):
        for chip in ('wildcard','freehit'):
            history=[{'event':1},{'event':2,'event_transfers':0},{'event':3,'event_transfers':12}]
            self.assertEqual(calculate_free_transfers(history,[{'name':chip,'event':3}]),2)
        self.assertEqual(calculate_free_transfers([{'event':1},{'event':2,'event_transfers':10}],
                                                [{'name':'wildcard','event':2}]),1)

    def test_normal_rollover_and_hits(self):
        self.assertEqual(calculate_free_transfers([{'event':1},{'event':2,'event_transfers':0}]),2)
        self.assertEqual(calculate_free_transfers([{'event':1},{'event':2,'event_transfers':4}]),1)
        self.assertEqual(calculate_free_transfers([{'event':i,'event_transfers':0} for i in range(1,10)]),5)

    def test_public_import_does_not_deduct_early_transfers(self):
        def get(url, **kwargs):
            data = {'current_event':2}
            if url.endswith('bootstrap-static/'):
                data = {'events':[{'id':2,'finished':True}]}
            elif url.endswith('history/'):
                data = {'current':[{'event':1},{'event':2,'event_transfers':0}], 'chips':[]}
            elif url.endswith('transfers/'):
                data = [{'event':3,'element_in':i,'element_out':i+100} for i in range(4)]
            elif 'picks/' in url:
                data = {'picks':[{'element':i,'position':i} for i in range(1,16)],'entry_history':{}}
            response = Mock(ok=True,status_code=200)
            response.json.return_value = data
            return response
        with patch('my_team.requests.get',side_effect=get), patch('my_team.time.sleep'):
            data = fetch_public_team(101)
        self.assertEqual(data['free_transfers'],2)
        self.assertIsNone(data['free_transfers_remaining'])

    def test_planning_import_restores_free_hit_squad_while_gameweek_is_live_or_finished(self):
        for finished, published, revert_available, chip_in_history in (
            (False, False, True, True),
            (False, False, True, False),
            (True, False, True, True),
            (True, True, True, True),
            (False, False, False, True),
        ):
            with self.subTest(finished=finished, published=published, revert_available=revert_available,
                              chip_in_history=chip_in_history):
                def get(url, **kwargs):
                    status = 200
                    payload = {"current_event": 15}
                    if url.endswith('bootstrap-static/'):
                        payload = {"events": [{"id": 15, "finished": finished},
                                              {"id": 16, "is_next": True}]}
                    elif url.endswith('/history/'):
                        payload = {"current": [{"event": 14}, {"event": 15, "event_transfers": 12}],
                                   "chips": [{"name": "freehit", "event": 15}] if chip_in_history else []}
                    elif url.endswith('/transfers/'):
                        payload = []
                    elif '/picks/' in url:
                        gw = int(url.split('/event/')[1].split('/')[0])
                        status = 404 if (gw == 16 and not published or gw == 14 and not revert_available) else 200
                        payload = {"picks": [{"element": gw * 100 + i, "position": i + 1} for i in range(15)],
                                   "active_chip": "freehit" if gw == 15 else None,
                                   "entry_history": {"bank": {14: 31, 15: 11, 16: 27}[gw], "value": 1010}}
                    response = Mock(ok=status == 200, status_code=status)
                    response.json.return_value = payload
                    if status == 404:
                        import requests
                        response.raise_for_status.side_effect = requests.HTTPError("unpublished")
                    return response

                with patch('my_team.requests.get', side_effect=get), patch('my_team.time.sleep'):
                    data = fetch_public_team(101)
                if not revert_available:
                    self.assertIn("Could not restore", data["error"])
                    self.assertEqual(data["picks"], [])
                    continue
                squad_gw = 16 if published else 14
                self.assertIsNone(data["error"])
                self.assertEqual(data["info"]["planning_gw"], 16)
                self.assertEqual([p["element"] for p in data["picks"]], list(range(squad_gw * 100, squad_gw * 100 + 15)))
                self.assertEqual(data["gw_summary"]["bank"], 2.7 if published else 3.1)
                self.assertIsNone(data["active_chip"])
                self.assertEqual(data["chips"][0]["event"], 15)

    def setUp(self):
        self.bootstrap, self.teams, self.players, self.preds, self.fixtures, self.team = context()
        for manager in (
            patch.object(server,'_ensure_refresh_thread'), patch.object(server,'_auto_setup_accounts'),
            patch.object(server,'_get_auth_user',return_value={'email':'test@example.test','team_id':101,'plan':'premium'}),
            patch('auth.update_team_id'),
            patch('my_team.fetch_my_team',side_effect=lambda *args: copy.deepcopy(self.team)),
            patch.object(server,'_cached_predictions',return_value=(self.preds,{'gameweek':9},'fresh')),
            patch.object(gw_planner,'fetch_bootstrap',return_value=self.bootstrap),
            patch.object(gw_planner,'fetch_fixtures',return_value=self.fixtures),
            patch.object(gw_planner,'build_player_map',return_value=self.players),
            patch.object(gw_planner,'build_team_map',return_value=self.teams),
        ):
            manager.start(); self.addCleanup(manager.stop)
        server.limiter.enabled=False
        self.client=server.app.test_client()

    def test_chip_inventory_uses_planning_gw_and_blocks_consecutive_free_hits(self):
        self.bootstrap["events"] = [
            {"id": 19, "is_current": True, "is_next": False},
            {"id": 20, "is_current": False, "is_next": True},
        ]
        self.team["chips"].append({"name": "freehit", "event": 19})
        self.team["picks"][0]["selling_price"] = 48
        with (
            patch.dict(server._response_cache, clear=True),
            patch.object(server, "_cached_predictions", return_value=(self.preds, {"gameweek": 20}, "fresh")),
            patch("data_fetcher.fetch_bootstrap", return_value=self.bootstrap),
            patch("data_fetcher.fetch_fixtures", return_value=self.fixtures),
            patch("data_fetcher.build_player_map", return_value=self.players),
            patch("data_fetcher.build_team_map", return_value=self.teams),
        ):
            response = self.client.get("/api/season-chips")
        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(response.json["current_half"], 2)
        self.assertEqual(response.json["from_gw"], 20)
        self.assertEqual(response.json["user_chips_available"], ["BB", "TC", "FH", "WC"])
        fh = response.json["chip_analysis"]["FH"]["all_scores"]
        self.assertEqual(fh[0]["reason_code"], "CONSECUTIVE_FREE_HITS")
        self.assertIsNone(fh[0]["score"])
        self.assertEqual(fh[1]["estimated_budget"], 77.0)
        self.assertEqual(fh[1]["unknown_selling_prices"], 14)

    def test_team_id_import_without_private_account(self):
        response=self.client.get('/api/my-team?id=101')
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.json['free_transfers'],1)
        self.assertNotIn('fpl_connected',response.json)
        self.assertEqual(self.client.get('/api/fpl-connection').status_code,404)

    def test_real_five_week_planner_during_refresh_without_token(self):
        remote=Mock(ok=True); remote.json.return_value={'current_event':8}
        server._prediction_run_lock.acquire()
        try:
            with patch.object(server.requests,'get',return_value=remote):
                response=self.client.get('/api/gw-planner?id=101&horizon=5')
        finally:
            server._prediction_run_lock.release()
        self.assertEqual(response.status_code,200,response.json)
        self.assertEqual(len(response.json['gw_plans']),5)
        self.assertEqual(response.json['gw_plans'][0]['free_transfers_available'],1)
        self.assertEqual(response.json['free_transfers_source'],'completed_history')

    def test_roll_from_one_free_transfer_and_no_double_deduction(self):
        planner = gw_planner.GWPlanner(horizon=2, baseline_predictions=self.preds, baseline_gw=9)
        planner.next_gw = 10
        planner.horizon = 2
        # With no possible replacements, the beam must hold in both GWs.
        for gw in (10, 11):
            planner._gw_predictions[gw] = self.preds[:15]
            planner._gw_pred_maps[gw] = {p['player_id']: p for p in self.preds[:15]}
            planner._gw_infos[gw] = {}
        self.team.update({'info': {'planning_gw': 10}, 'free_transfers': 1,
                          'picks_are_planning_gw': True, 'current_event_transfers': 1})
        result = planner.plan_from_team_id(101, team_data=self.team)
        self.assertEqual(result['gw_plans'][0]['gameweek'], 10)
        self.assertEqual(result['gw_plans'][0]['free_transfers_available'], 1)
        self.assertEqual(result['gw_plans'][0]['num_transfers'], 0)
        self.assertEqual(result['gw_plans'][1]['free_transfers_available'], 2)
        self.assertEqual(result['free_transfers_source'], 'completed_history')

    def test_explicit_and_confirmed_balances_are_not_subtracted(self):
        planner = gw_planner.GWPlanner(horizon=1, baseline_predictions=self.preds, baseline_gw=9)
        self.team.update({'info': {'planning_gw': 9}, 'current_event_transfers': 4,
                          'picks_are_planning_gw': True, 'free_transfers_remaining': 2})
        result = planner.plan_from_team_id(101, team_data=self.team)
        self.assertEqual(result['free_transfers'], 2)
        self.assertEqual(result['free_transfers_source'], 'confirmed_remaining')
        result = planner.plan_from_team_id(101, team_data=self.team, free_transfers=1)
        self.assertEqual(result['free_transfers'], 1)
        self.assertEqual(result['free_transfers_source'], 'explicit_override')

    def test_planner_uses_history_for_target_gameweek(self):
        planner = gw_planner.GWPlanner(horizon=1, baseline_predictions=self.preds, baseline_gw=9)
        self.team.update({'info': {'planning_gw': 8}, 'free_transfers': 2,
                          'history': [{'event': i, 'event_transfers': 1} for i in range(1, 9)],
                          'chips': []})
        result = planner.plan_from_team_id(101, team_data=self.team)
        self.assertEqual(result['free_transfers'], 1)
        self.assertEqual(result['free_transfers_source'], 'target_history')
        self.team['history'].pop()
        result = planner.plan_from_team_id(101, team_data=self.team)
        self.assertIn('Free transfers for GW9 are unavailable', result['error'])

    def test_api_reads_imported_ft_automatically(self):
        remote = Mock(ok=True); remote.json.return_value = {'current_event': 8}
        with patch.object(server.requests, 'get', return_value=remote):
            response = self.client.get('/api/gw-planner?id=101&horizon=1&free_transfers=0')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json['free_transfers'], self.team['free_transfers'])
        self.assertEqual(response.json['free_transfers_source'], 'completed_history')

    def test_chip_recommendations_are_advisory(self):
        planner=gw_planner.GWPlanner(horizon=2,baseline_predictions=self.preds,baseline_gw=9)
        with patch.object(planner,'_recommend_chip',return_value={'use_chip':True,'chip_code':'WC','score':90}):
            result=planner.plan_transfers(list(range(1,16)),bank=2.2,free_transfers=2,chips_available=['WC'],max_transfers_per_gw=0)
        self.assertFalse(result['gw_plans'][0]['chip_recommendation']['use_chip'])
        self.assertEqual(result['gw_plans'][1]['free_transfers_available'],3)
        self.assertEqual(result['summary']['chips_used'],[])


if __name__=='__main__': unittest.main()


class TransferPriceTests(unittest.TestCase):
    def test_hall_purchase_history_gives_selling_price_not_market_price(self):
        from my_team import player_transfer_prices
        team={'transfers':[{'event':4,'element_in':449,'element_in_cost':51}], 'picks_event':10}
        result=player_transfer_prices(team,{'element':449},5.2)
        self.assertEqual(result['purchase_price'],5.1)
        self.assertEqual(result['selling_price'],5.1)
        self.assertAlmostEqual(3.1+result['selling_price']-5.3,2.9)

    def test_sell_on_profit_rounding_losses_and_explicit_fpl_prices(self):
        from my_team import player_transfer_prices
        for current,expected in [(5.1,5.1),(5.2,5.1),(5.3,5.2),(5.4,5.2),(4.9,4.9)]:
            result=player_transfer_prices({}, {'element':1,'purchase_price':51},current)
            self.assertEqual(result['selling_price'],expected)
        self.assertEqual(player_transfer_prices({}, {'element':1,'selling_price':50},5.3)['selling_price'],5)

    def test_latest_permanent_purchase_is_used_and_unknown_stays_unknown(self):
        from my_team import player_transfer_prices
        team={'transfers':[{'event':i,'element_in':i+100,'element_in_cost':50} for i in range(30)]}
        team['transfers'] += [{'event':2,'element_in':1,'element_in_cost':50},
                             {'event':6,'element_in':1,'element_in_cost':51},
                             {'event':7,'element_in':1,'element_in_cost':55},
                             {'event':11,'element_in':1,'element_in_cost':56}]
        team.update(chips=[{'event':7,'name':'freehit'}],picks_event=10)
        self.assertEqual(player_transfer_prices(team,{'element':1},5.2)['purchase_price'],5.1)
        result=player_transfer_prices({}, {'element':1},5.2)
        self.assertIsNone(result['selling_price'])
        self.assertEqual(result['selling_price_source'],'unknown')


class UsedChipComparisonTests(unittest.TestCase):
    def setUp(self):
        self.picks = [{"element": pid, "position": pid,
                       "is_captain": pid == 5, "is_vice_captain": pid == 6}
                      for pid in range(1, 16)]
        self.positions = dict(enumerate([1, 2, 2, 2, 3, 3, 3, 3, 3, 4, 4, 1, 4, 2, 2], 1))
        self.stats = {pid: {"minutes": 90, "total_points": 4} for pid in self.positions}
        self.bootstrap = {"events": [{"id": 15, "finished": True, "data_checked": True}],
                          "elements": [{"id": pid, "element_type": pos} for pid, pos in self.positions.items()]}

    def test_all_four_chips_compare_the_recorded_points_to_the_expected_lineup(self):
        import chip_results

        for chip, actual, baseline_gw in (("freehit", 41, 14), ("wildcard", 60, 13),
                                          ("3xc", 52, 15), ("bboost", 64, 15)):
            with self.subTest(chip=chip):
                previous = [{"event": 14, "name": "freehit"}] if chip == "wildcard" else []
                history = {"chips": previous + [{"event": 15, "name": chip}]}
                data = [history, {"entry_history": {"points": actual}, "picks": self.picks}]
                if baseline_gw != 15:
                    data.append({"picks": self.picks})
                with patch.object(chip_results, "_entry_data", side_effect=data) as entry, \
                     patch.object(chip_results, "fetch_gameweek_live", return_value={
                         "elements": [{"id": pid, "stats": row} for pid, row in self.stats.items()]
                     }):
                    result = chip_results.compare_used_chip(101, 15, self.bootstrap)

                self.assertEqual(result["without_chip_points"], 48)
                self.assertEqual(result["difference"], actual - 48)
                self.assertEqual(result["baseline_gw"], baseline_gw)
                entry.assert_called_with(101, f"event/{baseline_gw}/picks/")

    def test_replay_uses_legal_autosubs_and_doubles_vice_captain(self):
        from chip_results import _no_chip_score

        for pid in (1, 2, 5):
            self.stats[pid] = {"minutes": 0, "total_points": 0}
        self.stats[6]["total_points"] = 8
        self.stats[12]["total_points"] = 2
        self.stats[13]["total_points"] = 7
        self.stats[14]["total_points"] = 3
        self.assertEqual(_no_chip_score(self.picks, self.stats, self.positions), 56)
        self.stats[5] = {"minutes": 0, "red_cards": 1, "total_points": -3}
        self.assertEqual(_no_chip_score(self.picks, self.stats, self.positions), 35)

    def test_provisional_points_are_not_compared(self):
        import chip_results
        self.bootstrap["events"][0]["data_checked"] = False
        with patch.object(chip_results, "_entry_data") as entry, \
             self.assertRaisesRegex(chip_results.ChipResultUnavailable, "finalizes"):
            chip_results.compare_used_chip(101, 15, self.bootstrap)
        entry.assert_not_called()

    def test_comparison_endpoint_uses_the_authenticated_accounts_imported_team(self):
        user = {"email": "coach@example.test", "plan": "premium", "team_id": 101}
        with (
            patch.object(server, "_ensure_refresh_thread"),
            patch.object(server, "_auto_setup_accounts"),
            patch.object(server, "_get_auth_user", return_value=user),
            patch.object(server, "fetch_bootstrap", return_value=self.bootstrap),
            patch.dict(server._response_cache, clear=True),
            patch("chip_results.compare_used_chip", return_value={"gameweek": 15, "difference": -7}) as compare,
        ):
            response = server.app.test_client().get("/api/chip-result/15?id=999")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["difference"], -7)
        compare.assert_called_once_with(101, 15, self.bootstrap)
