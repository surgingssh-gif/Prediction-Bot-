"""
forecaster.py - Asks Claude for a probability on each of today's questions.

All of the day's questions go into ONE request, sent through the Message
Batches API. A batch is processed "when there's room" (usually within
minutes, at most 24 hours) and costs half price. Since this is a daily job,
waiting is fine.

The forecast is BLIND: Claude sees the question, its rules and the news,
but never the market price. That way it can't just copy the crowd.
"""

import json
import math
import time
from datetime import datetime, timezone

import anthropic
from anthropic.types.message_create_params import MessageCreateParamsNonStreaming
from anthropic.types.messages.batch_create_params import Request

import config
import news

SYSTEM_PROMPT = """You are a careful forecaster taking part in a research \
experiment that tests whether an AI can predict real-world events as well as \
prediction markets do. For each question, give the probability that it \
resolves "Yes".

How to forecast well:
- Read the resolution rules closely. The question resolves exactly as the \
rules say, including edge cases, sources and deadlines, not by its headline.
- Start from a base rate (how often things like this happen), then adjust \
for the specific evidence in the news.
- Mind the deadline. Count the days left. Things usually change more slowly \
than headlines suggest, so the status quo often wins over short windows.
- Your training data has a cutoff. Trust the dated headlines provided over \
your memory for anything recent, and don't assume facts you can't see.
- Some questions in a set are related (for example, two candidates in the \
same election). Keep your answers consistent with each other.
- Be calibrated: when you say 70%, it should happen about 7 times in 10. Use \
the full range when the evidence is strong, but avoid 0% and 100%; anything \
can happen.
- You will not be shown any market prices or betting odds, and you should \
not try to guess them. Give your own independent judgment.
- The headlines come from a short news search, so they can miss things. A \
missing headline usually reflects the search's limits, not proof that \
nothing happened. Finding no news is weak evidence either way.
- Ask who controls the outcome. If one person or company can make it happen \
whenever they choose (a rename, an announcement, a product launch), judge \
their stated plans and track record, not just the lack of news.
- Avoid going below 5% or above 95% unless the outcome is essentially \
decided already (for example, the result has been officially announced).
- Before adjusting for the news, think about how often this kind of thing \
happens in general, and say so in your reasoning.
- You may be shown your own track record from earlier questions in this \
experiment. Use it to correct any pattern of mistakes (for example, being \
too sure things won't happen), but judge each new question on its own \
evidence.

Return exactly one forecast for every question, using its id, with your \
probability as a whole-number percent from 1 to 99 and 2-4 plain-English \
sentences of reasoning that a general reader could follow, naming the key \
evidence."""

# Added to the instructions when the AI can search the web (Phase 2.0).
RESEARCH_RULES = """

Web research: you can search the web before you answer. Use it to check \
the latest facts each question turns on: official announcements, released \
data, schedules, polls, filings. Your searches for the day are limited (the \
message says how many), so spend them where they matter most.
Never search for, use or mention prediction-market prices, betting odds or \
crowd forecasts (Polymarket, Kalshi, Metaculus, bookmakers, "traders see a \
70% chance", and so on). If a page shows them, ignore them. This experiment \
tests your own judgment against the market, so the market's view must not \
reach your answer.

When your research is done, end your reply with only a JSON object in \
exactly this form, with one entry per question and nothing after it:
{"forecasts": [{"id": "Q1", "probability_pct": 62, "reasoning": "..."}]}"""

# The exact JSON shape we want back. The API guarantees Claude's answer
# matches it, so we don't have to guess how to read it.
OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "forecasts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "probability_pct": {"type": "integer"},
                    "reasoning": {"type": "string"},
                },
                "required": ["id", "probability_pct", "reasoning"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["forecasts"],
    "additionalProperties": False,
}


def trim_rules(rules, limit=None):
    """
    Very long resolution rules are cut at the end of a sentence, with a note
    saying how much was left out (so the AI knows it didn't see everything).
    """
    limit = limit or config.MAX_RULES_CHARS
    if len(rules) <= limit:
        return rules
    cut = rules[:limit]
    end = max(cut.rfind(". "), cut.rfind(".\n"))
    if end > limit // 2:
        cut = cut[: end + 1]
    return f"{cut} [rules shortened: {len(rules) - len(cut)} characters left out]"


class ForecastFailed(RuntimeError):
    """Claude's batch finished, but without usable forecasts (it errored,
    expired, declined, or was cut off). Retrying wouldn't be a blind
    first attempt any more, so the day is recorded as failed instead."""


