"""Bounded, optional article stage after every base job has left the pool."""
from dataclasses import replace
from datetime import datetime, timezone, timedelta
from collections import Counter
import multiprocessing
import math
import re
import time

import requests

import emergency_history as history
import emergency_sources as adapters

from emergency_links import PATHS, trusted
from emergency_diagnostics import cooldown_reason

ENERGY = re.compile(r"знеструм|без світла|відключ|електропостач|\bс?гав\b|енергосистем", re.I)


CACHE_RETENTION = timedelta(days=7)


def fresh_cache(cache, now):
    cutoff = history.stamp(now - CACHE_RETENTION)
    # Legacy results have no observation time. Never assign them a fresh clock.
    return {k:v for k,v in cache.items() if isinstance(v, list) and v[1] >= cutoff}


def allowed(s, url):
    return trusted(s.publisher, url)


def download(url, started):
    started[0] = 1
    with requests.get(url, timeout=4, allow_redirects=False, stream=True) as response:
        delay = response.headers.get("Retry-After")
        retry = adapters.retry_delay(delay) if delay else 0
        started[1] = min(math.ceil(retry or 0), 10**12)
        if len(started) > 4:
            started[4] = 1 if retry is not None and delay else 0
        if len(started) > 2:
            started[2] = response.status_code
        if response.status_code != 200:
            return ""
        data = bytearray()
        for chunk in response.iter_content(32768):
            data.extend(chunk)
            if len(started) > 3:
                started[3] = len(data)
            if len(data) > 2_000_000:
                return ""
        return data.decode("utf-8-sig")


def bounded(url, deadline):
    end = min(deadline, time.monotonic() + 4)
    ctx = multiprocessing.get_context("spawn")
    flags = ctx.RawArray("q", 5)
    page = ""
    received = None
    with ctx.Pool(1, initializer=bind, initargs=(flags,)) as pool:
        job = pool.apply_async(read_one, (url, end))
        try:
            page = job.get(timeout=max(0, end - time.monotonic()))
        except (multiprocessing.TimeoutError, requests.RequestException):
            received = flags[2] or None
            flags[2] = 0
        except Exception:
            pass
    return page, *flags[:4], received or flags[2] or None, bool(flags[4])


def bind(flags):
    global progress
    progress = flags


def read_one(url, end):
    return download(url, progress) if time.monotonic() < end else ""


IMPORTANT = re.compile(r"аварійн|знеструм|без світла|обстріл|відновл|\bс?гав\b", re.I)


def priority(m, now):
    when = m.published_at or datetime.combine(m.published_date, datetime.min.time(), adapters.KYIV)
    age = (now-when).total_seconds()
    weight = 2*bool(re.search("волин", m.body, re.I)) + bool(IMPORTANT.search(m.body))
    return (not 0 <= age <= 86400, -weight, -when.timestamp())


def enrich(s, m, page):
    paragraphs = [(p, links) for p, links in adapters.Markup(page).paragraphs if p and len(p) < 2500]
    if not paragraphs:
        return m, "PARSE"
    extra = [p for p, _ in paragraphs if ENERGY.search(p) and p not in m.body
             and (s.platform == "html" or re.search("волин", p, re.I))]
    fields = adapters.attribution(paragraphs) if not m.original_url else {}
    if not extra and not fields:
        return m, "NO_INFO"
    return replace(m, supplemented=True, text="\n".join([m.text, *extra[:2]]).strip(), **fields), "USEFUL"


