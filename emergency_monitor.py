"""One independent emergency cycle. No scheduling loop or delivery."""
import argparse
from dataclasses import dataclass, replace, field
from datetime import datetime, timedelta, timezone
import json
import multiprocessing
import math
import re
import os
from pathlib import Path
import signal
import sys
import time
from xml.etree.ElementTree import ParseError

import requests

import emergency_articles as articles
import emergency_diagnostics as report
from emergency_links import canonical
import emergency_history as history
import emergency_sources as adapters
from emergency_classifier import classify, Category, KYIV
from emergency_store import Conflict, LostHistory, atomic, read, save, serialize, writer

stamp = history.stamp
DAY = timedelta(days=1)
DIAGNOSTIC_RETENTION = timedelta(days=30)
FAULT_RETENTION = timedelta(days=30)
FAULT_LIMIT = 30
QUIET_HOURS = {"minenergo": 24, "ukrenergo": 48, "volyn_ova": 48,
               "volynoblenergo": 45*24, "suspilne": 6, "ukrinform": 24,
               "interfax": 12, "kmu": 72}


@dataclass
class Result:
    messages: tuple = ()
    http: int | None = None
    error: str = ""
    detail: str = ""
    retry: float = 0
    partial: bool = False
    attempted: str | None = None
    requests: int = 0
    articles: dict = field(default_factory=dict)
    expired_cache: int = 0
    article_meta: dict = field(default_factory=dict)
    outcomes: dict = field(default_factory=dict)
    article_bytes: int = 0
    body_bytes: int = 0
    listings: dict = field(default_factory=dict)
    first_attempt: str | None = None
    queued: str | None = None
    finished: str | None = None
    elapsed_ms: float | None = None
    attempt_stats: list = field(default_factory=list)
    parse_stats: dict = field(default_factory=dict)
    base_retry: float | None = None
    failure: str | None = None
    article_stats: dict = field(default_factory=dict)
    article_pair: tuple = ()
    facts: list = field(default_factory=list)
    observed_start: str | None = None
    observed_end: str | None = None
    observed_http: int | None = None
    observed_bytes: int | None = None
    selected: list = field(default_factory=list)
    relevant: int = 0
    reused: int = 0
    contradictory: int = 0
    insufficient: int = 0


def poll(source, get=requests.get, trace=None):
    progress = getattr(trace, "progress", None)
    result = Result()
    begin = time.monotonic()

    def observe(*args, **kwargs):
        result.requests += 1
        if trace:
            trace(result.requests, 0)
        attempt = dict(http=None, bytes=0, retry_after_s=None)
        result.attempt_stats.append(attempt)
        result.observed_start = result.observed_start or stamp(datetime.now(timezone.utc))
        if progress:
            progress(0, result.body_bytes)
        response = get(*args, **kwargs)
        attempt["http"] = response.status_code
        result.http = response.status_code
        if progress:
            progress(result.http, result.body_bytes)
        chunks = response.iter_content

        def counted(*args, **kwargs):
            for chunk in chunks(*args, **kwargs):
                result.body_bytes += len(chunk)
                attempt["bytes"] += len(chunk)
                if progress:
                    progress(result.http, result.body_bytes)
                yield chunk

        response.iter_content = counted
        after = response.headers.get("Retry-After")
        if after:
            result.base_retry = adapters.retry_delay(after)
            attempt["retry_after_s"] = result.base_retry
            result.retry = result.base_retry or 0
            if trace:
                trace(0, result.retry)
        return response

    try:
        data = adapters.fetch(source.url, get=observe, strict_retry=True)
        if not data.strip():
            result.error = "EMPTY"
        else:
            messages, bad = adapters.parse(source, data, stats=result.parse_stats)
            result.messages = tuple(messages)
            result.partial = bool(bad)
    except adapters.FetchError as exc:
        result.error = "HTTP" if str(exc).startswith("HTTP ") else "NETWORK"
        if result.body_bytes > 4_000_000:
            result.failure = "SIZE_LIMIT"
    except (ValueError, ParseError):
        result.error = "STRUCTURE"
    result.elapsed_ms = round((time.monotonic()-begin)*1000,3)
    result.observed_end = stamp(datetime.now(timezone.utc))
    result.detail = result.error
    return result


def bind(progress):
    global counters
    counters = progress