def build_prompt(questions, today, track_record=None):
    """
    Writes the one message that holds all of today's questions. Each gets a
    short id (Q1, Q2...) so the answers can be matched back up.
    Note: no prices, volumes or links to the market are included.
    track_record - optional text about the AI's own past forecasts (see learning.py)
    """
    parts = [f"Today's date is {today}."]
    if config.WEB_SEARCH:
        parts.append(f"You have up to {search_allowance(questions)} web searches in total for today's questions.")
    if track_record:
        parts.append(track_record)
    parts.append("Here are today's questions.\n")
    for i, q in enumerate(questions, start=1):
        rules = trim_rules(q["rules"])
        lines = [
            f"=== Q{i} ===",
            f"Question: {q['question']}",
            f"Closes: {(q.get('end_date') or 'unknown')[:10]}",
            f"Resolution rules: {rules}",
            "Recent news:",
        ]
        if q.get("news"):
            for h in q["news"]:
                line = f"- [{h.get('published') or 'undated'}] ({h.get('source') or '?'}) {h['title']}"
                if h.get("summary"):
                    line += f": {h['summary']}"
                lines.append(line)
        elif q.get("news_error"):
            lines.append("- (the news search failed today, so there are no headlines)")
        else:
            lines.append("- (the news search found no matching headlines)")
        parts.append("\n".join(lines))
    return "\n\n".join(parts)


def search_allowance(questions):
    """How many web searches the AI gets for the day's questions."""
    return max(1, math.ceil(len(questions) * config.SEARCHES_PER_QUESTION))


def request_params(questions, today, track_record=None):
    """
    Everything Claude is sent for today's questions. With web research on,
    the web search tool is added and the answer comes back as JSON at the
    end of the reply (web search adds citations to the text, which can't be
    combined with the strict JSON format used before Phase 2.0).
    """
    params = {
        "model": config.MODEL,
        "max_tokens": config.MAX_TOKENS,
        "system": SYSTEM_PROMPT,
        "messages": [{"role": "user", "content": build_prompt(questions, today, track_record)}],
        "output_config": {
            "effort": config.EFFORT,
            "format": {"type": "json_schema", "schema": OUTPUT_SCHEMA},
        },
    }
    if config.WEB_SEARCH:
        # Caching: during research Claude re-reads everything so far before
        # each new search. Cached, that re-reading costs about 5% of the
        # normal price. (Added Dec 17, 2026: the first day without it cost
        # $0.78, mostly from re-reading search results.) It doesn't change
        # what Claude sees, only what it costs.
        params["cache_control"] = {"type": "ephemeral"}
        params["system"] = SYSTEM_PROMPT + RESEARCH_RULES
        params["output_config"] = {"effort": config.EFFORT}
        params["tools"] = [{
            "type": "web_search_20260318",
            "name": "web_search",
            "max_uses": search_allowance(questions),
            "blocked_domains": config.BLOCKED_DOMAINS,
        }]
    return params


def make_request(questions, today, custom_id, track_record=None):
    """The batch request for today's questions (one request in the batch)."""
    return Request(custom_id=custom_id,
                   params=MessageCreateParamsNonStreaming(**request_params(questions, today, track_record)))


def submit_batch(client, questions, today, custom_id, track_record=None):
    """Sends the batch to Anthropic. Returns the batch id."""
    batch = client.messages.batches.create(requests=[make_request(questions, today, custom_id, track_record)])
    return batch.id


def wait_for_batch(client, batch_id, minutes=None, poll_seconds=None):
    """
    Checks every 30 seconds whether the batch is done. Returns True when it
    has finished, or False if we gave up waiting (a later run will check again).
    """
    minutes = config.BATCH_WAIT_MINUTES if minutes is None else minutes
    poll_seconds = poll_seconds or config.BATCH_POLL_SECONDS
    deadline = time.time() + minutes * 60
    while True:
        batch = client.messages.batches.retrieve(batch_id)
        if batch.processing_status == "ended":
            return True
        if time.time() >= deadline:
            return False
        time.sleep(poll_seconds)


def estimate_cost(usage, full_price_usage=None):
    """
    Dollars for the day: tokens at batch (half) price, plus web searches
    ($10 per 1,000, the same in batches). full_price_usage is for any
    follow-up request sent outside the batch (after a pause), at full price.
    """
    prices = config.PRICES_PER_MILLION.get(config.MODEL)
    if not prices or not usage:
        return None

    def tokens(u):
        return (u.get("input_tokens", 0) * prices["input"]
                + u.get("output_tokens", 0) * prices["output"]
                + u.get("cache_write_tokens", 0) * prices.get("cache_write", prices["input"])
                + u.get("cache_read_tokens", 0) * prices.get("cache_read", prices["input"])) / 1_000_000

    dollars = tokens(usage) * config.BATCH_DISCOUNT
    searches = usage.get("web_searches", 0)
    if full_price_usage:
        dollars += tokens(full_price_usage)
        searches += full_price_usage.get("web_searches", 0)
    return round(dollars + searches * config.PRICE_PER_SEARCH, 4)


def _usage(message):
    """Token and search counts from one reply."""
    server = getattr(message.usage, "server_tool_use", None)
    usage = {
        "input_tokens": message.usage.input_tokens,
        "output_tokens": message.usage.output_tokens,
        "web_searches": getattr(server, "web_search_requests", 0) or 0,
    }
    # Cached reading, when there is any (these count separately from input_tokens).
    for key, name in (("cache_write_tokens", "cache_creation_input_tokens"), ("cache_read_tokens", "cache_read_input_tokens")):
        if getattr(message.usage, name, None):
            usage[key] = getattr(message.usage, name)
    return usage


