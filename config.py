"""
config.py - Every setting for the experiment, in one place.

IMPORTANT: once the experiment starts, don't change the settings marked
"FROZEN". Changing them halfway would mix two different experiments
together and make the results hard to trust. If you must change one, write
down the date and the reason in the README's "Experiment log".
"""

# ---------------------------------------------------------------------------
# The AI model (FROZEN)
# ---------------------------------------------------------------------------
# The same model is used for the whole experiment, so every forecast is
# comparable. Choices (prices per million tokens, before the 50% batch discount):
#   "claude-opus-5-5"   - best quality,  $4 in / $20 out  (roughly $2-3 a month here)
#   "claude-sonnet-5-5" - cheaper,       $2 in / $10 out  (roughly $1-1.50 a month here)
MODEL = "claude-opus-5-5"

# How hard Claude thinks before answering ("low", "medium", "high").
# Raised from "medium" to "high" on 2026-10-23 (Phase 1.2): the AI was
# trailing the market, and the whole run cost only about $1 a month, so
# there was room to let it think harder. (FROZEN)
EFFORT = "high"

# The most Claude may write in one answer, thinking included. Raised with
# the effort level so a long think can't cut the answer off. Batches have
# no time limit per request, so a big number is safe here.
MAX_TOKENS = 32000

# Price per million tokens for each model, used to log what each day cost.
# The Message Batches API charges half of these.
PRICES_PER_MILLION = {
    # cache_write: saving reading material for the next step (1.25x input);
    # cache_read: re-reading it (much cheaper than reading it fresh)
    "claude-opus-5-5": {"input": 4.00, "output": 20.00, "cache_write": 5.00, "cache_read": 0.20},
    "claude-sonnet-5-5": {"input": 2.00, "output": 10.00, "cache_write": 2.50, "cache_read": 0.10},
}
BATCH_DISCOUNT = 0.5

# ---------------------------------------------------------------------------
# Picking questions (FROZEN)
# ---------------------------------------------------------------------------
QUESTIONS_PER_DAY = 10
MIN_DAYS_TO_RESOLVE = 1     # skip questions ending in less than 1 day
MAX_DAYS_TO_RESOLVE = 30    # ...or more than 30 days away
MIN_VOLUME = 10_000         # total $ traded so far (shows people care)
MIN_LIQUIDITY = 2_000       # $ waiting in the order book (prices are meaningful)
MAX_SPREAD = 0.05           # gap between best buy and sell price (5 cents)
# Skip near-certain questions: the crowd says under 5% or over 95%.
# There's little to learn from them, and both sides would score well.
MIN_CROWD_PRICE = 0.05
MAX_CROWD_PRICE = 0.95
MIN_RULES_LENGTH = 100      # resolution rules shorter than this are too vague
MAX_PER_EVENT = 2           # e.g. at most 2 candidates from one election, ever
MAX_PER_TOPIC_PER_DAY = 3   # keeps each day's questions varied

# ---------------------------------------------------------------------------
# Research (FROZEN)
# ---------------------------------------------------------------------------
HEADLINES_PER_QUESTION = 6
NEWS_LOOKBACK = "14d"       # Google News "when:" filter: only the last 14 days

# Resolution rules longer than this are cut (at a sentence end, with a note).
# Raised from 1,500 on 2026-10-09 (Phase 1.1): the cut was hiding the
# deciding fine print on 31 of the first 76 questions. (FROZEN)
MAX_RULES_CHARS = 8000

# Which version of the experiment's rules made a forecast. Every forecast
# file records it, so results can be split before/after a logged change.
#   1.0 - Oct 2-9, 2026: the original setup
#   1.1 - Oct 10-23, 2026: wider odds filter, better news searches, full
#         rules, realistic fills, exact-10-point fix, conflict/odds-market
#         filters (see the README's experiment log)
#   1.2 - from Oct 24, 2026: high effort, a track record of its own past
#         forecasts in the prompt ("learning"), new forecasting rules,
#         searches for economists' forecasts, cautious bet sizing and a
#         fresh $1,000 paper account
#   1.3 - Nov 6 - Dec 16, 2026: no bets when the AI disagrees by more
#         than 35 points (MAX_EDGE); still the Phase 1.2 paper account
#   2.0 - from Dec 17, 2026: the AI does its own web research (with
#         betting and prediction-market sites blocked); paper betting off
PHASE = "2.0"

