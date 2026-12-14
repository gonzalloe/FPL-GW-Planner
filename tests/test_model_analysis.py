import copy
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import model_optimizer as optimizer
with patch.dict(os.environ, {'SUPABASE_URL': '', 'SUPABASE_KEY': ''}):
    import server


class ModelAnalysisMetricsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.events = [{'id': gw, 'finished': True, 'is_current': gw == 9,
                        'deadline_time': f'2026-10-{gw:02d}T10:00:00Z'} for gw in (8, 9)]
        self.bootstrap = {'events': self.events}
        self.settings = {}
        self.live = {'elements': [{'id': 1, 'stats': {'minutes': 90, 'total_points': 4}},
                                  {'id': 2, 'stats': {'minutes': 90, 'total_points': 2}}]}
        for p in (patch.object(optimizer, 'OUTPUT_DIR', self.directory),
                  patch.object(optimizer, 'fetch_bootstrap', return_value=self.bootstrap),
                  patch.object(optimizer, 'fetch_gameweek_live', return_value=self.live),
                  patch('app_storage.get_setting', side_effect=lambda key, default=None: self.settings.get(key, default)),
                  patch('app_storage.set_setting', side_effect=self.save)):
            p.start(); self.addCleanup(p.stop)

    def save(self, key, value):
        self.settings[key] = copy.deepcopy(value)
        return True

    def forecast(self, gw, after=False):
        return {'gameweek': gw, 'generated_at': f'2026-10-{gw:02d}T{(12 if after else 9):02d}:00:00+00:00',
                'predictions': [{'player_id': 1, 'position_id': 2, 'predicted_points': 3},
                                {'player_id': 2, 'position_id': 3, 'predicted_points': 5}]}

    def write(self, gw, after=False):
        (self.directory / f'gw{gw}_predictions.json').write_text(json.dumps(self.forecast(gw, after)))

    def test_latest_finished_current_gw_is_scored_with_historical_actuals(self):
        self.write(8); self.write(9)
        result = optimizer.analyze_recent_gameweeks(3)
        self.assertEqual(result['gameweeks_analyzed'], [9, 8])
        self.assertEqual(result['averages']['mae'], 2)
        self.assertEqual(optimizer.analyze_position_accuracy(8)['MID']['mae'], 3)

    def test_missing_and_post_deadline_forecasts_are_not_generated_or_scored(self):
        empty = optimizer.analyze_recent_gameweeks()
        self.assertIn('No eligible', empty['error'])
        self.write(9, after=True)
        with patch.object(optimizer, 'fetch_gameweek_live') as actuals:
            result = optimizer.analyze_recent_gameweeks()
        actuals.assert_not_called()
        self.assertIn('hindsight', result['skipped_gameweeks'][0]['reason'])
        self.assertNotIn('suggested_weights', result)

    def test_persisted_pre_deadline_snapshot_survives_missing_or_rebuilt_file(self):
        self.assertTrue(optimizer.archive_prediction_forecast(self.forecast(9), self.bootstrap))
        self.assertFalse(optimizer.archive_prediction_forecast(self.forecast(9, after=True), self.bootstrap))
        self.write(9, after=True)
        result = optimizer.analyze_recent_gameweeks()
        self.assertEqual(result['gameweeks_analyzed'], [9])
        self.assertEqual(result['averages']['mae'], 2)
        (self.directory / 'gw9_predictions.json').unlink()
        self.assertEqual(optimizer.analyze_recent_gameweeks()['gameweeks_analyzed'], [9])

    def test_restored_latest_cache_can_be_scored_after_its_gw_finishes(self):
        (self.directory / 'latest_predictions.json').write_text(json.dumps(self.forecast(9)))
        self.assertEqual(optimizer.find_available_prediction_gws(), [9])
        result = optimizer.analyze_recent_gameweeks()
        self.assertEqual(result['gameweeks_analyzed'], [9])
        self.assertEqual(result['averages']['mae'], 2)

    def test_upcoming_forecast_gives_actionable_waiting_state(self):
        self.events[1]['finished'] = False
        (self.directory / 'latest_predictions.json').write_text(json.dumps(self.forecast(9)))
        result = optimizer.analyze_recent_gameweeks()
        self.assertEqual(result['status'], 'waiting_for_data')
        self.assertEqual(result['pending_gameweeks'], [9])
        self.assertIn('saved for GW9', result['message'])
        self.assertNotIn('averages', result)

    def test_late_latest_cache_is_still_excluded(self):
        (self.directory / 'latest_predictions.json').write_text(json.dumps(self.forecast(9, after=True)))
        result = optimizer.analyze_recent_gameweeks()
        self.assertEqual(result['status'], 'waiting_for_data')
        self.assertIn('after the deadline', result['skipped_gameweeks'][0]['reason'])

    def test_unfinished_gw_is_not_scored(self):
        self.events[1]['finished'] = False
        self.write(9)
        with patch.object(optimizer, 'fetch_gameweek_live') as actuals:
            result = optimizer.analyze_recent_gameweeks()
        actuals.assert_not_called()
        self.assertIn('error', result)


