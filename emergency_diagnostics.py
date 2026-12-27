"""One-cycle aggregates. No downloads, no persistent state, no free-form content."""
from collections import Counter
from datetime import datetime, timezone
import gzip
import json

from emergency_classifier import classify, Category
from emergency_history import stamp
from emergency_store import serialize
from emergency_transfer import MAX_GZIP, MAX_JSON, WIDTH, PARTS


def size(value):
    return len(serialize(value))


def storage(state, folder):
    db = state["history"]
    records = db["records"]
    versions = [row for rows in records.values() for row in rows]
    revisions = [row for rows in records.values() for row in rows[1:]]
    status = db["status"].values()
    protected = {uid for st in status for uid in st["proof"]}
    change_proofs = {uid for change in db["changes"] for uid in change["proof"]}
    issues = {uid for st in status for uid in st["issues"]}
    evidence = [r for r in versions if r["id"] in protected]
    referenced = protected | issues | change_proofs
    cache = {key:h["articles"] for key,h in state["health"].items() if "articles" in h}
    path = folder / "faults.json"
    faults = json.loads(path.read_bytes()) if path.exists() else []
    raw = serialize([state, faults])
    compressed = len(gzip.compress(raw, mtime=0))
    encoded = 4*((compressed+2)//3)
    usage = max(len(raw)/MAX_JSON, compressed/MAX_GZIP)
    return dict(
        dedup_entries=sum(map(len, db.get("dedup", {}).values())), dedup_bytes=size(db.get("dedup", {})),
        records=len(records), versions=len(versions), revisions=len(revisions),
        groups=len({rows[-1]["group"] for rows in records.values()}),
        events=sum(len(r["events"]) for r in versions), protected=len(protected),
        referenced=len(referenced), referenced_bytes=sum(size(r) for r in versions if r["id"] in referenced),
        issues=len(issues), conflicts=sum(st["conflict"] for st in status),
        cache_entries=sum(map(len,cache.values())), journal_entries=len(state["journal"]),
        changes=len(db["changes"]), faults=len(faults),
        history_bytes=size(db), records_bytes=size(records),
        revisions_bytes=sum(map(size,revisions)), proof_bytes=sum(map(size,evidence)),
        cache_bytes=sum(map(size,cache.values())), journal_bytes=size(state["journal"]),
        changes_bytes=size(db["changes"]), faults_bytes=size(faults), health_bytes=size(state["health"]),
        state_bytes=size(state), json_bytes=len(raw), gzip_bytes=compressed, base64_bytes=encoded,
        parts=(encoded+WIDTH-1)//WIDTH, max_parts=PARTS,
        base64_pct=round(100*encoded/(WIDTH*PARTS),3), json_pct=round(100*len(raw)/MAX_JSON,3),
        gzip_pct=round(100*compressed/MAX_GZIP,3),
        limit="OVER" if usage>1 else "WARN" if usage>=.8 else "OK")


def describe(message, now):
    facts = classify(message, as_of=now)
    return dict(categories=sorted({str(e.category) for e in facts}),
                regions=sorted({e.region for e in facts}))


def cooldown_reason(health):
    if health.get("article_meta", {}).get("denied"):
        return "FORBIDDEN"
    return next((k for k in health.get("article_outcomes", {})
                 if k in {"NETWORK","RATE_LIMIT","HTTP","PARSE"}), "UNKNOWN")


def article(s, r, now, health):
    if s.platform == "telegram":
        return {"phase":"NOT_APPLICABLE"}
    if not r or r.error or not r.article_stats:
        meta = health.get("article_meta", {})
        remaining = max(0, (datetime.fromisoformat(meta["until"])-now).total_seconds()) if meta else 0
        return dict(phase="NOT_DUE" if not r else "BASE_FAILED" if r.error else "NOT_RUN",
                    attempts=0, candidates=None, http=None, duration_ms=None, body_bytes=None,
                    remaining_s=remaining, cooldown_until=meta.get("until") if remaining else None,
                    cooldown_reason=cooldown_reason(health) if remaining else None)
    info = dict(r.article_stats)
    info["retry_until"] = health.get("retry_after")
    info.update(phase="ATTEMPTED" if r.article_pair else "NO_ATTEMPT",
                outcomes=dict(r.outcomes), deferred_count=sum(info["deferred"].values()))
    for key in ("http","duration_ms","body_bytes","addition","selection","before","after",
                "cooldown_s","remaining_s","result","retry_after_s"):
        info.setdefault(key,None)
    if r.article_pair:
        info["before"], info["after"] = (describe(m,now) for m in r.article_pair)
    return info


def source(s, h, r):
    phase = h["phase"] if r else "NOT_DUE"
    error = h["error"] if r and phase == "COMPLETED" else r.error if r else None
    valid = r and not r.error
    start = (r.first_attempt or r.attempted or r.observed_start) if r else None
    finish = (r.finished or r.observed_end) if r else None
    elapsed = r.elapsed_ms if r else None
    if elapsed is None and start and finish:
        elapsed = round((datetime.fromisoformat(finish)-datetime.fromisoformat(start)).total_seconds()*1000,3)
    counts = r.parse_stats if r else {}
    latest = max((stamp(m.published_at) if m.published_at else m.published_date.isoformat()
                  for m in r.messages), default=None) if valid else None
    http = None
    if r:
        http = r.attempt_stats[-1]["http"] if r.attempt_stats else r.observed_http or r.http
    next_slot = None
    if h.get("slot") is not None:
        next_slot = stamp(datetime.fromtimestamp((h["slot"]+1)*s.interval_minutes*60, timezone.utc))
    allowed = max((v for v in (next_slot,h.get("next_attempt")) if v),default=None)
    return dict(planned=r is not None, phase=phase, start=start, finish=finish, duration_ms=elapsed,
                requests=r.requests if r else 0, retries=max(0,r.requests-1) if r else 0,
                http=http, attempts=r.attempt_stats if r and r.attempt_stats else None,
                body_bytes=r.body_bytes if phase=="COMPLETED" else r.observed_bytes if r else None,
                partial_bytes=phase=="INTERRUPTED",
                found=counts.get("found"), accepted=len(r.messages) if valid else counts.get("accepted"),
                rejected=counts.get("rejected"), rejection_reasons=counts.get("reasons"),
                relevant=r.relevant if valid and error!="REGRESSED" else None,
                categories=tally(r.facts)["materials"] if valid and error!="REGRESSED" else None,
                newest=latest,
                last_success=h.get("last_success"), latest_successful_publication=h.get("latest"),
                available=bool(h["last_success"] and not h["down_since"] and not h["quiet"]
                               and h["phase"]=="COMPLETED"),
                complete=not h["incomplete"], condition=h["condition"],
                error=(r.failure or error or None) if r else None,
                retry_after_s=r.base_retry if r else None,
                retry_until=h.get("retry_after"), next_attempt=h.get("next_attempt"), next_allowed=allowed)


def tally(groups):
    materials, events, geography = Counter(), Counter(), Counter()
    stale = total = 0
    for facts in groups:
        total += 1
        materials.update({cat for cat, _, _ in facts})
        stale += any(old for _,_,old in facts)
        for cat,region,_ in facts:
            events[cat] += 1
            geography[region] += 1
    for key in ("volyn", "other", "unknown", "ukraine"):
        geography.setdefault(key, 0)
    return dict(total_materials=total, total_events=sum(events.values()),
                recognized=sum(n for k,n in events.items() if k not in ("UNKNOWN","IRRELEVANT")),
                materials=dict(sorted(materials.items())), events=dict(events),
                geography=dict(geography), stale_materials=stale)


def classification(results, decision, db):
    facts = [group for r in results.values() for group in r.facts]
    after = {}
    for event in decision.get("new_events", []):
        after.setdefault(event["proof"],[]).append((event["category"],event["region"],event["stale"]))
    log = decision.get("log", [])
    counts = Counter(entry[0] for entry in log)
    records = db["records"]
    touched = {entry[1] for entry in log if entry[1] in records}
    possible = sum(records[k][-1]["grouping"].startswith("POSSIBLE_COPY") for k in touched)
    changes = {name:dict(previous=old,current=db["status"][name]["value"])
               for name, old in decision.get("previous",{}).items() if old!=db["status"][name]["value"]}
    return dict(before=tally(facts), selected=tally(group for r in results.values() for group in r.selected),
                after=tally(after.values()), evidence_filter=decision.get("evidence_counts"),
                conflicting_materials=len({uid for st in db["status"].values() if st["conflict"]
                                           for uid in st["issues"]+st["proof"]}),
                listing_duplicates=sum(r.parse_stats.get("reasons",{}).get("DUPLICATE",0)
                                       for r in results.values()),
                duplicates=counts["SAME"]+sum(r.reused for r in results.values()),
                revisions=counts["EDIT"], supplements=counts["SUPPLEMENT"],
                review_required=decision.get("review_required", False),
                review_categories=[entry[2] for entry in log if len(entry) > 2 and
                                   entry[0] in ("REVIEW_REVISION", "UNVERIFIED_RETURN")],
                unverified_returns=counts["UNVERIFIED_RETURN"],
                compact_only=sum(e[-1]=="COMPACT_ONLY" for e in log),
                older=counts["OLDER_REVISION"], reprints=counts["REPRINT"],
                possible_copies=possible, status_changes=changes,
                contradictory=sum(r.contradictory for r in results.values()),
                insufficient=sum(r.insufficient for r in results.values()))


def collect(entries, results, decision, state, folder, now):
    """Produce a JSON-safe projection. Never serialize Result or Message directly."""
    return dict(sources={s.id:source(s,state["health"][s.id],results.get(s.id)) for s in entries},
                articles={s.publisher:article(s,results.get(s.id),now,state["health"][s.id]) for s in entries},
                classification=classification(results,decision,state["history"]),
                cleanup=decision.get("cleanup"), storage=storage(state,folder))


def summary(output):
    stats = output.get("metrics",{})
    lines = ["## Аварійний монітор"]
    def table(heading, columns, rows):
        lines.extend(["", ("**Очищення**" if heading == "Очищення" else "### "+heading), "", "|"+columns+"|",
                      "|"+"---|"*(columns.count("|")+1)])
        for row in rows:
            lines.append("|"+"|".join("—" if v is None else str(v) for v in row)+"|")

    if "sources" not in stats:
        return lines[0]+"\n\nДіагностика недоступна. "+output.get("error","UNKNOWN")+"\n"
    table("Джерела", "ID|Фаза|HTTP|мс|GET|Прийнято|Відхилено|Волинь|Доступне|Повне|Стан",
          ([key,r["phase"],r["http"],r["duration_ms"],r["requests"],r["accepted"],
            r["rejected"],r["relevant"],r["available"],r["complete"],r["error"] or r["condition"]] for key,r in stats["sources"].items()))
    table("Статті", "Видавець|Кандидати|Допуск|Відкладено|Кеш|GET|HTTP|Результат|Тип",
          ([k,*[r.get(x) for x in ("candidates","admitted","deferred_count","cached","attempts","http")],
            r.get("result") or r["phase"],r.get("addition")] for k,r in stats["articles"].items()
           if r["phase"]!="NOT_APPLICABLE"))
    cl = stats["classification"]
    table("Класифікація", "Категорія|Матеріали до|Події до|Матеріали після|Події після",
          ([cat,*[cl[phase][unit].get(cat,0) for phase in ("before","after")
                   for unit in ("materials","events")]] for cat in Category))
    if cl["before"]["total_materials"]:
        geo = cl["before"]["geography"]
        lines.extend(["", f"Волинь {geo['volyn']} · інші регіони {geo['other']} · "
                      f"Україна {geo['ukraine']} · невизначено {geo['unknown']} · "
                      f"дублікати {cl['duplicates']} · передруки {cl['reprints']}"])
    table("Статуси", "Домен|Стан|Докази|Конфлікт|Перевірити",
          ([name,st["value"],len(st["proof"]),st["conflict"],st["review"]]
           for name,st in output.get("status",{}).items()))
    table("Продуктивність", "GET|Повтори|Байти|База, с|Статті, с|Клас. та історія, с|Запис, с|Всього, с",
          [[stats["requests"],stats["retries"],stats["body_bytes"],
            *[round(stats["seconds"][k],4) for k in ("base","articles","classify_and_history","save","total")]]])
    st = stats["storage"]
    table("Історія", "Записи|Ревізії|Докази|Кеш|JSON, Б|gzip, Б|Base64, Б|JSON %|gzip %",
          [[st[k] for k in ("records","revisions","protected","cache_entries","json_bytes",
                            "gzip_bytes","base64_bytes","json_pct","gzip_pct")]])
    if stats.get("classification", {}).get("review_required"):
        lines.append("**Потрібна перевірка повернення або редакції публікації.**")
    clean = stats.get("cleanup")
    if clean:
        table("Очищення", "Публікації|Ревізії|Кеш|Дедупл.|Зміни|Діагн.|Помилки|Захищено|До, Б|Після, Б|с",
              [[clean[k] for k in ("publications","revisions","cache","dedup","changes","diagnostics",
                                   "faults","protected","before_bytes","after_bytes","seconds")]])
    table("Помилки й обмеження", "Неповні|Пропущені|Перервані|Бюджет вичерпано|Передача|Цикл",
          [[stats["incomplete"],stats["skipped"],stats["interrupted"],stats["budget"],st["limit"],
            output.get("error","OK")]])
    return "\n".join(lines)+"\n"


def write_summary(path, output):
    with open(path,"a",encoding="utf8") as stream:
        stream.write(summary(output))
