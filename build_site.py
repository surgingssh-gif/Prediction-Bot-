"""
build_site.py - Works out all the scores from the saved records and writes
docs/data.js, which the website (docs/index.html + docs/app.js) reads.

Everything is recomputed from the raw records every time, so the website
can always be checked against the forecast files.

Run it with:  python build_site.py
"""

import hashlib
import json
import os
import re
from datetime import datetime, timedelta, timezone

import config
import scoring
import storage
import trading

OUTPUT_FILE = os.path.join("docs", "data.js")
DEFAULT_REPO = "surgingssh-gif/Prediction-Bot-"


MAX_SPARK_POINTS = 40  # keeps each sparkline (and data.js) small


def _spark(day, q, history):
    """
    The crowd's price over time for one question: the price when the AI
    forecast it, then one point per day after that.
    """
    start = (day.get("created_at") or "")[:10]
    points = [[start, q["snapshot"].get("crowd")]]
    points += [p for p in history if p[0] > start]
    if len(points) > MAX_SPARK_POINTS:
        step = len(points) / MAX_SPARK_POINTS
        points = [points[int(i * step)] for i in range(MAX_SPARK_POINTS - 1)] + [points[-1]]
    return points


def _row(day, q, resolutions, pnl_by_id, prices=None):
    """One question, trimmed to what the website shows (short keys keep the file small)."""
    res = resolutions.get(q["market_id"]) or {}
    history = (prices or {}).get(q["market_id"]) or []
    forecast = q.get("forecast") or {}
    bet = q.get("bet")
    row = {
        "id": q["market_id"],
        "run": day["run_id"],
        "q": q["question"],
        "topic": q.get("topic"),
        "url": q.get("url"),
        "end": (q.get("end_date") or "")[:10],
        "asked": day.get("created_at"),
        "ai": forecast.get("probability"),
        "crowd": q["snapshot"].get("crowd"),
        "why": forecast.get("reasoning"),
        "news": [
            {"t": h["title"], "s": h.get("source"), "d": h.get("published"), "l": h.get("link")}
            for h in q.get("news") or []
        ],
        "note": q.get("bet_note"),
        "spark": _spark(day, q, history),
        "phase": day.get("phase", "1.0"),
        "account": trading.account_for(day.get("phase", "1.0")),
    }
    # The latest price we saw while the market was still open (a market is
    # never picked twice, so a same-day price is a real update too).
    if history and history[-1][0] >= (day.get("created_at") or "")[:10]:
        row["latest"] = history[-1][1]
    if bet:
        row["bet"] = {k: bet[k] for k in ("side", "price", "shares", "cost", "fee", "gap_pts")}
        if bet.get("fill"):
            row["bet"]["fill"] = bet["fill"]
        if not res and "latest" in row:
            # What the bet would be worth at today's price (not yet real profit).
            price = row["latest"] if bet["side"] == "YES" else 1 - row["latest"]
            row["bet"]["value"] = round(bet["shares"] * price, 2)
    if q.get("excluded"):
        row["excluded"] = q["excluded"]
    if res:
        row["outcome"] = res["outcome"]
        row["settled"] = res["resolved_at"]
        if row["ai"] is not None and not q.get("excluded") and res["outcome"] in (0, 1):
            row["ai_brier"] = round(scoring.brier(row["ai"], res["outcome"]), 4)
            row["crowd_brier"] = round(scoring.brier(row["crowd"], res["outcome"]), 4)
            row["blend_brier"] = round(scoring.brier((row["ai"] + row["crowd"]) / 2, res["outcome"]), 4)
        if q["market_id"] in pnl_by_id:
            row["pnl"] = pnl_by_id[q["market_id"]]
    return row


def daily_bankroll(history, days):
    """The bankroll at the end of each day (for the chart), from the first forecast day on."""
    points = {}
    if days:
        first = days[0].get("forecast_at") or days[0].get("created_at")
        points[first[:10]] = config.STARTING_BANKROLL
    for point in history:
        if point["time"]:
            points[point["time"][:10]] = point["equity"]
    return [{"date": d, "equity": e} for d, e in sorted(points.items())]