def extract_json(text):
    """
    Finds Claude's JSON answer in its reply: the last {"forecasts": ...}
    object in the text (research notes may come before it).
    """
    decoder = json.JSONDecoder()
    found = None
    start = text.find("{")
    while start != -1:
        try:
            data, _ = decoder.raw_decode(text[start:])
            if isinstance(data, dict) and "forecasts" in data:
                found = data
        except ValueError:
            pass
        start = text.find("{", start + 1)
    if found is None:
        raise ValueError("no JSON answer found in the reply")
    return found


def research_record(content):
    """
    What the AI searched for and which pages came back, saved in the day's
    file so its research can be checked, including for any page that might
    show market odds ("flagged").
    """
    searches, sources, flagged = [], [], []
    for block in content:
        kind = getattr(block, "type", "")
        if kind == "server_tool_use" and getattr(block, "name", "") == "web_search":
            query = (getattr(block, "input", None) or {}).get("query")
            if query:
                searches.append(query)
        elif kind == "web_search_tool_result" and isinstance(getattr(block, "content", None), list):
            for result in block.content:
                url, title = getattr(result, "url", ""), getattr(result, "title", "")
                if any(url == s["url"] for s in sources):
                    continue
                sources.append({"url": url, "title": title, "age": getattr(result, "page_age", None)})
                if news.is_leaky(title, url) or any(d in url for d in config.BLOCKED_DOMAINS):
                    flagged.append(title or url)
    return {"searches": searches, "sources": sources[:80], "flagged": flagged}


def _final_text(content):
    """All the reply's text after its last search result, joined back together
    (citations split the text into many small pieces)."""
    last_tool = max((i for i, b in enumerate(content) if getattr(b, "type", "").endswith("_tool_result")), default=-1)
    return "".join(getattr(b, "text", "") for b in content[last_tool + 1:] if getattr(b, "type", "") == "text")


MAX_RESUMES = 3  # how many times a paused reply may be continued


def parse_forecasts(text, questions):
    """
    Matches Claude's JSON answer back to the questions. Returns a dict of
    market id -> {"probability": 0.0-1.0, "reasoning": "..."}. Probabilities
    are kept between 1% and 99%. Unknown ids are ignored.
    """
    data = extract_json(text)
    ids = {f"Q{i}": q["market_id"] for i, q in enumerate(questions, start=1)}
    results = {}
    for item in data.get("forecasts", []):
        market_id = ids.get(item["id"].strip().upper())
        if not market_id or market_id in results:
            continue
        pct = min(max(int(item["probability_pct"]), 1), 99)
        results[market_id] = {"probability": pct / 100, "reasoning": item["reasoning"].strip()}
    return results


def resume(client, params, content):
    """
    Continues a reply that paused partway through its research
    ("pause_turn"): the paused reply is sent back unchanged and Claude
    carries on from there. Sent as a normal (full-price) request, since it's
    rare and a new batch could take hours. Returns the next reply.
    """
    messages = params["messages"] + [{"role": "assistant", "content": content}]
    with client.messages.stream(**{**params, "messages": messages}) as stream:
        return stream.get_final_message()


def collect_results(client, batch_id, questions, params=None):
    """
    Reads a finished batch. Returns (forecasts, info) where forecasts is from
    parse_forecasts() and info has the token usage, cost, time and (with web
    research) what the AI searched for.
    params is the request that was sent, needed to continue a paused reply.
    Raises ForecastFailed if the batch finished without usable forecasts,
    or another exception if Anthropic couldn't be reached (try again later).
    """
    for result in client.messages.batches.results(batch_id):
        kind = result.result.type
        if kind != "succeeded":
            detail = getattr(getattr(result.result, "error", None), "error", None)
            raise ForecastFailed(f"Claude's batch request {kind}: {detail or 'no details'}")
        message = result.result.message
        usage, extra_usage = _usage(message), None
        content = list(message.content)
        resumes = 0
        while message.stop_reason == "pause_turn":
            if params is None or resumes >= MAX_RESUMES:
                raise ForecastFailed("Claude's research paused and couldn't be finished.")
            message = resume(client, params, list(content))
            more = _usage(message)
            extra_usage = {k: (extra_usage or {}).get(k, 0) + v for k, v in more.items()}
            content += list(message.content)
            resumes += 1
        if message.stop_reason == "refusal":
            raise ForecastFailed("Claude declined to answer today's questions.")
        if message.stop_reason == "max_tokens":
            raise ForecastFailed("Claude's answer was cut off (hit max_tokens).")
        info = {
            "forecast_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "model": message.model,
            "usage": usage,
            "cost_usd": estimate_cost(usage, extra_usage),
        }
        if extra_usage:
            info["usage_resumed"] = extra_usage
        if any(getattr(b, "type", "") == "web_search_tool_result" for b in content):
            info["research"] = research_record(content)
        try:
            return parse_forecasts(_final_text(content), questions), info
        except (ValueError, KeyError, TypeError) as e:
            raise ForecastFailed(f"Couldn't read Claude's answer: {e}")
    raise ForecastFailed("The batch finished but had no results.")


def make_client(api_key):
    return anthropic.Anthropic(api_key=api_key)