class ModelAnalysisJobTests(unittest.TestCase):
    def setUp(self):
        for p in (patch.object(server, '_ensure_refresh_thread'), patch.object(server, '_auto_setup_accounts'),
                  patch.object(server, '_get_auth_user', return_value={'plan': 'admin'})):
            p.start(); self.addCleanup(p.stop)
        with server._MODEL_ANALYSIS_LOCK:
            server._MODEL_ANALYSIS_JOB.update(status='idle', job_id=None, error=None, result=None)
            server._MODEL_ANALYSIS_ACCESS.update(token=None, expires_at=0.0)
        server.limiter.enabled = False
        self.client = server.app.test_client()

    def test_slow_analysis_returns_immediately_and_duplicate_click_reuses_job(self):
        entered, release = threading.Event(), threading.Event()
        threads = []
        real_thread = threading.Thread
        def thread_factory(**kwargs):
            thread = real_thread(**kwargs); threads.append(thread); return thread
        def analyze():
            entered.set()
            if not release.wait(3): raise RuntimeError('Test did not release analysis')
            return {'averages': {'mae': 2}, 'suggested_weights': {}}
        with patch('model_optimizer.suggest_weight_adjustments', side_effect=analyze) as analysis, patch.object(server.threading, 'Thread', side_effect=thread_factory), patch.object(server, '_run_predictions') as engine:
            try:
                response = self.client.post('/api/admin/model-analysis')
                self.assertEqual(response.status_code, 202)
                self.assertTrue(entered.wait(1))
                self.assertEqual(self.client.get('/api/admin/model-analysis').json['status'], 'running')
                duplicate = self.client.post('/api/admin/model-analysis')
                self.assertEqual(duplicate.json['job_id'], response.json['job_id'])
                self.assertEqual(duplicate.json['poll_token'], response.json['poll_token'])
                self.assertEqual(analysis.call_count, 1)
            finally:
                release.set()
                for thread in threads: thread.join(2)
            report = self.client.get('/api/admin/model-analysis').json
            self.assertEqual(report['status'], 'completed')
            self.assertEqual(report['result']['averages']['mae'], 2)
            engine.assert_not_called()

    def test_analysis_errors_and_exceptions_are_pollable_json(self):
        for outcome in ({'error': 'No forecasts', 'suggestion': 'Wait for saved forecasts'}, RuntimeError('test failure')):
            with server._MODEL_ANALYSIS_LOCK:
                server._MODEL_ANALYSIS_JOB.update(status='running', job_id='test', error=None, result=None)
            kwargs = {'side_effect': outcome} if isinstance(outcome, Exception) else {'return_value': outcome}
            with patch('model_optimizer.suggest_weight_adjustments', **kwargs), patch.object(server.app.logger, 'exception'):
                server._run_model_analysis_job('test')
            response = self.client.get('/api/admin/model-analysis')
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json['status'], 'failed')
            self.assertTrue(response.json['error'])

    def test_poll_token_avoids_remote_auth_and_settings_reads(self):
        class InlineThread:
            def __init__(self, target, args=(), **kwargs): self.target, self.args = target, args
            def start(self): self.target(*self.args)
        with patch.object(server.threading, 'Thread', InlineThread), patch('model_optimizer.suggest_weight_adjustments', return_value={'averages': {'mae': 2}}):
            response = self.client.post('/api/admin/model-analysis')
        token = response.json['poll_token']
        self.assertEqual(len(token), 64)
        with patch.object(server, '_get_auth_user', side_effect=AssertionError('Remote auth must not run during polling')), patch('app_storage.get_setting', side_effect=AssertionError('Polling must not query storage')):
            report = self.client.get('/api/admin/model-analysis', headers={'X-Analysis-Token': token})
        self.assertEqual(report.status_code, 200)
        self.assertEqual(report.json['status'], 'completed')
        self.assertNotIn('poll_token', report.json)

    def test_poll_token_is_scoped_expiring_and_rotates_with_job(self):
        class InlineThread:
            def __init__(self, target, args=(), **kwargs): self.target, self.args = target, args
            def start(self): self.target(*self.args)
        with patch.object(server.threading, 'Thread', InlineThread), patch('model_optimizer.suggest_weight_adjustments', return_value={}):
            first = self.client.post('/api/admin/model-analysis').json['poll_token']
            second = self.client.post('/api/admin/model-analysis').json['poll_token']
        self.assertNotEqual(first, second)
        for invalid in (first, 'wrong', 'é', '0'*64):
            with patch.object(server, '_get_auth_user', side_effect=AssertionError('Invalid tokens must fail locally')):
                response = self.client.get('/api/admin/model-analysis', headers={'X-Analysis-Token': invalid})
            self.assertEqual(response.status_code, 401)
        with patch.object(server, '_get_auth_user', return_value=None):
            self.assertEqual(self.client.post('/api/admin/model-analysis', headers={'X-Analysis-Token': second}).status_code, 403)
            self.assertEqual(self.client.post('/api/admin/users', headers={'X-Analysis-Token': second}).status_code, 403)
        with server._MODEL_ANALYSIS_LOCK:
            server._MODEL_ANALYSIS_ACCESS['expires_at'] = 0
        self.assertEqual(self.client.get('/api/admin/model-analysis', headers={'X-Analysis-Token': second}).status_code, 401)

    def test_no_forecast_is_a_waiting_state_instead_of_job_failure(self):
        with server._MODEL_ANALYSIS_LOCK:
            server._MODEL_ANALYSIS_JOB.update(status='running', job_id='waiting')
        with patch('model_optimizer.suggest_weight_adjustments', return_value={
                'status': 'waiting_for_data', 'error': 'No eligible forecasts',
                'message': 'Forecast saved for GW10; wait for its results.'}):
            server._run_model_analysis_job('waiting')
        response = self.client.get('/api/admin/model-analysis')
        self.assertEqual(response.json['status'], 'no_data')
        self.assertIsNone(response.json['error'])
        self.assertIn('GW10', response.json['result']['message'])

    def test_thread_start_failure_returns_json_and_does_not_leave_running_job(self):
        with patch.object(server.threading, 'Thread') as thread:
            thread.return_value.start.side_effect = RuntimeError('thread unavailable')
            with self.assertLogs(server.app.logger, level='ERROR'):
                response = self.client.post('/api/admin/model-analysis')
        self.assertEqual(response.status_code, 503)
        self.assertIn('error', response.json)
        self.assertEqual(self.client.get('/api/admin/model-analysis').json['status'], 'failed')

    def test_admin_required_for_start_and_poll(self):
        with patch.object(server, '_get_auth_user', return_value={'plan': 'free'}):
            self.assertEqual(self.client.get('/api/admin/model-analysis').status_code, 403)
            self.assertEqual(self.client.post('/api/admin/model-analysis').status_code, 403)

    def test_applying_weights_only_regenerates_upcoming_predictions(self):
        class InlineThread:
            def __init__(self, target, **kwargs): self.target = target
            def start(self): self.target()
        with patch('model_optimizer.apply_weight_adjustments', return_value=True), patch.object(server.threading, 'Thread', InlineThread), patch.object(server, '_run_predictions') as engine:
            response = self.client.post('/api/admin/apply-weights', json={'weights': {'form': 0.2}})
        self.assertTrue(response.json['ok'])
        engine.assert_called_once_with()