def _price_on(history, date):
    """The last recorded price on or before a date (None if there isn't one)."""
    price = None
    for day, value in history:
        if day > date:
            break
        price = value
    return price


def account_history(days, resolutions, prices, today=None):
    """
    The paper account's value at the end of every day: cash plus every open
    bet valued at that day's market price (bets with no price yet count at
    what was paid). This moves every day, unlike the bankroll at cost,
    which only changes when a bet settles.
    """
    bets = []
    for day in days:
        for q in day.get("questions", []):
            if not q.get("bet"):
                continue
            res = resolutions.get(q["market_id"])
            opened = day["forecast_at"][:10]
            settled = max(res["resolved_at"][:10], opened) if res else None
            bets.append((q, opened, settled, res))
    if not bets:
        return []
    start = min(b[1] for b in bets)
    end = today or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    points = []
    date = datetime.fromisoformat(start)
    while date.strftime("%Y-%m-%d") <= end:
        d = date.strftime("%Y-%m-%d")
        cash, value = config.STARTING_BANKROLL, 0.0
        for q, opened, settled, res in bets:
            if opened > d:
                continue
            bet = q["bet"]
            cash -= bet["cost"]
            if settled and settled <= d:
                cash += trading.payout(bet, res["outcome"])
                continue
            price = _price_on((prices or {}).get(q["market_id"]) or [], d)
            if price is None:
                value += bet["cost"]
            else:
                value += bet["shares"] * (price if bet["side"] == "YES" else 1 - price)
        points.append({"date": d, "value": round(cash + value, 2)})
        date += timedelta(days=1)
    return points


def _grade(ret_pct):
    """A letter grade for a week's settled bets, by their return."""
    if ret_pct is None:
        return None
    for grade, floor in (("A", 20), ("B", 5), ("C", -5), ("D", -20)):
        if ret_pct >= floor:
            return grade
    return "F"


def weekly_report(rows):
    """
    One report card per week (Monday to Sunday) of bets placed: how many,
    how much went in, how the settled ones did, and the best and worst bet
    so far (open bets counted at today's price).
    """
    weeks = {}
    for r in rows:
        bet = r.get("bet")
        if not bet or not r.get("asked"):
            continue
        day = datetime.fromisoformat(r["asked"][:10])
        monday = (day - timedelta(days=day.weekday())).strftime("%Y-%m-%d")
        if "pnl" in r:
            pnl, settled = r["pnl"], True
        else:
            pnl, settled = bet.get("value", bet["cost"]) - bet["cost"], False
        weeks.setdefault(monday, []).append({"q": r["q"], "pnl": round(pnl, 2), "cost": bet["cost"], "settled": settled})
    report = []
    for monday, bets in sorted(weeks.items(), reverse=True):
        done = [b for b in bets if b["settled"]]
        done_cost = sum(b["cost"] for b in done)
        ret = round(sum(b["pnl"] for b in done) / done_cost * 100, 1) if done_cost else None
        best = max(bets, key=lambda b: b["pnl"])
        worst = min(bets, key=lambda b: b["pnl"])
        report.append({
            "week": monday,
            "bets": len(bets),
            "invested": round(sum(b["cost"] for b in bets), 2),
            "settled": len(done),
            "wins": sum(1 for b in done if b["pnl"] > 0),
            "settled_pnl": round(sum(b["pnl"] for b in done), 2),
            "open_pnl": round(sum(b["pnl"] for b in bets if not b["settled"]), 2),
            "return_pct": ret,
            "grade": _grade(ret),
            "best": {"q": best["q"], "pnl": best["pnl"]},
            "worst": {"q": worst["q"], "pnl": worst["pnl"]},
        })
    return report


def _short(row):
    """A question in brief, for the best and worst calls lists."""
    keys = ("id", "run", "q", "topic", "url", "ai", "crowd", "outcome", "settled", "ai_brier", "crowd_brier")
    return {k: row[k] for k in keys if k in row}