def timed_worker(worker, source, index, deadline):
    def trace(number, delay):
        if number:
            if time.monotonic() >= deadline:
                raise TimeoutError
            counters[index] = time.time_ns() // 1000
            if number == 1:
                counters[index+3] = counters[index]
            counters[index+1] = number
        else:
            counters[index+2] = min(10**12, math.ceil(delay))

    if time.monotonic() >= deadline:
        return Result(error="BUDGET")
    def progress(code, size):
        counters[index+4] = code
        counters[index+5] = size

    if len(counters) >= index+6:
        trace.progress = progress
    result = poll(source, trace=trace) if worker is poll else worker(source)
    result.finished = stamp(datetime.now(timezone.utc))
    return result


def parallel(entries, deadline, worker=poll):
    """Each source has one writer. The parent can inspect starts after termination."""
    if not entries or time.monotonic() >= deadline:
        return {s.id: Result(error="BUDGET") for s in entries}
    ctx = multiprocessing.get_context("spawn")
    progress = ctx.RawArray("q", 6*len(entries))
    results = {}
    with ctx.Pool(min(3, len(entries)), initializer=bind, initargs=(progress,)) as pool:
        queued = stamp(datetime.now(timezone.utc))
        jobs = {s.id: pool.apply_async(timed_worker, (worker, s, i*6, deadline))
                for i, s in enumerate(entries)}
        while jobs and time.monotonic() < deadline:
            for key, job in list(jobs.items()):
                if job.ready():
                    try:
                        results[key] = job.get()
                    except Exception:
                        results[key] = Result(error="WORKER")
                    del jobs[key]
            if jobs:
                time.sleep(0.02)
    for i, s in enumerate(entries):
        r = results.setdefault(s.id, Result(error="BUDGET"))
        r.queued = queued
        started, requests_made, retry, first, code, size = progress[i*6:i*6+6]
        if started:
            if r.error in ("BUDGET","WORKER"):
                r.observed_http = code or None
                r.observed_bytes = size if code or size else None
                r.base_retry = retry or None
            r.first_attempt = stamp(datetime.fromtimestamp((first or started)/1e6, timezone.utc))
            r.attempted = stamp(datetime.fromtimestamp(started/1e6, timezone.utc))
            r.requests = max(1, requests_made)
            r.retry = max(r.retry, retry)
    return results


def slot(s, now):
    return int(now.timestamp()) // (60*s.interval_minutes)


def due(s, h, now):
    return s.enabled and (not h or (slot(s, now) > h.get("slot", -1)
                                    and stamp(now) >= h["next_attempt"]))


def boundary_wait(entries, health, now):
    # A worker can spend up to one second reaching GET. Wait out this edge
    # before dispatch, never advance a server deadline or cross a slot early.
    delays = []
    for s in entries:
        h = health.get(s.id)
        if h and slot(s, now) > h.get("slot", -1):
            delta = (datetime.fromisoformat(h["next_attempt"]) - now).total_seconds()
            if 0 < delta <= 1:
                delays.append(delta)
    return max(delays, default=0)


def public_id(value):
    return value if re.fullmatch("[0-9]{1,16}", value) else history.digest(value)


def telegram_url(value):
    match = re.fullmatch(r"https://t\.me/(\w+)/[0-9]{1,16}", value)
    return value if match and match[1].lower() in adapters.CHANNELS else ""


def public_message(m, revision):
    # No slugs, arbitrary GUIDs, forwarded URL parameters or free-form body.
    return replace(m, message_id=public_id(m.message_id or m.url), url=(telegram_url(m.url) if m.platform == "telegram" else
                       canonical(m.publisher, m.platform, m.url)),
                   original_url=telegram_url(m.original_url),
                   original_id=public_id(m.original_id) if m.original_id else "",
                   text=revision, title="", caption="")


def publication(m):
    if m.published_at:
        return stamp(m.published_at)
    return m.published_date.isoformat()


