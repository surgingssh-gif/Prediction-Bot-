"""
main.py - The daily AI Forecaster run. Use it like this:

    python main.py            normal run
    python main.py --dry-run  picks today's questions and finds the news, then
                              prints what Claude WOULD be asked (no Claude
                              call, nothing saved, costs nothing)
    python main.py --force    also make a new round of forecasts if today's
                              already exist (saved as e.g. 2026-10-02-2.json)

Each run does these steps:
  1. Collect answers to any earlier batch that was still waiting
  2. Check which questions have settled, record the results, and note
     each open question's current price (for the website)
  3. If today has no forecasts yet: pick ~10 new questions, research
     each one in the news, and send them all to Claude in one batch
  4. When Claude answers: save the forecasts and make paper bets
  5. Post a short summary to Discord (optional)

If one step fails, the others still run, and the problem is noted.
PAPER TRADING ONLY: this program never places real bets.
"""

import os
import sys
from datetime import datetime, timezone

from dotenv import load_dotenv

import config
import forecaster
import groups
import learning
import markets
import news
import storage
import trading
from discord_notify import build_message, send_to_discord
from resolver import check_resolutions


# Problems that mean the bot couldn't do its main job (reach Claude, or
# check results). If any happen, the run ends with an error so GitHub shows
# a red X (and emails you) instead of a green check. The other steps, like
# saving and rebuilding the website, still run first. Added 2026-11-05 after
# a broken API key went unnoticed for four days.
SERIOUS_PROBLEMS = (
    "ANTHROPIC_API_KEY is not set",
    "Checking Claude's batch",
    "Couldn't finish the waiting batch",
    "Making today's forecasts failed",
    "Checking results failed",
)


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def place_bets(day, forecasts, fetch=None, asks_for=None):
    """
    Adds Claude's forecasts to the day's questions and decides on paper bets.

    Prices are looked up again right now, because a real trader could only
    trade after the forecast arrived. (The score comparison still uses the
    crowd's price from when the questions were sent, since that's when the
    AI's news was gathered: same information, same moment.)
    """
    fetch = fetch or markets.fetch_market
    asks_for = asks_for or markets.fetch_asks
    # Only this phase's paper account counts: its cash, open bets and
    # today's spending. (Phase 1.2 started a fresh account; see config.py.)
    account = trading.account_for(day.get("phase", config.PHASE))
    past_days = trading.account_days(storage.read_forecasts(), account)
    portfolio = trading.replay(past_days, storage.read_resolutions())
    equity, cash = portfolio["equity"], portfolio["cash"]
    # Today's spending limit, by the calendar day the bets are actually
    # placed (UTC). Every run that places bets today shares it, including a
    # late batch from yesterday that finishes today.
    today = now_iso()[:10]
    spent_today = sum(q["bet"]["cost"] for d in past_days if (d.get("forecast_at") or "")[:10] == today
                      for q in d.get("questions", []) if q.get("bet"))
    budget = trading.daily_budget(cash, spent_today)
    for q in day["questions"]:
        q["forecast"] = forecasts.get(q["market_id"])
        q["bet"] = None
        if not q["forecast"]:
            q["bet_note"] = "Claude gave no forecast for this question."
            continue
        market = None
        try:
            market = fetch(q["market_id"])
            live = markets.snapshot(market)
            if market.get("closed"):
                # It ended before the answer arrived, so it can't count fairly.
                q["excluded"] = "The market closed before the forecast arrived."
                q["bet_note"] = "Market already closed."
                continue
        except Exception as e:
            print(f"Couldn't get live prices for {q['market_id']} ({e}); using the earlier prices.")
            live = q["snapshot"]
        q["trade_snapshot"] = live
        if not config.BETTING:
            q["bet_note"] = "Paper betting is switched off (since Dec 16, 2026)."
            continue
        args = (q["forecast"]["probability"], live["best_bid"], live["best_ask"], live["fee_rate"], equity, cash)
        bet, note = trading.decide_bet(*args)
        if bet:
            # Fill it like a real order, from the shares actually on offer.
            tokens = markets.token_ids(market) if market else None
            asks = None
            if tokens:
                try:
                    asks = asks_for(tokens[0] if bet["side"] == "YES" else tokens[1])
                except Exception as e:
                    print(f"Couldn't read the order book for {q['market_id']} ({e}); using the best price.")
            bet, note = trading.decide_bet(*args, asks=asks)
        q["bet"], q["bet_note"] = bet, note

    # Don't pile onto one story: at most MAX_BETS_PER_STORY open bets on
    # related questions. The biggest disagreements get first pick.
    holding = list(portfolio["open"])
    candidates = sorted((q for q in day["questions"] if q.get("bet")), key=lambda q: -q["bet"]["gap_pts"])
    for q in candidates:
        same_story = [h for h in holding if groups.related(q, h)]
        if len(same_story) >= config.MAX_BETS_PER_STORY:
            q["bet"] = None
            q["bet_note"] = (f"Skipped: already {len(same_story)} open bets on the same story "
                             f"(limit {config.MAX_BETS_PER_STORY}).")
        else:
            holding.append(q)

    # Shrink the day's bets together if they'd go over today's budget.
    bets = [q["bet"] for q in day["questions"] if q.get("bet")]
    trading.fit_to_budget(bets, budget)
    for q in day["questions"]:
        bet = q.get("bet")
        if bet and bet.pop("dropped", False):
            q["bet"] = None
            q["bet_note"] = ("No cash left for new bets today; it's all in open bets." if budget < config.MIN_BET
                             else "Too small after fitting the day's bets into the daily budget.")
        elif bet and "scaled" in bet:
            q["bet_note"] += f" Scaled to {bet['scaled'] * 100:.0f}% to fit the daily budget of ${budget:,.2f}."
    day["budget"] = round(budget, 2)
    day["account"] = account
    return day


