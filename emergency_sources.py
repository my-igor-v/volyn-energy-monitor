"""One-shot public GET adapters. No scheduler, storage or delivery."""
from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import sys
import time
from urllib.parse import urljoin, urlsplit
import xml.etree.ElementTree as ET

import requests

from emergency_classifier import CHANNELS, KYIV, Category, Message, classify, link_key


@dataclass(frozen=True)
class Source:
    id: str
    publisher: str
    platform: str
    url: str
    official: bool
    primary: bool
    enabled: bool
    interval_minutes: int


def sources(path=Path(__file__).with_name("emergency_sources.json")):
    entries = [Source(**item) for item in json.loads(path.read_text(encoding="utf-8"))]
    if len({s.id for s in entries}) != len(entries):
        raise ValueError("Повторений ID джерела")
    for s in entries:
        if (not s.id or not s.publisher or s.platform not in PARSERS
                or not s.url.startswith("https://") or not urlsplit(s.url).hostname
                or type(s.interval_minutes) is not int or s.interval_minutes < 1
                or not all(type(x) is bool for x in (s.official, s.primary, s.enabled))):
            raise ValueError(f"Некоректна конфігурація {s.id}")
    return entries


class FetchError(Exception):
    pass


def retry_delay(value):
    if not value:
        return 1
    if value.isdecimal():
        return int(value) if len(value) < 13 else 10**12
    try:
        return max(0, (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds())
    except (ValueError, TypeError, OverflowError):
        return None


def fetch(url, *, get=requests.get, sleep=time.sleep, strict_retry=False):
    for attempt in range(2):
        try:
            with get(url, timeout=(4, 10), allow_redirects=False, stream=True,
                     headers={"User-Agent": "VolynEnergyMonitor/1.0"}) as response:
                code = response.status_code
                if code == 200:
                    data = bytearray()
                    for chunk in response.iter_content(65536):
                        data.extend(chunk)
                        if len(data) > 4_000_000:
                            raise FetchError("Відповідь перевищує 4 МБ")
                    return data.decode("utf-8-sig")
                after = response.headers.get("Retry-After")
                delay = retry_delay(after)
                if (strict_retry and after) or attempt or not (code == 429 or 500 <= code < 600) or delay is None or delay > 3:
                    raise FetchError(f"HTTP {code}")
        except requests.RequestException as exc:
            if attempt:
                raise FetchError(type(exc).__name__) from exc
            delay = 1
        sleep(delay)


class Markup(HTMLParser):
    """Extract closed anchors, paragraphs and Telegram data-post blocks."""
    def __init__(self, html):
        super().__init__()
        self.links, self.paragraphs, self.posts, self.words = [], [], [], []
        self.anchor = self.paragraph = self.post = None
        self.depth = 0
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        classes = (a.get("class") or "").split()
        if tag == "a":
            self.anchor = (a.get("href") or "", len(self.words))
        if tag == "p":
            self.paragraph = (len(self.words), len(self.links))
        if tag == "br":
            self.words.append("\n")
        if tag == "div":
            self.depth += 1
            if "data-post" in a:
                self.post = {"id": a["data-post"], "depth": self.depth}
            if self.post and "tgme_widget_message_text" in classes:
                self.post["start"] = len(self.words), self.depth
        if self.post:
            if tag == "time" and a.get("datetime"):
                self.post.setdefault("time", a["datetime"])
            if a.get("data-edited"):
                self.post["edited"] = a["data-edited"]
            if "tgme_widget_message_meta" in classes:
                self.post["meta"] = len(self.words)
            if any(c.startswith(("tgme_widget_message_photo", "tgme_widget_message_video",
                                 "tgme_widget_message_grouped")) for c in classes):
                self.post["media"] = True

    def handle_data(self, data):
        self.words.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self.anchor:
            href, start = self.anchor
            self.links.append((href, "".join(self.words[start:]).strip()))
            self.anchor = None
        if tag == "p" and self.paragraph:
            start, links = self.paragraph
            self.paragraphs.append(("".join(self.words[start:]).strip(), self.links[links:]))
            self.paragraph = None
        if tag == "div":
            if self.post:
                index, depth = self.post.get("start", (0, -1))
                if depth == self.depth:
                    self.post["text"] = "".join(self.words[index:]).strip()
                    del self.post["start"]
                if self.post["depth"] == self.depth:
                    if "meta" in self.post:
                        meta = "".join(self.words[self.post["meta"]:])
                        self.post["marked"] = bool(re.search(r"\bedited\b", meta))
                    self.posts.append(self.post)
                    self.post = None
            self.depth -= 1


def timestamp(value):
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        dt = parsedate_to_datetime(value)
    if dt.utcoffset() is None:
        raise ValueError("Невідомий часовий пояс")
    return dt.astimezone(KYIV)


def message(s, uid, url, **fields):
    return Message(publisher=s.publisher, platform=s.platform, message_id=uid,
                   url=url, official=s.official, source_id=s.id, **fields)


def telegram(s, data, rejected=None):
    channel = urlsplit(s.url).path.split("/")[-1]
    for item in Markup(data).posts:
        match = re.fullmatch(re.escape(channel) + r"/(\d+)", item["id"] or "", re.I)
        if not match or not item.get("text") or not item.get("time"):
            if rejected is not None:
                rejected["INVALID_ID" if not match else "MISSING_TEXT" if not item.get("text")
                         else "MISSING_TIME"] += 1
            yield None
            continue
        try:
            yield message(s, match[1], "https://t.me/" + item["id"],
                          published_at=timestamp(item["time"]),
                          edit_marked=bool(item.get("marked") or item.get("edited")),
                          edited_at=timestamp(item["edited"]) if item.get("edited") else None,
                          text="" if item.get("media") else item["text"],
                          caption=item["text"] if item.get("media") else "")
        except (ValueError, OverflowError):
            if rejected is not None:
                rejected["INVALID_TIME"] += 1
            yield None


def same_site(s, url):
    parts = urlsplit(url)
    return (parts.scheme == "https" and parts.netloc == urlsplit(s.url).netloc
            and bool(parts.path.strip("/")))


def html_news(s, data, rejected=None):
    for href, label in Markup(data).links:
        url = urljoin(s.url, href)
        if not url.startswith(s.url) or url == s.url:
            continue
        match = re.fullmatch(r"(\d{2}\.\d{2}\.\d{2}(?:\d{2})?)\s*[-–—]\s*(.+)", label, re.S)
        if not match:
            continue
        try:
            date = datetime.strptime(match[1], "%d.%m.%y" if len(match[1]) == 8 else "%d.%m.%Y")
            yield message(s, "", url, published_at=None, published_date=date.date(),
                          title=match[2].strip(), text="")
        except ValueError:
            if rejected is not None:
                rejected["INVALID_DATE"] += 1
            yield None


def attribution(paragraphs):
    candidates = set()
    for text, links in paragraphs:
        if not re.search(r"повідом\w*|за даними|за інформацією|зазнач\w*|заяв\w*", text, re.I):
            continue
        for href, label in links:
            match = re.fullmatch(r"t\.me/(\w+)/(\d+)", link_key(href))
            if not match or match[1] not in CHANNELS:
                continue
            name = CHANNELS[match[1]]
            keywords = {"minenergo": "міненерго|міністерств[ао] енергетики",
                        "volyn_ova": "волинськ[аої]+ ова", "ukrenergo": "укренерго",
                        "volynoblenergo": "волиньобленерго"}
            if label and re.search(keywords[name], text, re.I) and re.search(
                    keywords[name] + r"|повідом\w*|зазнач\w*|заяв\w*|телеграм\w*", label, re.I):
                candidates.add((name, href, match[2]))
    if len(candidates) == 1:
        author, link, uid = candidates.pop()
        return dict(original_publisher=author, original_url=link, original_id=uid)
    return {}


def rss(s, data, rejected=None):
    if "<!DOCTYPE" in data.upper():
        raise ValueError("DTD не підтримується")
    root = ET.fromstring(data)
    if root.tag.split("}")[-1] != "rss":
        raise ValueError("Очікується RSS")
    for item in root.findall("./{*}channel/{*}item"):
        fields = {node.tag.split("}")[-1]: (node.text or "").strip() for node in item}
        try:
            reason = "MISSING_FIELD"
            url = fields["link"]
            title = fields["title"]
            reason = "EMPTY_TITLE" if not title else "INVALID_LINK"
            if not title or not same_site(s, url):
                raise ValueError("Пошкоджений запис")
            reason = "INVALID_CONTENT"
            markup = Markup(fields.get("encoded") or fields.get("description", ""))
            reason = "INVALID_TIME" if fields.get("pubDate") else "MISSING_TIME"
            edited = fields.get("updated")
            yield message(s, fields.get("guid", ""), url, title=title,
                          published_at=timestamp(fields["pubDate"]),
                          edited_at=timestamp(edited) if edited else None,
                          text=" ".join("".join(markup.words).split()),
                          **attribution(markup.paragraphs))
        except (KeyError, ValueError, OverflowError):
            if rejected is not None:
                rejected[reason] += 1
            yield None


PARSERS = {"telegram": telegram, "rss": rss, "html": html_news}


def parse(s, data, *, stats=None):
    records = {}
    rejected = 0
    reasons = Counter()
    found = 0
    for msg in PARSERS[s.platform](s, data, reasons):
        found += 1
        if msg is None:
            rejected += 1
            continue
        key = msg.message_id or msg.url
        if key in records and records[key].revision != msg.revision:
            if stats is not None:
                stats.update(reasons={"CONFLICTING_ID": 1})
            raise ValueError("Різні версії одного запису у відповіді")
        if key in records:
            reasons["DUPLICATE"] += 1
        records[key] = msg
    if stats is not None:
        stats.update(found=found, accepted=len(records), rejected=found-len(records),
                     reasons=dict(reasons))
    if not records:
        raise ValueError("Немає придатних публікацій")
    return list(records.values()), rejected


def enrich(s, messages, download):
    """Read at most two relevant articles per site. Keep the listing on failure."""
    failures = 0
    candidates = [m for m in messages if not m.original_url and re.search(
        r"знеструм|без світла|аварійн\w* відключ|екстрен\w* відключ|віднов\w* електропостач|\bс?гав\b",
        m.body, re.I)]
    candidates.sort(key=lambda m: not bool(re.search("волин", m.body, re.I)))
    for m in candidates[:2]:
        try:
            page = Markup(download(m.url))
            paragraphs = [(p, links) for p, links in page.paragraphs if p and len(p) < 2500]
            extra = [p for p, _ in paragraphs if (s.platform == "html" or (
                     not re.search(r"волин", m.body, re.I) and re.search(r"волин", p, re.I)))
                     and re.search(r"знеструм|електропостач|відключ|без світла|ГАВ\b", p, re.I)
                     and p not in m.body]
            fields = attribution(paragraphs)
            if not paragraphs:
                failures += 1
            messages[messages.index(m)] = replace(m, text="\n".join([m.text, *extra[:2]]).strip(), **fields)
        except Exception:
            failures += 1
    return failures


def collect(entries, download=fetch):
    for s in entries:
        if not s.enabled:
            continue
        try:
            messages, skipped = parse(s, download(s.url))
        except Exception as exc:
            yield s, [], f"{type(exc).__name__}: {exc}"
            continue
        failures = enrich(s, messages, download) if s.platform != "telegram" else 0
        warnings = []
        if skipped:
            warnings.append(f"пропущено {skipped}")
        if failures:
            warnings.append(f"статей недоступно {failures}")
        yield s, messages, ", ".join(warnings)


def batch(entries, download=fetch):
    """Resolve primary timestamps only against direct posts in this run."""
    yield from resolve(list(collect(entries, download)))


def resolve(rows):
    originals = {link_key(m.url): m for _, messages, _ in rows for m in messages
                 if m.official and m.platform == "telegram" and not m.original_url}
    for s, messages, warning in rows:
        messages = list(messages)
        for index, m in enumerate(messages):
            original = originals.get(link_key(m.original_url))
            if original and original.publisher == m.original_publisher:
                messages[index] = replace(m, original_published_at=original.published_at)
        yield s, messages, warning


def preview(entries, download=fetch):
    for s, messages, warning in batch(entries, download):
        dates = [m.published_at.isoformat() if m.published_at else m.published_date.isoformat()
                 for m in messages]
        print(s.id, len(messages), max(dates, default="—"), warning,
              "редаговано", sum(m.edit_marked or m.edited_at is not None for m in messages))
        counts = Counter()
        for msg, published in zip(messages, dates):
            try:
                events = classify(msg, as_of=datetime.now(KYIV))
            except (ValueError, OverflowError) as exc:
                print(s.id, msg.url, "Помилка класифікації", exc)
                continue
            for event in events:
                if event.category == Category.IRRELEVANT:
                    continue
                counts[event.category] += 1
                print(event.category, event.region, s.id, published, msg.url, event.reason,
                      msg.original_url, msg.original_published_at or "", event.event_at or "",
                      "застаріле" if event.stale else "", event.evidence[:120])
        if counts:
            print(dict(counts))


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    preview(sources())