def update(s, old, r, now, planned=None):
    h = dict(old)
    interval = s.interval_minutes * 60
    attempted = datetime.fromisoformat(r.attempted) if r.attempted else now
    planned = planned or now
    skipped = not r.attempted and r.error in ("BUDGET", "WORKER")
    # Preserve the recorded clock even when wall time regresses.
    h.update(planned=stamp(planned), queued=r.queued, finished=r.finished,
             requests=r.requests, first_attempt=r.first_attempt or r.attempted,
             phase="NOT_STARTED" if skipped else "INTERRUPTED" if r.error in ("BUDGET", "WORKER") else "COMPLETED")
    if skipped:
        h.setdefault("last_attempt", None)
        h.setdefault("next_attempt", stamp(planned))
        h.setdefault("failures", 0)
        h.setdefault("error", "")
        h.setdefault("detail", "")
        h.setdefault("condition", "NOT_STARTED")
        h["incomplete"] = True
    try:
        retry_at = now + timedelta(seconds=r.retry)
    except OverflowError:
        retry_at = datetime.max.replace(tzinfo=timezone.utc)
    if not skipped:
        previous_slot = old.get("slot", slot(s, planned)-1)
        h.update(missed_slots=max(0, slot(s, planned)-previous_slot-1), last_attempt=stamp(attempted), http=r.http, error=r.error, detail=r.error,
                 slot=max(slot(s, planned), slot(s, attempted)), retry_after=stamp(retry_at) if r.retry else None,
                 next_attempt=stamp(max(max(planned, attempted) + timedelta(seconds=interval-30), retry_at)),
                 incomplete=r.partial or bool(r.error))
    for field in ("last_success", "latest", "down_since", "recovered_at", "gap_at",
                  "last_downtime_seconds"):
        h.setdefault(field, None)
    h.setdefault("window", [])
    h.setdefault("gap", False)
    h.setdefault("quiet", False)
    if skipped:
        return h
    if r.article_meta:
        h.update(article_meta=r.article_meta, article_outcomes=dict(r.outcomes))
    if r.error:
        h["down_since"] = h["down_since"] or stamp(now)
        h["failures"] = old.get("failures", 0) + 1
        h["condition"] = r.error
    else:
        window = sorted({public_id(m.message_id or m.url) for m in r.messages})
        newest = max(map(publication, r.messages))
        regressed = bool(h["latest"] and newest < h["latest"])
        h["gap"] = bool(h["window"] and set(h["window"]).isdisjoint(window))
        if h["gap"]:
            h["gap_at"] = stamp(now)
        if not regressed:
            if h["down_since"]:
                h["last_downtime_seconds"] = int((now - datetime.fromisoformat(h["down_since"])).total_seconds())
                h["recovered_at"] = stamp(now)
            h["last_success"] = stamp(now)
            h.update(window=window, latest=newest)
            if r.article_stats or r.articles or "articles" not in h:
                h["articles"] = r.articles
            h.update(failures=0, down_since=None)
        else:
            h.update(failures=old.get("failures", 0)+1, down_since=h["down_since"] or stamp(now),
                     error="REGRESSED", detail="Отримана старіша версія вікна")
        h["quiet"] = quiet(s, h["latest"], now)
        h["condition"] = ("REGRESSED" if regressed else "STALE" if h["quiet"] else
                          "PARTIAL" if r.partial else "UNCHANGED" if newest == old.get("latest") else "OK")
        h["incomplete"] |= regressed or h["gap"] or h["quiet"]
    return h


def quiet(s, latest, now):
    limit = now - timedelta(hours=QUIET_HOURS.get(s.publisher, 48))
    if len(latest) == 10:
        return latest < limit.astimezone(KYIV).date().isoformat()
    return latest < stamp(limit)


def diagnostics(state, active, now):
    alerts = state["alerts"]
    for s in active:
        h = state["health"][s.id]
        down = h["down_since"]
        duration = int((now - datetime.fromisoformat(down)).total_seconds()) if down else 0
        h["downtime_seconds"] = duration
        if not down and h["latest"]:
            h["quiet"] = quiet(s, h["latest"], now)
            if h["quiet"]:
                h.update(condition="STALE", incomplete=True)
        if down:
            yield "UNAVAILABLE", s.id, h["error"]
            if duration >= (1800 if s.primary else 7200):
                yield "PROLONGED", s.id, h["detail"]
        elif "UNAVAILABLE/" + s.id in alerts:
            yield "RECOVERED", s.id, h["condition"]
        if h["quiet"]:
            yield "QUIET", s.id, "Можливе припинення публікацій"
        if h["gap"]:
            yield "GAP", s.id, "Вікна без перекриття"
        if h["condition"] in ("REGRESSED", "PARTIAL"):
            yield "INCOMPLETE", s.id, h["condition"]


def record(state, signals, now):
    previous = state["alerts"]
    current = {}
    emitted = []
    for kind, source, detail in signals:
        key = kind + "/" + source
        last = previous.get(key)
        if not last or datetime.fromisoformat(last) <= now - DAY:
            emitted.append(dict(at=stamp(now), kind=kind, source=source, detail=detail))
            last = stamp(now)
        current[key] = last
    state["alerts"] = current
    state["journal"] = state["journal"] + [dict(e, detail=e["kind"]) for e in emitted]
    return emitted


