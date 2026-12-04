#!/usr/bin/env python3
"""Undervisited Radar: rank the next Roblox breakout (account B entry).

Reads one snapshot from /input/<id>.in and writes a ranked shortlist of at
most 10 eligible game ids to /output/<id>.out.

How it decides, in plain terms
------------------------------
A game can only break out if it is eligible (under 25,000 total visits) and
its visits can plausibly reach 100,000 within 30 days. The program scores
each eligible game with a weighted sum of log-domain signals:

* log-slope growth -- the per-day growth rate of daily visits, fitted by
  least squares on log(daily + 1). Steady compounders outrank flat games.
* recent pace -- the median of the last three days' visits.
* 14-day volume -- the sum of the last fortnight's visits.
* favorite share -- log(1 + 40 * favorites / visits); games people favorite
  keep their players.
* session quality -- log(0.5 + avg_session_min / 10), capped at 30 minutes.
* youth -- younger games have more runway; -log(days_since_release).
* consistency -- how many of the last seven days ran at at least half of
  the week's best day; steady games beat one-day wonders.
* a small new-launch term for games released in the last five days, whose
  slope fit sees too little history.

Before scoring, a single-day spike in an established game is replaced by
the median of the other days, so a spike that fades cannot pose as growth.

Week shape decides the list. A week where nothing breaks out is slower and
weaker still: when the median eligible game's log-slope is negative and the
established games are not drifting up, the answer is an empty list. A viral
week (established games drifting up fast) gets a full list of 10; other
weeks get a short list of 6, because extra names past the confident few
only dilute the score when few games break out.

Python 3.13 standard library only. No network, no randomness: fully
deterministic, so repeated runs write identical bytes.
"""

import json
import math
import os
import statistics
import sys

ELIGIBLE_MAX_VISITS = 25000
MAX_PICKS = 10
SHORT_LIST = 6

# Weights for the additive log-score, tuned on the 12 public practice
# snapshots (rounded to avoid overfitting any single week).
WEIGHTS = {
    "pace": 0.20,        # log(median of last 3 days + 1)
    "slope": 20.0,       # daily log-growth rate, capped to [-0.05, 0.15]
    "favorites": 0.65,   # log(1 + 40 * favorites / visits)
    "session": 0.50,     # log(0.5 + avg_session_min / 10)
    "visits": -0.15,     # log(total visits + 1); slight headroom preference
    "launch": 0.05,      # log(last day + 1), only for games <= 5 days old
    "youth": 0.30,       # -log(days_since_release)
    "consistency": 1.50,  # share of last 7 days at >= half the week's best
    "volume": 0.90,      # log(14-day visits + 1)
}

# A week with nothing breaking out is slower and weaker still: median
# eligible slope below this and established games not drifting up.
EMPTY_MEDIAN_SLOPE = -0.010
EMPTY_ESTABLISHED_DRIFT = 1.0

# Established games drifting up this fast marks a viral week: full list.
VIRAL_ESTABLISHED_DRIFT = 1.2


def clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x