def finish_batch(client, day, problems, wait_minutes=0):
    """
    Checks a submitted batch. If Claude has answered, saves the day's
    forecasts (and bets) for good and removes the "pending" file.
    Returns the saved day, or None if it's still waiting.
    """
    try:
        if not forecaster.wait_for_batch(client, day["batch_id"], minutes=wait_minutes):
            print(f"Batch for {day['run_id']} is still processing; the next run will check again.")
            return None
        # The same request that was sent, in case a paused reply needs continuing.
        params = forecaster.request_params(day["questions"], day.get("date") or day["run_id"][:10],
                                           day.get("track_record"))
        forecasts, info = forecaster.collect_results(client, day["batch_id"], day["questions"], params)
    except forecaster.ForecastFailed as e:
        # Keep an honest record: the questions are saved with no forecasts
        # and are never retried (a retry wouldn't be a first, blind guess).
        problems.append(f"Claude's forecasts for {day['run_id']} failed: {e}")
        day["forecast_at"] = now_iso()
        day["error"] = str(e)
        for q in day["questions"]:
            q["forecast"], q["bet"] = None, None
    except Exception as e:
        # Couldn't reach Anthropic: leave it pending and try next run.
        problems.append(f"Checking Claude's batch for {day['run_id']} failed: {e}")
        return None
    else:
        day.update(info)
        place_bets(day, forecasts)
    storage.save_forecast(day)
    storage.delete_pending(day["run_id"])
    return day


def start_new_run(client, date_str, problems, dry_run=False):
    """Picks today's questions, researches them and sends them to Claude."""
    events = markets.fetch_events()
    pick_stats = {}
    questions = markets.pick_questions(events, storage.already_forecast(), stats=pick_stats)
    print(f"Picked {len(questions)} questions from {len(events)} Polymarket events. "
          f"Eligible by topic: {pick_stats.get('eligible')}")
    if not questions:
        problems.append("No questions passed today's filters.")
        return None

    news_failures = 0
    for q in questions:
        try:
            found = news.fetch_news(q)
            q["news"], q["news_query"] = found["headlines"], found["query"]
        except Exception as e:
            print(f"News search failed for {q['market_id']}: {e}")
            q["news"], q["news_error"] = [], type(e).__name__
            news_failures += 1
    if news_failures:
        problems.append(f"News search failed for {news_failures} of {len(questions)} questions.")

    # The AI's own track record so far (forecasts and results only, never
    # market prices), so it can learn from its past mistakes.
    track_record = None
    try:
        track_record = learning.track_record(storage.read_forecasts(), storage.read_resolutions())
    except Exception as e:
        problems.append(f"Couldn't build the AI's track record ({type(e).__name__}); forecasting without it.")

    if dry_run:
        print("\n----- DRY RUN: this is what Claude would see (nothing sent or saved) -----\n")
        print(forecaster.build_prompt(questions, date_str, track_record))
        print("\n----- Crowd prices (hidden from Claude) -----")
        for q in questions:
            print(f"{q['snapshot']['crowd'] * 100:5.1f}%  [{q['topic']}] {q['question']}")
        return None

    day = {
        "run_id": storage.new_run_id(date_str),
        "date": date_str,
        "created_at": now_iso(),
        "model": config.MODEL,
        "effort": config.EFFORT,
        "phase": config.PHASE,
        "pick_stats": pick_stats,
        # Saved so the record shows exactly what the AI was told about itself.
        "track_record": track_record,
        "questions": questions,
    }
    day["batch_id"] = forecaster.submit_batch(client, questions, date_str, custom_id=day["run_id"],
                                              track_record=track_record)
    # Saved straight away, so a crash can't lose the batch.
    storage.save_pending(day)
    print(f"Sent {len(questions)} questions to Claude (batch {day['batch_id']}). Waiting...")
    return finish_batch(client, day, problems, wait_minutes=config.BATCH_WAIT_MINUTES)


