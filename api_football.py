import json
import os
import time
import requests

SUPABASE_URL = os.getenv("SUPABASE_URL", "").strip()
SUPABASE_KEY = os.getenv("SUPABASE_KEY", "").strip()

SUPABASE_STORAGE_BUCKET = "api-football-cache"
_supabase = None

# ============================================================
# API-FOOTBALL CONFIG
# ============================================================

APIFOOTBALL_KEY = os.getenv("API_FOOTBALL_KEY", "")
APIFOOTBALL_BASE = "https://apiv3.apifootball.com/"

ENGLAND_COUNTRY_ID = 44
CHAMPIONSHIP_NAME = "Championship"

# Be polite to the API.
REQUEST_DELAY = 0.3

# ============================================================
# Supabase CONFIG
# ============================================================

def _get_supabase():
    global _supabase
    if _supabase is not None:
        return _supabase
    if not SUPABASE_URL or not SUPABASE_KEY:
        print("[API-FOOTBALL] Supabase Storage not configured")
        return None
    try:
        from supabase import create_client

        _supabase = create_client(
            SUPABASE_URL,
            SUPABASE_KEY,
        )

        return _supabase

    except Exception as e:
        print(
            "[API-FOOTBALL] Supabase init failed:",
            repr(e),
        )
        return None

def _storage_cache_path(cache_key):
    cache_key = str(cache_key).strip()

    if not cache_key.endswith(".json"):
        cache_key += ".json"

    return cache_key


def _load_storage_cache(cache_key):
    """
    Load cached API-Football data from Supabase Storage.
    """
    sb = _get_supabase()
    if sb is None:
        return None, None

    path = _storage_cache_path(cache_key)

    try:
        data = (
            sb.storage
            .from_(SUPABASE_STORAGE_BUCKET)
            .download(path)
        )

        if not data:
            print(
                f"[API-FOOTBALL] SUPABASE CACHE EMPTY: "
                f"{SUPABASE_STORAGE_BUCKET}/{path}"
            )
            return None, None

        parsed = json.loads(
            data.decode("utf-8")
            if isinstance(data, bytes)
            else data
        )

        print(
            f"[API-FOOTBALL] SUPABASE CACHE HIT: "
            f"{SUPABASE_STORAGE_BUCKET}/{path}"
        )

        return parsed, None

    except Exception as e:
        print(
            f"[API-FOOTBALL] SUPABASE CACHE MISS: "
            f"{SUPABASE_STORAGE_BUCKET}/{path} | "
            f"{repr(e)}"
        )

        return None, None


def _save_storage_cache(cache_key, data):
    """
    Save API-Football response to Supabase Storage
    and verify that the object can be downloaded.
    """

    sb = _get_supabase()

    if sb is None:
        return False

    path = _storage_cache_path(cache_key)

    try:
        payload = json.dumps(
            data,
            ensure_ascii=False,
        ).encode("utf-8")

        response = (
            sb.storage
            .from_(SUPABASE_STORAGE_BUCKET)
            .upload(
                path,
                payload,
                file_options={
                    "content-type": "application/json",
                    "cache-control": "2592000",
                    "upsert": "true",
                },
            )
        )

        print(
            f"[API-FOOTBALL] SUPABASE CACHE SAVED: "
            f"{SUPABASE_STORAGE_BUCKET}/{path}"
        )

        # Verify the object actually exists.
        verify = (
            sb.storage
            .from_(SUPABASE_STORAGE_BUCKET)
            .download(path)
        )

        if not verify:
            print(
                f"[API-FOOTBALL] CACHE VERIFY FAILED: "
                f"{path}"
            )
            return False

        print(
            f"[API-FOOTBALL] SUPABASE CACHE VERIFIED: "
            f"{path}"
        )

        return True

    except Exception as e:
        print(
            f"[API-FOOTBALL] Supabase cache save failed: "
            f"{repr(e)}"
        )
        return False

# ============================================================
# RAW API CALL
# ============================================================

