"""
BirdBox — Daily MLB Data Pipeline
Fetches yesterday's box scores, standings, and league leaders
from statsapi.mlb.com and upserts everything into Supabase.

Run nightly via n8n cron or GitHub Actions around 1–2 AM ET,
after all West Coast games are final.

Usage:
    python fetch_mlb_data.py                    # yesterday
    python fetch_mlb_data.py --date 2026-05-13  # specific date
    python fetch_mlb_data.py --dry-run          # print, don't write

Requirements:
    pip install requests supabase python-dotenv
"""

import argparse
import json
import os
import sys
import time
from datetime import date, timedelta
from typing import Optional

import requests
from dotenv import load_dotenv
from supabase import create_client, Client

load_dotenv()

# ── Config ────────────────────────────────────────────────────────────────────

MLB_BASE = "https://statsapi.mlb.com/api/v1"
SUPABASE_URL = os.environ["SUPABASE_URL"]
SUPABASE_KEY = os.environ["SUPABASE_SERVICE_KEY"]   # use service key for pipeline

LEAGUE_IDS = {103: "AL", 104: "NL"}

HITTING_CATEGORIES  = ["battingAverage", "hits", "homeRuns", "runsBattedIn", "stolenBases"]
PITCHING_CATEGORIES = ["strikeouts", "wins", "saves", "earnedRunAverage"]

LEADERS_LIMIT = 12   # how many leaders per category to store


# ── Helpers ───────────────────────────────────────────────────────────────────

def mlb_get(path: str, params: dict = {}, retries: int = 3) -> dict:
    """GET from MLB Stats API with simple retry logic."""
    url = f"{MLB_BASE}{path}"
    for attempt in range(retries):
        try:
            r = requests.get(url, params=params, timeout=15)
            r.raise_for_status()
            return r.json()
        except requests.RequestException as e:
            if attempt == retries - 1:
                raise
            print(f"  ⚠ Retry {attempt + 1}/{retries} for {url}: {e}")
            time.sleep(2 ** attempt)


def upsert(sb: Client, table: str, rows: list[dict], conflict_cols: str,
           dry_run: bool = False) -> None:
    if not rows:
        return
    if dry_run:
        print(f"  [dry-run] Would upsert {len(rows)} rows into {table}")
        return
    # Deduplicate within the batch on the conflict key(s) — Postgres cannot
    # resolve two rows with the same conflict target in a single statement.
    keys = [k.strip() for k in conflict_cols.split(",")]
    seen: dict = {}
    for row in rows:
        seen[tuple(row[k] for k in keys)] = row
    deduped = list(seen.values())
    sb.table(table).upsert(deduped, on_conflict=conflict_cols).execute()
    print(f"  ✓ Upserted {len(deduped)} rows → {table}")


# ── Schedule ──────────────────────────────────────────────────────────────────

def fetch_schedule(target_date: date) -> list[dict]:
    """Return list of final game objects for the given date."""
    data = mlb_get("/schedule", {
        "sportId": 1,
        "date": target_date.isoformat(),
        "hydrate": "linescore",
        "gameType": "R",                        # regular season only
    })

    games = []
    for date_entry in data.get("dates", []):
        for g in date_entry.get("games", []):
            if g["status"]["abstractGameState"] == "Final":
                games.append(g)

    print(f"  Found {len(games)} final games on {target_date}")
    return games


# ── Games + Linescore ─────────────────────────────────────────────────────────