def robust_daily(game):
    """Daily visits with a one-day spike replaced by the median day.

    Only for established games: a game released in the last few days has
    all its visits in one or two days by definition, so a concentrated
    launch is not a spike.
    """
    daily = list(game["daily_visits"])
    if game["days_since_release"] > 3 and len(daily) > 3:
        peak = max(daily)
        if peak > 0.55 * sum(daily):
            rest = sorted(v for v in daily if v != peak) or [0]
            daily[daily.index(peak)] = rest[len(rest) // 2]
    return daily


def log_slope(daily):
    """Least-squares slope of log(daily + 1) over the nonzero days."""
    points = [(i, math.log(v + 1.0)) for i, v in enumerate(daily) if v > 0]
    if len(points) < 3:
        return 0.0
    n = len(points)
    mean_x = sum(p[0] for p in points) / n
    mean_y = sum(p[1] for p in points) / n
    num = sum((p[0] - mean_x) * (p[1] - mean_y) for p in points)
    den = sum((p[0] - mean_x) ** 2 for p in points)
    return num / den if den else 0.0


def game_score(game):
    """Weighted sum of log-domain signals for one eligible game."""
    daily = robust_daily(game)
    raw = game["daily_visits"]

    last3 = sorted(daily[-3:])
    pace = last3[1] if len(last3) == 3 else sum(daily[-3:]) / 3.0
    slope = clamp(log_slope(daily), -0.05, 0.15)

    visits = game["visits"]
    fav_rate = game["favorites"] / visits if visits > 0 else 0.0
    session = clamp(game["avg_session_min"], 0.0, 30.0)

    last7 = daily[-7:]
    best7 = max(last7) if last7 else 0
    consistency = (
        sum(1 for v in last7 if v >= 0.5 * best7) / 7.0 if best7 > 0 else 0.0
    )

    launch = 0.0
    if game["days_since_release"] <= 5:
        launch = math.log(raw[-1] + 1.0)

    return (
        WEIGHTS["pace"] * math.log(pace + 1.0)
        + WEIGHTS["slope"] * slope
        + WEIGHTS["favorites"] * math.log(1.0 + 40.0 * fav_rate)
        + WEIGHTS["session"] * math.log(0.5 + session / 10.0)
        + WEIGHTS["visits"] * math.log(visits + 1.0)
        + WEIGHTS["launch"] * launch
        + WEIGHTS["youth"] * (-math.log(game["days_since_release"]))
        + WEIGHTS["consistency"] * consistency
        + WEIGHTS["volume"] * math.log(sum(raw) + 1.0)
    )


def week_shape(snapshot):
    """Median eligible slope and established-game drift for the snapshot."""
    eligible = [g for g in snapshot["games"]
                if g["visits"] < ELIGIBLE_MAX_VISITS]
    established = [g for g in snapshot["games"]
                   if g["visits"] >= ELIGIBLE_MAX_VISITS]
    median_slope = statistics.median(
        log_slope(robust_daily(g)) for g in eligible) if eligible else 0.0
    early = sum(sum(g["daily_visits"][:-3]) for g in established)
    late = sum(sum(g["daily_visits"][-3:]) for g in established)
    drift = (late / 3.0) / (early / 11.0) if early > 0 else 0.0
    return median_slope, drift


def rank_snapshot(snapshot):
    """Return the ranked list of game ids for one snapshot dict."""
    median_slope, drift = week_shape(snapshot)

    # No-breakout week: nothing stands out, so guess nothing.
    if median_slope < EMPTY_MEDIAN_SLOPE and drift < EMPTY_ESTABLISHED_DRIFT:
        return []

    scored = []
    for game in snapshot["games"]:
        if game["visits"] >= ELIGIBLE_MAX_VISITS:
            continue
        if sum(game["daily_visits"]) <= 0:
            continue
        scored.append((game_score(game), game["id"]))
    scored.sort(key=lambda pair: (-pair[0], pair[1]))

    limit = MAX_PICKS if drift >= VIRAL_ESTABLISHED_DRIFT else SHORT_LIST
    return [gid for _, gid in scored[:limit]]


def main():
    in_dir = os.environ.get("INPUT_DIR", "/input")
    out_dir = os.environ.get("OUTPUT_DIR", "/output")
    os.makedirs(out_dir, exist_ok=True)
    debug = os.environ.get("RADAR_DEBUG") == "1"

    names = sorted(n for n in os.listdir(in_dir) if n.endswith(".in"))
    for name in names:
        case_id = name[:-3]
        with open(os.path.join(in_dir, name), "r", encoding="utf-8") as fh:
            snapshot = json.load(fh)
        picks = rank_snapshot(snapshot)
        if debug:
            print(f"{case_id}: picks={picks}", file=sys.stderr)
        with open(os.path.join(out_dir, case_id + ".out"), "w",
                  encoding="utf-8") as fh:
            json.dump({"ranked": picks}, fh)
            fh.write("\n")


if __name__ == "__main__":
    main()