def apifootball_call(
    action,
    cache_key=None,
    cache_ttl=None,
    *,
    accept=None,
    read_cache=True,
    **params,
):
    """
    Make an API-Football call with persistent
    Supabase Storage caching.

    Use the Supabase cache first. If accept is provided, only accepted
    responses can be reused or saved. read_cache=False makes a fresh request.
    """

    if cache_key and read_cache:
        cached_data, _ = _load_storage_cache(cache_key)
        if cached_data is not None and (accept is None or accept(cached_data)):
            return cached_data

    if not APIFOOTBALL_KEY:
        print("[API-FOOTBALL] API_FOOTBALL_KEY is not set")
        return None

    # -------------------------------------------------
    # API REQUEST
    # -------------------------------------------------

    query = {
        "action": action,
        "APIkey": APIFOOTBALL_KEY,
        **params,
    }

    print("\n" + "=" * 70)
    print(
        f"[API-FOOTBALL] ACTION: {action}"
    )
    print(
        f"[API-FOOTBALL] PARAMS: {params}"
    )
    print("=" * 70)

    try:
        response = requests.get(
            APIFOOTBALL_BASE,
            params=query,
            timeout=30,
        )

        print(
            "[API-FOOTBALL] STATUS:",
            response.status_code,
        )

        response.raise_for_status()

        data = response.json()
        if accept is not None and not accept(data):
            print(f"[API-FOOTBALL] Unusable response for {action}")
            return None

        if isinstance(data, list):
            print(
                "[API-FOOTBALL] ITEMS:",
                len(data),
            )
        else:
            print(
                "[API-FOOTBALL] RESPONSE TYPE:",
                type(data).__name__,
            )

        # -------------------------------------------------
        # SAVE TO SUPABASE
        # -------------------------------------------------

        if cache_key:
            _save_storage_cache(
                cache_key,
                data,
            )

        return data

    except (requests.RequestException, ValueError) as exc:
        # Requests exceptions can embed the query string, which includes the API key.
        print(f"[API-FOOTBALL] {action} failed ({type(exc).__name__})")
        if cache_key and read_cache:
            stale_data, _ = _load_storage_cache(cache_key)
            if stale_data is not None and (accept is None or accept(stale_data)):
                return stale_data
        return None


def _find_championship_league(data):
    if not isinstance(data, list):
        return None

    names = {"championship", "efl championship", "england championship", "sky bet championship"}
    for league in data:
        if not isinstance(league, dict):
            continue
        name = " ".join(str(league.get("league_name", "")).lower().replace("-", " ").split())
        country_id = league.get("country_id")
        if (
            name in names
            and (country_id is None or str(country_id) == str(ENGLAND_COUNTRY_ID))
            and _to_int(str(league.get("league_id", ""))) > 0
        ):
            return league
    return None


def get_championship_league():
    """Find the Championship, retrying against the provider if the cache has no match."""
    data = apifootball_call(
        "get_leagues",
        cache_key="england_leagues",
        country_id=ENGLAND_COUNTRY_ID,
        accept=_find_championship_league,
    )
    return _find_championship_league(data)


def get_fpl_season_dates(bootstrap, year_offset=0):
    """
    Determine the FPL season from bootstrap data.
    year_offset:
        0  = current FPL season
       -1  = previous FPL season
    """

    events = bootstrap.get("events", [])
    if not events:
        raise RuntimeError(
            "FPL bootstrap contains no events"
        )
    dates = []

    for event in events:
        deadline = event.get("deadline_time")

        if deadline:
            dates.append(deadline[:10])

    if not dates:
        raise RuntimeError(
            "Could not determine FPL season dates"
        )

    first_date = min(dates)
    first_year = int(first_date[:4]) + year_offset

    return {
        "season": f"{first_year}/{first_year + 1}",
        "from_date": f"{first_year}-08-01",
        "to_date": f"{first_year + 1}-05-31",
    }

def get_championship_config(bootstrap, year_offset=0):
    """
    Automatically determine:
        - Championship league ID
        - relevant season
        - historical date range
    No manual season/year/league-ID changes required.
    """

    league = get_championship_league()
    if league is None:
        return None
    season_info = get_fpl_season_dates(bootstrap,  year_offset=year_offset)
    config = {
        "league_id": str(
            league["league_id"]
        ),
        "league_name": league.get(
            "league_name",
            CHAMPIONSHIP_NAME,
        ),
        "season": season_info["season"],
        "from_date": season_info["from_date"],
        "to_date": season_info["to_date"],
    }

    print("\n" + "=" * 70)
    print("API-FOOTBALL CHAMPIONSHIP CONFIG")
    print("=" * 70)
    print(
        "League:",
        config["league_name"],
    )
    print(
        "League ID:",
        config["league_id"],
    )
    print(
        "Season:",
        config["season"],
    )
    print(
        "Date range:",
        config["from_date"],
        "to",
        config["to_date"],
    )
    print("=" * 70)

    return config