def parse_game_row(g: dict, target_date: date) -> dict:
    """Build a games table row from a schedule entry."""
    ls = g.get("linescore", {})
    teams = g["teams"]

    def team_totals(side: str) -> dict:
        return ls.get("teams", {}).get(side, {})

    innings = []
    for inn in ls.get("innings", []):
        innings.append({
            "num": inn["num"],
            "home": {k: inn["home"].get(k, 0) for k in ("runs", "hits", "errors")},
            "away": {k: inn["away"].get(k, 0) for k in ("runs", "hits", "errors")},
        })

    return {
        "game_pk":       g["gamePk"],
        "game_date":     target_date.isoformat(),
        "season":        int(g["season"]),
        "status":        g["status"]["detailedState"],
        "away_team_id":  teams["away"]["team"]["id"],
        "away_team_name": teams["away"]["team"]["name"],
        "away_team_abbr": teams["away"]["team"].get("abbreviation", ""),
        "home_team_id":  teams["home"]["team"]["id"],
        "home_team_name": teams["home"]["team"]["name"],
        "home_team_abbr": teams["home"]["team"].get("abbreviation", ""),
        "away_score":    teams["away"].get("score"),
        "home_score":    teams["home"].get("score"),
        "away_hits":     team_totals("away").get("hits"),
        "home_hits":     team_totals("home").get("hits"),
        "away_errors":   team_totals("away").get("errors"),
        "home_errors":   team_totals("home").get("errors"),
        "innings":       json.dumps(innings),
        "venue_name":    g.get("venue", {}).get("name"),
        "game_info":     None,      # filled in after boxscore fetch
    }


# ── Box Score ─────────────────────────────────────────────────────────────────

def fetch_boxscore(game_pk: int, game_date: date) -> tuple[list[dict], list[dict], dict]:
    """
    Returns (batting_rows, pitching_rows, game_info_dict) for one game.
    game_info_dict contains WP/LP/SV, attendance, duration, umpires, etc.
    """
    data = mlb_get(f"/game/{game_pk}/boxscore")

    batting_rows  = []
    pitching_rows = []

    for side, side_data in data["teams"].items():                # 'home', 'away'
        team_id   = side_data["team"]["id"]
        team_name = side_data["team"]["name"]
        players   = side_data.get("players", {})

        # Batting order list lets us set batting_order correctly
        batter_ids  = side_data.get("batters", [])
        pitcher_ids = side_data.get("pitchers", [])

        for pid in batter_ids:
            p = players.get(f"ID{pid}")
            if not p:
                continue
            bs = p["stats"].get("batting", {})
            ss = p.get("seasonStats", {}).get("batting", {})

            batting_rows.append({
                "game_pk":       game_pk,
                "game_date":     game_date.isoformat(),
                "team_id":       team_id,
                "team_name":     team_name,
                "team_side":     side,
                "player_id":     p["person"]["id"],
                "player_name":   p["person"]["fullName"],
                "player_name_box": p["person"].get("boxscoreName"),
                "position":      p["position"]["abbreviation"],
                "batting_order": int(p.get("battingOrder", 0)) // 100 if p.get("battingOrder") else None,
                "at_bats":       bs.get("atBats", 0),
                "runs":          bs.get("runs", 0),
                "hits":          bs.get("hits", 0),
                "rbi":           bs.get("rbi", 0),
                "walks":         bs.get("baseOnBalls", 0),
                "strikeouts":    bs.get("strikeOuts", 0),
                "doubles":       bs.get("doubles", 0),
                "triples":       bs.get("triples", 0),
                "home_runs":     bs.get("homeRuns", 0),
                "stolen_bases":  bs.get("stolenBases", 0),
                "caught_stealing": bs.get("caughtStealing", 0),
                "hit_by_pitch":  bs.get("hitByPitch", 0),
                "sac_flies":     bs.get("sacFlies", 0),
                "sac_bunts":     bs.get("sacBunts", 0),
                "plate_appearances": bs.get("plateAppearances", 0),
                "left_on_base":  bs.get("leftOnBase", 0),
                # season stats snapshot
                "season_avg":    ss.get("avg"),
                "season_obp":    ss.get("obp"),
                "season_ops":    ss.get("ops"),
                "season_hr":     ss.get("homeRuns"),
                "season_rbi":    ss.get("rbi"),
            })

        for pitch_order, pid in enumerate(pitcher_ids, start=1):
            p = players.get(f"ID{pid}")
            if not p:
                continue
            ps = p["stats"].get("pitching", {})
            ss = p.get("seasonStats", {}).get("pitching", {})

            pitching_rows.append({
                "game_pk":       game_pk,
                "game_date":     game_date.isoformat(),
                "team_id":       team_id,
                "team_name":     team_name,
                "team_side":     side,
                "player_id":     p["person"]["id"],
                "player_name":   p["person"]["fullName"],
                "player_name_box": p["person"].get("boxscoreName"),
                "pitch_order":   pitch_order,
                "innings_pitched": ps.get("inningsPitched"),
                "hits":          ps.get("hits", 0),
                "runs":          ps.get("runs", 0),
                "earned_runs":   ps.get("earnedRuns", 0),
                "walks":         ps.get("baseOnBalls", 0),
                "strikeouts":    ps.get("strikeOuts", 0),
                "home_runs":     ps.get("homeRuns", 0),
                "pitches_thrown": ps.get("pitchesThrown"),
                "strikes":       ps.get("strikes"),
                "win":           ps.get("wins", 0) > 0,
                "loss":          ps.get("losses", 0) > 0,
                "save":          ps.get("saves", 0) > 0,
                "hold":          ps.get("holds", 0) > 0,
                "blown_save":    ps.get("blownSaves", 0) > 0,
                # season stats snapshot
                "season_era":    ss.get("era"),
                "season_wins":   ss.get("wins"),
                "season_losses": ss.get("losses"),
                "season_saves":  ss.get("saves"),
                "season_whip":   ss.get("whip"),
                "season_ip":     ss.get("inningsPitched"),
            })

    # Parse game_info block (WP, LP, attendance, time, etc.)
    # Note: some items (e.g. the date label) have no 'value' key — skip them.
    info_dict = {
        item["label"]: item["value"]
        for item in data.get("info", [])
        if "value" in item
    }

    return batting_rows, pitching_rows, info_dict