class AnalysisStorageTimeoutTests(unittest.TestCase):
    def test_settings_client_has_bounded_database_timeout(self):
        import app_storage
        fake_client = Mock()
        with patch.object(app_storage, '_USE_SUPABASE', True), patch.object(app_storage, '_sb_client', None), patch('supabase.create_client', return_value=fake_client) as create:
            self.assertIs(app_storage._get_sb(), fake_client)
            self.assertEqual(create.call_args.kwargs['options'].postgrest_client_timeout, 5)



class WeightRecommendationTests(unittest.TestCase):
    def test_poor_grade_can_have_no_weight_change_after_normalization(self):
        analysis = {'averages': {'mae': 2.14, 'rmse': 3.13, 'correlation': 0.195},
                    'gameweeks_analyzed': [14], 'individual_results': []}
        weights = {'fixture_difficulty': 0.199, 'ict_index': 0.12, 'form': 0.163,
                   'season_avg': 0.066, 'other': 0.456}
        with patch.object(optimizer, 'analyze_recent_gameweeks', return_value=analysis), \
             patch.object(optimizer, 'PREDICTION_WEIGHTS', weights):
            result = optimizer.suggest_weight_adjustments()
        self.assertTrue(result['performance_grade'].startswith('D'))
        self.assertFalse(result['weights_changed'])
        self.assertEqual(result['suggested_weights'], weights)
        self.assertIn('no weight change', result['suggestions'][0]['recommendation'])

    def test_actionable_recommendation_reports_the_actual_delta(self):
        analysis = {'averages': {'mae': 2.14, 'correlation': 0.195}, 'individual_results': []}
        weights = {'fixture_difficulty': 0.16, 'ict_index': 0.10, 'form': 0.60, 'season_avg': 0.14}
        with patch.object(optimizer, 'analyze_recent_gameweeks', return_value=analysis), \
             patch.object(optimizer, 'PREDICTION_WEIGHTS', weights):
            result = optimizer.suggest_weight_adjustments()
        self.assertTrue(result['weights_changed'])
        self.assertGreater(result['suggested_weights']['fixture_difficulty'], weights['fixture_difficulty'])
        self.assertIn('fixture difficulty +0.021', result['suggestions'][0]['recommendation'])