# ============================================================
# VALUE CONVERSION HELPERS
# ============================================================

def _to_int(value, default=0):
    """
    Safely convert an API value to int.
    """

    if value in (None, ""):
        return default

    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _to_float(value, default=None):
    """
    Safely convert an API value to float.
    """

    if value in (None, ""):
        return default

    try:
        return float(value)
    except (TypeError, ValueError):
        return default

# ============================================================
# EVENT FIELD HELPERS
# ============================================================

def _get_event_id(event):
    """
    Extract match/event ID from an API-Football event.
    """

    return (
        event.get("match_id")
        or event.get("event_key")
        or event.get("match_key")
    )


def _get_event_date(event):
    """
    Extract match date from an API-Football event.
    """

    return (
        event.get("match_date")
        or event.get("event_date")
    )


def _get_home_team(event):
    """
    Extract home team name.
    """

    return (
        event.get("match_hometeam_name")
        or event.get("event_home_team")
        or event.get("home_team")
    )


def _get_away_team(event):
    """
    Extract away team name.
    """

    return (
        event.get("match_awayteam_name")
        or event.get("event_away_team")
        or event.get("away_team")
    )


# ============================================================
# RECURSIVE PLAYER RECORD SEARCH
# ============================================================

def _find_player_records(obj):
    """
    Recursively search an API-Football event for player-stat records.

    API-Football can place player information inside nested
    structures depending on the response.

    A dictionary is considered a player-stat record when it
    contains player_key and at least one recognised player
    statistic field.
    """

    found = []

    if isinstance(obj, dict):

        if (
            "player_key" in obj
            and (
                "player_minutes_played" in obj
                or "player_goals" in obj
                or "player_rating" in obj
                or "player_assists" in obj
            )
        ):
            found.append(obj)

        for value in obj.values():
            found.extend(
                _find_player_records(value)
            )

    elif isinstance(obj, list):

        for item in obj:
            found.extend(
                _find_player_records(item)
            )

    return found


# ============================================================
# PLAYER MATCHING
# ============================================================

def _player_matches(
    player,
    player_key=None,
    player_name=None,
):
    """
    Determine whether an API-Football player record matches
    the requested player.

    player_key is preferred because it is much safer than
    name matching.
    """

    current_player_key = str(
        player.get("player_key", "")
    )

    current_name = str(
        player.get("player_name", "")
    )

    # --------------------------------------------------------
    # Exact player-key match
    # --------------------------------------------------------

    if player_key is not None:

        if current_player_key == str(player_key):
            return True

        # If a key was supplied and does not match,
        # don't fall back to name matching.
        return False

    # --------------------------------------------------------
    # Name matching
    # --------------------------------------------------------

    if player_name:

        requested = player_name.strip().lower()
        current = current_name.strip().lower()

        if requested and requested in current:
            return True

    return False


# ============================================================
# HISTORICAL PLAYER MATCH STATISTICS
# ============================================================

