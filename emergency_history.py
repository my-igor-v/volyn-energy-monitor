"""Offline, single-writer history of normalized emergency reports."""
from collections import defaultdict
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile, TemporaryDirectory

from emergency_classifier import Category, Message, classify, link_key, relation

TTL = timedelta(hours=12)
PUBLICATION_RETENTION = timedelta(days=7)
REVISION_RETENTION = timedelta(days=7)
CHANGE_RETENTION = timedelta(days=30)
DEDUP_RETENTION = timedelta(days=30)
AUTHORITY = {"volynoblenergo": 4, "ukrenergo": 3, "minenergo": 2, "volyn_ova": 1}
RULES = {
    "EMERGENCY_ACTIVE": ("mode", "ACTIVE"),
    "EMERGENCY_CANCELLED": ("mode", "INACTIVE"),
    "DAMAGE_OUTAGE": ("damage", "REPORTED"),
    "LOCAL_OUTAGE": ("local", "REPORTED"),
    "POTENTIAL_EMERGENCY": ("warning", "POTENTIAL"),
}
DOMAINS = ("mode", "damage", "local", "warning")


def stamp(value):
    if value is None:
        return None
    if value.utcoffset() is None:
        raise ValueError("Час без часового поясу")
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def decode_message(fields):
    data = fields.copy()
    for name in ("published_at", "original_published_at", "edited_at", "event_at"):
        if data.get(name):
            data[name] = datetime.fromisoformat(data[name])
    if data.get("published_date"):
        data["published_date"] = date.fromisoformat(data["published_date"])
    return Message(**data)


def encode_message(m):
    data = asdict(m)
    for key, value in data.items():
        if isinstance(value, datetime):
            data[key] = stamp(value)
        elif isinstance(value, date):
            data[key] = value.isoformat()
    return data


def digest(data):
    raw = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return sha256(raw.encode()).hexdigest()


def initial():
    return {"schema_version": 2, "dedup": {}, "as_of": None, "records": {}, "changes": [], "gaps": [],
            "status": {name: {"value": "UNKNOWN", "at": None, "proof": [],
                              "stale": False, "conflict": False, "conflict_at": None, "incomplete": True,
                              "review": False, "issues": [], "reason": "Немає підтверджень"}
                       for name in DOMAINS}}


def validate(db):
    keys = set(initial())
    if db["schema_version"] == 1:
        keys.remove("dedup")
    else:
        validate_compact(db["dedup"])
    if (set(db) != keys or type(db["schema_version"]) is not int or db["schema_version"] not in (1, 2) or
            not isinstance(db["gaps"], list) or not all(isinstance(g, str) for g in db["gaps"]) or
            set(db["status"]) != set(DOMAINS) or not isinstance(db["changes"], list)):
        raise ValueError("Невідома структура або версія")
    if db["as_of"] is not None:
        stamp(datetime.fromisoformat(db["as_of"]))
    ids = set()
    for key, versions in db["records"].items():
        if not isinstance(versions, list) or not versions:
            raise ValueError("Порожня історія публікації")
        for row in versions:
            m = decode_message(row["message"])
            if identity(m) != key or row["hash"] != m.revision or not row["events"]:
                raise ValueError("Некоректна ревізія")
            stamp(datetime.fromisoformat(row["received"]))
            if (row["id"] in ids or type(m.official) is not bool
                    or type(row["changed"]) is not bool or not row["group"] or not row["grouping"]):
                raise ValueError("Повторений ID ревізії або некоректне джерело")
            ids.add(row["id"])
            for event in row["events"]:
                Category(event["category"])
                if not {"region", "scope", "evidence", "reason", "event_at"} <= event.keys():
                    raise ValueError("Неповна подія")
    for name, state in db["status"].items():
        allowed = {"UNKNOWN"} | {v for k, v in RULES.values() if k == name}
        if name == "damage":
            allowed.update(("PARTIAL", "RESTORED"))
        if (set(state) != set(initial()["status"][name]) or state["value"] not in allowed
                or any(type(state[k]) is not bool for k in ("stale", "review", "incomplete", "conflict"))
                or not set(state["proof"] + state["issues"]) <= ids
                or (state["value"] != "UNKNOWN" and not (state["at"] and state["proof"]))):
            raise ValueError("Некоректний статус або втрачено докази")
        if state["at"]:
            stamp(datetime.fromisoformat(state["at"]))
    for change in db["changes"]:
        if change["domain"] not in DOMAINS or not set(change["proof"]) <= ids:
            raise ValueError("Втрачено історію рішення")