class PredictionRefreshStatusTests(unittest.TestCase):
    def test_status_reports_snapshot_age_and_upcoming_gw(self):
        saved = '2026-12-11T03:34:16.301287+00:00'
        now = server._parse_forecast_time(saved) + 76 * 3600
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(server, '_ensure_refresh_thread'), patch.object(server, '_auto_setup_accounts'), \
             patch.object(server, 'OUTPUT_DIR', Path(directory)), \
             patch.object(server, '_PREDICTIONS_MEMO', {}), \
             patch.object(server, '_last_known_target_gw', 16), \
             patch.object(server.time, 'time', return_value=now):
            path = Path(directory) / 'gw15_predictions.json'
            path.write_text(json.dumps({'gameweek': 15, 'generated_at': saved, 'predictions': []}))
            first = server.app.test_client().get('/api/refresh-status').get_json()
            self.assertEqual(first['seconds_ago'], 76 * 3600)
            self.assertEqual(first['gameweek'], 15)
            self.assertEqual(first['target_gameweek'], 16)
            self.assertTrue(first['stale'])
            # A memoized snapshot remains usable and is reclassified when the target changes.
            with patch.object(server, '_last_known_target_gw', 15), \
                 patch.object(server.time, 'time', return_value=now - 75 * 3600):
                self.assertFalse(server.app.test_client().get('/api/refresh-status').get_json()['stale'])

    def test_upcoming_deadline_controls_the_refresh_interval(self):
        events = {'events': [
            {'id': 15, 'is_current': True, 'is_next': False, 'finished': False,
             'deadline_time': '2026-12-12T13:30:00Z'},
            {'id': 16, 'is_current': False, 'is_next': True, 'finished': False,
             'deadline_time': '2026-12-19T11:00:00Z'},
        ]}
        now = server._parse_forecast_time('2026-12-19T10:00:00Z')
        with patch.object(server, 'fetch_bootstrap', return_value=events), \
             patch.object(server, 'restore_prediction_cache'), \
             patch.object(server, '_last_known_gw', 15), \
             patch.object(server, '_last_known_target_gw', 15), \
             patch.object(server, '_last_known_gw_finished', False), \
             patch.object(server, '_current_refresh_interval', server.NORMAL_REFRESH_INTERVAL), \
             patch.object(server, '_last_refresh', now - 30), \
             patch.object(server, '_prediction_status', {'finished_at': None, 'last_error': None}), \
             patch.object(server.time, 'time', return_value=now), \
             patch.object(server.time, 'sleep', side_effect=SystemExit), \
             patch.object(server, '_refresh_data') as refresh:
            with self.assertRaises(SystemExit):
                server._auto_refresh_loop()
            refresh.assert_called_once_with()
            self.assertEqual(server._last_known_target_gw, 16)
            self.assertEqual(server._current_refresh_interval, 3600)


    def test_failed_generation_keeps_last_success_time(self):
        status = {"running": False, "last_error": None}
        with patch.object(server, "_prediction_status", status), \
             patch.object(server, "_last_refresh", 100), \
             patch("prediction_engine.PredictionEngine", side_effect=RuntimeError("upstream timeout")) as engine:
            with self.assertRaises(RuntimeError):
                server._run_predictions()
            self.assertEqual(server._last_refresh, 100)
        engine.assert_called_once_with(require_fresh_fpl=True)
        self.assertFalse(status["running"])
        self.assertIn("refresh failed", status["last_error"])


if __name__ == '__main__': unittest.main()