def get_historical_player_stats(
    league_id,
    from_date,
    to_date,
    player_key=None,
    player_name=None,
):
    """
    Retrieve historical match-by-match player statistics
    from API-Football.

    Args:
        league_id:
            API-Football league ID.

        from_date:
            Start date in YYYY-MM-DD format.

        to_date:
            End date in YYYY-MM-DD format.

        player_key:
            API-Football player key.

            Preferred over player_name.

        player_name:
            Optional fallback for player matching.

    Returns:
        list[dict]
    """

    # --------------------------------------------------------
    # Validate player selector
    # --------------------------------------------------------

    if player_key is None and not player_name:
        print(
            "[API-FOOTBALL] ERROR: "
            "Provide player_key or player_name"
        )
        return []

    # --------------------------------------------------------
    # Request historical events
    # --------------------------------------------------------

    events = apifootball_call(
        "get_events",
        league_id=league_id,
        **{
            "from": from_date,
            "to": to_date,
            "withPlayerStats": 1,
        },
    )

    if not isinstance(events, list):

        print(
            "[API-FOOTBALL] ERROR: "
            "get_events did not return a list"
        )

        return []

    # --------------------------------------------------------
    # Extract player records
    # --------------------------------------------------------

    records = []

    # Used to protect against duplicate nested records.
    seen = set()

    for event in events:

        if not isinstance(event, dict):
            continue

        event_id = _get_event_id(event)

        event_date = _get_event_date(event)

        home_team = _get_home_team(event)

        away_team = _get_away_team(event)

        player_records = _find_player_records(event)

        for player in player_records:

            if not _player_matches(
                player,
                player_key=player_key,
                player_name=player_name,
            ):
                continue

            # ------------------------------------------------
            # API-Football can expose lineup-only records
            # where player_minutes_played is missing.
            #
            # We do NOT count those as actual appearances.
            # ------------------------------------------------

            minutes_raw = player.get(
                "player_minutes_played"
            )

            if minutes_raw in (None, ""):
                continue

            try:
                minutes = int(minutes_raw)

            except (TypeError, ValueError):
                continue

            # ------------------------------------------------
            # Prevent duplicate records
            # ------------------------------------------------

            current_player_key = str(
                player.get("player_key", "")
            )

            dedupe_key = (
                str(event_id),
                current_player_key,
            )

            if dedupe_key in seen:
                continue

            seen.add(dedupe_key)

            # ------------------------------------------------
            # Build normalized record
            # ------------------------------------------------

            records.append(
                {
                    "match_id": event_id,
                    "date": event_date,
                    "home": home_team,
                    "away": away_team,
                    "player_name": player.get(
                        "player_name"
                    ),
                    "player_key": current_player_key,
                    "minutes": minutes,
                    "goals": _to_int(
                        player.get("player_goals")
                    ),
                    "assists": _to_int(
                        player.get("player_assists")
                    ),
                    "yellow_cards": _to_int(
                        player.get(
                            "player_yellow_cards"
                        )
                    ),
                    "red_cards": _to_int(
                        player.get(
                            "player_red_cards"
                        )
                    ),
                    "rating": _to_float(
                        player.get("player_rating")
                    ),
                }
            )

    # --------------------------------------------------------
    # Sort chronologically
    # --------------------------------------------------------

    records.sort(
        key=lambda x: (
            x.get("date") or "",
            str(x.get("match_id") or ""),
        )
    )

    # --------------------------------------------------------
    # Debug summary
    # --------------------------------------------------------

    total_minutes = sum(
        record["minutes"]
        for record in records
    )

    print("\n")
    print("=" * 70)
    print("API-FOOTBALL HISTORICAL PLAYER SUMMARY")
    print("=" * 70)

    print(
        "League ID:",
        league_id,
    )

    print(
        "Date range:",
        from_date,
        "to",
        to_date,
    )

    print(
        "Player:",
        player_name
        if player_name
        else player_key,
    )

    print(
        "Records:",
        len(records),
    )

    print(
        "Total minutes:",
        total_minutes,
    )
    return records

def get_player_championship_history(
    bootstrap,
    player_key=None,
    player_name=None,
):
    """
    Automatically fetch the relevant Championship history
    for the current FPL season.

    No hard-coded:
        league ID
        season
        dates
    """

    config = get_championship_config(bootstrap)
    if config is None:
        return []

    return get_historical_player_stats(
        league_id=config["league_id"],
        from_date=config["from_date"],
        to_date=config["to_date"],
        player_key=player_key,
        player_name=player_name,
    )