def apply_cycle(state, entries, results, now, planned=None):
    health = state["health"]
    rows = []
    for s in entries:
        if s.id in results:
            r = results[s.id]
            health[s.id] = update(s, health.get(s.id, {}), r, now, planned)
            if not r.error and health[s.id]["condition"] != "REGRESSED":
                rows.append((s, r.messages, r.detail))
    signals = list(diagnostics(state, entries, now))
    gaps = [s.id for s in entries if health[s.id]["incomplete"]]
    messages = []
    projected = {}
    for s, items, _ in adapters.resolve(rows):
        for m in items:
            r = results[s.id]
            # Window IDs cover all posts. Retain Volyn evidence and edits of tracked posts.
            revision = results[s.id].listings.get(history.identity(m), m.revision)
            safe = public_message(m, revision)
            known = state["history"]["records"].get(history.identity(safe))
            if known and not m.supplemented:
                last = history.decode_message(known[-1]["message"])
                if (last.text == revision and last.edited_at == m.edited_at
                        and last.published_at == m.published_at and last.published_date == m.published_date
                        and last.event_at == m.event_at and
                        (last.supplemented or (not last.url and safe.url and
                         replace(safe, url="") == last))):
                    r.reused += 1
                    facts = known[-1]["events"]
                    cached = [(e["category"], e["region"], e["stale"]) for e in facts]
                    r.facts.append(cached)
                    r.relevant += any(e["region"]=="volyn" and e["category"]!="IRRELEVANT" for e in facts)
                    continue
            if known and m.original_url and not m.original_published_at:
                prior = history.decode_message(known[-1]["message"])
                if prior.original_url and prior.original_url == m.original_url and prior.original_published_at:
                    m = replace(m, original_published_at=prior.original_published_at)
            events = classify(m, as_of=now)
            r.facts.append([(str(e.category),e.region,e.stale) for e in events])
            r.contradictory += any(e.reason == "Суперечливі дії" for e in events)
            r.insufficient += any(e.reason.startswith(("Недостатньо доказів","Бракує підтвердження",
                                                        "Згадка без підтвердженої")) for e in events)
            relevant = any(e.region == "volyn" and e.category != Category.IRRELEVANT for e in events)
            r.relevant += relevant
            if known or relevant or history.digest(history.identity(safe)) in state["history"].get("dedup", {}):
                r.selected.append(r.facts[-1])
                projected[m] = public_message(m, revision)
                messages.append(m)
    evidence = {}
    result = history.advance(state["history"], messages, now, gaps=gaps,
                             project=projected.__getitem__, observations=evidence, cleanup=False)
    result["evidence_counts"] = evidence
    for domain, status in result["status"].items():
        for flag in ("conflict", "stale"):
            if status[flag]:
                signals.append((flag.upper(), domain, status["reason"]))
    return result, signals


def cleanup(state, folder, now, results=None):
    start = time.monotonic()
    before = serialize(state)
    stats = history.prune(state["history"], now)
    cache = sum(r.expired_cache for key, r in (results or {}).items()
                if state["health"].get(key, {}).get("articles") is r.articles)
    for h in state["health"].values():
        if "articles" in h:
            old = h["articles"]
            h["articles"] = articles.fresh_cache(old, now)
            cache += len(old) - len(h["articles"])
    journal = state["journal"]
    state["journal"] = [e for e in journal if e["at"] >= stamp(now - DIAGNOSTIC_RETENTION)]
    path = folder / "faults.json"
    faults = json.loads(path.read_bytes()) if path.exists() else []
    kept = recent_faults(faults, now)
    if faults != kept:
        atomic(path, serialize(kept))
    after = serialize(state)
    stats.update(cache=cache, diagnostics=len(journal)-len(state["journal"]), faults=len(faults)-len(kept),
                 before_bytes=len(before)+len(serialize(faults))+3,
                 after_bytes=len(after)+len(serialize(kept))+3,
                 changed=before != after, seconds=time.monotonic()-start)
    return stats


def recent_faults(events, now):
    return [e for e in events if e["at"] >= stamp(now - FAULT_RETENTION)][-FAULT_LIMIT:]