PHASE_NAMES = {
    "1.0": "Original rules",
    "1.1": "New rules (after the Oct 9 review)",
    "1.2": "Learning AI, high effort, cautious bets",
    "1.3": "No bets on huge disagreements",
    "2.0": "Live web research, no betting",
}


def phase_report(all_rows, scored_rows):
    """
    Results split by phase (the version of the rules a question was asked
    under), so bets and forecasts made under the new rules get their own
    scorecard instead of being mixed in with the old ones.

    Bets are valued the same way as on the main scorecard: settled bets at
    what they paid, open bets at today's price (or at cost if no newer price).
    """
    report = []
    for phase in sorted({r["phase"] for r in all_rows}):
        rows = [r for r in all_rows if r["phase"] == phase]
        asked = sorted(r["asked"][:10] for r in rows if r.get("asked"))
        bets = [r for r in rows if r.get("bet")]
        settled = [r for r in bets if "pnl" in r]
        open_bets = [r for r in bets if "outcome" not in r]
        settled_pnl = sum(r["pnl"] for r in settled)
        open_pnl = sum(r["bet"].get("value", r["bet"]["cost"]) - r["bet"]["cost"] for r in open_bets)
        report.append({
            "phase": phase,
            "name": PHASE_NAMES.get(phase, ""),
            "first": asked[0] if asked else None,
            "last": asked[-1] if asked else None,
            "questions": len(rows),
            "accuracy": scoring.summary([r for r in scored_rows if r["phase"] == phase]),
            "bets": len(bets),
            "settled_bets": len(settled),
            "wins": sum(1 for r in settled if r["pnl"] > 0),
            "invested": round(sum(r["bet"]["cost"] for r in bets), 2),
            "settled_pnl": round(settled_pnl, 2),
            "open_pnl": round(open_pnl, 2),
            "pnl": round(settled_pnl + open_pnl, 2),
        })
    return report


def account_book(account_id, name, days, resolutions, prices, all_rows):
    """
    Everything the scorecard shows for ONE paper account: the money
    figures, the value-over-time chart, the bet breakdowns and the weekly
    report cards. Each account starts with its own STARTING_BANKROLL.
    """
    days = trading.account_days(days, account_id)
    rows = [r for r in all_rows if r["account"] == account_id]
    portfolio = trading.replay(days, resolutions)
    open_bets = [r["bet"] for r in rows if r.get("bet") and "outcome" not in r and not r.get("excluded")]
    open_value = sum(b.get("value", b["cost"]) for b in open_bets)
    settled_bet_rows = [{**r["bet"], "topic": r.get("topic"), "pnl": r["pnl"]}
                        for r in rows if r.get("bet") and "pnl" in r]
    all_bets = [r["bet"] for r in rows if r.get("bet")]
    settled = portfolio["settled"]
    first = min((d.get("created_at") or "" for d in days), default=None)
    return {
        "id": account_id,
        "name": name,
        "phases": sorted({d.get("phase", "1.0") for d in days}),
        "first": first[:10] if first else None,
        "portfolio": {
            "start": config.STARTING_BANKROLL,
            "equity": portfolio["equity"],
            "cash": portfolio["cash"],
            "open_cost": portfolio["open_cost"],
            "open_bets": len(portfolio["open"]),
            "bets": len(all_bets),
            "settled_bets": len(settled),
            "wins": sum(1 for b in settled if b["pnl"] > 0),
            "pnl": round(sum(b["pnl"] for b in settled), 2),
            "staked": round(sum(b["cost"] for b in settled_bet_rows), 2),
            "fees": round(sum(b["fee"] for b in all_bets), 2),
            "unrealized": round(open_value - sum(b["cost"] for b in open_bets), 2),
            "marked_equity": round(portfolio["cash"] + open_value, 2),
        },
        "bets": scoring.bet_breakdown(settled_bet_rows),
        "bankroll": daily_bankroll(portfolio["history"], days),
        "account": account_history(days, resolutions, prices),
        "weeks": weekly_report(rows),
    }