def supplement(entries, results, state, deadline, reader=bounded, *, now=None):
    now_live = now is None
    now = now or datetime.now(timezone.utc)
    clock = history.stamp(now)
    queue = []
    for s in entries:
        r = results.get(s.id)
        if not r or r.error or s.platform not in ("rss", "html"):
            continue
        old = state["health"].get(s.id, {})
        cache = old.get("articles", {})
        r.articles = fresh_cache(cache, now)
        r.expired_cache = len(cache) - len(r.articles)
        r.article_meta = dict(old.get("article_meta", {}))
        r.outcomes = Counter()
        info = r.article_stats
        info.update(candidates=0, admitted=0, cached=0, attempts=0, deferred=Counter(),
                    cooldown_until=None, cooldown_reason=None)
        if clock < r.article_meta.get("until", ""):
            info["cooldown_until"] = r.article_meta["until"]
            info["remaining_s"] = (datetime.fromisoformat(r.article_meta["until"])-now).total_seconds()
            info["cooldown_reason"] = cooldown_reason(old)
        for i, m in enumerate(r.messages):
            if not (ENERGY.search(m.body) or IMPORTANT.search(m.body) and re.search("волин", m.body, re.I)):
                continue
            if m.original_url and re.search("волин", m.body, re.I):
                continue
            info["candidates"] += 1
            version = [m.url, m.revision]
            if m.edited_at:
                version.append(history.stamp(m.edited_at))
            key = history.digest(version)
            if key in r.articles:
                info["cached"] += 1
                continue
            # An unchanged, dated archive listing must not trigger periodic GETs.
            if ((m.edited_at or m.published_at) and (m.edited_at or m.published_at) < now - CACHE_RETENTION
                    or not m.published_at and not m.edited_at and m.published_date
                    and m.published_date < (now - CACHE_RETENTION).date()):
                info["deferred"]["ARCHIVE"] += 1
                r.outcomes["DEFERRED"] += 1
                continue
            if not allowed(s, m.url):
                r.outcomes["DISALLOWED"] += 1
                r.partial = True
            elif r.retry or clock < r.article_meta.get("until", ""):
                info["deferred"]["RETRY_AFTER" if r.retry else "COOLDOWN"] += 1
                r.outcomes["COOLDOWN"] += 1
                r.partial = True
            else:
                # Oldest service first. Break ties by urgency and recency.
                info["admitted"] += 1
                queue.append((r.article_meta.get("last", ""), priority(m, now), s.id, i, key, s))
    used = set()
    count = 0
    for last, rank, _, i, key, s in sorted(queue):
        r = results[s.id]
        info = r.article_stats
        if len(used) >= 2 or s.publisher in used or time.monotonic()+4 > deadline:
            r.partial = True
            why = "SITE_LIMIT" if s.publisher in used else "CYCLE_LIMIT" if len(used) >= 2 else "BUDGET"
            info["deferred"][why] += 1
            r.outcomes["DEFERRED"] += 1
            continue
        used.add(s.publisher)
        m = r.messages[i]
        begin = time.monotonic()
        reader_failed = False
        try:
            page, attempts, delay, *details = reader(m.url, deadline)
        except Exception:
            reader_failed = True
            page, attempts, delay, details = "", 1, 0, []
        elapsed = time.monotonic()-begin
        if not attempts:
            info["deferred"]["NOT_STARTED"] += 1
            r.partial = True
            r.outcomes["DEFERRED"] += 1
            continue
        count += attempts
        code = details[0] if details else (200 if page else 0)
        r.article_bytes += details[1] if len(details) > 1 else len(page.encode())
        r.retry = max(r.retry, delay)
        outcome = {403:"FORBIDDEN", 429:"RATE_LIMIT", 200:"PARSE"}.get(
            code, "NETWORK" if not code or code >= 500 else "HTTP")
        if code == 200:
            try:
                updated, outcome = enrich(s, m, page)
                r.messages = r.messages[:i] + (updated,) + r.messages[i+1:]
            except (ValueError, UnicodeError, IndexError):
                outcome = "PARSE"
        # A timed-out body can still have a response code. The original
        # control code remains zero in that case so retry policy is unchanged.
        observed_http = details[2] if len(details)>2 else (code if details else None)
        info.update(attempts=None if reader_failed else attempts, http=observed_http or None,
                    duration_ms=round(elapsed*1000,3), body_bytes=None if reader_failed else r.article_bytes,
                    retry_after_s=delay if delay or (len(details)>3 and details[3]) else None, result=outcome,
                    selection=dict(previous_attempt=last or None, fresh_24h=not rank[0],
                                   volyn=bool(-rank[1] & 2), urgent=bool(-rank[1] & 1)))
        r.article_pair = (m, r.messages[i])
        if outcome == "USEFUL":
            text_added = m.text.strip() != r.messages[i].text.strip()
            attributed = m.original_url != r.messages[i].original_url
            info["addition"] = "BOTH" if text_added and attributed else "TEXT" if text_added else "ORIGIN"
        r.outcomes[outcome] += 1
        strikes = min(2, r.article_meta.get("denied", 0)+1) if code == 403 else 0
        pause = {"FORBIDDEN": 86400 if strikes == 2 else 3600, "RATE_LIMIT":3600,
                 "NETWORK":1800, "HTTP":21600, "PARSE":21600}.get(outcome, 0)
        finished = datetime.now(timezone.utc) if now_live else now
        r.article_meta = dict(last=clock, denied=strikes,
                              until=history.stamp(finished + timedelta(seconds=pause)))
        info.update(cooldown_s=pause, cooldown_until=r.article_meta["until"] if pause else None,
                    cooldown_reason=outcome if pause else None)
        if pause:
            r.partial = True
        else:
            r.articles[key] = [outcome, history.stamp(finished)]
            r.expired_cache += max(0, len(r.articles)-256)
            r.articles = dict(list(r.articles.items())[-256:])
    return count