def get_historical_player_stats_bulk(
    league_id,
    from_date,
    to_date,
):
    """
    Fetch historical player match statistics once and return them
    grouped by normalized player name.

    This is much more efficient than calling get_historical_player_stats()
    separately for every player.
    """

    events = apifootball_call(
        "get_events",
        league_id=league_id,
        **{
            "from": from_date,
            "to": to_date,
            "withPlayerStats": 1,
        },
    )

    if not isinstance(events, list):
        print("ERROR: get_events did not return a list")
        return {}

    def find_player_records(obj):
        found = []

        if isinstance(obj, dict):
            if (
                "player_key" in obj
                and (
                    "player_minutes_played" in obj
                    or "player_goals" in obj
                    or "player_rating" in obj
                )
            ):
                found.append(obj)

            for value in obj.values():
                found.extend(find_player_records(value))

        elif isinstance(obj, list):
            for item in obj:
                found.extend(find_player_records(item))

        return found

    def to_int(value):
        try:
            return int(value)
        except (TypeError, ValueError):
            return 0

    def to_float(value):
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    grouped = {}

    for event in events:
        event_id = (
            event.get("match_id")
            or event.get("event_key")
            or event.get("match_key")
        )

        event_date = (
            event.get("match_date")
            or event.get("event_date")
        )

        home_team = (
            event.get("match_hometeam_name")
            or event.get("event_home_team")
            or event.get("home_team")
        )

        away_team = (
            event.get("match_awayteam_name")
            or event.get("event_away_team")
            or event.get("away_team")
        )

        player_records = find_player_records(event)

        for player in player_records:
            minutes_raw = player.get("player_minutes_played")

            # Ignore lineup-only records.
            if minutes_raw in (None, ""):
                continue

            try:
                minutes = int(minutes_raw)
            except (TypeError, ValueError):
                continue

            player_name = str(
                player.get("player_name", "")
            ).strip()

            if not player_name:
                continue

            key = player_name.lower()

            grouped.setdefault(key, []).append({
                "match_id": event_id,
                "date": event_date,
                "home": home_team,
                "away": away_team,
                "player_name": player_name,
                "player_key": str(
                    player.get("player_key", "")
                ),
                "minutes": minutes,
                "goals": to_int(
                    player.get("player_goals")
                ),
                "assists": to_int(
                    player.get("player_assists")
                ),
                "yellow_cards": to_int(
                    player.get("player_yellow_cards")
                ),
                "red_cards": to_int(
                    player.get("player_red_cards")
                ),
                "rating": to_float(
                    player.get("player_rating")
                ),
            })

    print(
        f"[API-FOOTBALL] Historical players indexed: "
        f"{len(grouped)}"
    )
    return grouped

def get_championship_player_history(
    bootstrap,
    force_refresh=False,
    year_offset=-1,
):
    """
    Fetch and cache Championship history for the
    requested season.
    year_offset=-1 means the Championship season
    immediately preceding the current FPL season.
    """

    season = get_fpl_season_dates(bootstrap, year_offset=year_offset)
    season_key = season["season"].replace("/", "_")
    cache_key = f"championship_events_{season_key}"

    # A usable season archive is enough to build role priors. The league
    # catalogue is only needed when making a fresh events request.
    previous, _ = _load_storage_cache(cache_key)
    if not _valid_championship_events(previous):
        previous = []
    if previous and not force_refresh:
        return previous

    league = get_championship_league()
    if league is None:
        print("[API-FOOTBALL] Championship league unavailable")
        return previous

    events = apifootball_call(
        "get_events",
        cache_key=cache_key,
        accept=_valid_championship_events,
        read_cache=False,
        league_id=str(league["league_id"]),
        **{
            "from": season["from_date"],
            "to": season["to_date"],
            "withPlayerStats": 1,
        },
    )
    return events or previous


def _valid_championship_events(events):
    return (
        isinstance(events, list)
        and bool(events)
        and all(isinstance(event, dict) for event in events)
        and any(_get_event_id(event) for event in events)
    )


# ============================================================
# PLAYER SEASON SUMMARY
# ============================================================

def summarize_player_stats(records):
    """
    Convert match-by-match historical records into a
    season-level summary.

    Returns:

        {
            "matches": ...,
            "starts_or_appearances": ...,
            "minutes": ...,
            "goals": ...,
            "assists": ...,
            "yellow_cards": ...,
            "red_cards": ...,
            "average_rating": ...,
        }
    """

    if not records:
        return {
            "matches": 0,
            "starts_or_appearances": 0,
            "minutes": 0,
            "goals": 0,
            "assists": 0,
            "yellow_cards": 0,
            "red_cards": 0,
            "average_rating": None,
        }

    total_minutes = sum(
        _to_int(r.get("minutes"))
        for r in records
    )

    total_goals = sum(
        _to_int(r.get("goals"))
        for r in records
    )

    total_assists = sum(
        _to_int(r.get("assists"))
        for r in records
    )

    total_yellows = sum(
        _to_int(r.get("yellow_cards"))
        for r in records
    )

    total_reds = sum(
        _to_int(r.get("red_cards"))
        for r in records
    )

    ratings = [
        r.get("rating")
        for r in records
        if r.get("rating") is not None
    ]

    average_rating = (
        sum(ratings) / len(ratings)
        if ratings
        else None
    )

    return {
        "matches": len(records),
        "appearances": len(records),
        "minutes": total_minutes,
        "goals": total_goals,
        "assists": total_assists,
        "yellow_cards": total_yellows,
        "red_cards": total_reds,
        "average_rating": (
            round(average_rating, 2)
            if average_rating is not None
            else None
        ),
    }