# ---------------------------------------------------------------------------
# Web research (Phase 2.0, FROZEN)
# ---------------------------------------------------------------------------
# The AI can search the web itself, on top of the news headlines. Over the
# first 390 questions it trailed the market, mostly (it seems) because six
# headlines are much less than traders know. This tests that idea.
WEB_SEARCH = True
SEARCHES_PER_QUESTION = 1.5     # the day's total search allowance, per question
PRICE_PER_SEARCH = 0.01         # $10 per 1,000 searches (same in batches)
# Sites that show market prices, betting odds or crowd forecasts. The AI
# can't search them, so its forecasts stay as blind as possible. (Articles
# elsewhere can still mention odds; the searches and sources are saved in
# each day's file so that can be checked.)
BLOCKED_DOMAINS = [
    "polymarket.com", "kalshi.com", "manifold.markets", "predictit.org", "metaculus.com",
    "polymarketanalytics.com", "electionbettingodds.com", "insightprediction.com",
    "gjopen.com", "goodjudgment.com", "cmegroup.com",
    "betfair.com", "smarkets.com", "oddschecker.com", "oddsshark.com", "actionnetwork.com",
    "covers.com", "sportsbookreview.com", "bet365.com", "williamhill.com", "paddypower.com",
    "ladbrokes.com", "draftkings.com", "fanduel.com", "betmgm.com",
]

# ---------------------------------------------------------------------------
# Paper trading (FROZEN) - no real money, ever
# ---------------------------------------------------------------------------
STARTING_BANKROLL = 1000.00
MIN_EDGE = 0.10             # bet only if the AI disagrees with the price by 10+ points
KELLY_FRACTION = 0.25       # bet a quarter of what the Kelly formula says (safer)
MAX_BET_FRACTION = 0.05     # never put more than 5% of the bankroll on one question
MIN_BET = 1.00              # skip bets smaller than $1
# At most this share of the available cash goes into new bets each day
# (added 2026-10-05; see the README's experiment log). Without it, the
# whole bankroll was tied up within 4 days and no new bets could be made.
DAILY_BUDGET_FRACTION = 0.10
# At most this many open bets on the same real-world story (questions that
# share a name like "Brazil" or "Gemini"; see groups.py). Added 2026-10-05.
MAX_BETS_PER_STORY = 2

# Cautious sizing (added 2026-10-23, Phase 1.2). Bets are decided and sized
# as if the AI's forecast were only this far from the market's midpoint
# toward its own number: 0.5 = halfway. So the AI must disagree by about
# 20 points before a bet is made (10 points after halving), and bets are
# smaller. The AI's own forecast is still what gets scored.
SIZING_SHRINK = 0.5

# No bet when the AI disagrees with the price we'd pay by more than this
# (added 2026-11-05, Phase 1.3). Over the first 177 settled questions, when
# the AI was 40+ points away from the market it was on the right side only
# 4 times in 16: a huge gap usually meant it had missed or misread
# something. The forecast is still made and scored; only betting is skipped.
MAX_EDGE = 0.35

# Paper betting on or off. Switched off on 2026-12-16 (Phase 2.0): over
# 390 questions, bets (made only when the AI disagreed with the market)
# lost in every phase and taught nothing new. Open bets still settle.
BETTING = False

# Separate paper accounts. Each starts with STARTING_BANKROLL, and bets
# made under a phase use that phase's account. Phase 1.2 got a fresh
# account so the new rules aren't stuck with the old account's losses.
ACCOUNTS = [
    # (account id, name shown on the site, first phase in it)
    ("original", "Original account", "1.0"),
    ("phase-1.2", "Phase 1.2+ account", "1.2"),
]

# ---------------------------------------------------------------------------
# Running the job
# ---------------------------------------------------------------------------
# How long one run waits for Claude's batch to finish before saving it as
# "pending" for the next run to pick up. Most finish in a few minutes.
BATCH_WAIT_MINUTES = 50
BATCH_POLL_SECONDS = 30

# How many settled questions to list on the website (all of them still
# count in the scores; this only keeps docs/data.js small).
MAX_SETTLED_ON_PAGE = 300

DISCLAIMER = "Research only. Paper trading with fake money. Not financial or betting advice."