# ── Standings ─────────────────────────────────────────────────────────────────

def fetch_standings(season: int, fetch_date: date) -> list[dict]:
    data = mlb_get("/standings", {
        "leagueId": "103,104",
        "season": season,
        "standingsType": "regularSeason",
        "hydrate": "team,record(splits=[home,away,lastTen])",
    })

    rows = []
    for division_record in data.get("records", []):
        league_id   = division_record["league"]["id"]
        league_name = LEAGUE_IDS.get(league_id, str(league_id))
        division_id = division_record["division"]["id"]

        # Division name not always in standings; look it up from team
        division_name = ""

        for tr in division_record.get("teamRecords", []):
            team = tr["team"]
            division_name = team.get("division", {}).get("name", "")
            lr = tr["leagueRecord"]

            # Parse split records
            splits = {s["type"]: s for s in tr.get("records", {}).get("splitRecords", [])}
            home   = splits.get("home", {})
            away   = splits.get("away", {})
            last10 = splits.get("lastTen", {})

            streak = tr.get("streak", {}).get("streakCode", "")

            rows.append({
                "fetch_date":           fetch_date.isoformat(),
                "season":               season,
                "team_id":              team["id"],
                "team_name":            team["name"],
                "team_abbr":            team.get("abbreviation", ""),
                "league_id":            league_id,
                "league_name":          league_name,
                "division_id":          division_id,
                "division_name":        division_name,
                "division_rank":        int(tr.get("divisionRank", 0) or 0),
                "wins":                 lr["wins"],
                "losses":               lr["losses"],
                "pct":                  lr["pct"],
                "games_back":           tr.get("gamesBack", "-"),
                "wildcard_games_back":  tr.get("wildCardGamesBack", "-"),
                "streak":               streak,
                "last10_wins":          last10.get("wins"),
                "last10_losses":        last10.get("losses"),
                "home_wins":            home.get("wins"),
                "home_losses":          home.get("losses"),
                "away_wins":            away.get("wins"),
                "away_losses":          away.get("losses"),
            })

    print(f"  Parsed standings for {len(rows)} teams")
    return rows


# ── League Leaders ────────────────────────────────────────────────────────────