def fault(folder, kind, now):
    # Separate failure log remains writable when the primary JSON is corrupt.
    if kind not in ("HISTORY_LOST", "SAVE_FAILED", "BUDGET"):
        raise ValueError("Невідомий код")
    path = folder / "faults.json"
    try:
        events = json.loads(path.read_bytes()) if path.exists() else []
        retained = recent_faults(events, now)
        if retained != events:
            atomic(path, serialize(retained))
        events = retained
        if events and events[-1]["kind"] == kind and events[-1]["at"] > stamp(now-DAY):
            return []
        event = dict(kind=kind, at=stamp(now))
        atomic(path, serialize((events + [event])[-FAULT_LIMIT:]))
        return [event]
    except (OSError, ValueError, TypeError, KeyError, IndexError):
        return [{"kind": kind, "detail": "Журнал помилок недоступний"}]


def metrics(entries, health, results, now, extra=0):
    ages = {}
    for s in entries:
        last = health[s.id].get("last_success")
        ages[s.id] = int((now-datetime.fromisoformat(last)).total_seconds()) if last else None
    available = sum(ages[s.id] is not None and not health[s.id]["down_since"]
                    and not health[s.id]["quiet"] and health[s.id]["phase"] == "COMPLETED" for s in entries)
    return dict(body_bytes=sum((r.observed_bytes or r.body_bytes)+r.article_bytes for r in results.values()),
                body_bytes_partial=any(r.error in ("BUDGET","WORKER") and r.attempted for r in results.values()),
                article_bytes=sum(r.article_bytes for r in results.values()),
                article_outcomes={k:dict(r.outcomes) for k,r in results.items() if r.outcomes},
                retries=sum(max(0,r.requests-1) for r in results.values()),
                available=available, planned=len(results),
                requests=sum(r.requests for r in results.values())+extra, article_requests=extra,
                missed_slots=sum(health[k].get("missed_slots", 0) for k in results
                                 if health[k]["phase"] != "NOT_STARTED"),
                skipped=sum(health[k]["phase"] == "NOT_STARTED" for k in results),
                interrupted=sum(health[k]["phase"] == "INTERRUPTED" for k in results),
                not_due=len(entries)-len(results), success_age_seconds=ages,
                completed=sum(health[k]["phase"] == "COMPLETED" for k in results),
                all_down=bool(entries) and all(health[s.id]["down_since"] for s in entries),
                budget=any(r.error=="BUDGET" for r in results.values()),
                incomplete=sum(bool(health[s.id]["incomplete"]) for s in entries))