def build_data(days, resolutions, pending=None, prices=None, now=None):
    """Everything the website needs, as one dict."""
    pending = pending or []
    now = now or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = scoring.scored_questions(days, resolutions, now=now)
    # Each settled bet's profit (the same whichever account it's in).
    pnl_by_id = {s["market_id"]: s["pnl"] for s in trading.replay(days, resolutions)["settled"]}

    all_rows = [_row(d, q, resolutions, pnl_by_id, prices) for d in days for q in d.get("questions", [])]
    # Questions Claude didn't answer still show (marked "no AI forecast").
    open_rows = [r for r in all_rows if "outcome" not in r and not r.get("excluded")]
    settled_rows = [r for r in all_rows if "outcome" in r]
    for r in settled_rows:
        if "ai_brier" in r and r["end"] and r["end"] > now[:10]:
            r["early"] = True  # settled before its deadline: joins the score then
    settled_rows.sort(key=lambda r: r["settled"], reverse=True)

    costs = [d.get("cost_usd") for d in days if d.get("cost_usd") is not None]

    # One scorecard per paper account. The current phase's account is the
    # main one on the site (and in "portfolio", "account", "bets"...).
    current = trading.account_for(config.PHASE)
    accounts = [account_book(account_id, name, days, resolutions, prices, all_rows)
                for account_id, name, _first in config.ACCOUNTS]
    accounts = [a for a in accounts if a["id"] == current or a["portfolio"]["bets"]]
    main = next(a for a in accounts if a["id"] == current)

    scored_rows = [r for r in all_rows if "ai_brier" in r and not r.get("early")]
    best, worst = scoring.best_and_worst(scored_rows)
    moving = [r for r in open_rows if r["ai"] is not None]  # open questions only
    latest_run = days[-1]["run_id"] if days else None

    return {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "repo": os.getenv("GITHUB_REPOSITORY") or DEFAULT_REPO,
        "model": config.MODEL,
        "effort": config.EFFORT,
        "settings": {
            "per_day": config.QUESTIONS_PER_DAY,
            "min_days": config.MIN_DAYS_TO_RESOLVE,
            "max_days": config.MAX_DAYS_TO_RESOLVE,
            "min_volume": config.MIN_VOLUME,
            "min_liquidity": config.MIN_LIQUIDITY,
            "max_spread": config.MAX_SPREAD,
            "min_price": config.MIN_CROWD_PRICE,
            "max_price": config.MAX_CROWD_PRICE,
            "headlines": config.HEADLINES_PER_QUESTION,
            "lookback": config.NEWS_LOOKBACK,
            "start": config.STARTING_BANKROLL,
            "min_edge": config.MIN_EDGE,
            "kelly": config.KELLY_FRACTION,
            "max_bet": config.MAX_BET_FRACTION,
            "daily_budget": config.DAILY_BUDGET_FRACTION,
            "per_story": config.MAX_BETS_PER_STORY,
            "shrink": config.SIZING_SHRINK,
            "max_edge": config.MAX_EDGE,
            "betting": config.BETTING,
            "web_search": config.WEB_SEARCH,
        },
        "stats": scoring.summary(rows),
        "phase": config.PHASE,
        "by_phase": [{"phase": p, **scoring.summary([r for r in rows if r["phase"] == p])}
                     for p in sorted({r["phase"] for r in rows})],
        "phases": phase_report(all_rows, rows),
        "unanswered": sum(1 for r in all_rows if r["ai"] is None),
        "calibration": {"ai": scoring.calibration(rows, "ai"), "crowd": scoring.calibration(rows, "crowd")},
        "topics": scoring.by_topic(rows),
        "by_gap": scoring.by_disagreement(rows),
        "running": scoring.running_scores(rows),
        "portfolio": main["portfolio"],
        "current_account": current,
        "accounts": accounts,
        "movement": scoring.movement(moving),
        "bets": main["bets"],
        "best": [_short(r) for r in best],
        "worst": [_short(r) for r in worst],
        "latest_run": latest_run,
        # The newest run's questions that have already settled (rare, but
        # the "Latest forecasts" section should still list them).
        "latest_settled": [r for r in settled_rows if r["run"] == latest_run and latest_run],
        "bankroll": main["bankroll"],
        "account": main["account"],
        "weeks": main["weeks"],
        "open": sorted(open_rows, key=lambda r: r["end"]),
        "settled": settled_rows[: config.MAX_SETTLED_ON_PAGE],
        "settled_total": len(settled_rows),
        "runs": [
            {"run": d["run_id"], "asked": d.get("created_at"), "answered": d.get("forecast_at"),
             "n": len(d.get("questions", [])), "cost": d.get("cost_usd"), "error": d.get("error"),
             "phase": d.get("phase", "1.0"), "eligible": (d.get("pick_stats") or {}).get("eligible"),
             "answered_n": sum(1 for q in d.get("questions", []) if q.get("forecast")),
             "searches": len((d.get("research") or {}).get("searches") or []) if d.get("research") else None,
             "flagged": len((d.get("research") or {}).get("flagged") or []) if d.get("research") else None}
            for d in days
        ],
        "pending": [{"run": d["run_id"], "asked": d.get("created_at"), "n": len(d.get("questions", []))}
                    for d in pending],
        "total_cost": round(sum(costs), 4),
    }


