"""
FPL Predictor - Season-Wide Chip Planner
Scans all remaining GWs to find the best gameweek for each chip.

Preseason behavior:
- FPL account/team info may exist before GW1.
- Current squad picks are not available before the first deadline.
- Chip scores are therefore NOT calculated preseason.
- Scores are returned as None rather than misleading 0/5 values.
"""
import math
from collections import Counter, defaultdict
from functools import lru_cache
from types import SimpleNamespace
from config import MAX_PER_TEAM, POSITION_LIMITS, SQUAD_SIZE, STARTING_XI
from data_fetcher import (
    get_dgw_teams,
    get_bgw_teams,
    get_fixtures_for_gameweek,
    get_player_fixtures,
)


class ProjectionDataUnavailable(ValueError):
    pass


class SeasonChipPlanner:
    """
    Analyzes ALL remaining GWs to find the optimal deployment for each chip.

    Considers:
    - DGWs
    - BGWs
    - fixture swings
    - current squad composition
    - bench quality
    - captain candidates

    Preseason:
    - Returns score=None until GW1 squad data exists.
    """

    def __init__(
        self,
        engine=None,
        *,
        bootstrap=None,
        fixtures=None,
        teams=None,
        players=None,
        next_gw=None,
        baseline_predictions=None,
    ):
        if engine is not None:
            self.engine = engine
            self.bootstrap = engine.bootstrap
            self.fixtures = engine.fixtures
            self.teams = engine.teams
            self.next_gw = engine.next_gw

            self._baseline_predictions = getattr(
                engine,
                "_baseline_predictions",
                []
            )
            self._target_prediction_cache = {}
        else:
            if (
                bootstrap is None
                or fixtures is None
                or teams is None
                or players is None
                or next_gw is None
            ):
                raise ValueError(
                    "Lightweight SeasonChipPlanner requires "
                    "bootstrap, fixtures, teams, players and next_gw."
                )

            # Small compatibility object.
            # This is NOT a PredictionEngine.
            self.engine = SimpleNamespace(
                bootstrap=bootstrap,
                fixtures=fixtures,
                teams=teams,
                players=players,
                next_gw=next_gw,
                _baseline_predictions=(
                    baseline_predictions or []
                ),
            )

            self.bootstrap = bootstrap
            self.fixtures = fixtures
            self.teams = teams
            self.next_gw = next_gw

            self._baseline_predictions = (
                baseline_predictions or []
            )
            self._target_prediction_cache = {}


    def _position_fdr_modifier(self, position_id, fdr, is_home):
        """
        Convert FPL fixture difficulty into an xPts multiplier.
        FDR:
            1 = easiest
            2 = easy
            3 = neutral
            4 = difficult
            5 = hardest
        The baseline prediction is treated as a neutral-fixture
        per-fixture expectation.
        """

        try:
            position_id = int(position_id)
        except (TypeError, ValueError):
            position_id = 3

        try:
            fdr = int(fdr)
        except (TypeError, ValueError):
            fdr = 3

        fdr = max(1, min(5, fdr))

        # Base FDR multipliers.
        base = {
            1: 1.12,   # FDR 1
            2: 1.06,   # FDR 2
            3: 1.00,   # FDR 3
            4: 0.93,   # FDR 4
            5: 0.86,   # FDR 5
        }

        modifier = base[fdr]

        # Small home advantage.
        if is_home:
            modifier *= 1.03
        else:
            modifier *= 0.98

        # Goalkeepers/defenders are slightly more sensitive
        # to fixture difficulty because clean-sheet probability
        # is heavily fixture dependent.
        if position_id in (1, 2):
            defensive_adjustment = {
                1: 1.04,
                2: 1.02,
                3: 1.00,
                4: 0.96,
                5: 0.92,
            }
            modifier *= defensive_adjustment[fdr]

        # For midfielders/forwards, attacking output is affected
        # by fixture difficulty, but less aggressively.
        elif position_id in (3, 4):
            attacking_adjustment = {
                1: 1.03,
                2: 1.015,
                3: 1.00,
                4: 0.985,
                5: 0.97,
            }
            modifier *= attacking_adjustment[fdr]

        return modifier


    # ------------------------------------------------------------------
    # Fixture helper
    # ------------------------------------------------------------------

    def _neutral_baseline(self, base):
        neutral = base.get("neutral_xpts")
        if isinstance(neutral, (int, float)) and math.isfinite(neutral) and neutral >= 0:
            return float(neutral)
        if "neutral_xpts" in base:
            raise ProjectionDataUnavailable("Prediction baseline is invalid. Please refresh the prediction cache.")
        if (base.get("availability") or {}).get("status") == "unavailable":
            return 0.0
        # Compatibility with existing non-blank caches: undo each baseline
        # fixture modifier before averaging. Never repeat a DGW total per match.
        fixtures = base.get("fixtures") or []
        count = base.get("num_fixtures", len(fixtures) or 1)
        if count == 0 or (base.get("availability") or {}).get("status") == "blank_gw":
            raise ProjectionDataUnavailable("Blank-GW projections need refreshed predictions. Please refresh the prediction cache.")
        total = float(base.get("raw_xpts", base.get("predicted_points", 0)) or 0)
        if not math.isfinite(total) or total < 0:
            raise ProjectionDataUnavailable("Prediction baseline is invalid. Please refresh the prediction cache.")
        if not fixtures:
            return total / max(count, 1)
        normalized = []
        for fixture in fixtures:
            value = fixture.get("xp_adjusted", fixture.get("xp_single", total / max(count, 1)))
            modifier = self._position_fdr_modifier(base.get("position_id", 3),
                                                   fixture.get("fdr", 3), fixture.get("is_home", False))
            normalized.append(float(value) / modifier)
        return sum(normalized) / len(normalized)

    def _get_target_predictions(self, gw, candidate_ids=None):
        """
        Get target-GW player projections.

        Targeted mode:
            Used by Triple Captain analysis.
            Returns only the requested player IDs.

        Full mode:
            Returns projections for the complete player pool.

        Full PredictionEngine mode:
            Uses engine.predict_player(pid, gw).

        Lightweight mode:
            Uses cached baseline predictions and projects them onto
            the target GW using that GW's fixtures/FDR.

        IMPORTANT:
            If targeted engine prediction returns no usable players,
            targeted mode falls back to lightweight baseline projection.
            This prevents:
                [CHIP] Targeted TC predictions GWx: 0 players
        """

        # ================================================================
        # 1. NORMALISE INPUT
        # ================================================================

        try:
            gw = int(gw)
        except (TypeError, ValueError):
            return []

        if candidate_ids:
            candidate_ids = list(
                dict.fromkeys(
                    int(pid)
                    for pid in candidate_ids
                    if pid is not None
                )
            )
        else:
            candidate_ids = None

        # ================================================================
        # 2. CACHE
        # ================================================================

        cache = getattr(
            self,
            "_target_prediction_cache",
            {},
        )

        if candidate_ids is not None:
            cache_key = (
                "targeted",
                gw,
                tuple(sorted(candidate_ids)),
            )
        else:
            cache_key = (
                "full",
                gw,
            )

        if cache_key in cache:
            return cache[cache_key]

        # ================================================================
        # 3. TARGETED ENGINE MODE
        #
        # Try the full prediction engine first.
        #
        # IMPORTANT:
        # If it returns zero usable predictions, DO NOT return [].
        # Fall through to lightweight mode.
        # ================================================================

        if candidate_ids:

            results = []

            if hasattr(self.engine, "predict_player"):

                for pid in candidate_ids:

                    try:
                        pred = self.engine.predict_player(
                            pid,
                            gw,
                        )

                        if pred and not pred.get("error"):

                            if pred.get("player_id") is None:
                                pred["player_id"] = pid

                            results.append(pred)

                    except Exception as exc:

                        print(
                            f"[CHIP] Target prediction failed "
                            f"GW{gw} player={pid}: {exc}"
                        )

            # Only return here if the targeted engine actually
            # produced usable predictions.

            if results:

                cache[cache_key] = results
                self._target_prediction_cache = cache

                print(
                    f"[CHIP] Targeted TC predictions GW{gw}: "
                    f"{len(results)} players"
                )

                return results

            print(
                f"[CHIP] Targeted engine returned no usable "
                f"predictions GW{gw}; falling back to lightweight mode."
            )

        # ================================================================
        # 4. BASELINE PREDICTIONS
        # ================================================================

        baseline = getattr(
            self,
            "_baseline_predictions",
            [],
        )

        if not baseline:

            print(
                f"[CHIP] No baseline predictions available for GW{gw}"
            )

            cache[cache_key] = []
            self._target_prediction_cache = cache

            return []

        # ================================================================
        # 5. FILTER BASELINE FOR TARGETED MODE
        # ================================================================

        if candidate_ids:

            candidate_set = set(candidate_ids)

            baseline_to_project = [
                base
                for base in baseline
                if base.get("player_id") in candidate_set
            ]

        else:

            baseline_to_project = baseline

        # ================================================================
        # 6. LIGHTWEIGHT PROJECTION
        # ================================================================

        results = []

        for base in baseline_to_project:

            try:

                pid = base.get("player_id")

                if pid is None:
                    continue

                player = self.engine.players.get(
                    pid,
                    {},
                )

                if not player:
                    continue

                team_id = player.get("team")

                if not team_id:
                    continue

                fixtures = get_player_fixtures(
                    team_id,
                    gw,
                    self.fixtures,
                )

                # ========================================================
                # BGW
                # ========================================================

                if not fixtures:

                    projected = dict(base)

                    projected["player_id"] = pid
                    projected["predicted_points"] = 0.0
                    projected["raw_xpts"] = 0.0
                    projected["num_fixtures"] = 0
                    projected["is_dgw"] = False
                    projected["fixtures"] = []
                    projected["availability"] = {"status": "blank_gw"}
                    projected["starter_quality"] = {"tier": "unavailable", "p_start": 0.0}

                    results.append(projected)

                    continue

                # ========================================================
                # BASELINE XPTS
                # ========================================================

                base_xpts = self._neutral_baseline(base)

                # ========================================================
                # POSITION
                # ========================================================

                position_id = int(
                    base.get(
                        "position_id",
                        player.get(
                            "position_id",
                            player.get(
                                "element_type",
                                3,
                            ),
                        ),
                    )
                    or 3
                )

                # ========================================================
                # PROJECT EACH FIXTURE
                # ========================================================

                fixture_values = []

                for fixture in fixtures:

                    fdr = int(
                        fixture.get(
                            "fdr",
                            3,
                        )
                        or 3
                    )

                    is_home = bool(
                        fixture.get(
                            "is_home",
                            False,
                        )
                    )

                    try:

                        modifier = self._position_fdr_modifier(
                            position_id,
                            fdr,
                            is_home,
                        )

                    except Exception as exc:

                        print(
                            f"[CHIP] FDR modifier failed "
                            f"GW{gw} player={pid} "
                            f"fdr={fdr}: {exc}"
                        )

                        modifier = 1.0

                    fixture_xpts = (
                        base_xpts * modifier
                    )

                    fixture_xpts = max(
                        fixture_xpts,
                        0.0,
                    )

                    fixture_values.append(
                        {
                            "fixture": fixture,
                            "xpts": fixture_xpts,
                        }
                    )

                # ========================================================
                # TOTAL TARGET-GW XPTS
                # ========================================================

                projected_xpts = sum(
                    item["xpts"]
                    for item in fixture_values
                )

                projected = dict(base)

                projected["player_id"] = pid
                projected["position_id"] = position_id

                projected["predicted_points"] = round(
                    projected_xpts,
                    3,
                )

                projected["raw_xpts"] = round(
                    projected_xpts,
                    3,
                )

                projected["num_fixtures"] = len(
                    fixtures
                )

                projected["is_dgw"] = (
                    len(fixtures) >= 2
                )

                projected["fixtures"] = fixtures
                if (base.get("availability") or {}).get("status") == "blank_gw":
                    projected["starter_quality"] = dict(base.get("neutral_starter_quality") or {})
                    projected["availability"] = dict(base.get("neutral_availability") or {})
                projected["projection_source"] = ("neutral_fixture" if "neutral_xpts" in base else "legacy_normalized")

                results.append(projected)

            except ProjectionDataUnavailable:
                raise
            except Exception as exc:

                print(
                    f"[CHIP] Lightweight projection failed "
                    f"GW{gw} player={base.get('player_id')}: "
                    f"{exc}"
                )

        # ================================================================
        # 7. CACHE
        # ================================================================

        cache[cache_key] = results

        self._target_prediction_cache = cache

        if candidate_ids:

            print(
                f"[CHIP] Targeted TC predictions GW{gw}: "
                f"{len(results)} players"
            )

        else:

            print(
                f"[CHIP] Lightweight target projections GW{gw}: "
                f"{len(results)} players"
            )

        return results

    # ------------------------------------------------------------------
    # Main analysis
    # ------------------------------------------------------------------

    def analyze_season(
        self,
        chips_available=None,
        current_squad_ids=None,
        bank=0.0,
        selling_prices=None,
        free_hit_used_gws=(),
    ):
        """
        Scan all remaining GWs and score each chip.
        Preseason:
            If this is GW1 and no current squad exists, chip scores are
            unavailable and returned as None.
        Normal season:
            Scores are calculated normally.
        """

        if chips_available is None:
            chips_available = ["BB", "TC", "FH", "WC"]
        if self.next_gw <= 19:
            half_start = 1
            half_end = 19
            season_half = 1
        else:
            half_start = 20
            half_end = 38
            season_half = 2

        max_gw = half_end

        remaining_gws = list(
            range(
                max(self.next_gw, half_start),
                half_end + 1,
            )
        )

        print(
            f"[CHIP] Season half={season_half} "
            f"GW{half_start}-{half_end}"
        )
        preseason = (
            self.next_gw == 1
            and not current_squad_ids
        )
        print(
            f"[CHIP] Analyze season: GW{self.next_gw}-{max_gw} | "
            f"squad={len(current_squad_ids) if current_squad_ids else 0} | "
            f"preseason={preseason}"
        )

        # ------------------------------------------------------------
        # PRESEASON
        # ------------------------------------------------------------
 
        if preseason:
            chip_scores = {
                chip: [
                    {
                        "gameweek": gw,
                        "score": None,
                        "reason": (
                            "Preseason — current squad "
                            "data unavailable"
                        ),
                        "is_dgw": False,
                        "is_bgw": False,
                        "dgw_teams": 0,
                        "fixtures": 0,
                        "score_available": False,
                        "reason_code": "PRESEASON",
                    }
                    for gw in remaining_gws
                ]
                for chip in chips_available
            }

            return {
                "from_gw": self.next_gw,
                "to_gw": max_gw,
                "remaining_gws": len(remaining_gws),
                "gw_metadata": {},
                "chip_analysis": {
                    chip: {
                        "best_gw": None,
                        "best_score": None,
                        "best_reason": (
                            "Preseason — waiting for "
                            "GW1 squad data"
                        ),
                        "top_3": [],
                        "all_scores": chip_scores[chip],
                        "score_available": False,
                        "reason_code": "PRESEASON",
                    }
                    for chip in chips_available
                },

                "recommended_sequence": [],
                "chips_available": chips_available,
                "preseason": True,
                "squad_data_available": False,
                "score_status": "unavailable",
                "score_status_reason": (
                    "Chip scores will be calculated "
                    "once GW1 squad data is available."
                ),
            }

        # ------------------------------------------------------------
        # Build GW metadata
        # ------------------------------------------------------------
        gw_meta = {}
        for gw in remaining_gws:
            fixes = get_fixtures_for_gameweek(gw, self.fixtures)
            dgw = get_dgw_teams(gw, self.fixtures)
            bgw = get_bgw_teams(gw, self.fixtures, self.bootstrap)
            gw_meta[gw] = {
                "gameweek": gw,
                "total_fixtures": len(fixes),
                "is_dgw": len(dgw) > 0,
                "dgw_team_count": len(dgw),
                "dgw_teams": {
                    tid: self.teams.get(
                        tid,
                        {}
                    ).get(
                        "short_name",
                        "?"
                    )
                    for tid in dgw
                },
                "is_bgw": len(bgw) > 0,
                "bgw_team_count": len(bgw),
                "bgw_teams": {
                    tid: self.teams.get(
                        tid,
                        {}
                    ).get(
                        "short_name",
                        "?"
                    )
                    for tid in bgw
                },
            }

        # ------------------------------------------------------------
        # Score every chip for every GW
        # ------------------------------------------------------------

        chip_scores = {
            chip: []
            for chip in chips_available
        }

        if self._baseline_predictions and not hasattr(self.engine, "predict_player"):
            self._target_prediction_cache[("full", self.next_gw)] = self._baseline_predictions

        for gw in remaining_gws if chips_available else []:
            meta = gw_meta[gw]
            predictions = self._get_target_predictions(gw) if current_squad_ids else []

            for chip in chips_available:
                score_data = self._score_chip_for_gw(
                    chip, gw, meta, predictions, current_squad_ids, bank,
                    selling_prices, free_hit_used_gws,
                )
                chip_scores[chip].append(score_data)

        # ------------------------------------------------------------
        # Find best GW for each chip
        # ------------------------------------------------------------

        best_gws = {}

        for chip in chips_available:
            scores = chip_scores[chip]

            if not scores:
                continue

            # Only numerical scores participate.
            valid_scores = [
                x
                for x in scores
                if x.get("score") is not None
            ]

            if not valid_scores:
                best_gws[chip] = {
                    "best_gw": None,
                    "best_score": None,
                    "best_reason": (
                        "Chip score unavailable"
                    ),
                    "top_3": [],
                    "all_scores": scores,
                    "score_available": False,
                }
                continue

            best = max(
                valid_scores,
                key=self._chip_rank
            )

            top_3 = sorted(
                valid_scores,
                key=self._chip_rank,
                reverse=True
            )[:3]

            best_gws[chip] = {
                "best_gw": best["gameweek"],
                "best_score": best["score"],
                "best_reason": best["reason"],
                "top_3": top_3,
                "all_scores": scores,
                "score_available": True,
            }

        # ------------------------------------------------------------
        # Build recommended chip sequence
        # ------------------------------------------------------------

        sequence = self._build_chip_sequence(
            best_gws,
            chips_available,
            gw_meta,
        )

        any_scores = any(info["score_available"] for info in best_gws.values())
        return {
            "from_gw": self.next_gw,
            "to_gw": max_gw,
            "remaining_gws": len(remaining_gws),
            "gw_metadata": gw_meta,
            "chip_analysis": best_gws,
            "recommended_sequence": sequence,
            "chips_available": chips_available,
            "preseason": False,
            "squad_data_available": bool(
                current_squad_ids
            ),
            "score_status": "available" if any_scores else "unavailable",
            "score_status_reason": (
                None if any_scores or not chips_available
                else "No chip scores are available. Import a team to analyze your squad."
                if not current_squad_ids
                else "The analysis could not score any gameweeks from the available data."
            ),
        }


    # ------------------------------------------------------------------
    # Individual chip scoring
    # ------------------------------------------------------------------

    def _score_chip_for_gw(
        self,
        chip,
        gw,
        meta,
        predictions,
        current_squad_ids,
        bank,
        selling_prices=None,
        free_hit_used_gws=(),
    ):
        """Score one chip for one GW."""

        score = 0
        reason = ""
        details = {}

        if gw == 1 and chip in ("FH", "WC"):
            score, reason, details = self._unavailable("Unavailable before the GW1 deadline", "GW1")
        elif chip == "FH" and gw - 1 in free_hit_used_gws:
            score, reason, details = self._unavailable(
                f"Free Hit was used in GW{gw - 1}", "CONSECUTIVE_FREE_HITS",
            )
        elif chip == "BB":
            score, reason, details = self._score_bb(
                gw,
                meta,
                predictions,
                meta,
                current_squad_ids,
            )

        elif chip == "TC":
            score, reason, details = self._score_tc(
                gw,
                meta,
                predictions,
                current_squad_ids,
            )

        elif chip == "FH":
            score, reason, details = self._score_fh(
                gw, meta, predictions, current_squad_ids, bank, selling_prices,
            )

        elif chip == "WC":
            score, reason, details = self._score_wc(
                gw, meta, predictions, current_squad_ids, bank, selling_prices,
            )

        # ------------------------------------------------------------
        # Preserve None.
        #
        # Never convert unavailable -> 0.
        # ------------------------------------------------------------

        score_value = (
            None
            if score is None
            else min(
                100,
                max(0, score)
            )
        )

        return {
            "gameweek": gw,
            "score": score_value,
            "reason": reason,
            "is_dgw": meta["is_dgw"],
            "is_bgw": meta["is_bgw"],
            "dgw_teams": meta.get("dgw_team_count", 0),
            "fixtures": meta["total_fixtures"],
            **details,
        }

    # ------------------------------------------------------------------
    # Bench Boost
    # ------------------------------------------------------------------

    def _score_bb(self, gw, meta, predictions, gw_info, current_squad_ids=None):
        """Score Bench Boost using expected incremental bench points."""

        if not current_squad_ids:
            return (
                None,
                "Unavailable — current squad missing",
                {
                    "score_available": False,
                    "reason_code": "NO_SQUAD",
                },
            )

        if not predictions:
            return (
                None,
                "Unavailable — no target-GW predictions",
                {
                    "score_available": False,
                    "reason_code": "NO_TARGET_PREDICTIONS",
                },
            )

        pred_map = {
            p["player_id"]: p
            for p in predictions
            if p.get("player_id") is not None
        }

        squad_preds = [
            pred_map[pid]
            for pid in current_squad_ids
            if pid in pred_map
        ]

        if len(squad_preds) < 15:
            return (
                None,
                "Unavailable — incomplete squad predictions",
                {
                    "score_available": False,
                    "reason_code": "INCOMPLETE_SQUAD",
                },
            )

        # ------------------------------------------------------------
        # Find the best legal starting XI for this target GW.
        # ------------------------------------------------------------

        best_xi, xi_xpts = self._select_best_xi(squad_preds)

        if not best_xi:
            return (
                None,
                "Unavailable — could not build legal XI",
                {
                    "score_available": False,
                    "reason_code": "XI_FAILED",
                },
            )

        # ------------------------------------------------------------
        # Bench Boost value =
        # all 15 expected points
        # minus
        # best legal XI expected points.
        # ------------------------------------------------------------

        total_15_xpts = sum(
            float(
                p.get("predicted_points", 0.0) or 0.0
            )
            for p in squad_preds
        )

        bb_ev = max(
            0.0,
            total_15_xpts - xi_xpts,
        )

        bench_preds = [
            p
            for p in squad_preds
            if p not in best_xi
        ]

        bench_dgw = sum(
            1
            for p in bench_preds
            if p.get("num_fixtures", 0) >= 2
        )

        # ------------------------------------------------------------
        # Details
        # ------------------------------------------------------------

        details = {
            "bb_ev_xpts": round(bb_ev, 2),
            "bench_xpts": round(bb_ev, 2),
            "normal_xi_xpts": round(xi_xpts, 2),
            "bb_total_15_xpts": round(total_15_xpts, 2),
            "bench_dgw_count": bench_dgw,
            "bench_players": [
                p.get("name")
                for p in bench_preds
            ],
            "score_available": True,
        }

        # ------------------------------------------------------------
        # Linear 0-100 BB score.
        #
        # 20 xPts = 100.
        # This is a calibration scale, not raw FPL points.
        # ------------------------------------------------------------

        score = round(
            min(
                100.0,
                max(
                    0.0,
                    (bb_ev / 20.0) * 100.0,
                ),
            )
        )

        reason = (
            f"+{bb_ev:.1f} xPts from bench"
            f" · {meta['total_fixtures']} fixtures"
        )

        if bench_dgw:
            reason += f" · {bench_dgw}/4 bench have DGW"

        return (
            score,
            reason,
            details,
        )

    # ------------------------------------------------------------------
    # Triple Captain
    # ------------------------------------------------------------------

    def _score_tc(self, gw, meta, predictions, current_squad_ids=None,):
        """
        Score Triple Captain for one GW.

        TC should not simply select the player with the highest raw
        predicted_points. It should consider:

        - Expected points
        - Number of fixtures
        - DGW opportunity
        - Attacking ceiling
        - Difference versus the next-best captain
        - Whether the candidate is a weak SGW opportunity

        This prevents defenders such as Calafiori from becoming the
        automatic TC candidate every GW simply because their raw xPts
        are slightly higher.
        """

        # --------------------------------------------------------------
        # 1. Validate inputs
        # --------------------------------------------------------------

        if not current_squad_ids:
            return (
                None,
                "Unavailable — no current squad",
                {
                    "score_available": False,
                    "reason_code": "NO_SQUAD",
                },
            )

        if not predictions:
            return (
                None,
                "Unavailable — no target-GW predictions",
                {
                    "score_available": False,
                    "reason_code": "NO_TARGET_PREDICTIONS",
                },
            )

        pred_map = {
            p["player_id"]: p
            for p in predictions
            if p.get("player_id") is not None
        }

        candidates = [
            pred_map[pid]
            for pid in current_squad_ids
            if pid in pred_map
        ]

        if not candidates:
            return (
                None,
                "Unavailable — no captain candidates",
                {
                    "score_available": False,
                    "reason_code": "NO_CAPTAIN_CANDIDATES",
                },
            )

        # --------------------------------------------------------------
        # 2. Helpers
        # --------------------------------------------------------------

        def safe_float(value, default=0.0):
            try:
                return float(value or default)
            except (TypeError, ValueError):
                return default

        def get_position(player):
            position = player.get("position_id")

            if position is None:
                position = player.get("element_type")

            if position is None:
                engine_player = self.engine.players.get(
                    player.get("player_id"),
                    {},
                )

                position = engine_player.get("position_id")

                if position is None:
                    position = engine_player.get("element_type")

            try:
                return int(position)
            except (TypeError, ValueError):
                return 0

        def get_fixtures(player):
            try:
                return int(
                    player.get("num_fixtures", 0) or 0
                )
            except (TypeError, ValueError):
                return 0

        # --------------------------------------------------------------
        # 3. Score every possible captain
        # --------------------------------------------------------------

        scored_candidates = []

        for player in candidates:

            xpts = safe_float(
                player.get("predicted_points", 0.0)
            )

            if xpts <= 0:
                continue

            position = get_position(player)
            fixtures = get_fixtures(player)

            is_goalkeeper = position == 1
            is_defender = position == 2
            is_midfielder = position == 3
            is_forward = position == 4
            is_attacker = position in (3, 4)

            # ----------------------------------------------------------
            # DGW multiplier
            #
            # We want DGW to matter, but not allow a mediocre player
            # to automatically beat a genuinely elite captain.
            # ----------------------------------------------------------

            if fixtures >= 3:
                dgw_bonus = 1.18
            elif fixtures >= 2:
                dgw_bonus = 1.12
            else:
                dgw_bonus = 1.00

            # ----------------------------------------------------------
            # Attacking ceiling
            #
            # TC is a high-upside chip.
            #
            # We give forwards/midfielders a modest advantage while
            # still allowing an exceptional defender to win.
            # ----------------------------------------------------------

            if is_forward:
                ceiling_bonus = 1.08
            elif is_midfielder:
                ceiling_bonus = 1.06
            elif is_defender:
                ceiling_bonus = 0.97
            elif is_goalkeeper:
                ceiling_bonus = 0.94
            else:
                ceiling_bonus = 1.00

            # ----------------------------------------------------------
            # TC candidate value
            # ----------------------------------------------------------

            tc_value = (
                xpts
                * dgw_bonus
                * ceiling_bonus
            )

            scored_candidates.append(
                {
                    "player": player,
                    "xpts": xpts,
                    "position": position,
                    "fixtures": fixtures,
                    "is_attacker": is_attacker,
                    "is_forward": is_forward,
                    "is_midfielder": is_midfielder,
                    "is_defender": is_defender,
                    "is_goalkeeper": is_goalkeeper,
                    "dgw_bonus": dgw_bonus,
                    "ceiling_bonus": ceiling_bonus,
                    "tc_value": tc_value,
                }
            )

        if not scored_candidates:
            return (
                None,
                "Unavailable — no valid captain projections",
                {
                    "score_available": False,
                    "reason_code": "NO_VALID_CAPTAIN_PROJECTIONS",
                },
            )

        scored_candidates.sort(key=lambda item: item["tc_value"], reverse=True)
        best = scored_candidates[0]
        best_attacker = next((item for item in scored_candidates if item["is_attacker"]), None)
        # Apply the existing close-call preference before rating the selected captain.
        if (
            best["is_defender"] and best_attacker
            and best["tc_value"] - best_attacker["tc_value"] < 0.75
        ):
            best = best_attacker

        best_player = best["player"]
        captain_xpts = best["xpts"]
        fixture_count = best["fixtures"]
        best_tc_value = best["tc_value"]
        runner_up = next((item for item in scored_candidates if item is not best), None)
        captain_edge = max(0, best_tc_value - runner_up["tc_value"]) if runner_up else 0

        # --------------------------------------------------------------
        # 7. Minimum quality threshold
        #
        # A 6.x xPts player in a normal SGW should not be considered
        # a strong TC opportunity.
        # --------------------------------------------------------------

        if fixture_count >= 2:
            minimum_xpts = 6.5
        else:
            minimum_xpts = 7.5

        weak_tc = captain_xpts < minimum_xpts

        # --------------------------------------------------------------
        # 8. TC expected value
        #
        # Triple captain gives:
        #
        # Normal captain = 2x
        # Triple captain = 3x
        #
        # Therefore the incremental value of TC is approximately one
        # additional copy of the captain's expected points.
        # --------------------------------------------------------------

        tc_ev = captain_xpts

        # --------------------------------------------------------------
        # 9. Base score
        #
        # Deliberately nonlinear.
        #
        # 7 xPts should NOT automatically equal 70/100.
        # --------------------------------------------------------------

        if tc_ev < 5.5:
            score = 25.0
        elif tc_ev < 6.0:
            score = 35.0
        elif tc_ev < 6.5:
            score = 45.0
        elif tc_ev < 7.0:
            score = 52.0
        elif tc_ev < 7.5:
            score = 60.0
        elif tc_ev < 8.0:
            score = 68.0
        elif tc_ev < 8.5:
            score = 76.0
        elif tc_ev < 9.0:
            score = 84.0
        elif tc_ev < 9.5:
            score = 91.0
        else:
            score = 96.0

        # --------------------------------------------------------------
        # 10. DGW bonus
        # --------------------------------------------------------------

        if fixture_count >= 2:
            score += 8.0

        if fixture_count >= 3:
            score += 4.0

        # --------------------------------------------------------------
        # 11. Position / attacking ceiling
        # --------------------------------------------------------------

        if best["is_forward"]:
            score += 6.0
        elif best["is_midfielder"]:
            score += 4.0
        elif best["is_defender"]:
            score -= 3.0
        elif best["is_goalkeeper"]:
            score -= 5.0

        # --------------------------------------------------------------
        # 12. Captain advantage
        # --------------------------------------------------------------

        if captain_edge >= 2.0:
            score += 8.0
        elif captain_edge >= 1.0:
            score += 4.0
        elif captain_edge >= 0.5:
            score += 2.0

        # --------------------------------------------------------------
        # 13. Normal SGW penalty
        #
        # This is critical.
        #
        # A player with 7.0 xPts in a normal GW should NOT routinely
        # receive a 70/100 TC recommendation.
        # --------------------------------------------------------------

        if fixture_count < 2:

            if tc_ev < 7.0:
                score -= 15.0
            elif tc_ev < 7.5:
                score -= 10.0
            elif tc_ev < 8.0:
                score -= 5.0

        # --------------------------------------------------------------
        # 14. Weak TC penalty
        # --------------------------------------------------------------

        if weak_tc:
            score -= 10.0

        # --------------------------------------------------------------
        # 16. Final score bounds
        # --------------------------------------------------------------

        score = round(
            min(
                100.0,
                max(
                    0.0,
                    score,
                ),
            )
        )

        # --------------------------------------------------------------
        # 17. Top candidates for debugging/UI
        # --------------------------------------------------------------

        top_candidates = scored_candidates[:5]

        details = {
            "best_captain": best_player.get("name"),
            "captain_xpts": round(
                captain_xpts,
                2,
            ),
            "captain_fixture_count": fixture_count,
            "is_dgw_captain": fixture_count >= 2,
            "tc_ev_xpts": round(
                tc_ev,
                2,
            ),
            "tc_value": round(
                best_tc_value,
                2,
            ),
            "captain_edge_xpts": round(
                captain_edge,
                2,
            ),
            "score_available": True,
            "tc_model": (
                "expected_points_plus_dgw_plus_ceiling"
            ),
            "top_tc_candidates": [
                {
                    "name": item["player"].get("name"),
                    "xpts": round(
                        item["xpts"],
                        2,
                    ),
                    "fixtures": item["fixtures"],
                    "position": item["position"],
                    "tc_value": round(
                        item["tc_value"],
                        2,
                    ),
                    "dgw_bonus": round(
                        item["dgw_bonus"],
                        3,
                    ),
                    "ceiling_bonus": round(
                        item["ceiling_bonus"],
                        3,
                    ),
                }
                for item in top_candidates
            ],
        }

        # --------------------------------------------------------------
        # 18. Human-readable reason
        # --------------------------------------------------------------

        reasons = [
            f"{best_player.get('name')} ~{captain_xpts:.1f} xPts"
        ]

        if fixture_count >= 2:
            reasons.append(
                f"DGW ({fixture_count} fixtures)"
            )
        else:
            reasons.append(
                "single fixture"
            )

        if best["is_forward"]:
            reasons.append(
                "high attacking ceiling"
            )
        elif best["is_midfielder"]:
            reasons.append(
                "strong attacking ceiling"
            )
        elif best["is_defender"]:
            reasons.append(
                "defensive candidate"
            )

        if captain_edge >= 1.0:
            reasons.append(
                f"+{captain_edge:.1f} vs next captain"
            )

        if score < 60:
            reasons.append(
                "weak TC opportunity"
            )
        elif score >= 85:
            reasons.append(
                "elite TC opportunity"
            )

        return (
            score,
            " · ".join(reasons),
            details,
        )

    def _select_best_xi(self, player_pool, include_captain=False):
        """
        Select the highest-xPts legal FPL starting XI.
        Formation rules:
            GK  = 1
            DEF = 3-5
            MID = 2-5
            FWD = 1-3
        Club rule:
            Maximum 3 players from one club.
        Uses a bounded candidate search rather than the previous
        full combinatorial search, which could take minutes for
        a 600-player prediction pool.
        """
        player_lookup = getattr(self.engine, "players", {}) or {}

        def position_id(player):
            value = player.get("position_id")

            if value is None:
                value = player.get("element_type")

            if value is None:
                engine_player = player_lookup.get(
                    player.get("player_id"),
                    {},
                )
                value = engine_player.get("position_id")
                
                if value is None:
                    value = engine_player.get("element_type")

            try:
                return int(value or 0)
            except (TypeError, ValueError):
                return 0

        def xpts(player):
            try:
                return float(
                    player.get("predicted_points", 0.0) or 0.0
                )
            except (TypeError, ValueError):
                return 0.0

        def team_id(player):
            engine_player = player_lookup.get(player.get("player_id"), {})
            return engine_player.get("team") or player.get("team_id") or player.get("team")

        def add_best(players, count, used_team_counts):
            """
            Select the best available players while respecting
            the 3-player-per-club limit.
            """
            selected = []

            for player in players:
                team = team_id(player)

                if team is not None:
                    if used_team_counts.get(team, 0) >= 3:
                        continue

                selected.append(player)

                if team is not None:
                    used_team_counts[team] = (
                        used_team_counts.get(team, 0) + 1
                    )

                if len(selected) >= count:
                    break

            return selected

        # ------------------------------------------------------------
        # Separate positions
        # ------------------------------------------------------------

        goalkeepers = sorted(
            [
                p for p in player_pool
                if position_id(p) == 1
            ],
            key=xpts,
            reverse=True,
        )

        defenders = sorted(
            [
                p for p in player_pool
                if position_id(p) == 2
            ],
            key=xpts,
            reverse=True,
        )

        midfielders = sorted(
            [
                p for p in player_pool
                if position_id(p) == 3
            ],
            key=xpts,
            reverse=True,
        )

        forwards = sorted(
            [
                p for p in player_pool
                if position_id(p) == 4
            ],
            key=xpts,
            reverse=True,
        )

        if not goalkeepers:
            return [], 0.0

        # ------------------------------------------------------------
        # Keep a bounded candidate pool.
        #
        # We only need the strongest candidates to find a good XI.
        # ------------------------------------------------------------

        goalkeepers = goalkeepers[:3]
        defenders = defenders[:12]
        midfielders = midfielders[:12]
        forwards = forwards[:8]

        formations = (
            (3, 5, 2),
            (3, 4, 3),
            (4, 5, 1),
            (4, 4, 2),
            (4, 3, 3),
            (5, 4, 1),
            (5, 3, 2),
            (5, 2, 3),
        )

        best_xi = []
        best_points = -1.0

        # ------------------------------------------------------------
        # Try every valid formation and GK.
        #
        # Instead of combinations of 30+ players, we build the XI
        # greedily while checking club limits.
        # ------------------------------------------------------------

        valid_formations = [
            (d, m, f)
            for d, m, f in formations
            if (
                3 <= d <= 5
                and 2 <= m <= 5
                and 1 <= f <= 3
                and d + m + f == 10
            )
        ]

        for gk in goalkeepers:
            for defender_count, midfielder_count, forward_count in (valid_formations):
                team_counts = {}
                gk_team = team_id(gk)
                if gk_team is not None:
                    team_counts[gk_team] = 1

                selected_defs = add_best(defenders, defender_count, team_counts)
                if len(selected_defs) != defender_count:
                    continue
                selected_mids = add_best(midfielders, midfielder_count, team_counts)
                if len(selected_mids) != midfielder_count:
                    continue
                selected_fwds = add_best(forwards, forward_count, team_counts)
                if len(selected_fwds) != forward_count:
                    continue
                xi = ([gk] + selected_defs + selected_mids + selected_fwds)
                if len(xi) != 11:
                    continue
                total = sum(
                    xpts(player)
                    for player in xi
                )
                if include_captain:
                    total += max(xpts(player) for player in xi)
                if total > best_points:
                    best_points = total
                    best_xi = xi

        if not best_xi:
            return [], 0.0

        return (
            best_xi,
            best_points,
        )

    # ------------------------------------------------------------------
    # Free Hit
    # ------------------------------------------------------------------

    @staticmethod
    def _unavailable(reason, code):
        return None, reason, {"score_available": False, "reason_code": code}

    def _affordable_chip_squad(self, predictions, current_squad_ids, bank, selling_prices):
        """Find a legal 15-player squad, including the cost of its bench."""
        from pulp import (
            LpBinary, LpMaximize, LpProblem, LpVariable, PULP_CBC_CMD,
            PulpSolverError, lpSum,
        )

        owned = set(current_squad_ids)
        if len(owned) != SQUAD_SIZE:
            return None
        selling_prices = selling_prices or {}
        players = {}
        costs = {}
        teams = {}
        positions = {}
        points = {}
        for player in predictions:
            pid = player.get("player_id")
            raw = self.engine.players.get(pid, {})
            team = raw.get("team") or player.get("team_id") or player.get("team")
            position = raw.get("element_type") or player.get("position_id")
            market = raw.get("now_cost")
            if market is None and player.get("price") is not None:
                market = round(player["price"] * 10)
            if pid is None or team is None or position not in POSITION_LIMITS or not market:
                continue
            if pid not in owned and (raw.get("can_transact") is False or raw.get("removed_from_game")):
                continue
            players[pid] = player
            teams[pid] = team
            positions[pid] = position
            selling_price = selling_prices.get(pid) if pid in owned else None
            costs[pid] = round(selling_price * 10) if selling_price is not None else market
            points[pid] = float(player.get("predicted_points") or 0)

        if not owned.issubset(players):
            return None

        # Keeping a player costs the proceeds forgone by not selling them.
        budget = round(bank * 10) + sum(costs[pid] for pid in owned)
        # Include the current squad, strong starters and budget bench options.
        candidates = set(owned)
        for position in POSITION_LIMITS:
            pool = [pid for pid in players if positions[pid] == position]
            candidates.update(sorted(pool, key=lambda pid: (-points[pid], costs[pid]))[:25])
            candidates.update(sorted(pool, key=lambda pid: (costs[pid], -points[pid]))[:15])
        ids = sorted(candidates)

        model = LpProblem("chip_squad", LpMaximize)
        squad = LpVariable.dicts("owned", ids, cat=LpBinary)
        xi = LpVariable.dicts("starts", ids, cat=LpBinary)
        captain = LpVariable.dicts("captain", ids, cat=LpBinary)
        model += lpSum(points[pid] * (xi[pid] + captain[pid]) for pid in ids)
        model += lpSum(costs[pid] * squad[pid] for pid in ids) <= budget
        model += lpSum(xi.values()) == STARTING_XI
        model += lpSum(captain.values()) == 1
        current_xi, _ = self._select_best_xi(
            [players[pid] for pid in owned], include_captain=True,
        )
        starting_ids = {p["player_id"] for p in current_xi}
        captain_id = max(starting_ids, key=points.get) if starting_ids else None
        by_team = defaultdict(list)
        for pid in ids:
            squad[pid].setInitialValue(int(pid in owned))
            xi[pid].setInitialValue(int(pid in starting_ids))
            captain[pid].setInitialValue(int(pid == captain_id))
            model += captain[pid] <= xi[pid]
            model += xi[pid] <= squad[pid]
            by_team[teams[pid]].append(squad[pid])
        for members in by_team.values():
            model += lpSum(members) <= MAX_PER_TEAM
        for position, limits in POSITION_LIMITS.items():
            group = [pid for pid in ids if positions[pid] == position]
            model += lpSum(squad[pid] for pid in group) == limits["squad_min"]
            model += lpSum(xi[pid] for pid in group) >= limits["play_min"]
            model += lpSum(xi[pid] for pid in group) <= limits["play_max"]

        # A feasible incumbent is usable even when the time limit is reached.
        try:
            model.solve(PULP_CBC_CMD(msg=False, warmStart=True, timeLimit=0.15, timeMode="cpu"))
        except PulpSolverError:
            return None
        selected = [pid for pid in ids if squad[pid].value() == 1]
        counts = Counter(positions[pid] for pid in selected)
        if (
            len(selected) != SQUAD_SIZE
            or any(counts[pos] != limits["squad_min"] for pos, limits in POSITION_LIMITS.items())
            or max(Counter(teams[pid] for pid in selected).values()) > MAX_PER_TEAM
            or sum(costs[pid] for pid in selected) > budget
        ):
            return None

        return selected, budget / 10, len(owned - selling_prices.keys())

    def _score_fh(self, gw, meta, predictions, current_squad_ids, bank=0.0, selling_prices=None):
        if not current_squad_ids:
            return self._unavailable("Unavailable — no current squad", "NO_SQUAD")

        pred_map = {p["player_id"]: p for p in predictions}
        current_players = [pred_map[pid] for pid in current_squad_ids if pid in pred_map]
        current_xi, current_xpts = self._select_best_xi(current_players, include_captain=True)
        if not current_xi or len(current_players) != SQUAD_SIZE:
            return self._unavailable("Unavailable — incomplete squad projections", "NO_SQUAD_PROJECTIONS")

        result = self._affordable_chip_squad(predictions, current_squad_ids, bank, selling_prices)
        if result is None:
            return self._unavailable("Unavailable — no affordable Free Hit squad found", "FH_SQUAD_FAILED")
        ids, budget, unknown_prices = result
        fh_xi, fh_xpts = self._select_best_xi([pred_map[pid] for pid in ids], include_captain=True)
        if not fh_xi:
            return self._unavailable("Unavailable — could not project a Free Hit XI", "FH_XI_FAILED")

        gain = max(0, fh_xpts - current_xpts)
        return round(min(100, gain * 5)), (
            f"+{gain:.1f} xPts vs current XI including captain"
            + (" · budget estimated" if unknown_prices else "")
        ), {
            "fh_gain_xpts": round(gain, 2),
            "current_xi_xpts": round(current_xpts, 2),
            "fh_xi_xpts": round(fh_xpts, 2),
            "current_xi": [p.get("name") for p in current_xi],
            "fh_xi": [p.get("name") for p in fh_xi],
            "estimated_budget": budget,
            "unknown_selling_prices": unknown_prices,
            "score_available": True,
        }

    def _score_wc(self, gw, meta, predictions, current_squad_ids, bank=0.0, selling_prices=None):
        if not current_squad_ids:
            return self._unavailable("Unavailable — no current squad", "NO_SQUAD")

        weeks = [predictions] + [
            self._get_target_predictions(week) for week in range(gw + 1, min(gw + 4, 39))
        ]
        weekly = [{p["player_id"]: p for p in week} for week in weeks]
        eligible = set.intersection(*(set(week) for week in weekly))
        if not set(current_squad_ids).issubset(eligible):
            return self._unavailable("Unavailable — incomplete squad projections", "NO_SQUAD_PROJECTIONS")

        # Shortlist a squad on aggregate projections, then score its best XI each week.
        aggregate = [
            dict(p, predicted_points=sum(float(week[pid].get("predicted_points") or 0) for week in weekly))
            for pid, p in weekly[0].items() if pid in eligible
        ]
        result = self._affordable_chip_squad(aggregate, current_squad_ids, bank, selling_prices)
        if result is None:
            return self._unavailable("Unavailable — no affordable Wildcard squad found", "WC_SQUAD_FAILED")
        ids, budget, unknown_prices = result

        current_xpts = 0.0
        wildcard_xpts = 0.0
        for week in weekly:
            current_xi, current_total = self._select_best_xi(
                [week[pid] for pid in current_squad_ids], include_captain=True,
            )
            wildcard_xi, wildcard_total = self._select_best_xi(
                [week[pid] for pid in ids], include_captain=True,
            )
            if not current_xi or not wildcard_xi:
                return self._unavailable("Unavailable — could not project both XIs", "WC_XI_FAILED")
            current_xpts += current_total
            wildcard_xpts += wildcard_total

        gain = max(0, wildcard_xpts - current_xpts)
        horizon = len(weekly)
        score = round(100 * (1 - math.exp(-gain / 45)))
        return score, (
            f"+{gain:.1f} xPts over {horizon} {'GW' if horizon == 1 else 'GWs'} including captains"
            + (" · budget estimated" if unknown_prices else "")
        ), {
            "wildcard_gain_xpts": round(gain, 2),
            "current_xpts_4gw": round(current_xpts, 2),
            "wildcard_xpts_4gw": round(wildcard_xpts, 2),
            "estimated_budget": budget,
            "unknown_selling_prices": unknown_prices,
            "score_available": True,
        }

    @staticmethod
    def _chip_rank(candidate):
        gain = next(
            (candidate[key] for key in ("fh_gain_xpts", "wildcard_gain_xpts", "bb_ev_xpts", "tc_ev_xpts")
             if key in candidate),
            0,
        )
        return candidate["score"], gain, -candidate["gameweek"]

    def _build_chip_sequence(self, best_gws, chips_available, gw_meta):
        """Maximize combined chip scores with one chip per gameweek."""
        weeks = sorted(gw_meta)
        options = defaultdict(list)
        for index, chip in enumerate(chips_available):
            for candidate in best_gws.get(chip, {}).get("all_scores", []):
                if (candidate["score"] or 0) > 0:
                    options[candidate["gameweek"]].append((1 << index, chip, candidate))

        @lru_cache(maxsize=None)
        def choose(index, used):
            if index == len(weeks):
                return (0, 0, 0), ()
            best_rank, best_plan = choose(index + 1, used)
            for bit, chip, candidate in options[weeks[index]]:
                if bit & used:
                    continue
                rank, plan = choose(index + 1, used | bit)
                score, gain, timing = self._chip_rank(candidate)
                new_rank = (rank[0] + score, rank[1] + gain, rank[2] + timing)
                if new_rank > best_rank:
                    best_rank, best_plan = new_rank, ((chip, candidate), *plan)
            return best_rank, best_plan

        return [
            {
                "chip": chip,
                "gameweek": candidate["gameweek"],
                "score": candidate["score"],
                "reason": candidate["reason"],
                "is_dgw": gw_meta[candidate["gameweek"]]["is_dgw"],
            }
            for chip, candidate in choose(0, 0)[1]
        ]