def cycle(folder, *, enabled=False, initialize=False, entries=None, now=None, budget=60, run=parallel, reader=None):
    if not enabled:
        return {"disabled": True}
    start = time.monotonic()
    deadline = start + min(60, budget)
    folder = Path(folder)
    simulated = now is not None
    now = now or datetime.now(timezone.utc)
    entries = [s for s in (adapters.sources() if entries is None else entries) if s.enabled]
    stages = dict(base=0, articles=0, classify_and_history=0, save=0)

    results, result = {}, {}

    def measured(stats, state, snapshot="SAVED"):
        mark = time.monotonic()
        try:
            stats.update(report.collect(entries, results, result, state, folder, now))
        except Exception:
            stats["report_error"] = "UNAVAILABLE"
        stages["report"] = time.monotonic()-mark
        stats["snapshot"] = snapshot
        stats["history_bytes"] = len(serialize(state["history"]))
        stats["state_bytes"] = len(serialize(state))
        stats["calendar_missed"] = stats["missed_slots"]
        stats["unfinished"] = stats["skipped"] + stats["interrupted"]
        stats["seconds"] = dict(stages, total=time.monotonic()-start)
        stats["budget"] |= time.monotonic() >= deadline
        return stats

    with writer(folder):
        try:
            state, token, repaired = read(folder, initialize)
        except LostHistory:
            return {"error": "HISTORY_LOST", "diagnostics": fault(folder, "HISTORY_LOST", now)}
        stages["load"] = time.monotonic()-start
        prev = state["history"]["as_of"]
        if prev and stamp(now) < prev:
            raise Conflict("Запуск старіший за збережений стан")
        wait = boundary_wait(entries, state["health"], now)
        if wait and not simulated and time.monotonic()+wait < deadline-10:
            time.sleep(wait)
            now = datetime.now(timezone.utc)
            if prev and stamp(now) < prev:
                raise Conflict("Час змінився під час очікування")
        pending = [s for s in entries if due(s, state["health"].get(s.id), now)]
        if not pending and prev:
            try:
                result["cleanup"] = cleanup(state, folder, now)
                changed = repaired or result["cleanup"]["changed"]
                if changed:
                    save(folder, state, token)
            except (OSError, ValueError, Conflict):
                return {"error": "SAVE_FAILED", "diagnostics": fault(folder, "SAVE_FAILED", now)}
            list(diagnostics(state, entries, now))
            return {"metrics": measured(metrics(entries, state["health"], {}, now), state, "SAVED" if changed else "NOT_WRITTEN"), "checked": [], "diagnostics": [], "status": state["history"]["status"]}
        # Give a delayed reserve a slot before retrying a stalled platform.
        pending.sort(key=lambda s: state["health"].get(s.id, {}).get("next_attempt", ""))
        if len(pending) > 3 and all(s.primary for s in pending[:3]):
            pending.insert(2, pending.pop(3))
        planned = now
        poll_end = deadline - min(10, budget/3)
        mark = time.monotonic()
        results = run(pending, poll_end)
        stages["base"] = time.monotonic()-mark
        mark = time.monotonic()
        for s in pending:
            r = results.setdefault(s.id, Result(error="BUDGET"))
            r.facts, r.selected = [], []
            r.reused = r.relevant = r.contradictory = r.insufficient = 0
            r.article_stats, r.article_pair = {}, ()
            r.listings = {history.identity(m): m.revision for m in r.messages}
        extra = 0
        stages["listing"] = time.monotonic()-mark
        mark = time.monotonic()
        if reader or (run is parallel and not simulated):
            extra = articles.supplement(pending, results, state, poll_end, reader or articles.bounded, now=now if simulated else None)
        stages["articles"] = time.monotonic()-mark
        if not simulated:
            now = datetime.now(timezone.utc)
        now = max(planned, now)
        mark = time.monotonic()
        result, signals = apply_cycle(state, entries, results, now, planned)
        stages["classify_and_history"] = time.monotonic()-mark
        stats = metrics(entries, state["health"], results, now, extra)
        mark = time.monotonic()
        if repaired:
            signals.append(("HISTORY_RESTORED", "storage", "Відновлено з перевіреної копії"))
        events = record(state, signals, now)
        try:
            result["cleanup"] = cleanup(state, folder, now, results)
        except OSError:
            return {"error":"SAVE_FAILED", "diagnostics":fault(folder, "SAVE_FAILED", now)}
        stages["diagnostics"] = time.monotonic()-mark
        if time.monotonic() >= deadline:
            return {"error": "BUDGET", "metrics": measured(dict(stats, budget=True), state, "UNSAVED"), "diagnostics": fault(folder, "BUDGET", now)}
        try:
            mark = time.monotonic()
            save(folder, state, token)
            stages["save"] = time.monotonic()-mark
        except (OSError, ValueError, Conflict):
            return {"error": "SAVE_FAILED", "metrics": measured(stats, state, "UNSAVED"), "diagnostics": fault(folder, "SAVE_FAILED", now)}
        return {"metrics": measured(stats, state), "checked": [k for k in results if state["health"][k]["phase"] != "NOT_STARTED"], "diagnostics": events, "gaps": result["gaps"],
                "status": result["status"]}


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser()
    parser.add_argument("--folder", type=Path, required=True)
    parser.add_argument("--initialize", action="store_true")
    args = parser.parse_args()
    def hard_stop(signum, frame):
        print('{"error":"BUDGET","metrics":{"budget":true}}', flush=True)
        raise SystemExit(1)

    if hasattr(signal, "SIGALRM"):
        signal.signal(signal.SIGALRM, hard_stop)
        signal.alarm(60)
    try:
        output = cycle(args.folder, enabled=os.getenv("EMERGENCY_MONITOR_ENABLED") == "true",
                       initialize=args.initialize)
    except Exception:
        output = {"error": "CYCLE_FAILED"}
    stats = output.get("metrics", {})
    if stats.get("all_down") or stats.get("budget") or stats.get("available") == 0:
        print("::warning::Emergency monitor degraded")
        output.setdefault("error", "NO_DATA_OR_BUDGET")
    if path := os.getenv("GITHUB_STEP_SUMMARY"):
        try:
            report.write_summary(path, output)
        except (OSError, ValueError, KeyError, TypeError):
            output["summary_error"] = "UNAVAILABLE"
    print(json.dumps(output, ensure_ascii=False))
    sys.exit(2 if output.get("error") == "NO_DATA_OR_BUDGET" else int("error" in output))