def fetch_leaders(season: int, fetch_date: date) -> list[dict]:
    rows = []

    for league_id, league_name in LEAGUE_IDS.items():
        for stat_group, categories in [
            ("hitting",  HITTING_CATEGORIES),
            ("pitching", PITCHING_CATEGORIES),
        ]:
            data = mlb_get("/stats/leaders", {
                "leaderCategories": ",".join(categories),
                "season":           season,
                "sportId":          1,
                "leagueId":         league_id,
                "statGroup":        stat_group,
                "limit":            LEADERS_LIMIT,
            })

            for cat_data in data.get("leagueLeaders", []):
                category = cat_data["leaderCategory"]
                for entry in cat_data.get("leaders", []):
                    rows.append({
                        "fetch_date":  fetch_date.isoformat(),
                        "season":      season,
                        "league_id":   league_id,
                        "league_name": league_name,
                        "category":    category,
                        "stat_group":  stat_group,
                        "rank":        entry["rank"],
                        "player_id":   entry["person"]["id"],
                        "player_name": entry["person"]["fullName"],
                        "team_id":     entry.get("team", {}).get("id"),
                        "team_name":   entry.get("team", {}).get("name"),
                        "value":       str(entry["value"]),
                    })

    print(f"  Parsed {len(rows)} leader entries")
    return rows


# ── Main Pipeline ─────────────────────────────────────────────────────────────

def run(target_date: date, dry_run: bool = False) -> None:
    print(f"\n{'='*60}")
    print(f"BirdBox pipeline — {target_date}  [dry_run={dry_run}]")
    print(f"{'='*60}")

    sb: Client = create_client(SUPABASE_URL, SUPABASE_KEY)
    season = target_date.year

    # ── 1. Schedule ──────────────────────────────────────────
    print("\n[1/4] Fetching schedule...")
    schedule = fetch_schedule(target_date)
    if not schedule:
        print("  No final games found. Exiting.")
        return

    # ── 2. Box Scores ─────────────────────────────────────────
    print(f"\n[2/4] Fetching box scores for {len(schedule)} games...")
    game_rows    = []
    batting_rows  = []
    pitching_rows = []

    for g in schedule:
        game_pk   = g["gamePk"]
        away_name = g["teams"]["away"]["team"]["name"]
        home_name = g["teams"]["home"]["team"]["name"]
        print(f"  → {away_name} @ {home_name} (gamePk {game_pk})")

        game_row = parse_game_row(g, target_date)

        try:
            bat, pit, info = fetch_boxscore(game_pk, target_date)
            game_row["game_info"] = json.dumps(info)
            batting_rows.extend(bat)
            pitching_rows.extend(pit)
        except Exception as e:
            print(f"    ✗ Box score failed: {e}")

        game_rows.append(game_row)
        time.sleep(0.3)     # be polite to MLB's API

    upsert(sb, "games",             game_rows,    "game_pk",             dry_run)
    upsert(sb, "box_score_batting", batting_rows, "game_pk,player_id",   dry_run)
    upsert(sb, "box_score_pitching",pitching_rows,"game_pk,player_id",   dry_run)

    # ── 3. Standings ──────────────────────────────────────────
    print("\n[3/4] Fetching standings...")
    standings_rows = fetch_standings(season, target_date)
    upsert(sb, "standings", standings_rows, "fetch_date,team_id", dry_run)

    # ── 4. Leaders ────────────────────────────────────────────
    print("\n[4/4] Fetching league leaders...")
    leader_rows = fetch_leaders(season, target_date)
    upsert(sb, "league_leaders", leader_rows,
           "fetch_date,league_id,category,rank", dry_run)

    print(f"\n✅ Pipeline complete for {target_date}\n")


# ── Entry Point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="BirdBox MLB data pipeline")
    parser.add_argument("--date", help="Target date YYYY-MM-DD (default: yesterday)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Fetch and parse but do not write to Supabase")
    args = parser.parse_args()

    if args.date:
        target = date.fromisoformat(args.date)
    else:
        target = date.today() - timedelta(days=1)

    run(target, dry_run=args.dry_run)