PREFIX = "window.FORECAST_DATA = "


def _same_as_saved(data, path):
    """True if the saved file has the same data (ignoring when it was built)."""
    try:
        with open(path, encoding="utf-8") as f:
            saved = json.loads(f.read().strip()[len(PREFIX):].rstrip(";"))
    except (OSError, ValueError):
        return False
    return {**saved, "generated_at": None} == {**data, "generated_at": None}


def write_data(data, path=OUTPUT_FILE):
    """Writes docs/data.js. Skips it if nothing but the time changed, so the
    repository doesn't get a pointless commit on every run. Returns True if written."""
    if _same_as_saved(data, path):
        return False
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(PREFIX)
        # Compact (no spaces) so the file stays small as the months go by.
        json.dump(data, f, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
        f.write(";\n")
    return True


INDEX_FILE = os.path.join("docs", "index.html")


def stamp_versions(index_path=INDEX_FILE):
    """
    Adds a fingerprint to the page's links to app.js and data.js, like
    "app.js?v=3f9a1c2b". The fingerprint changes whenever the file changes,
    so browsers always load the matching version instead of an old copy they
    saved earlier (an old app.js with a new page breaks the dashboard).
    Returns True if the page was updated.
    """
    try:
        with open(index_path, encoding="utf-8") as f:
            page = f.read()
    except FileNotFoundError:
        return False
    new_page = page
    for name in ("app.js", "data.js"):
        path = os.path.join(os.path.dirname(index_path), name)
        if not os.path.exists(path):
            continue
        with open(path, "rb") as f:
            fingerprint = hashlib.sha256(f.read()).hexdigest()[:10]
        new_page = re.sub(r'src="' + re.escape(name) + r'(\?v=[0-9a-f]*)?"', f'src="{name}?v={fingerprint}"', new_page)
    if new_page == page:
        return False
    with open(index_path, "w", encoding="utf-8") as f:
        f.write(new_page)
    return True


def main():
    data = build_data(storage.read_forecasts(), storage.read_resolutions(), storage.read_pending(),
                      storage.read_prices())
    wrote = write_data(data)
    stamp_versions()
    if not wrote:
        print(f"{OUTPUT_FILE} is already up to date.")
        return
    print(f"Wrote {OUTPUT_FILE}: {len(data['open'])} open, {data['settled_total']} settled, "
          f"bankroll ${data['portfolio']['equity']:,.2f}.")


if __name__ == "__main__":
    main()
