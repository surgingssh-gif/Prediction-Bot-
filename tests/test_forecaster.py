"""
Tests that run WITHOUT any API keys or internet. They swap the real
Polymarket / Google News / Claude / Discord calls for fake ones.

Run them with:  python -m pytest
"""

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

# Let the tests import main.py, markets.py, etc. from the project folder.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import build_site
import config
import discord_notify
import forecaster
import groups
import learning
import main
import markets
import news
import scoring
import storage
import trading
from resolver import check_resolutions, record_price

NOW = datetime(2026, 10, 2, 12, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Fake data
# ---------------------------------------------------------------------------

def fake_market(market_id="1", days=10, bid=0.40, ask=0.42, volume=50_000, **extra):
    market = {
        "id": market_id,
        "question": f"Will thing {market_id} happen?",
        "description": "This market resolves Yes if thing happens by the date, per official sources. " * 3,
        "outcomes": '["Yes", "No"]',
        "outcomePrices": f'["{(bid + ask) / 2}", "{1 - (bid + ask) / 2}"]',
        "endDate": (NOW + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "active": True,
        "closed": False,
        "acceptingOrders": True,
        "volumeNum": volume,
        "liquidityNum": 10_000,
        "volume24hr": volume / 10,
        "bestBid": bid,
        "bestAsk": ask,
        "feesEnabled": True,
        "feeSchedule": {"rate": 0.04},
        "clobTokenIds": f'["yes-{market_id}", "no-{market_id}"]',
    }
    market.update(extra)
    return market


def live_market(market_id="1", **extra):
    """
    A fake market that ends 10 days from the REAL current time. The full
    daily-run tests use the real clock, so their markets must always be in
    the future (otherwise these tests would start failing as time passes).
    """
    end = (datetime.now(timezone.utc) + timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return fake_market(market_id, endDate=end, **extra)


def fake_event(event_id="e1", tags=("politics",), markets_list=None, title="Some event"):
    return {
        "id": event_id,
        "title": title,
        "slug": f"event-{event_id}",
        "tags": [{"slug": t} for t in tags],
        "markets": markets_list if markets_list is not None else [fake_market()],
    }


def fake_question(market_id="1", crowd=0.40, topic="Politics"):
    q = markets.make_question(fake_event(), fake_market(market_id), topic)
    q["snapshot"]["crowd"] = crowd
    q["news"] = [{"title": "Big news", "source": "Reuters", "published": "2026-10-01", "summary": "", "link": "x"}]
    return q


def fake_day(run_id, questions, forecast_at="2026-10-02T13:00:00Z"):
    return {"run_id": run_id, "date": run_id[:10], "created_at": "2026-10-02T12:00:00Z",
            "forecast_at": forecast_at, "model": config.MODEL, "questions": questions}


# ---------------------------------------------------------------------------
# Picking questions
# ---------------------------------------------------------------------------

def test_topics_skip_sports_and_crypto():
    assert markets.topic_for(["politics", "elections"]) == "Politics"
    assert markets.topic_for(["economy", "fed-rates"]) == "Economy"
    assert markets.topic_for(["sports", "politics"]) is None      # skip wins
    assert markets.topic_for(["crypto", "economy"]) is None
    assert markets.topic_for(["random-unknown-tag"]) is None


@pytest.mark.parametrize("change, reason", [
    ({"days": 0.5}, "ends in"),
    ({"days": 45}, "ends in"),
    ({"volume": 500}, "too little volume"),
    ({"bid": 0.97, "ask": 0.98}, "nearly certain"),
    ({"bid": 0.30, "ask": 0.50}, "spread"),
    ({"description": "Short."}, "too short"),
    ({"closed": True}, "not open"),
    ({"outcomes": '["Lula", "Bolsonaro"]'}, "yes/no"),
    ({"question": "Will Anthropic have the best AI model?"}, "own company"),
])
def test_market_filters(change, reason):
    assert markets.market_problem(fake_market(), NOW) is None
    assert reason in markets.market_problem(fake_market(**change), NOW)


def test_pick_questions_respects_caps_and_history():
    events = [
        fake_event("e1", ["politics"], [fake_market(str(i)) for i in range(1, 5)]),   # 4 markets in one event
        fake_event("e2", ["economy"], [fake_market("10")]),
        fake_event("e3", ["sports"], [fake_market("20")]),                            # skipped
    ]
    picked = markets.pick_questions(events, already_forecast={"1": "e1"}, now=NOW)
    ids = [q["market_id"] for q in picked]
    assert "1" not in ids          # forecast before
    assert "20" not in ids         # sports
    assert sum(1 for q in picked if q["event_id"] == "e1") == config.MAX_PER_EVENT - 1  # one already used
    assert "10" in ids


def test_crowd_price_is_midpoint():
    assert markets.crowd_price(fake_market(bid=0.40, ask=0.44)) == 0.42


@pytest.mark.parametrize("prices, closed, expected", [
    ('["1", "0"]', True, 1),
    ('["0", "1"]', True, 0),
    ('["0.5", "0.5"]', True, "void"),
    ('["0.7", "0.3"]', True, None),    # closed but not final yet
    ('["1", "0"]', False, None),       # still open
])
def test_resolution(prices, closed, expected):
    assert markets.resolution({"closed": closed, "outcomePrices": prices}) == expected


# ---------------------------------------------------------------------------
# News
# ---------------------------------------------------------------------------

RSS = """<?xml version="1.0"?><rss><channel>
<item><title>Fed holds rates steady - Reuters</title><source>Reuters</source>
<pubDate>Thu, 01 Oct 2026 13:00:00 GMT</pubDate><link>https://a</link>
<description>&lt;a href="x"&gt;Fed holds rates steady&lt;/a&gt;</description></item>
<item><title>Polymarket traders bet on a cut - CoinDesk</title><source>CoinDesk</source>
<pubDate>Thu, 01 Oct 2026 12:00:00 GMT</pubDate><link>https://b</link></item>
<item><title>Rate hike odds slip to 40% - CNBC</title><source>CNBC</source><link>https://c</link></item>
<item><title>Traders flip to a hold - Kalshi News</title><source>Kalshi News</source><link>https://d</link></item>
<item><title>Jobs report surprises - AP</title><source>AP</source><link>https://e</link></item>
</channel></rss>"""


def test_news_drops_headlines_that_leak_market_prices():
    headlines = news.parse_rss(RSS, limit=10)
    titles = [h["title"] for h in headlines]
    assert titles == ["Fed holds rates steady", "Jobs report surprises"]
    assert headlines[0]["source"] == "Reuters"
    assert headlines[0]["published"] == "2026-10-01"
    assert headlines[0]["summary"] == ""  # it only repeated the title


def test_news_query_is_short_and_uses_the_option():
    q = {"question": "Will the Fed cut rates after the October 2026 meeting?", "option": "", "event_title": ""}
    assert news.build_query(q) == "Fed cut rates meeting"       # no dates or filler
    q2 = {"question": "Will Lula win?", "option": "Lula", "event_title": "Brazil Presidential Election"}
    assert news.build_queries(q2) == ["Lula win", "Brazil Presidential Election Lula"]


# ---------------------------------------------------------------------------
# Claude (faked)
# ---------------------------------------------------------------------------

def test_prompt_never_shows_the_market_price():
    q = fake_question(crowd=0.4321)
    q["snapshot"].update(best_bid=0.4211, best_ask=0.4433)
    prompt = forecaster.build_prompt([q], "2026-10-02")
    for secret in ("0.4321", "43.21", "0.4211", "0.4433", "43%", "polymarket.com"):
        assert secret not in prompt
    assert "Q1" in prompt and q["question"] in prompt and "Big news" in prompt


def test_parse_forecasts_clamps_and_matches_ids():
    questions = [fake_question("a"), fake_question("b")]
    text = json.dumps({"forecasts": [
        {"id": "Q1", "probability_pct": 100, "reasoning": "Sure thing."},
        {"id": "q2", "probability_pct": 0, "reasoning": "No way."},
        {"id": "Q9", "probability_pct": 50, "reasoning": "Unknown id."},
    ]})
    result = forecaster.parse_forecasts(text, questions)
    assert result == {"a": {"probability": 0.99, "reasoning": "Sure thing."},
                      "b": {"probability": 0.01, "reasoning": "No way."}}


class FakeBatches:
    """Stands in for client.messages.batches."""

    def __init__(self, answer=None, stop_reason="end_turn", status="ended", kind="succeeded"):
        self.answer, self.stop_reason, self.status, self.kind = answer, stop_reason, status, kind
        self.created = []

    def create(self, requests):
        self.created.append(requests)
        return SimpleNamespace(id=f"batch_{len(self.created)}")

    def retrieve(self, batch_id):
        return SimpleNamespace(processing_status=self.status)

    def results(self, batch_id):
        message = SimpleNamespace(
            stop_reason=self.stop_reason,
            model=config.MODEL,
            content=[SimpleNamespace(type="text", text=json.dumps(self.answer or {"forecasts": []}))],
            usage=SimpleNamespace(input_tokens=8000, output_tokens=5000),
        )
        yield SimpleNamespace(custom_id="x", result=SimpleNamespace(type=self.kind, message=message))


def fake_client(**kwargs):
    return SimpleNamespace(messages=SimpleNamespace(batches=FakeBatches(**kwargs)))


def test_collect_results_reads_answers_and_cost():
    questions = [fake_question("a")]
    client = fake_client(answer={"forecasts": [{"id": "Q1", "probability_pct": 70, "reasoning": "R"}]})
    forecasts, info = forecaster.collect_results(client, "batch_1", questions)
    assert forecasts["a"]["probability"] == 0.70
    assert info["usage"] == {"input_tokens": 8000, "output_tokens": 5000, "web_searches": 0}
    assert info["cost_usd"] > 0


def test_collect_results_reports_refusal():
    with pytest.raises(forecaster.ForecastFailed, match="declined"):
        forecaster.collect_results(fake_client(stop_reason="refusal"), "b", [fake_question()])


def test_request_uses_frozen_model_and_json_schema(monkeypatch):
    monkeypatch.setattr(config, "WEB_SEARCH", False)   # how requests looked before Phase 2.0
    request = forecaster.make_request([fake_question()], "2026-10-02", "2026-10-02")
    assert request["params"]["model"] == config.MODEL
    assert request["params"]["output_config"]["format"]["type"] == "json_schema"
    assert "tools" not in request["params"]


# ---------------------------------------------------------------------------
# Paper trading
# ---------------------------------------------------------------------------

def test_fee_matches_polymarket_table():
    # Polymarket's docs: 100 shares at $0.50 with a 0.07 rate cost $1.75 in fees.
    assert round(100 * trading.fee_per_share(0.50, 0.07), 2) == 1.75
    assert round(100 * trading.fee_per_share(0.10, 0.07), 2) == 0.63


def test_kelly():
    assert trading.kelly_fraction(0.6, 0.5) == pytest.approx(0.2)
    assert trading.kelly_fraction(0.4, 0.5) == 0.0


def test_bet_yes_when_ai_is_higher():
    bet, note = trading.decide_bet(0.70, 0.48, 0.50, 0.04, equity=1000, cash=1000, shrink=1)
    assert bet["side"] == "YES" and bet["price"] == 0.50
    assert bet["cost"] <= 1000 * config.MAX_BET_FRACTION + 0.01   # capped at 5%
    assert bet["cost"] == pytest.approx(bet["stake"] + bet["fee"], abs=0.02)
    assert "YES" in note


def test_bet_no_when_ai_is_lower():
    bet, _ = trading.decide_bet(0.20, 0.40, 0.42, 0.0, equity=1000, cash=1000, shrink=1)
    assert bet["side"] == "NO" and bet["price"] == pytest.approx(0.60)


def test_no_bet_when_gap_is_small():
    bet, note = trading.decide_bet(0.55, 0.48, 0.50, 0.04, equity=1000, cash=1000)
    assert bet is None and "under" in note


def test_no_bet_when_out_of_cash():
    bet, _ = trading.decide_bet(0.90, 0.48, 0.50, 0.04, equity=1000, cash=0.50)
    assert bet is None


def test_payouts():
    yes = {"side": "YES", "shares": 10}
    no = {"side": "NO", "shares": 10}
    assert trading.payout(yes, 1) == 10 and trading.payout(yes, 0) == 0
    assert trading.payout(no, 0) == 10 and trading.payout(no, 1) == 0
    assert trading.payout(yes, "void") == 5


def test_replay_bankroll():
    q1, q2 = fake_question("a"), fake_question("b")
    q1["bet"] = {"side": "YES", "shares": 100, "cost": 42.0, "fee": 1.0}
    q2["bet"] = {"side": "NO", "shares": 50, "cost": 30.0, "fee": 0.5}
    days = [fake_day("2026-10-02", [q1, q2])]
    resolutions = {"a": {"outcome": 1, "resolved_at": "2026-10-05T00:00:00Z"}}
    result = trading.replay(days, resolutions, starting=1000)
    # a won: 1000 - 42 - 30 + 100 = 1028 cash; b still open (30 at cost)
    assert result["cash"] == 1028.0
    assert result["equity"] == 1058.0
    assert [q["market_id"] for q in result["open"]] == ["b"]
    assert result["settled"][0]["pnl"] == 58.0


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------

def test_brier_examples():
    assert scoring.brier(0.8, 1) == pytest.approx(0.04)
    assert scoring.brier(0.8, 0) == pytest.approx(0.64)


def test_summary_and_calibration():
    rows = [
        {"ai": 0.9, "crowd": 0.6, "outcome": 1},
        {"ai": 0.2, "crowd": 0.4, "outcome": 0},
        {"ai": 0.7, "crowd": 0.5, "outcome": 0},
    ]
    for r in rows:
        r["ai_brier"], r["crowd_brier"] = scoring.brier(r["ai"], r["outcome"]), scoring.brier(r["crowd"], r["outcome"])
    s = scoring.summary(rows)
    assert s["n"] == 3
    assert s["ai_brier"] == pytest.approx((0.01 + 0.04 + 0.49) / 3, abs=1e-4)
    assert s["crowd_brier"] == pytest.approx((0.16 + 0.16 + 0.25) / 3, abs=1e-4)
    assert s["ai_closer"] == 2 and s["crowd_closer"] == 1
    assert s["ci_low"] is None        # only 3 separate stories: too few for a range
    cal = scoring.calibration(rows, "ai")
    assert [c["bin"] for c in cal] == [2, 7, 9]
    assert scoring.summary([]) == {"n": 0}


def test_void_and_excluded_questions_are_not_scored():
    q1, q2, q3 = fake_question("a"), fake_question("b"), fake_question("c")
    for q in (q1, q2, q3):
        q["forecast"] = {"probability": 0.6, "reasoning": ""}
    q3["excluded"] = "closed early"
    resolutions = {m: {"outcome": o, "resolved_at": "2026-10-05T00:00:00Z"}
                   for m, o in (("a", 1), ("b", "void"), ("c", 0))}
    rows = scoring.scored_questions([fake_day("2026-10-02", [q1, q2, q3])], resolutions, now="2026-12-01T00:00:00Z")
    assert [r["market_id"] for r in rows] == ["a"]


def test_check_resolutions_adds_results_without_touching_forecasts():
    q = fake_question("a")
    q["forecast"] = {"probability": 0.3, "reasoning": "R"}
    days = [fake_day("2026-10-02", [q])]
    before = json.dumps(days, sort_keys=True)
    resolutions = {}
    settled_market = {"closed": True, "outcomePrices": '["0", "1"]', "closedTime": "2026-10-04 18:46:00.2+00"}
    newly, failures = check_resolutions(days, resolutions, fetch=lambda _id: settled_market)
    assert newly == ["a"] and failures == 0
    assert resolutions["a"]["outcome"] == 0
    assert resolutions["a"]["resolved_at"] == "2026-10-04T18:46:00Z"
    assert json.dumps(days, sort_keys=True) == before


# ---------------------------------------------------------------------------
# The whole daily run, with everything faked
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def no_internet(monkeypatch):
    """Makes sure no test can reach the real internet by accident."""
    def blocked(*args, **kwargs):
        raise RuntimeError("Tests must not use the internet")
    monkeypatch.setattr("requests.get", blocked)
    monkeypatch.setattr("requests.post", blocked)


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    """Runs in an empty temporary folder with fake Polymarket and news."""
    monkeypatch.chdir(tmp_path)
    events = [fake_event("e1", ["politics"], [live_market("1"), live_market("2", bid=0.20, ask=0.22)]),
              fake_event("e2", ["economy"], [live_market("3")])]
    monkeypatch.setattr(markets, "fetch_events", lambda: events)
    by_id = {m["id"]: m for e in events for m in e["markets"]}
    monkeypatch.setattr(markets, "fetch_market", lambda market_id: by_id[market_id])
    monkeypatch.setattr(news, "fetch_news",
                        lambda q: {"headlines": [{"title": "Headline", "source": "AP"}], "query": "q"})
    # A fake order book: plenty of shares at 2 cents above the best price.
    monkeypatch.setattr(markets, "fetch_asks", lambda token_id: [(0.43, 5_000), (0.60, 5_000)])
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fake-key")
    monkeypatch.delenv("DISCORD_WEBHOOK_URL", raising=False)
    monkeypatch.setattr(main, "load_dotenv", lambda: None)
    return tmp_path


def run_main(monkeypatch, client, *args):
    monkeypatch.setattr(forecaster, "make_client", lambda key: client)
    monkeypatch.setattr(sys, "argv", ["main.py", *args])
    main.main()


ANSWER = {"forecasts": [
    {"id": "Q1", "probability_pct": 75, "reasoning": "Strong evidence."},
    {"id": "Q2", "probability_pct": 42, "reasoning": "Close call."},
    {"id": "Q3", "probability_pct": 10, "reasoning": "Unlikely."},
]}


def test_daily_run_saves_forecasts_and_bets(workspace, monkeypatch):
    monkeypatch.setattr(config, "BETTING", True)   # tests the betting rules (off since Phase 2.0)
    run_main(monkeypatch, fake_client(answer=ANSWER))
    files = list((workspace / "data" / "forecasts").glob("*.json"))
    assert len(files) == 1
    day = json.loads(files[0].read_text())
    assert day["model"] == config.MODEL
    assert all(q["forecast"] for q in day["questions"])
    assert any(q["bet"] for q in day["questions"])          # 75% vs ~41% crowd -> a bet
    assert not list((workspace / "data" / "pending").glob("*.json"))


def test_second_run_same_day_does_not_forecast_again(workspace, monkeypatch):
    client = fake_client(answer=ANSWER)
    run_main(monkeypatch, client)
    run_main(monkeypatch, client)
    assert len(client.messages.batches.created) == 1
    assert len(list((workspace / "data" / "forecasts").glob("*.json"))) == 1


def test_force_adds_a_new_round_without_overwriting(workspace, monkeypatch):
    client = fake_client(answer=ANSWER)
    run_main(monkeypatch, client)
    run_main(monkeypatch, client, "--force")
    # All 3 questions were already used, so the forced round finds nothing new.
    assert len(client.messages.batches.created) == 1
    assert storage.new_run_id(datetime.now(timezone.utc).strftime("%Y-%m-%d")).endswith("-2")


def test_unfinished_batch_is_kept_pending_then_collected(workspace, monkeypatch):
    monkeypatch.setattr(config, "BATCH_WAIT_MINUTES", 0)
    client = fake_client(answer=ANSWER, status="in_progress")
    run_main(monkeypatch, client)
    assert len(list((workspace / "data" / "pending").glob("*.json"))) == 1
    assert not (workspace / "data" / "forecasts").exists()
    client.messages.batches.status = "ended"
    run_main(monkeypatch, client)
    assert len(list((workspace / "data" / "forecasts").glob("*.json"))) == 1
    assert not list((workspace / "data" / "pending").glob("*.json"))
    assert len(client.messages.batches.created) == 1        # not re-sent


def test_refused_batch_is_recorded_not_retried(workspace, monkeypatch):
    client = fake_client(stop_reason="refusal")
    run_main(monkeypatch, client)
    day = json.loads(next((workspace / "data" / "forecasts").glob("*.json")).read_text())
    assert "declined" in day["error"]
    assert all(q["forecast"] is None for q in day["questions"])


def test_forecast_files_are_never_overwritten(workspace):
    storage.save_forecast({"run_id": "2026-10-02", "questions": []})
    with pytest.raises(FileExistsError):
        storage.save_forecast({"run_id": "2026-10-02", "questions": []})


def test_dry_run_saves_nothing(workspace, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["main.py", "--dry-run"])
    main.main()
    out = capsys.readouterr().out
    assert "DRY RUN" in out and "Crowd prices (hidden from Claude)" in out
    assert not (workspace / "data").exists()


# ---------------------------------------------------------------------------
# Website data and Discord
# ---------------------------------------------------------------------------

def test_site_data_is_compact_and_complete(tmp_path):
    q1, q2 = fake_question("a"), fake_question("b")
    q1["forecast"] = {"probability": 0.8, "reasoning": "R"}
    q2["forecast"] = {"probability": 0.3, "reasoning": "R"}
    q1["bet"] = {"side": "YES", "price": 0.42, "shares": 50, "stake": 21, "fee": 0.5, "cost": 21.5, "gap_pts": 38}
    days = [fake_day("2026-10-02", [q1, q2])]
    resolutions = {"a": {"outcome": 1, "resolved_at": "2026-10-05T00:00:00Z"}}
    data = build_site.build_data(days, resolutions, now="2026-12-01T00:00:00Z")
    assert data["stats"]["n"] == 1
    assert [r["id"] for r in data["open"]] == ["b"]
    assert data["settled"][0]["pnl"] == 28.5
    original = next(a for a in data["accounts"] if a["id"] == "original")   # fake days have no phase
    assert original["portfolio"]["equity"] == 1028.5
    path = tmp_path / "data.js"
    build_site.write_data(data, path=str(path))
    text = path.read_text()
    assert text.startswith("window.FORECAST_DATA = {") and ", " not in text[:200]
    # Rebuilding with only a new time doesn't rewrite the file.
    assert build_site.write_data({**data, "generated_at": "later"}, path=str(path)) is False
    assert build_site.write_data({**data, "total_cost": 1.0}, path=str(path)) is True


def test_discord_message_has_disclaimer_and_splits(workspace):
    message = discord_notify.build_message([], [], {}, ["Something failed"])
    assert message.endswith(f"_{config.DISCLAIMER}_")
    long = "\n".join(["x" * 150] * 40) + f"\n_{config.DISCLAIMER}_"
    chunks = discord_notify.split_message(long)
    assert len(chunks) > 1
    assert all(len(c) <= discord_notify.DISCORD_LIMIT for c in chunks)
    assert all(c.endswith(f"_{config.DISCLAIMER}_") for c in chunks)   # every piece


# ---------------------------------------------------------------------------
# Live prices and analysis
# ---------------------------------------------------------------------------

def test_record_price_keeps_one_point_per_day():
    prices = {}
    record_price(prices, "a", fake_market(bid=0.40, ask=0.42), "2026-10-03")
    record_price(prices, "a", fake_market(bid=0.50, ask=0.52), "2026-10-03")   # same day: replaced
    record_price(prices, "a", fake_market(bid=0.60, ask=0.62), "2026-10-04")
    assert prices == {"a": [["2026-10-03", 0.51], ["2026-10-04", 0.61]]}


def test_results_check_records_prices_only_for_open_markets():
    q1, q2 = fake_question("a"), fake_question("b")
    for q in (q1, q2):
        q["forecast"] = {"probability": 0.6, "reasoning": "R"}
    live = {"a": fake_market("a", bid=0.45, ask=0.47),
            "b": {"closed": True, "outcomePrices": '["1", "0"]', "closedTime": "2026-10-04 00:00:00+00"}}
    prices = {}
    check_resolutions([fake_day("2026-10-02", [q1, q2])], {}, prices, fetch=live.get, today="2026-10-03")
    assert prices == {"a": [["2026-10-03", 0.46]]}


def test_crowd_movement_toward_the_ai():
    questions = [
        {"ai": 0.70, "crowd": 0.50, "latest": 0.60},   # +10 toward
        {"ai": 0.20, "crowd": 0.50, "latest": 0.55},   # -5 away
        {"ai": 0.51, "crowd": 0.50, "latest": 0.90},   # AI basically agreed: skipped
        {"ai": 0.90, "crowd": 0.50, "latest": None},   # no newer price: skipped
    ]
    assert scoring.movement(questions) == {"n": 2, "toward": 1, "away": 1, "avg_pts": 2.5}
    assert scoring.movement([]) == {"n": 0}


def test_bet_breakdown_groups():
    bets = [
        {"gap_pts": 12, "side": "YES", "topic": "Tech", "cost": 50, "pnl": 30},
        {"gap_pts": 25, "side": "NO", "topic": "Tech", "cost": 50, "pnl": -50},
        {"gap_pts": 40, "side": "NO", "topic": "Politics", "cost": 40, "pnl": 10},
    ]
    result = scoring.bet_breakdown(bets)
    assert [g["label"] for g in result["by_gap"]] == ["10-20 points", "20-30 points", "30+ points"]
    no = next(g for g in result["by_side"] if g["label"] == "Bought NO")
    assert no == {"label": "Bought NO", "n": 2, "wins": 1, "pnl": -40, "roi": -44.4}
    assert result["by_topic"][0]["label"] == "Tech"


def test_site_shows_live_value_blend_and_sparkline():
    q1, q2 = fake_question("a", crowd=0.40), fake_question("b", crowd=0.50)
    q1["forecast"] = {"probability": 0.70, "reasoning": "R"}
    q2["forecast"] = {"probability": 0.90, "reasoning": "R"}
    q1["bet"] = {"side": "YES", "price": 0.42, "shares": 100, "stake": 42, "fee": 1, "cost": 43, "gap_pts": 28}
    days = [fake_day("2026-10-02", [q1, q2])]
    resolutions = {"b": {"outcome": 1, "resolved_at": "2026-10-05T00:00:00Z"}}
    prices = {"a": [["2026-10-03", 0.50], ["2026-10-04", 0.55]]}
    data = build_site.build_data(days, resolutions, prices=prices, now="2026-12-01T00:00:00Z")
    open_row = data["open"][0]
    assert open_row["latest"] == 0.55
    assert open_row["spark"] == [["2026-10-02", 0.40], ["2026-10-03", 0.50], ["2026-10-04", 0.55]]
    assert open_row["bet"]["value"] == 55.0              # 100 YES shares at 55 cents
    original = next(a for a in data["accounts"] if a["id"] == "original")
    assert original["portfolio"]["unrealized"] == 12.0
    assert data["stats"]["blend_brier"] == pytest.approx(0.09, abs=1e-4)   # (0.7 - 1)^2
    assert data["movement"]["toward"] == 1
    assert [r["id"] for r in data["best"]] == ["b"]      # AI 90% beat crowd 50% on a YES
    assert data["latest_run"] == "2026-10-02"


def test_account_value_uses_each_days_market_price():
    q1, q2 = fake_question("a"), fake_question("b")
    q1["bet"] = {"side": "YES", "price": 0.40, "shares": 100, "cost": 41.0, "fee": 1, "gap_pts": 20}
    q2["bet"] = {"side": "NO", "price": 0.60, "shares": 50, "cost": 30.5, "fee": 0.5, "gap_pts": 15}
    days = [fake_day("2026-10-02", [q1, q2], forecast_at="2026-10-02T13:00:00Z")]
    resolutions = {"b": {"outcome": 0, "resolved_at": "2026-10-04T00:00:00Z"}}   # NO won: pays $50
    prices = {"a": [["2026-10-03", 0.50]], "b": [["2026-10-03", 0.30]]}
    points = build_site.account_history(days, resolutions, prices, today="2026-10-04")
    cash = 1000 - 41.0 - 30.5
    assert points == [
        {"date": "2026-10-02", "value": round(cash + 41.0 + 30.5, 2)},       # no prices yet: at cost
        {"date": "2026-10-03", "value": round(cash + 100 * 0.50 + 50 * 0.70, 2)},
        {"date": "2026-10-04", "value": round(cash + 50 + 100 * 0.50, 2)},  # b settled
    ]



def test_daily_budget():
    assert trading.daily_budget(cash=1000, spent_today=0) == pytest.approx(100)
    assert trading.daily_budget(cash=940, spent_today=60) == pytest.approx(40)    # 10% of 1000, minus 60
    assert trading.daily_budget(cash=0, spent_today=0) == 0


def test_fit_to_budget_scales_all_bets_equally():
    a, _ = trading.decide_bet(0.80, 0.48, 0.50, 0.04, equity=1000, cash=1000)
    b, _ = trading.decide_bet(0.20, 0.48, 0.50, 0.04, equity=1000, cash=1000)
    c, _ = trading.decide_bet(0.75, 0.38, 0.40, 0.04, equity=1000, cash=1000)
    before = [a["cost"], b["cost"], c["cost"]]
    kept = trading.fit_to_budget([a, b, c], budget=60)
    assert len(kept) == 3
    assert sum(x["cost"] for x in kept) <= 60
    ratios = [x["cost"] / old for x, old in zip(kept, before)]
    assert max(ratios) - min(ratios) < 0.01             # same proportion for every bet
    assert a["cost"] == pytest.approx(a["stake"] + a["fee"], abs=0.02)


def test_fit_to_budget_leaves_small_days_alone_and_drops_with_no_cash():
    a, _ = trading.decide_bet(0.80, 0.48, 0.50, 0.04, equity=1000, cash=1000)
    cost = a["cost"]
    assert trading.fit_to_budget([a], budget=1000) == [a] and a["cost"] == cost
    assert trading.fit_to_budget([a], budget=0) == [] and a["dropped"]


def test_daily_run_respects_the_budget(workspace, monkeypatch):
    monkeypatch.setattr(config, "BETTING", True)   # tests the betting rules (off since Phase 2.0)
    run_main(monkeypatch, fake_client(answer=ANSWER))
    day = json.loads(next((workspace / "data" / "forecasts").glob("*.json")).read_text())
    spent = sum(q["bet"]["cost"] for q in day["questions"] if q["bet"])
    assert 0 < spent <= config.STARTING_BANKROLL * config.DAILY_BUDGET_FRACTION
    assert day["budget"] == pytest.approx(100)



def _q(event_title, question, option=""):
    return {"event_title": event_title, "question": question, "option": option}


def test_related_questions_share_a_name():
    lula = _q("Brazil Presidential Election", "Will Luiz Inácio Lula da Silva win the 2026 Brazilian presidential election?", "Lula")
    second = _q("Brazil Presidential Election First Round: 2nd Place", "Will Flávio Bolsonaro finish in second place?", "Flávio Bolsonaro")
    flavio = _q("Brazil Presidential Election First Round Winner", "Will Flavio Bolsonaro win the most votes in the first round?")
    bulgaria = _q("Bulgaria Presidential Election", "Will Iliana Iotova win the next Bulgarian presidential election?")
    fed = _q("Fed Decision in October?", "Will the Fed cut rates after the October 2026 meeting?")
    ecb = _q("ECB Interest Rates: October 2026", "Will the ECB announce no change at the October 2026 meeting?")
    assert groups.related(lula, second) and groups.related(second, flavio)   # "Flávio" = "Flavio"
    assert not groups.related(lula, bulgaria)        # "presidential election" alone doesn't count
    assert not groups.related(fed, ecb)              # "October", "rates" don't count
    assert "brazil" in groups.key_names(lula) and "election" not in groups.key_names(lula)


def test_bets_capped_per_story(workspace, monkeypatch):
    monkeypatch.setattr(config, "BETTING", True)   # tests the betting rules (off since Phase 2.0)
    # Three markets about the same story ("Gemini"); the AI disagrees with all three.
    events = [fake_event(f"e{i}", ["tech"], [live_market(str(i))], title="Next Google Gemini model released by...?")
              for i in range(1, 4)]
    monkeypatch.setattr(markets, "fetch_events", lambda: events)
    by_id = {m["id"]: m for e in events for m in e["markets"]}
    monkeypatch.setattr(markets, "fetch_market", lambda market_id: by_id[market_id])
    answer = {"forecasts": [{"id": f"Q{i}", "probability_pct": p, "reasoning": "R"}
                            for i, p in ((1, 66), (2, 76), (3, 72))]}
    run_main(monkeypatch, fake_client(answer=answer))
    day = json.loads(next((workspace / "data" / "forecasts").glob("*.json")).read_text())
    bets = {q["market_id"]: q["bet"] for q in day["questions"]}
    assert sum(1 for b in bets.values() if b) == config.MAX_BETS_PER_STORY
    assert bets["1"] is None                          # smallest disagreement is the one skipped
    skipped = next(q for q in day["questions"] if q["market_id"] == "1")
    assert "same story" in skipped["bet_note"]



def test_weekly_report_cards():
    rows = [
        {"q": "A", "asked": "2026-10-05T13:00:00Z", "bet": {"cost": 50}, "pnl": 30.0},     # Mon, settled win
        {"q": "B", "asked": "2026-10-07T13:00:00Z", "bet": {"cost": 50}, "pnl": -50.0},    # Wed, settled loss
        {"q": "C", "asked": "2026-10-08T13:00:00Z", "bet": {"cost": 40, "value": 52}},     # open, +12 today
        {"q": "D", "asked": "2026-10-02T13:00:00Z", "bet": {"cost": 50, "value": 45}},     # previous week
        {"q": "E", "asked": "2026-10-06T13:00:00Z"},                                        # no bet
    ]
    weeks = build_site.weekly_report(rows)
    assert [w["week"] for w in weeks] == ["2026-10-05", "2026-09-28"]
    this = weeks[0]
    assert (this["bets"], this["settled"], this["wins"]) == (3, 2, 1)
    assert this["settled_pnl"] == -20.0 and this["open_pnl"] == 12.0
    assert this["return_pct"] == -20.0 and this["grade"] == "D"
    assert this["best"]["q"] == "A" and this["worst"]["q"] == "B"
    assert weeks[1]["grade"] is None                     # nothing settled yet



def test_page_links_carry_a_version_fingerprint(tmp_path):
    (tmp_path / "app.js").write_text("console.log(1)")
    (tmp_path / "data.js").write_text("window.FORECAST_DATA = {};")
    page = tmp_path / "index.html"
    page.write_text('<script src="data.js"></script><script src="app.js"></script>')
    assert build_site.stamp_versions(str(page)) is True
    first = page.read_text()
    assert 'src="app.js?v=' in first and 'src="data.js?v=' in first
    assert build_site.stamp_versions(str(page)) is False          # nothing changed
    (tmp_path / "app.js").write_text("console.log(2)")
    assert build_site.stamp_versions(str(page)) is True
    assert page.read_text() != first                              # new fingerprint


# ---------------------------------------------------------------------------
# Phase 1.1 changes (2026-10-09)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("headline", [
    "Fed officials wash away market bets on a December cut",
    "Options Traders Give Nvidia a 50% Chance of a Record High",
    "Traders now see a rate cut as likely",
    "A December hike is now fully priced in",
    "Polymarket bettors back Lula",
    "CME FedWatch shows 70% probability of a cut",
    "Odds of a shutdown jump",
    "Markets expect the ECB to hold",
])
def test_headlines_that_leak_market_odds_are_dropped(headline):
    assert news.is_leaky(headline)


@pytest.mark.parametrize("headline", [
    "Fed holds rates steady",
    "Lula leads new Datafolha poll",
    "Apple unveils new iPhone",
    "ECB's Lagarde says inflation is easing",
    "Jobs report surprises economists",
    "Senate passes funding bill",
])
def test_normal_headlines_are_kept(headline):
    assert not news.is_leaky(headline)


def test_headlines_must_name_the_questions_subject():
    q = {"question": "Will Apple be the largest company by market cap?", "option": "", "event_title": ""}
    assert news.is_relevant({"title": "Apple shares hit a record"}, q)
    assert not news.is_relevant({"title": "Microsoft shares hit a record"}, q)


def test_fetch_news_uses_backup_search_and_limits_each_source(monkeypatch):
    results = {
        "Lula win": [{"title": f"Lula story {i}", "source": "Same Site"} for i in range(5)],
        "Brazil Presidential Election Lula": [{"title": "Lula campaign rally", "source": "Other"}],
    }
    monkeypatch.setattr(news, "_search", lambda query: results[query])
    q = {"question": "Will Lula win?", "option": "Lula", "event_title": "Brazil Presidential Election"}
    found = news.fetch_news(q, limit=8)
    assert [h["title"] for h in found["headlines"]] == ["Lula story 0", "Lula story 1", "Lula campaign rally"]
    assert found["query"] == "Lula win | Brazil Presidential Election Lula"


def test_long_rules_are_shortened_at_a_sentence_and_marked():
    rules = "First sentence here. " * 50
    trimmed = forecaster.trim_rules(rules, limit=100)
    assert len(trimmed) < 160 and "[rules shortened:" in trimmed
    assert trimmed.split(" [rules")[0].endswith(".")
    assert forecaster.trim_rules("Short rules.", limit=100) == "Short rules."


def test_prompt_says_when_the_news_search_failed():
    q = fake_question()
    q["news"], q["news_error"] = [], "ConnectionError"
    assert "news search failed" in forecaster.build_prompt([q], "2026-10-02")
    del q["news_error"]
    assert "found no matching headlines" in forecaster.build_prompt([q], "2026-10-02")


def test_exactly_ten_point_gap_counts():
    # 0.60 - 0.50 is 0.0999... in computer maths; it must still count as 10.
    bet, note = trading.decide_bet(0.50, 0.60, 0.602, 0.0, 1000, 1000, shrink=1)
    assert bet and bet["side"] == "NO" and bet["gap_pts"] == 10.0


def test_small_gap_note_explains_why():
    bet, note = trading.decide_bet(0.50, 0.45, 0.47, 0.0, 1000, 1000)
    assert bet is None and "under the 10-point minimum" in note


def test_order_book_fill_walks_up_and_stops_at_the_limit():
    asks = [(0.40, 10), (0.45, 10), (0.70, 1000)]
    shares, stake, fees, levels = trading.fill_order(100, asks, 0.0, limit_price=0.50)
    assert shares == 20 and stake == pytest.approx(8.5) and levels == 2   # never pays 70 cents


def test_bet_is_filled_from_the_order_book():
    asks = [(0.42, 20), (0.45, 1000)]
    bet, _ = trading.decide_bet(0.75, 0.40, 0.42, 0.0, 1000, 1000, asks=asks)
    assert bet["fill"] == "order book" and bet["levels"] == 2
    assert 0.42 < bet["price"] < 0.45 and bet["top_price"] == 0.42


def test_no_bet_when_the_book_is_too_thin():
    bet, note = trading.decide_bet(0.75, 0.40, 0.42, 0.0, 1000, 1000, asks=[(0.75, 1000)])
    assert bet is None and "Not enough shares" in note


def test_questions_about_odds_and_the_ais_own_company_are_skipped():
    odds = fake_market(question="Will the Democrats' odds be above 60%?")
    assert markets.market_problem(odds, NOW) == "resolves on betting odds"
    assert markets.event_conflict(fake_event(tags=("ai",), title="Best AI model end of October?",
                                             markets_list=[fake_market(groupItemTitle="Anthropic")]))
    assert markets.event_conflict(fake_event(tags=("claude",)))
    assert not markets.event_conflict(fake_event(title="Fed decision in October"))
    assert markets.topic_for(["politics", "derivatives"]) is None
    assert markets.topic_for(["tech", "gaming"]) is None


def test_only_settled_questions_past_their_deadline_are_scored():
    q = fake_question("a")
    q["forecast"] = {"probability": 0.6, "reasoning": ""}
    resolutions = {"a": {"outcome": 1, "resolved_at": "2026-10-05T00:00:00Z"}}
    days = [fake_day("2026-10-02", [q])]
    assert scoring.scored_questions(days, resolutions, now="2026-10-06T00:00:00Z") == []   # before deadline
    assert len(scoring.scored_questions(days, resolutions, now="2026-12-01T00:00:00Z")) == 1
    data = build_site.build_data(days, resolutions, now="2026-10-06T00:00:00Z")
    assert data["stats"]["n"] == 0 and data["settled"][0]["early"] is True


def test_questions_from_one_story_count_once_for_the_range():
    def row(event, diff, question):
        return {"event_id": event, "question": question, "end_date": "2026-10-20T00:00:00Z",
                "option": "", "event_title": "", "ai_brier": 0.1 + diff, "crowd_brier": 0.1}
    same = [row("e1", -0.05, f"Will thing {i} happen?") for i in range(6)]
    assert len(set(scoring.story_ids(same))) == 1
    assert scoring.summary(same)["stories"] == 1 and scoring.summary(same)["ci_low"] is None
    names = ["Apple", "Tesla", "Lula", "Ukraine", "Nvidia", "Rhine"]
    diffs = [-0.05, -0.02, 0.01, -0.04, 0.0, -0.03]
    separate = [row(f"e{i}", d, f"Will {n} make news?") for i, (n, d) in enumerate(zip(names, diffs))]
    s = scoring.summary(separate)
    assert s["stories"] == 6 and s["ci_low"] < s["diff"] < s["ci_high"]


def test_unanswered_questions_are_shown_but_not_scored():
    q1, q2 = fake_question("a"), fake_question("b")
    q1["forecast"] = {"probability": 0.8, "reasoning": "R"}
    q2["forecast"] = None
    resolutions = {"a": {"outcome": 1, "resolved_at": "2026-10-05T00:00:00Z"},
                   "b": {"outcome": 0, "resolved_at": "2026-10-05T00:00:00Z"}}
    data = build_site.build_data([fake_day("2026-10-02", [q1, q2])], resolutions, now="2026-12-01T00:00:00Z")
    assert data["stats"]["n"] == 1 and data["unanswered"] == 1
    b = next(r for r in data["settled"] if r["id"] == "b")
    assert b["ai"] is None and "ai_brier" not in b


def test_movement_counts_open_questions_only():
    q1, q2 = fake_question("a", crowd=0.40), fake_question("b", crowd=0.40)
    for q in (q1, q2):
        q["forecast"] = {"probability": 0.70, "reasoning": "R"}
    resolutions = {"b": {"outcome": 1, "resolved_at": "2026-10-05T00:00:00Z"}}
    prices = {"a": [["2026-10-03", 0.50]], "b": [["2026-10-04", 0.99]]}
    data = build_site.build_data([fake_day("2026-10-02", [q1, q2])], resolutions, prices=prices,
                                 now="2026-12-01T00:00:00Z")
    assert data["movement"]["n"] == 1


def test_daily_budget_is_shared_by_every_run_on_the_same_day(workspace, monkeypatch):
    # A bet placed earlier today (by another run) counts against today's budget.
    today = main.now_iso()[:10]
    old = fake_question("x")
    old["forecast"] = {"probability": 0.9, "reasoning": "R"}
    old["bet"] = {"side": "YES", "price": 0.42, "shares": 200, "stake": 84, "fee": 16, "cost": 100, "gap_pts": 48}
    storage.save_forecast({**fake_day("2026-10-01", [old], forecast_at=f"{today}T01:00:00Z"), "phase": config.PHASE})
    q = fake_question("1")
    day = main.place_bets({"questions": [q]}, {"1": {"probability": 0.9, "reasoning": "R"}})
    assert day["budget"] == pytest.approx(0.0)   # 10% of $1,000 was already used today
    assert q["bet"] is None


def test_results_are_split_by_phase():
    old, new = fake_question("a"), fake_question("b")
    for q in (old, new):
        q["forecast"] = {"probability": 0.8, "reasoning": "R"}
    old["bet"] = {"side": "YES", "price": 0.42, "shares": 50, "stake": 21, "fee": 0.5, "cost": 21.5, "gap_pts": 38}
    day_old = fake_day("2026-10-02", [old])                     # no "phase": the original rules
    day_new = {**fake_day("2026-10-10", [new]), "phase": "1.1"}
    resolutions = {"a": {"outcome": 1, "resolved_at": "2026-10-05T00:00:00Z"}}
    data = build_site.build_data([day_old, day_new], resolutions, now="2026-12-01T00:00:00Z")
    phases = {p["phase"]: p for p in data["phases"]}
    assert phases["1.0"]["bets"] == 1 and phases["1.0"]["pnl"] == 28.5
    assert phases["1.0"]["accuracy"]["n"] == 1
    assert phases["1.1"]["bets"] == 0 and phases["1.1"]["questions"] == 1 and phases["1.1"]["pnl"] == 0


# ---------------------------------------------------------------------------
# Phase 1.2 changes (2026-10-23)
# ---------------------------------------------------------------------------

def test_cautious_sizing_counts_half_the_disagreement():
    # Market 40-42 (midpoint 41%), AI says 70%: bets are based on 55.5%.
    assert trading.cautious_prob(0.70, 0.40, 0.42, shrink=0.5) == pytest.approx(0.555)
    bet, note = trading.decide_bet(0.70, 0.40, 0.42, 0.0, 1000, 1000, shrink=0.5)
    assert bet["side"] == "YES" and bet["gap_pts"] == 28.0 and bet["edge_pts"] == 13.5
    assert bet["sized_on"] == 0.555 and "cautious" in note
    full, _ = trading.decide_bet(0.70, 0.40, 0.42, 0.0, 1000, 1000, shrink=1)
    assert bet["kelly_full"] < full["kelly_full"] / 2       # sized much smaller (before the 5% cap)
    # A 15-point disagreement is only 7.5 after halving: no bet.
    none, note = trading.decide_bet(0.57, 0.40, 0.42, 0.0, 1000, 1000, shrink=0.5)
    assert none is None and "cautious sizing" in note


def test_phases_use_their_own_paper_account():
    assert trading.account_for("1.0") == "original" and trading.account_for("1.1") == "original"
    assert trading.account_for("1.2") == "phase-1.2" and trading.account_for("1.10") == "phase-1.2"
    old = {"phase": "1.1", "questions": []}
    new = {"phase": "1.2", "questions": []}
    assert trading.account_days([old, new], "phase-1.2") == [new]


def test_new_phase_bets_from_a_fresh_account(workspace, monkeypatch):
    monkeypatch.setattr(config, "BETTING", True)   # tests the betting rules (off since Phase 2.0)
    # The original account has spent everything; the new phase still has $1,000.
    spent = fake_question("x")
    spent["forecast"] = {"probability": 0.9, "reasoning": "R"}
    spent["bet"] = {"side": "YES", "price": 0.42, "shares": 2380, "stake": 1000, "fee": 0, "cost": 1000, "gap_pts": 48}
    storage.save_forecast({**fake_day("2026-10-01", [spent]), "phase": "1.1"})
    q = fake_question("1")
    day = main.place_bets({"phase": "1.2", "questions": [q]}, {"1": {"probability": 0.75, "reasoning": "R"}})
    assert day["account"] == "phase-1.2" and day["budget"] == pytest.approx(100.0)
    assert q["bet"] is not None


def test_site_shows_each_account_separately():
    old, new = fake_question("a"), fake_question("b")
    for q in (old, new):
        q["forecast"] = {"probability": 0.8, "reasoning": "R"}
        q["bet"] = {"side": "YES", "price": 0.42, "shares": 50, "stake": 21, "fee": 0.5, "cost": 21.5, "gap_pts": 38}
    days = [fake_day("2026-10-02", [old]), {**fake_day("2026-10-23", [new]), "phase": "1.2"}]
    resolutions = {"a": {"outcome": 1, "resolved_at": "2026-10-05T00:00:00Z"}}
    data = build_site.build_data(days, resolutions, now="2026-12-01T00:00:00Z")
    accounts = {a["id"]: a for a in data["accounts"]}
    assert data["current_account"] == "phase-1.2" and data["portfolio"] == accounts["phase-1.2"]["portfolio"]
    assert accounts["original"]["portfolio"]["equity"] == 1028.5
    assert accounts["phase-1.2"]["portfolio"]["cash"] == 978.5 and accounts["phase-1.2"]["portfolio"]["open_bets"] == 1
    assert {r["id"]: r["account"] for r in data["open"] + data["settled"]} == {"a": "original", "b": "phase-1.2"}


def past_forecasts(results):
    """Fake settled forecasts: a list of (AI probability, outcome)."""
    questions, resolutions = [], {}
    for i, (prob, outcome) in enumerate(results):
        q = fake_question(f"m{i}")
        q["question"] = f"Will thing {i} happen?"
        q["end_date"] = "2026-10-10T00:00:00Z"
        q["forecast"] = {"probability": prob, "reasoning": "R"}
        questions.append(q)
        resolutions[f"m{i}"] = {"outcome": outcome, "resolved_at": "2026-10-10T00:00:00Z"}
    return [fake_day("2026-10-02", questions)], resolutions


def test_track_record_shows_the_ais_own_results_but_no_prices():
    days, resolutions = past_forecasts([(0.05, 1)] * 3 + [(0.05, 0)] * 2 + [(0.6, 1)] * 5 + [(0.8, 0)] * 2)
    for q in days[0]["questions"]:
        q["snapshot"]["crowd"] = 0.4321                    # a market price that must never appear
    text = learning.track_record(days, resolutions, now="2026-11-01T00:00:00Z")
    assert "under 10%: it happened 3 times out of 5" in text
    assert "70-90%: it happened 0 times out of 2" in text
    assert "too low" in text                               # said 31% on average, 67% happened
    assert "You said 5%; it happened." in text             # a biggest miss
    assert "43" not in text and "market price" not in text.lower()
    # Too few settled questions: nothing to learn from yet.
    few_days, few_res = past_forecasts([(0.5, 1)] * 3)
    assert learning.track_record(few_days, few_res, now="2026-11-01T00:00:00Z") is None


def test_track_record_waits_for_the_deadline():
    days, resolutions = past_forecasts([(0.5, 1)] * 12)
    assert learning.track_record(days, resolutions, now="2026-10-05T00:00:00Z") is None


def test_track_record_goes_into_the_prompt_and_the_record(workspace, monkeypatch):
    monkeypatch.setattr(learning, "track_record", lambda days, res: "=== Your track record so far ===\nTEST")
    client = fake_client(answer=ANSWER)
    run_main(monkeypatch, client)
    prompt = client.messages.batches.created[0][0]["params"]["messages"][0]["content"]
    assert "Your track record so far" in prompt and prompt.index("TEST") < prompt.index("=== Q1 ===")
    day = json.loads(next((workspace / "data" / "forecasts").glob("*.json")).read_text())
    assert day["track_record"].endswith("TEST") and day["phase"] == config.PHASE


def test_economic_questions_also_search_for_economists_forecasts(monkeypatch):
    q = {"question": "Will monthly inflation increase by 0.3% in October?", "topic": "Economy", "option": "", "event_title": ""}
    queries = news.build_queries(q)
    assert queries[1] == "monthly inflation increase October economists forecast"
    results = {
        queries[0]: [{"title": f"Inflation story {i}", "source": f"Site {i}"} for i in range(6)],
        queries[1]: [{"title": "Economists see inflation steady", "source": "Reuters"}],
    }
    monkeypatch.setattr(news, "_search", lambda query: results[query])
    found = news.fetch_news(q, limit=6)
    titles = [h["title"] for h in found["headlines"]]
    assert len(titles) == 5 and titles[-1] == "Economists see inflation steady"   # 4 + room kept for it
    assert not news.is_economic({"question": "Will Lula win?", "topic": "Politics"})


def test_one_failed_search_keeps_the_other_headlines(monkeypatch):
    q = {"question": "Will Lula win?", "option": "Lula", "event_title": "Brazil Presidential Election"}
    def search(query):
        if query == "Lula win":
            raise RuntimeError("Google hiccup")
        return [{"title": "Lula campaign rally", "source": "AP"}]
    monkeypatch.setattr(news, "_search", search)
    assert [h["title"] for h in news.fetch_news(q)["headlines"]] == ["Lula campaign rally"]
    monkeypatch.setattr(news, "_search", lambda query: (_ for _ in ()).throw(RuntimeError("down")))
    with pytest.raises(RuntimeError):
        news.fetch_news(q)


# ---------------------------------------------------------------------------
# Phase 1.3 changes (2026-11-05)
# ---------------------------------------------------------------------------

def test_no_bet_when_the_disagreement_is_huge():
    # Market 40-42: the AI saying 80% is a 38-point gap, over the 35-point limit.
    bet, note = trading.decide_bet(0.80, 0.40, 0.42, 0.0, 1000, 1000)
    assert bet is None and "over the 35-point limit" in note
    bet, _ = trading.decide_bet(0.77, 0.40, 0.42, 0.0, 1000, 1000)   # 35 points exactly: still allowed
    assert bet is not None
    bet, note = trading.decide_bet(0.05, 0.45, 0.47, 0.0, 1000, 1000)  # 40 points the other way
    assert bet is None and "limit" in note


def test_phase_1_3_still_uses_the_phase_1_2_account():
    assert trading.account_for("1.3") == "phase-1.2"


def test_run_shows_a_red_x_when_claude_cannot_be_reached(workspace, monkeypatch):
    client = fake_client(answer=ANSWER)
    def broken(**kwargs):
        raise RuntimeError("Error code: 401 - invalid x-api-key")
    client.messages.batches.create = broken
    with pytest.raises(SystemExit) as stop:
        run_main(monkeypatch, client)
    assert stop.value.code == 1
    # Nothing was forecast, and the run ended with an error (a red X on GitHub).
    assert not list((workspace / "data" / "forecasts").glob("*.json"))


def test_run_is_green_when_only_minor_things_fail(workspace, monkeypatch):
    monkeypatch.setattr(news, "fetch_news", lambda q: (_ for _ in ()).throw(RuntimeError("Google down")))
    run_main(monkeypatch, fake_client(answer=ANSWER))   # no SystemExit: news is optional
    assert len(list((workspace / "data" / "forecasts").glob("*.json"))) == 1


# ---------------------------------------------------------------------------
# Phase 2.0 changes (2026-12-16): web research, betting off
# ---------------------------------------------------------------------------

def test_request_lets_the_ai_search_the_web_but_not_betting_sites():
    questions = [fake_question(str(i)) for i in range(7)]
    for q in questions:
        q["snapshot"]["crowd"] = 0.4321
    params = forecaster.make_request(questions, "2026-12-17", "2026-12-17")["params"]
    tool = params["tools"][0]
    assert tool["type"] == "web_search_20260318" and tool["name"] == "web_search"
    assert tool["max_uses"] == 11                                    # 1.5 per question, rounded up
    assert {"polymarket.com", "kalshi.com", "metaculus.com"} <= set(tool["blocked_domains"])
    assert "format" not in params["output_config"]                   # JSON at the end of the reply instead
    assert "Never search for, use or mention prediction-market prices" in params["system"]
    prompt = params["messages"][0]["content"]
    assert "up to 11 web searches" in prompt and "43" not in prompt  # still blind to the price


def text(t, **extra):
    return SimpleNamespace(type="text", text=t, **extra)


def research_reply(stop_reason="end_turn", answer_parts=None, searches=2):
    """A fake reply with two searches, their results, and the JSON answer
    split over several text pieces (as citations do)."""
    answer_parts = answer_parts if answer_parts is not None else [
        'Notes first. {"forecasts": [{"id": "Q1", "probability_pct": 64, ',
        '"reasoning": "The October data came in hot."}]}',
    ]
    content = [
        SimpleNamespace(type="server_tool_use", name="web_search", id="s1", input={"query": "October CPI release"}),
        SimpleNamespace(type="web_search_tool_result", tool_use_id="s1", content=[
            SimpleNamespace(url="https://www.bls.gov/cpi", title="CPI News Release", page_age="Dec 10, 2026"),
            SimpleNamespace(url="https://news.example.com/a", title="Traders now see a 70% chance of a hike", page_age=None),
        ]),
        text("I found the release. "),
    ] + [text(p, citations=[]) for p in answer_parts]
    return SimpleNamespace(stop_reason=stop_reason, model=config.MODEL, content=content,
                           usage=SimpleNamespace(input_tokens=20000, output_tokens=3000,
                                                 server_tool_use=SimpleNamespace(web_search_requests=searches)))


def research_client(first, after=None):
    """A fake client whose batch returns `first`; a paused reply continues with `after`."""
    batches = FakeBatches()
    batches.results = lambda batch_id: iter([SimpleNamespace(custom_id="x", result=SimpleNamespace(type="succeeded", message=first))])
    resumed = []

    class Stream:
        def __init__(self, **params):
            resumed.append(params)
        def __enter__(self):
            return self
        def __exit__(self, *exc):
            return False
        def get_final_message(self):
            return after

    return SimpleNamespace(messages=SimpleNamespace(batches=batches, stream=Stream)), resumed


def test_reply_with_web_research_is_read_and_recorded():
    client, _ = research_client(research_reply())
    forecasts, info = forecaster.collect_results(client, "b", [fake_question("a")], params={})
    assert forecasts["a"] == {"probability": 0.64, "reasoning": "The October data came in hot."}
    assert info["usage"]["web_searches"] == 2
    tokens_only = forecaster.estimate_cost({"input_tokens": 20000, "output_tokens": 3000})
    assert info["cost_usd"] == pytest.approx(tokens_only + 0.02)    # plus $10 per 1,000 searches
    research = info["research"]
    assert research["searches"] == ["October CPI release"]
    assert [s["url"] for s in research["sources"]] == ["https://www.bls.gov/cpi", "https://news.example.com/a"]
    assert research["flagged"] == ["Traders now see a 70% chance of a hike"]   # possible odds leak, logged


def test_paused_research_is_continued():
    paused = research_reply(stop_reason="pause_turn", answer_parts=[])
    done = SimpleNamespace(stop_reason="end_turn", model=config.MODEL,
                           content=[text('{"forecasts": [{"id": "Q1", "probability_pct": 30, "reasoning": "R"}]}')],
                           usage=SimpleNamespace(input_tokens=1000, output_tokens=500, server_tool_use=None))
    client, resumed = research_client(paused, done)
    params = {"model": config.MODEL, "messages": [{"role": "user", "content": "Q"}]}
    forecasts, info = forecaster.collect_results(client, "b", [fake_question("a")], params=params)
    assert forecasts["a"]["probability"] == 0.30
    # The paused reply was sent back unchanged so Claude could carry on.
    assert resumed[0]["messages"][-1] == {"role": "assistant", "content": paused.content}
    assert info["usage_resumed"]["input_tokens"] == 1000


def test_pause_without_the_request_fails_cleanly():
    client, _ = research_client(research_reply(stop_reason="pause_turn", answer_parts=[]))
    with pytest.raises(forecaster.ForecastFailed, match="paused"):
        forecaster.collect_results(client, "b", [fake_question("a")])


def test_json_answer_is_found_after_research_notes():
    text_ = 'Example {"x": 1}. Final: {"forecasts": [{"id": "Q1", "probability_pct": 5, "reasoning": "R"}]}'
    assert forecaster.extract_json(text_)["forecasts"][0]["probability_pct"] == 5
    with pytest.raises(ValueError):
        forecaster.extract_json("I could not decide.")


def test_no_paper_bets_while_betting_is_off(workspace, monkeypatch):
    run_main(monkeypatch, fake_client(answer=ANSWER))
    day = json.loads(next((workspace / "data" / "forecasts").glob("*.json")).read_text())
    assert all(q["forecast"] for q in day["questions"])               # still forecast and scored
    assert not any(q["bet"] for q in day["questions"])
    assert all("switched off" in q["bet_note"] for q in day["questions"])


def test_research_requests_use_caching_and_cache_costs_count():
    params = forecaster.make_request([fake_question()], "2026-12-18", "2026-12-18")["params"]
    assert params["cache_control"] == {"type": "ephemeral"}
    plain = forecaster.estimate_cost({"input_tokens": 100_000, "output_tokens": 0})
    cached = forecaster.estimate_cost({"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 100_000})
    assert cached == pytest.approx(plain * 0.05)                    # re-reading costs 5% on this model
    reply = SimpleNamespace(usage=SimpleNamespace(input_tokens=10, output_tokens=5, server_tool_use=None,
                                                  cache_creation_input_tokens=300, cache_read_input_tokens=9000))
    assert forecaster._usage(reply) == {"input_tokens": 10, "output_tokens": 5, "web_searches": 0,
                                        "cache_write_tokens": 300, "cache_read_tokens": 9000}