def main():
    dry_run = "--dry-run" in sys.argv
    force = "--force" in sys.argv

    # Keys come from .env on your computer, or GitHub Secrets on Actions.
    load_dotenv()
    api_key = os.getenv("ANTHROPIC_API_KEY")
    webhook_url = (os.getenv("DISCORD_WEBHOOK_URL") or "").strip()
    date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")  # dates are in UTC
    problems = []

    if dry_run:
        start_new_run(None, date_str, problems, dry_run=True)
        for p in problems:
            print(f"Problem: {p}")
        return

    client = forecaster.make_client(api_key) if api_key else None
    if not client:
        problems.append("ANTHROPIC_API_KEY is not set, so no forecasts were made.")

    # --- Step 1: earlier batches that were still waiting ---------------------
    finished = []
    if client:
        for day in storage.read_pending():
            try:
                saved = finish_batch(client, day, problems)
            except Exception as e:
                # One broken pending file mustn't stop every later step.
                problems.append(f"Couldn't finish the waiting batch {day.get('run_id')}: {type(e).__name__}")
                continue
            if saved:
                finished.append(saved)

    # --- Step 2: check results ------------------------------------------------
    resolutions = storage.read_resolutions()
    newly_settled = []
    try:
        prices = storage.read_prices()
        newly_settled, failures = check_resolutions(storage.read_forecasts(), resolutions, prices)
        storage.save_resolutions(resolutions)
        storage.save_prices(prices)
        print(f"{len(newly_settled)} question(s) settled since the last run.")
        if failures:
            problems.append(f"Couldn't check {failures} question(s) on Polymarket; will retry next run.")
    except Exception as e:
        problems.append(f"Checking results failed: {e}")

    # --- Step 3: today's new questions ----------------------------------------
    # GitHub starts scheduled runs late (sometimes hours), so the workflow has
    # several start times. The first one makes today's forecasts; the others
    # only do steps 1-2. --force makes an extra round anyway.
    if client and (force or not storage.run_ids_for(date_str)):
        try:
            saved = start_new_run(client, date_str, problems)
            if saved:
                finished.append(saved)
        except Exception as e:
            problems.append(f"Making today's forecasts failed: {e}")
    elif client:
        print(f"Already forecast for {date_str}. (Use --force for an extra round.)")

    # --- Step 4: tell Discord -------------------------------------------------
    for p in problems:
        print(f"Problem: {p}")
    if finished or newly_settled or problems:
        message = build_message(finished, newly_settled, resolutions, problems)
        if not webhook_url:
            print("\n(DISCORD_WEBHOOK_URL not set, so here's the summary instead.)\n" + message)
        else:
            try:
                send_to_discord(webhook_url, message)
            except Exception as e:
                # Only the error type: the full error text can contain the secret webhook link.
                status = getattr(getattr(e, "response", None), "status_code", None)
                print(f"Sending to Discord failed ({status or type(e).__name__}).\n{message}")

    # --- Step 5: a red X on GitHub if the main job failed ---------------------
    serious = [p for p in problems if p.startswith(SERIOUS_PROBLEMS)]
    if serious:
        print(f"::error::{serious[0]}")
        sys.exit(1)


if __name__ == "__main__":
    main()
