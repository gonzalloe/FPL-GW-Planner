"""
Model Optimizer - Analyze prediction accuracy and suggest weight refinements
"""
import json
import math
import os
import re
from typing import Dict, List, Tuple
from datetime import datetime, timezone
from pathlib import Path
from data_fetcher import fetch_bootstrap, fetch_gameweek_live, get_current_gameweek
from config import PREDICTION_WEIGHTS

OUTPUT_DIR = Path(__file__).resolve().parent / "output"


def _load_latest_predictions():
    try:
        data = json.loads((OUTPUT_DIR / 'latest_predictions.json').read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def load_predictions(gw: int) -> Dict:
    """Load the GW snapshot, including a matching restored latest cache."""
    try:
        with (OUTPUT_DIR / f'gw{gw}_predictions.json').open('r', encoding='utf-8') as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    latest = _load_latest_predictions()
    return latest if latest and latest.get('gameweek') == gw else None


def find_available_prediction_gws() -> List[int]:
    """Find GW snapshots and the restored cloud cache, if present."""
    if not OUTPUT_DIR.is_dir():
        return []
    gws = set()
    for path in OUTPUT_DIR.glob('gw*_predictions.json'):
        match = re.fullmatch(r'gw(\d+)_predictions\.json', path.name)
        if match:
            gws.add(int(match.group(1)))
    latest = _load_latest_predictions()
    if latest and isinstance(latest.get('gameweek'), int):
        gws.add(latest['gameweek'])
    return sorted(gws)


def _forecast_exclusion(predictions, event):
    """Reject reconstructed forecasts and timestamps that cannot establish provenance."""
    if not predictions or not predictions.get('predictions'):
        return 'Prediction file is missing, unreadable or empty.'
    if predictions.get('gameweek') != event['id']:
        return 'Prediction file gameweek does not match the event.'
    try:
        generated = datetime.fromisoformat(predictions['generated_at'].replace('Z', '+00:00'))
        deadline = datetime.fromisoformat(event['deadline_time'].replace('Z', '+00:00'))
        # Older releases wrote UTC host timestamps without the offset.
        generated = generated.replace(tzinfo=timezone.utc) if generated.tzinfo is None else generated
        deadline = deadline.replace(tzinfo=timezone.utc) if deadline.tzinfo is None else deadline
    except (KeyError, TypeError, ValueError, AttributeError):
        return 'Forecast creation time or deadline is unavailable; pre-deadline provenance cannot be verified.'
    if generated >= deadline:
        return 'Forecast was generated after the deadline; excluded to prevent hindsight bias.'
    return None


def _forecast_archive_prefix(bootstrap):
    events = sorted(bootstrap.get('events') or [], key=lambda row: row['id'])
    if not events or not events[0].get('deadline_time'):
        return None
    return 'model_forecasts:' + events[0]['deadline_time'][:10]


def archive_prediction_forecast(predictions, bootstrap):
    """Persist a compact pre-deadline snapshot through the existing settings store."""
    from app_storage import get_setting, set_setting
    gw = predictions.get('gameweek')
    event = next((e for e in bootstrap.get('events', []) if e['id'] == gw), None)
    prefix = _forecast_archive_prefix(bootstrap)
    if not event or not prefix or _forecast_exclusion(predictions, event):
        return False
    compact = {
        'gameweek': gw, 'generated_at': predictions['generated_at'],
        'predictions': [{key: player.get(key) for key in ('player_id', 'position_id', 'predicted_points')}
                        for player in predictions['predictions']],
        'weights': dict(PREDICTION_WEIGHTS),
    }
    if not set_setting(f'{prefix}:gw{gw}', compact):
        return False
    index = get_setting(prefix + ':index', []) or []
    return set_setting(prefix + ':index', sorted(set(index) | {gw}))


def find_analyzable_gw() -> int:
    """Find the latest completed GW with a saved pre-deadline forecast."""
    bootstrap = fetch_bootstrap()
    available = set(find_available_prediction_gws())
    for event in sorted(bootstrap.get('events', []), key=lambda row: row['id'], reverse=True):
        if event.get('finished') and event['id'] in available:
            if not _forecast_exclusion(load_predictions(event['id']), event):
                return event['id']
    return None


def calculate_accuracy_metrics(gw: int, predictions=None) -> Dict:
    """Calculate MAE, RMSE and correlation for a specific GW.

    Pulls the actual per-player points for *that* GW from the FPL live
    endpoint (/api/event/{gw}/live/), not from bootstrap.event_points
    which only reflects the single most-recently finished GW. This lets
    us score historical GWs and do true rolling evaluation.
    """
    predictions = predictions if predictions is not None else load_predictions(gw)
    if not predictions:
        return {"error": f"No predictions found for GW{gw}"}

    pred_list = predictions.get('predictions', [])
    if not pred_list:
        return {"error": f"No predictions data in file for GW{gw}"}

    # 1) Pull the historical actuals for this GW.
    try:
        live = fetch_gameweek_live(gw) or {}
    except Exception as e:
        return {"error": f"Failed to fetch live data for GW{gw}: {e}"}

    elements = live.get('elements') or []
    # id -> total_points; minutes used to filter zero-padded entries
    live_map = {}
    for el in elements:
        pid = el.get('id')
        stats = el.get('stats') or {}
        if pid is not None:
            live_map[pid] = {
                'total_points': stats.get('total_points', 0) or 0,
                'minutes': stats.get('minutes', 0) or 0,
            }

    if not live_map:
        return {"error": f"Live endpoint returned no elements for GW{gw}"}

    errors, abs_errors, squared_errors = [], [], []
    actual_points, predicted_points = [], []

    for pred in pred_list:
        player_id = pred.get('player_id')
        xpts = pred.get('predicted_points', 0) or 0
        if player_id is None or player_id not in live_map:
            continue
        live_row = live_map[player_id]
        actual = live_row['total_points']
        played = live_row['minutes'] > 0
        # Only count players who actually played OR were strongly predicted.
        # Same policy as before, just sourced from live_map.
        if not (played or xpts > 2):
            continue
        error = actual - xpts
        errors.append(error)
        abs_errors.append(abs(error))
        squared_errors.append(error ** 2)
        actual_points.append(actual)
        predicted_points.append(xpts)

    if not errors:
        return {"error": f"No matchable players for GW{gw}"}

    import math as _math
    mae = sum(abs_errors) / len(abs_errors)
    rmse = _math.sqrt(sum(squared_errors) / len(squared_errors))

    n = len(actual_points)
    sum_xy = sum(a * p for a, p in zip(actual_points, predicted_points))
    sum_x, sum_y = sum(actual_points), sum(predicted_points)
    sum_x2 = sum(a * a for a in actual_points)
    sum_y2 = sum(p * p for p in predicted_points)
    correlation = 0.0
    denom = _math.sqrt((n * sum_x2 - sum_x ** 2) * (n * sum_y2 - sum_y ** 2))
    if denom:
        correlation = (n * sum_xy - sum_x * sum_y) / denom

    over_predictions = [e for e in errors if e < 0]
    under_predictions = [e for e in errors if e > 0]

    return {
        "gw": gw,
        "total_analyzed": len(errors),
        "mae": round(mae, 2),
        "rmse": round(rmse, 2),
        "correlation": round(correlation, 3),
        "avg_error": round(sum(errors) / len(errors), 2),
        "over_predictions": {
            "count": len(over_predictions),
            "avg": round(sum(over_predictions) / len(over_predictions), 2) if over_predictions else 0
        },
        "under_predictions": {
            "count": len(under_predictions),
            "avg": round(sum(under_predictions) / len(under_predictions), 2) if under_predictions else 0
        }
    }


def analyze_position_accuracy(gw: int) -> Dict:
    """Analyze accuracy by position."""
    predictions = load_predictions(gw)
    if not predictions:
        return {"error": f"No predictions found for GW{gw}"}
    
    live = fetch_gameweek_live(gw) or {}
    player_map = {p['id']: p.get('stats') or {} for p in live.get('elements', []) if p.get('id') is not None}

    position_stats = {1: [], 2: [], 3: [], 4: []}  # GKP, DEF, MID, FWD
    
    pred_list = predictions.get('predictions', [])
    if not pred_list:
        return {"error": f"No predictions data in file"}
    
    for pred in pred_list:
        player_id = pred.get('player_id')  # Key is 'player_id'
        xpts = pred.get('predicted_points', 0)
        pos = pred.get('position_id')  # Position is numeric ID
        
        if player_id and player_id in player_map and pos in position_stats:
            player_data = player_map[player_id]
            actual = player_data.get('total_points', 0) or 0
            
            if (player_data.get('minutes', 0) or 0) > 0 or xpts > 2:
                error = abs(actual - xpts)
                position_stats[pos].append(error)
    
    pos_names = {1: "GKP", 2: "DEF", 3: "MID", 4: "FWD"}
    result = {}
    
    for pos, errors in position_stats.items():
        if errors:
            result[pos_names[pos]] = {
                "mae": round(sum(errors) / len(errors), 2),
                "count": len(errors)
            }
    
    return result


def analyze_recent_gameweeks(num_gws: int = 3) -> Dict:
    """Analyze accuracy for the most recent N completed GWs with predictions.

    Iterates backwards from the last-completed GW, computing per-GW metrics
    and a linear-decay weighted average (most recent GW has the largest
    weight). Gracefully handles missing prediction files or GWs where the
    live endpoint returns nothing.
    """
    try:
        num_gws = max(1, int(num_gws))
    except (TypeError, ValueError):
        num_gws = 3

    bootstrap = fetch_bootstrap()
    events = bootstrap.get('events') or []
    current_gw = next((e['id'] for e in events if e.get('is_current')), None)
    from app_storage import get_setting
    prefix = _forecast_archive_prefix(bootstrap)
    archived = get_setting(prefix + ':index', []) if prefix else []
    available = sorted(set(find_available_prediction_gws()) | {gw for gw in (archived or []) if isinstance(gw, int)})
    completed = sorted((event for event in events if event.get('finished')),
                       key=lambda event: event['id'], reverse=True)
    skipped = []
    results = []
    attempted = 0
    for event in completed:
        gw = event['id']
        if gw not in available:
            continue
        if attempted >= num_gws:
            break
        forecast = load_predictions(gw)
        reason = _forecast_exclusion(forecast, event)
        if reason and gw in (archived or []) and prefix:
            forecast = get_setting(f'{prefix}:gw{gw}')
            reason = _forecast_exclusion(forecast, event)
        if reason:
            skipped.append({'gw': gw, 'reason': reason})
            continue
        attempted += 1
        metrics = calculate_accuracy_metrics(gw, predictions=forecast)
        if 'error' in metrics:
            skipped.append({'gw': gw, 'reason': metrics['error']})
            continue
        results.append(metrics)
        if len(results) >= num_gws:
            break

    if not results:
        # Missing history is an expected initial state, not a server failure.
        pending = []
        for event in events:
            gw = event['id']
            if event.get('finished') or gw not in available:
                continue
            forecast = load_predictions(gw)
            reason = _forecast_exclusion(forecast, event)
            if reason and gw in (archived or []) and prefix:
                reason = _forecast_exclusion(get_setting(f'{prefix}:gw{gw}'), event)
            if reason:
                skipped.append({'gw': gw, 'reason': reason})
            else:
                pending.append(gw)
        pending.sort()
        if attempted:
            return {
                'error': 'Saved forecasts were found, but their actual results could not be scored.',
                'suggestion': 'Try again shortly. Check the skipped-gameweek details if the problem persists.',
                'skipped_gameweeks': skipped,
                'available_prediction_gws': available,
                'current_gw': current_gw,
            }
        if pending:
            message = ('Forecast data is saved for ' + ', '.join(f'GW{gw}' for gw in pending)
                       + '. Performance analysis becomes available after a gameweek with an eligible saved forecast finishes.')
        else:
            message = ('No pre-deadline forecast is available for a completed gameweek. '
                       'Refresh Data before the next gameweek deadline to save a forecast, then analyse it after that gameweek finishes.')
        return {
            'status': 'waiting_for_data',
            'message': message,
            'error': 'No eligible completed-gameweek forecasts are available for analysis.',
            'suggestion': 'Existing pre-deadline forecast backups can be used. Forecasts that were never saved cannot be recovered from results.',
            'pending_gameweeks': pending,
            'available_prediction_gws': available,
            'skipped_gameweeks': skipped,
            'current_gw': current_gw,
        }

    # Linear-decay weights: oldest=1 ... newest=len(results)
    # results is currently newest-first, so reverse for weighting
    ordered_oldest_first = list(reversed(results))
    weights = list(range(1, len(ordered_oldest_first) + 1))
    total_w = sum(weights)

    def _wavg(key):
        return sum((r.get(key) or 0) * w for r, w in zip(ordered_oldest_first, weights)) / total_w

    averages = {
        'mae': round(_wavg('mae'), 2),
        'rmse': round(_wavg('rmse'), 2),
        'correlation': round(_wavg('correlation'), 3),
    }

    return {
        'gameweeks_analyzed': [r['gw'] for r in results],
        'individual_results': results,
        'averages': averages,
        'current_gw': current_gw,
        'available_prediction_gws': available,
        'weighting': 'linear_decay (most recent GW weighted highest)',
        'skipped_gameweeks': skipped,
        'note': (
            f"Rolling analysis over {len(results)} GW(s): "
            f"{[r['gw'] for r in results]}. Averages are linear-decay weighted."
        ),
    }


def suggest_weight_adjustments() -> Dict:
    """Suggest weight adjustments based on recent accuracy analysis."""
    analysis = analyze_recent_gameweeks(3)
    
    if "error" in analysis:
        return analysis
    
    suggestions = []
    current_weights = PREDICTION_WEIGHTS.copy()
    candidate = current_weights.copy()
    avg_mae = analysis["averages"]["mae"]
    avg_correlation = analysis["averages"]["correlation"]

    if avg_mae > 3.5:
        candidate["form"] = max(candidate["form"], min(0.25, candidate["form"] + 0.03))
        candidate["season_avg"] = min(candidate["season_avg"], max(0.05, candidate["season_avg"] - 0.02))
    if avg_correlation < 0.5:
        candidate["fixture_difficulty"] = max(candidate["fixture_difficulty"], min(0.20, candidate["fixture_difficulty"] + 0.03))
        candidate["ict_index"] = max(candidate["ict_index"], min(0.12, candidate["ict_index"] + 0.02))

    adjusted_weights = current_weights
    if candidate != current_weights:
        total = sum(candidate.values())
        normalized = {key: round(value / total, 3) for key, value in candidate.items()}
        intended_changes = any(
            (candidate[key] - current_weights[key]) * (normalized[key] - round(current_weights[key], 3)) > 0
            for key in candidate
        )
        if intended_changes:
            adjusted_weights = normalized

    def adjustment_summary(keys):
        changes = [
            f"{key.replace('_', ' ')} {adjusted_weights[key] - round(current_weights[key], 3):+.3f}"
            for key in keys
            if round(adjusted_weights[key], 3) != round(current_weights[key], 3)
        ]
        return ("Heuristic weight changes — " + ", ".join(changes)) if changes else (
            "This rule produced no weight change at the current limits and precision."
        )

    if avg_mae > 3.5:
        suggestions.append({
            "issue": "Mean absolute error is above 3.5 points",
            "recommendation": adjustment_summary(("form", "season_avg")),
        })
    if avg_correlation < 0.5:
        suggestions.append({
            "issue": "Prediction-to-result correlation is below 0.5",
            "recommendation": adjustment_summary(("fixture_difficulty", "ict_index")),
        })

    # Analyze error bias
    for result in analysis['individual_results']:
        if result['avg_error'] < -1.5:
            suggestions.append({
                "issue": f"GW{result['gw']}: Systematic over-prediction (avg error: {result['avg_error']})",
                "recommendation": "Model is too bullish - consider dampening bonus and CS probabilities"
            })
        elif result['avg_error'] > 1.5:
            suggestions.append({
                "issue": f"GW{result['gw']}: Systematic under-prediction (avg error: {result['avg_error']})",
                "recommendation": "Model is too conservative - consider increasing goal/assist expectations"
            })
    
    return {
        "analysis": analysis,
        "averages": analysis.get("averages", {}),
        "gameweeks_analyzed": analysis.get("gameweeks_analyzed", []),
        "current_weights": current_weights,
        "suggested_weights": adjusted_weights,
        "weights_changed": adjusted_weights != current_weights,
        "suggestions": suggestions,
        "performance_grade": _grade_performance(avg_mae, avg_correlation)
    }


def _grade_performance(mae: float, correlation: float) -> str:
    """Grade model performance."""
    if mae < 2.5 and correlation > 0.6:
        return "A (Excellent)"
    elif mae < 3.0 and correlation > 0.5:
        return "B (Good)"
    elif mae < 3.5 and correlation > 0.4:
        return "C (Fair)"
    else:
        return "D (Needs Improvement)"


# _PERSIST_PATCH_APPLIED_
def apply_weight_adjustments(new_weights: Dict) -> bool:
    """Persist new weights to Supabase (app_settings table) AND apply them to
    the in-memory config so predictions immediately use them. Survives restart.

    We deliberately do NOT rewrite config.py anymore — that was wiped on every
    redeploy and was unsafe under concurrent admin edits.
    """
    try:
        import config as _config
        from app_storage import set_setting

        # 1) Sanitise: keep only keys the engine actually uses; coerce to float.
        valid_keys = set(_config.PREDICTION_WEIGHTS.keys())
        cleaned = {}
        for k, v in (new_weights or {}).items():
            if k in valid_keys:
                try:
                    cleaned[k] = float(v)
                except (TypeError, ValueError):
                    continue
        if not cleaned:
            print("[OPT] No valid weight keys in payload; nothing to apply.")
            return False

        # Merge so any missing key keeps its current value
        merged = dict(_config.PREDICTION_WEIGHTS)
        merged.update(cleaned)

        # 2) Persist first — if DB write fails we must NOT silently drift.
        ok = set_setting("prediction_weights", merged)
        if not ok:
            print("[OPT] set_setting returned False; aborting in-memory update.")
            return False

        # 3) Mutate the live dict IN PLACE so all existing imports
        #    (prediction_engine did `from config import PREDICTION_WEIGHTS`)
        #    see the new values without needing importlib.reload.
        _config.PREDICTION_WEIGHTS.clear()
        _config.PREDICTION_WEIGHTS.update(merged)

        # Keep prediction_engine module-level binding in sync too
        try:
            import prediction_engine as _pe
            _pe.PREDICTION_WEIGHTS = _config.PREDICTION_WEIGHTS
        except Exception:
            pass

        print(f"[OPT] Saved {len(merged)} weights to Supabase and hot-swapped in memory.")
        return True
    except Exception as e:
        print(f"[OPT] apply_weight_adjustments failed: {e}")
        return False


def load_saved_weights() -> bool:
    """Call once at app startup. Loads admin-tuned weights from Supabase
    (if present) and overlays them on config.PREDICTION_WEIGHTS in memory.
    Returns True if any saved weights were applied."""
    try:
        import config as _config
        from app_storage import get_setting
        saved = get_setting("prediction_weights", None)
        if not isinstance(saved, dict) or not saved:
            return False
        valid_keys = set(_config.PREDICTION_WEIGHTS.keys())
        applied = {k: float(v) for k, v in saved.items()
                   if k in valid_keys and isinstance(v, (int, float))}
        if not applied:
            return False
        _config.PREDICTION_WEIGHTS.update(applied)
        try:
            import prediction_engine as _pe
            _pe.PREDICTION_WEIGHTS = _config.PREDICTION_WEIGHTS
        except Exception:
            pass
        print(f"[OPT] Restored {len(applied)} admin-tuned weights from storage.")
        return True
    except Exception as e:
        print(f"[OPT] load_saved_weights failed: {e}")
        return False


def reset_weights_to_defaults() -> bool:
    """Admin action: wipe the saved override so the app reverts to config.py defaults
    on next restart. Does NOT mutate RAM — restart clears it."""
    try:
        from app_storage import delete_setting
        delete_setting("prediction_weights")
        return True
    except Exception as e:
        print(f"[OPT] reset_weights_to_defaults failed: {e}")
        return False


if __name__ == '__main__':
    import sys
    
    if len(sys.argv) > 1 and sys.argv[1] == 'analyze':
        result = suggest_weight_adjustments()
        print(json.dumps(result, indent=2))
    elif len(sys.argv) > 1 and sys.argv[1] == 'gw':
        gw = int(sys.argv[2]) if len(sys.argv) > 2 else get_current_gameweek()
        metrics = calculate_accuracy_metrics(gw)
        pos_acc = analyze_position_accuracy(gw)
        print(f"\nGW{gw} Accuracy Metrics:")
        print(json.dumps(metrics, indent=2))
        print(f"\nPosition Accuracy:")
        print(json.dumps(pos_acc, indent=2))
    else:
        print("Usage:")
        print("  python model_optimizer.py analyze    # Full analysis with suggestions")
        print("  python model_optimizer.py gw [num]   # Analyze specific GW")