def load(path):
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return initial()
    try:
        db = json.loads(raw)
        checksum = db.pop("checksum")
        if checksum != digest(db):
            raise ValueError("Контрольна сума")
        validate(db)
        return db
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"Пошкоджена історія {path}, запис зупинено") from exc


def _save(path, db):
    validate(db)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False, encoding="utf-8", mode="w") as stream:
            temp = Path(stream.name)
            json.dump(dict(db, checksum=digest(db)), stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        load(temp)
        os.replace(temp, path)
    finally:
        if temp:
            temp.unlink(missing_ok=True)


def identity(m):
    if not (m.message_id or m.url) or not m.publisher or not m.platform:
        raise ValueError("Бракує ідентифікатора публікації")
    return json.dumps([m.source_id or m.publisher, m.platform, m.message_id or link_key(m.url)])


def ingest(db, messages, now, log, project=None):
    for m in sorted(messages, key=lambda x: (identity(x), stamp(x.edited_at) or "", x.revision)):
        original = m
        if project:
            m = project(m)
        key = identity(m)
        versions = db["records"].get(key, [])
        prior = db.get("dedup", {}).get(digest(key), [])
        edited = stamp(m.edited_at)
        if not versions and not prior and not (m.published_at or m.published_date) and db["as_of"]:
            log.append(("UNVERIFIED_RETURN", key))
            continue
        published = stamp(m.published_at) or (m.published_date.isoformat() if m.published_date else None)
        previous_date = None
        if versions:
            prev_fields = versions[-1]["message"]
            previous_date = prev_fields.get("published_at") or prev_fields.get("published_date")
        elif prior:
            previous_date = prior[-1][2]
        redated = bool(previous_date and published and previous_date != published)
        if redated and not (m.event_at and now - TTL < m.event_at <= now):
            categories = sorted({str(e.category) for e in classify(original, as_of=now)})
            log.append(("UNVERIFIED_RETURN", key, categories))
            continue
        if prior:
            last = prior[-1]
            if (not versions and last[0] == m.revision and last[3] == edited
                    and (last[4] or not m.supplemented) and (not origin_hash(m) or last[5] == origin_hash(m))):
                log.append(("SAME", key))
                continue
            latest_edit = versions[-1]["message"].get("edited_at") if versions else last[3]
            if ((latest_edit and (not edited or edited < latest_edit))
                    or any(v[0] == m.revision for v in prior) and (not edited or edited == latest_edit)
                    and (versions or last[0] != m.revision)):
                log.append(("OLDER_REVISION", key))
                continue
        archived = not versions and not prior and (
                m.published_at and m.published_at < now - PUBLICATION_RETENTION or
                not m.published_at and m.published_date and m.published_date < (now - PUBLICATION_RETENTION).date())
        db["records"][key] = versions
        if versions:
            prev = decode_message(versions[-1]["message"])
            kind = relation(prev, m)
            if kind == "SAME" and encode_message(m) == versions[-1]["message"]:
                log.append(("SAME", key))
                continue
            if (prev.edited_at and (not m.edited_at or m.edited_at < prev.edited_at)
                    or any(v["hash"] == m.revision for v in versions[:-1])
                    and (not m.edited_at or m.edited_at == prev.edited_at)):
                log.append(("OLDER_REVISION", key))
                continue
        facts = []
        for event in classify(original, as_of=now):
            fact = vars(event).copy()
            del fact["message"]
            fact["event_at"] = stamp(event.event_at)
            if project:
                # Fixed markers preserve all contextual vetoes used by candidates().
                text = event.evidence.casefold()
                markers = ("волин", "гав", "аварій", "відключ", "введено", "скасовано",
                           "знеструм", "віднов", "окрем", "громад", "район", "частин",
                           "приклад", "спрост", "нібито", "фейк", "селі", "локальн")
                tokens = [word for word in markers if word in text]
                for pattern, marker in ((r"населен\w+ пункт", "населений пункт"),
                                        (r"міст[аі]\b", "міста"),
                                        (r"аварійн\w* відключ", "аварійні відключення")):
                    if re.search(pattern, text):
                        tokens.append(marker)
                if re.search(r"\b(?:не|немає|відсутн\w*|запереч\w*|неправд\w*|недостовір\w*)\b", text):
                    tokens.append("заперечення")
                fact["evidence"] = " ".join(tokens)
            facts.append(fact)
        fresh = [e for e in facts if e["region"] == "volyn" and not e["stale"]
                 and e["category"] != "IRRELEVANT" and e["event_at"]
                 and stamp(now - TTL) < e["event_at"] <= stamp(now)]
        if archived and not fresh:
            log.append(("UNVERIFIED_RETURN", key))
            del db["records"][key]
            continue
        changed = bool(versions and (versions[-1]["hash"] != m.revision or versions[-1]["changed"]))
        row = {"id": digest([key, versions[-1]["id"] if versions else "", stamp(now), encode_message(m)]),
               "changed": changed,
               "received": stamp(now), "message": encode_message(m), "hash": m.revision,
               "events": facts}
        kind = "EDIT" if archived else "NEW_PUBLICATION"
        if archived or redated:
            row["changed"] = True
            log.append(("REVIEW_REVISION", key, sorted({str(e["category"]) for e in facts})))
        if prior and not versions:
            kind = "EDIT" if last[0] != m.revision else "SUPPLEMENT"
            # A compact fingerprint is not sufficient evidence for a decision.
            entry = compact_row(row)
            if any(v[0] == entry[0] and v[3:6] == entry[3:6] for v in prior):
                log.append(("OLDER_REVISION", key))
                del db["records"][key]
                continue
            # Re-evaluate the full incoming material, never the fingerprint.
            # An edit timestamp by itself cannot refresh an old claim.
            if not fresh:
                prior.append(entry)
                del db["records"][key]
                log.append((kind, key, "COMPACT_ONLY"))
                log.append(("REVIEW_REVISION", key, entry[6]))
                continue
            row["changed"] = True
            if not redated:
                log.append(("REVIEW_REVISION", key, entry[6]))
        if versions:
            kind = "EDIT" if versions[-1]["hash"] != m.revision else "SUPPLEMENT"
        log.append((kind, key, [str(e["category"]) for e in facts]))
        # A batch may contain several versions of the same publication.
        row.update(group=row["id"], grouping="Окрема публікація")
        versions.append(row)


def direct(m):
    return (m.official is True and m.publisher in AUTHORITY and not m.original_url
            and not m.original_id and m.origin[0] == m.publisher)


def group_rows(db, log):
    """Index strong links and exact text separately. Never chain weak similarities."""
    groups = defaultdict(list)
    index = defaultdict(list)
    rows = [(decode_message(v[-1]["message"]), v[-1]) for v in db["records"].values()]
    rows.sort(key=lambda pair: (not direct(pair[0]), stamp(pair[0].published_at) or "",
                                pair[1]["received"], identity(pair[0])))
    for m, row in rows:
        keys = []
        if m.origin_link or m.url:
            keys.append(("url", link_key(m.origin_link or m.url)))
        if m.origin[1]:
            keys.append(("id", *m.origin))
        keys.append(("text", digest(" ".join(m.body.casefold().split()))))
        root = row["id"]
        reason = "Окрема публікація"
        for key in keys:
            for other, leader in index[key]:
                kind = relation(m, other)
                if kind == "POSSIBLE_COPY":
                    reason = "POSSIBLE_COPY без доказу спільного походження"
                    continue
                if key[0] == "text" and (m.platform == other.platform or m.event_at != other.event_at
                        or m.origin_link or other.origin_link or m.original_id or other.original_id):
                    continue
                if key[0] == "id" and m.platform != other.platform and not (
                        m.original_id or other.original_id or m.origin_link or other.origin_link):
                    continue
                if kind in ("REPRINT", "SAME"):
                    root = leader
                    reason = f"{kind} за {key[0]}"
                    break
            if root != row["id"]:
                break
        if root == row["id"]:
            for key in keys:
                index[key].append((m, root))
        elif row.get("group") != root:
            log.append(("REPRINT", identity(m), reason, root))
        row.update(group=root, grouping=reason)
        groups[root].append((m, row))
    return groups


def candidates(groups, now, revisions):
    decisions = defaultdict(list)
    issues = defaultdict(list)
    for root, members in groups.items():
        m, row = members[0]
        for fact in row["events"]:
            category = fact["category"]
            if fact["region"] != "volyn":
                continue
            text = fact["evidence"].casefold()
            if category == "SUPPLY_RESTORED":
                if fact["scope"] == "local":
                    continue  # No address/incident identifier to match local repairs.
                domain = "damage"
                value = "RESTORED" if fact["extent"] == "full" else "PARTIAL"
            elif category in RULES:
                domain, value = RULES[category]
            elif category == "UNKNOWN" and re.search(r"\bс?гав\b|аварійн\w* відключ|спрост", text):
                if not fact["stale"]:
                    issues["mode"].append(root)
                continue
            else:
                continue
            instant = fact["event_at"] or stamp(m.source_time)
            if domain == "warning":
                instant = stamp(m.source_time)
            if (instant and instant <= stamp(now - TTL)) or fact["stale"]:
                continue
            if (not direct(m) or not m.published_at or stamp(m.published_at) > row["received"] or not instant
                    or instant > stamp(now) or (m.edited_at and m.edited_at > now)
                    or domain == "mode" and (fact["scope"] != "region" or root in revisions or
                        re.search(r"окрем|громад|район|частин|приклад|спрост|нібито|фейк|"
                                  r"населен\w+ пункт|міст[аі]\b|селі\b|локальн", text))
                    or category == "SUPPLY_RESTORED" and (fact["extent"] == "unspecified"
                        or fact["extent"] == "full" and re.search(r"громад|район|населен\w+ пункт", text))):
                issues[domain].append(root)
                continue
            decisions[domain].append((instant, value, AUTHORITY[m.publisher], root))
    return decisions, issues


def decide(db, groups, now, gaps, first, observations=None):
    # A changed claim cannot reverse a previous decision by itself.
    revisions = {rows[-1]["id"] for rows in db["records"].values() if rows[-1]["changed"]}
    decisions, issues = candidates(groups, now, revisions)
    if observations is not None:
        observations["excluded_roots"] = len({uid for ids in issues.values() for uid in ids})
        observations["eligible_roots"] = len({d[-1] for rows in decisions.values() for d in rows})
    notifications = []
    all_rows = {r["id"]: r for rows in db["records"].values() for r in rows}
    for domain, state in db["status"].items():
        before = state["value"]
        old_proof = set(state["proof"])
        problems = {uid for uid in issues[domain]
                    if datetime.fromisoformat(all_rows[uid]["received"]) > now - TTL}
        for versions in db["records"].values():
            if versions[-1]["id"] in revisions and old_proof.intersection(v["id"] for v in versions[:-1]):
                problems.add(versions[-1]["id"])
        conflict = state["conflict"]
        conflict_at = state["conflict_at"]
        reason = "Збережено останній стан" if state["proof"] else "Немає підтверджень"
        by_time = defaultdict(list)
        for instant, value, priority, root in decisions[domain]:
            if not state["at"] or instant >= state["at"]:
                by_time[instant].append((value, priority, root))
        for instant, items in sorted(by_time.items()):
            if conflict_at and instant < conflict_at:
                continue
            values = {v for v, _, _ in items}
            if instant == state["at"]:
                values.add(state["value"])
            # A repeated phrase may still contradict an existing decision. Keep
            # the strongest witness per text and action, never count copies twice.
            sources = []
            seen = set()
            for action, _, uid in sorted(items, reverse=True):
                signature = (action, all_rows[uid]["message"]["text"].casefold().strip())
                if signature not in seen:
                    sources.append(uid)
                    seen.add(signature)
            if len(values) > 1 or instant == conflict_at:
                conflict = True
                conflict_at = instant
                problems.update(sources)
                reason = "Протилежні свідчення за однаковий час"
                continue
            value, priority, _ = max(items)
            if instant == state["at"]:
                existing = {all_rows[p]["message"]["text"].casefold().strip() for p in sources}
                state["proof"] = sorted(set(sources + [p for p in state["proof"]
                    if all_rows[p]["message"]["text"].casefold().strip() not in existing]))
                continue
            if value == state["value"] and state["proof"] and all(
                    all_rows[uid]["grouping"].startswith("POSSIBLE_COPY")
                    and any(all_rows[uid]["message"]["text"] == all_rows[p]["message"]["text"]
                            for p in state["proof"]) for uid in sources):
                # Do not refresh or resolve a conflict with a likely syndication.
                continue
            if domain == "mode" and state["at"] and value != state["value"]:
                old_rank = max(AUTHORITY[all_rows[p]["message"]["publisher"]] for p in state["proof"])
                if priority < old_rank and state["at"] > stamp(datetime.fromisoformat(instant) - TTL):
                    conflict = True
                    conflict_at = instant
                    problems.update(sources)
                    reason = "Суперечність із чинним пріоритетним джерелом"
                    continue
            if domain == "damage" and value in ("PARTIAL", "RESTORED") and state["value"] == "UNKNOWN":
                problems.update(sources)
                continue
            conflict = False
            conflict_at = None
            problems = {uid for uid in problems
                        if (all_rows[uid]["message"]["published_at"] or all_rows[uid]["received"]) >= instant}
            reason = "Пізніше пряме підтвердження за часом події або оригіналу"
            if state["value"] != value:
                db["changes"].append(dict(domain=domain, previous=state["value"], value=value,
                                          at=instant, received=stamp(now), proof=sources, reason=reason))
            state.update(value=value, at=instant, proof=sources)
        stale = bool(state["at"] and state["at"] <= stamp(now - TTL))
        if conflict:
            problems.update(state["issues"])
        if conflict and "Суперечність" not in reason and "Протилежні" not in reason:
            reason = "Попередня суперечність не усунена"
        if problems and not conflict:
            reason = "Доказ змінено або даних недостатньо"
        if stale:
            reason += ". Підтвердження застаріло"
        if gaps:
            reason += ". Неповне вікно джерел"
        state.update(stale=stale, conflict=conflict, conflict_at=conflict_at, issues=sorted(problems),
                     incomplete=bool(gaps or problems or not state["proof"]),
                     review=bool(stale or conflict or problems or gaps), reason=reason)
        if not first and before != state["value"] and not state["review"]:
            notifications.append((domain, before, state["value"]))
    return notifications


def origin_hash(m):
    origin = [m.origin_link, m.original_publisher, m.original_id, stamp(m.original_published_at)]
    return digest(origin) if any(origin) else None


def compact_row(row):
    m = decode_message(row["message"])
    return [row["hash"], row["received"], stamp(m.published_at) or row["message"].get("published_date"),
            stamp(m.edited_at), m.supplemented, origin_hash(m),
            sorted({str(e["category"]) for e in row["events"]})]


def validate_compact(index):
    for key, values in index.items():
        if not re.fullmatch("[a-f0-9]{64}", key) or not isinstance(values, list) or not values:
            raise ValueError("Індекс дедуплікації")
        for version, received, published, edited, extra, origin, categories in values:
            if (not re.fullmatch("[a-f0-9]{64}", version) or type(extra) is not bool
                    or origin is not None and not re.fullmatch("[a-f0-9]{64}", origin)
                    or not isinstance(categories, list) or not categories):
                raise ValueError("Некоректна компактна ревізія")
            for value in (received, edited if edited is not None else received):
                if stamp(datetime.fromisoformat(value)) != value:
                    raise ValueError("Час ревізії")
            if published is not None:
                if len(published) == 10:
                    date.fromisoformat(published)
                else:
                    stamp(datetime.fromisoformat(published))
            for category in categories:
                Category(category)


def protected_rows(db, recent):
    # Group IDs are revision IDs. Explicit attribution can also join two groups.
    edges = defaultdict(set)
    links = defaultdict(set)
    reasons = defaultdict(set)
    for change in db["changes"]:
        reasons["journal"].update(change["proof"])
    for state in db["status"].values():
        reasons["proof"].update(state["proof"])
        reasons["issues"].update(state["issues"])
        if state["conflict"] or state["conflict_at"]:
            reasons["conflict"].update(state["issues"] + state["proof"])
            if len(set(state["issues"] + state["proof"])) < 2:
                reasons["incomplete_conflict"].update(r["id"] for v in db["records"].values() for r in v)
    owners = {r["id"]:k for k,v in db["records"].items() for r in v}
    for versions in db["records"].values():
        latest = versions[-1]["id"]
        for row in versions:
            uid, root = row["id"], row["group"]
            edges[uid].add(root)
            edges[root].add(uid)
            if root not in owners:
                reasons["missing_group"].add(uid)
            if uid != latest:
                edges[uid].add(latest)
            m = row["message"]
            if uid == latest and m.get("url"):
                links["url", link_key(m["url"])].add(uid)
            if m.get("original_url"):
                links["url", link_key(m["original_url"])].add(uid)
            if uid == latest and m.get("message_id"):
                links["id", m["publisher"], m["message_id"]].add(uid)
            if m.get("original_id"):
                links["id", m.get("original_publisher") or m["publisher"], m["original_id"]].add(uid)
    # Do not tie every revision together simply because it has the same URL.
    for members in links.values():
        keys = {owners[u] for u in members}
        if len(keys) > 1:
            anchor = min(members)
            edges[anchor].update(members)
            for uid in members:
                edges[uid].add(anchor)
    roots = set().union(*reasons.values())
    keep = roots | recent
    stack = list(keep)
    while stack:
        uid = stack.pop()
        for dep in edges[uid] - keep:
            keep.add(dep)
            stack.append(dep)
    keep.intersection_update(owners)
    reasons["linked_or_latest"] = keep - recent - roots
    return keep, len(roots | reasons["linked_or_latest"]), {k:len(v) for k,v in reasons.items()}


def prune(db, now):
    change_cut = stamp(now - CHANGE_RETENTION)
    full_cut = stamp(now - PUBLICATION_RETENTION)
    rev_cut = stamp(now - REVISION_RETENTION)
    index_cut = stamp(now - DEDUP_RETENTION)
    count = len(db["changes"])
    db["changes"] = [c for c in db["changes"] if c["received"] >= change_cut]
    stats = dict(publications=0, revisions=0, dedup=0, changes=count-len(db["changes"]),
                 migrated=db["schema_version"] == 1)
    db["schema_version"] = 2
    index = db.setdefault("dedup", {})
    for key, versions in list(index.items()):
        retained = [v for v in versions if v[1] >= index_cut]
        stats["dedup"] += len(versions)-len(retained)
        if retained:
            index[key] = retained
        else:
            del index[key]
    recent = {r["id"] for versions in db["records"].values() for r in versions
              if r["received"] >= (full_cut if r is versions[-1] else rev_cut)}
    keep, stats["protected"], stats["reasons"] = protected_rows(db, recent)
    for key, versions in list(db["records"].items()):
        retained = []
        for row in versions:
            if row["id"] in keep:
                retained.append(row)
            elif row["received"] >= index_cut:
                index.setdefault(digest(key), []).append(compact_row(row))
        if retained:
            db["records"][key] = retained
        else:
            del db["records"][key]
            stats["publications"] += 1
        stats["revisions"] += len(versions)-max(1, len(retained))
    for entries in index.values():
        if len(entries) > 1:
            entries.sort(key=lambda v: (v[1], v[3] or ""))
    return stats


def process(path, messages, now, *, gaps=()):
    """One local snapshot. Caller reports missing sources or known gaps explicitly."""
    path = Path(path)
    db = load(path)
    result = advance(db, messages, now, gaps=gaps)
    _save(path, db)
    return result


def advance(db, messages, now, *, gaps=(), project=None, observations=None, cleanup=True):
    """Update an isolated snapshot. Caller owns the commit boundary."""
    first = db["as_of"] is None
    if not first and stamp(now) < db["as_of"]:
        raise ValueError("Час запуску передує останньому знімку")
    before = {k: v["value"] for k, v in db["status"].items()}
    log = []
    ingest(db, messages, now, log, project)
    groups = group_rows(db, log)
    alerts = decide(db, groups, now, gaps, first, observations)
    db.update(as_of=stamp(now), gaps=list(gaps))
    if cleanup:
        prune(db, now)
    new_ids = {item[1] for item in log if item[0] == "NEW_PUBLICATION"}
    review = [entry for entry in log if entry[0] in ("UNVERIFIED_RETURN", "REVIEW_REVISION")]
    return {"review_required": bool(review), "previous": before, "status": db["status"], "log": log,
            "new_events": [dict(event, proof=root) for root, members in groups.items()
                           if all(identity(m) in new_ids for m, _ in members)
                           for event in members[0][1]["events"]
                           if event["category"] != "IRRELEVANT" and not event["stale"]],
            "potential_notifications": alerts, "gaps": list(gaps),
            "sources": {r["id"]: [r["message"]["publisher"], r["message"]["url"]]
                        for rows in db["records"].values() for r in rows
                        if any(r["id"] in st["proof"] + st["issues"] for st in db["status"].values())}}


def demo(fixture):
    with TemporaryDirectory() as folder:
        for step in json.loads(Path(fixture).read_text(encoding="utf-8")):
            result = process(Path(folder) / "history.json", map(decode_message, step["messages"]),
                             datetime.fromisoformat(step["now"]), gaps=step.get("gaps", []))
            print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    import sys
    sys.stdout.reconfigure(encoding="utf-8")
    demo(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).with_name("emergency_demo.json"))
