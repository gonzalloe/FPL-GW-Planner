"""Compare a played chip with a documented no-chip lineup."""
from itertools import combinations

import requests

from config import FPL_API_BASE, POSITION_LIMITS
from data_fetcher import fetch_gameweek_live

CHIP_NAMES = {"bboost": "Bench Boost", "3xc": "Triple Captain",
              "freehit": "Free Hit", "wildcard": "Wildcard"}


class ChipResultUnavailable(ValueError):
    pass


def _entry_data(team_id, suffix):
    response = requests.get(
        f"{FPL_API_BASE}/entry/{team_id}/{suffix}",
        headers={"User-Agent": "FPL-Predictor/1.0"}, timeout=8,
    )
    response.raise_for_status()
    return response.json()


def _no_chip_score(picks, stats, positions):
    """Replay submitted XI, bench order and normal captaincy using actual results."""
    lineup = sorted(picks, key=lambda p: p["position"])
    ids = [p["element"] for p in lineup]
    if (len(set(ids)) != 15 or [p["position"] for p in lineup] != list(range(1, 16))
            or any(pid not in stats or positions.get(pid) not in POSITION_LIMITS for pid in ids)):
        raise ChipResultUnavailable("The lineup or player results are incomplete.")

    def played(pid):
        row = stats[pid]
        return any(row.get(key) for key in ("minutes", "yellow_cards", "red_cards"))

    def total(player_ids):
        return sum(stats[pid]["total_points"] for pid in player_ids)

    starting_ids = ids[:11]
    bench = [pid for pid in ids[11:] if played(pid)]
    missing = [pid for pid in starting_ids if not played(pid)]
    counts = {pos: sum(positions[pid] == pos for pid in starting_ids) for pos in POSITION_LIMITS}
    best_priority = (False,) * len(bench)
    replacements = ()
    # Test the small set of bench/out combinations together so an earlier
    # substitution can fit alongside a later one without breaking formation.
    for size in range(1, min(len(bench), len(missing)) + 1):
        for incoming in combinations(bench, size):
            priority = tuple(pid in incoming for pid in bench)
            if priority <= best_priority:
                continue
            for outgoing in combinations(missing, size):
                if sum(positions[pid] == 1 for pid in incoming) != sum(positions[pid] == 1 for pid in outgoing):
                    continue
                shape = counts.copy()
                for pid in incoming:
                    shape[positions[pid]] += 1
                for pid in outgoing:
                    shape[positions[pid]] -= 1
                if all(rule["play_min"] <= shape[pos] <= rule["play_max"]
                       for pos, rule in POSITION_LIMITS.items()):
                    best_priority, replacements = priority, incoming
                    break

    captain = next((p["element"] for flag in ("is_captain", "is_vice_captain")
                    for p in lineup[:11] if p.get(flag) and played(p["element"])), None)
    return total(pid for pid in starting_ids if played(pid)) + total(replacements) + (
        stats[captain]["total_points"] if captain is not None else 0
    )


def compare_used_chip(team_id, gw, bootstrap):
    event = next((row for row in bootstrap["events"] if row["id"] == gw), None)
    if not event or not event.get("finished") or event.get("data_checked") is False:
        raise ChipResultUnavailable(f"GW{gw} points will be compared once FPL finalizes the results.")

    history = _entry_data(team_id, "history/")
    chips = {int(row["event"]): row["name"] for row in history.get("chips", [])
             if row.get("name") in CHIP_NAMES and row.get("event") is not None}
    chip = chips.get(gw)
    if chip is None:
        raise ChipResultUnavailable(f"FPL has no saved chip use for GW{gw}.")

    actual = _entry_data(team_id, f"event/{gw}/picks/")
    points = actual.get("entry_history", {}).get("points")
    if type(points) is not int:
        raise ChipResultUnavailable(f"FPL has no saved team points for GW{gw}.")

    baseline_gw = gw
    baseline = actual
    if chip in {"freehit", "wildcard"}:
        baseline_gw = gw - 1
        while chips.get(baseline_gw) == "freehit":
            baseline_gw -= 1
        if baseline_gw < 1:
            raise ChipResultUnavailable("The pre-chip lineup is unavailable.")
        baseline = _entry_data(team_id, f"event/{baseline_gw}/picks/")

    positions = {player["id"]: player["element_type"] for player in bootstrap["elements"]}
    stats = {row["id"]: row["stats"] for row in fetch_gameweek_live(gw).get("elements", [])
             if type((row.get("stats") or {}).get("total_points")) is int}
    without = _no_chip_score(baseline.get("picks", []), stats, positions)
    return {
        "gameweek": gw,
        "chip": CHIP_NAMES[chip],
        "actual_points": points,
        "without_chip_points": without,
        "difference": points - without,
        "baseline_gw": baseline_gw,
    }
