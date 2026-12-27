"""Offline evidence extraction. No state transitions or delivery."""
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from enum import StrEnum
from hashlib import sha256
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

KYIV = ZoneInfo("Europe/Kyiv")


class Category(StrEnum):
    EMERGENCY_ACTIVE = "EMERGENCY_ACTIVE"
    EMERGENCY_CANCELLED = "EMERGENCY_CANCELLED"
    DAMAGE_OUTAGE = "DAMAGE_OUTAGE"
    LOCAL_OUTAGE = "LOCAL_OUTAGE"
    SUPPLY_RESTORED = "SUPPLY_RESTORED"
    SCHEDULE_UPDATE = "SCHEDULE_UPDATE"
    POTENTIAL_EMERGENCY = "POTENTIAL_EMERGENCY"
    IRRELEVANT = "IRRELEVANT"
    UNKNOWN = "UNKNOWN"


CHANNELS = {"energyofukraine": "minenergo", "ukrenergo": "ukrenergo",
            "volynskaoda": "volyn_ova", "energy_volyn_official": "volynoblenergo"}
LOCAL = {"volyn_ova", "volynoblenergo"}


def link_key(url):
    parts = urlsplit(url)
    host = (parts.hostname or "").removeprefix("www.")
    path = parts.path.rstrip("/")
    if host == "t.me":
        path = path.removeprefix("/s/").strip("/").lower()
        return f"t.me/{path}"
    return host + path + ("?" + parts.query if parts.query else "")


@dataclass(frozen=True)
class Message:
    # Publisher identifiers and official flag are supplied by the trusted adapter.
    publisher: str
    platform: str
    message_id: str
    published_at: datetime | None
    text: str
    url: str = ""
    caption: str = ""
    official: bool = False
    original_publisher: str = ""
    original_url: str = ""
    original_id: str = ""
    original_published_at: datetime | None = None
    event_at: datetime | None = None
    edited_at: datetime | None = None
    title: str = ""
    published_date: date | None = None
    source_id: str = ""
    edit_marked: bool = False
    supplemented: bool = False

    def __post_init__(self):
        for t in (self.published_at, self.original_published_at, self.event_at, self.edited_at):
            if t is not None and t.utcoffset() is None:
                raise ValueError("Потрібен час із часовим поясом")

    @property
    def body(self):
        return "\n".join(dict.fromkeys(s.strip() for s in (self.title, self.text, self.caption) if s.strip()))

    @property
    def origin_link(self):
        if self.source_id:  # Adapters supply only explicit, validated attribution.
            return self.original_url
        link = re.search(r"https?://(?:www\.)?t\.me/(?:s/)?[\w]+/\d+", self.body, re.I)
        return self.original_url or (link[0] if link else "")

    @property
    def origin(self):
        key = link_key(self.origin_link)
        tg = re.fullmatch(r"t\.me/(\w+)/(\d+)", key)
        author = self.original_publisher or (CHANNELS.get(tg[1], tg[1]) if tg else "")
        if not author and not self.official and not self.source_id:
            for name, pattern in (("minenergo", "міненерго|міністерств[оа] енергетики"),
                                  ("ukrenergo", "укренерго"), ("volynoblenergo", "волиньобленерго"),
                                  ("volyn_ova", "волинськ[аої]+ ова")):
                attribution = r'(?:повідом\w*|за даними|за інформацією|—)\s+(?:у\s+)?[«"]?'
                if re.search(attribution + "(?:" + pattern + ")", self.body, re.I):
                    author = name
                    break
        uid = self.original_id or (tg[2] if tg else "")
        if not (author or key or uid):
            uid = self.message_id
        return author or self.publisher, uid

    @property
    def source_time(self):
        if self.original_published_at:
            return self.original_published_at
        if self.origin_link or self.original_id or self.origin[0] != self.publisher:
            return None
        return self.published_at

    @property
    def revision(self):
        return sha256(self.body.encode()).hexdigest()


def relation(a: Message, b: Message) -> str:
    """Compare publications, not event state. Only SAME and REPRINT are duplicates."""
    def identity(m):
        return m.publisher, m.platform, m.message_id

    def root(m):
        return link_key(m.origin_link or m.url)

    if (a.message_id and identity(a) == identity(b)) or (a.url and link_key(a.url) == link_key(b.url)):
        return "SAME" if a.revision == b.revision else "EDIT"
    if root(a) and root(a) == root(b):
        return "REPRINT"
    for copy, original in ((a, b), (b, a)):
        if (copy.original_id or copy.origin_link) and copy.origin[1] and copy.origin == (original.publisher, original.message_id):
            return "REPRINT"
    if a.original_id and a.origin == b.origin:
        return "REPRINT"
    def normalized(m):
        return " ".join(m.body.casefold().split())
    if (a.published_at and b.published_at and normalized(a) and normalized(a) == normalized(b)
            and abs(a.published_at - b.published_at) <= timedelta(hours=12)):
        return "REPRINT" if a.origin[0] == b.origin[0] else "POSSIBLE_COPY"
    return "DISTINCT"


@dataclass(frozen=True)
class Event:
    message: Message
    category: Category
    region: str
    scope: str
    event_at: datetime | None
    confidence: str
    reason: str
    evidence: str
    stale: bool
    quoted: bool
    extent: str = "unspecified"


VOLYN = r"\bволин(?:ь|і|ню|ськ(?:а|ої|ій|у|ою))\b"
TOWN = r"\b(?:луцьк\w*|ковел\w*|нововолинськ\w*|володимирі|камінь-каширськ\w*|ківерц\w*|рожищ\w*|любомл\w*)\b"
OTHER = (r"\b(?:київ|києв|харків|житомир|запоріз|рівнен|львів|донецьк|одес|сумськ|миколаєв|дніпро\b|"
         r"черкас|чернігів|чернівец|дніпропетров|херсон|вінниц|миколаїв|полтав|луган|"
         r"хмельниц|тернопіл|закарпат|івано-франків|кіровоград|кропивниц|дніпрі)\w*")
GAV = r"\bс?гав\b|(?:аварійн|екстрен)\w*\s+(?:відключ|вимк|графік|обмежен)\w*|графік\w* аварійн\w*"
OFF = r"знеструм\w*|без (?:світла|електро\w*|живлення)|зникло світло"
RESTORE = r"(?:відновлено|відновили|відновлене|повернули) (?:електропостачання|живлення|світло)|зажив(?:или|лено)|(?:живлення|електропостачання|світло) (?:повністю |частково )?(?:відновлено|відновлене|повернули)"
SCHEDULE = r"\bгпв\b|(?:графік\w* погодинн|погодинн\w+ графік)"
FUTURE = r"\b(?:мож\w+|ймовір\w*|імовір\w*|очіку\w*|плану\w*|якщо|у разі|за умови|завтра|буде|будуть|запровадять|введуть|застосують|діятимуть|попереджа\w*)\b"
CANCEL = r"\b(?:скасувал[иа]|скасован[оі]|відмінили|відмінено|припинено|знято|скасовуємо)\b"
ACTIVE = r"\b(?:введен[оі]|введено|ввели|уведено|застосовано|застосовуються|застосовуємо|запроваджен[оі]|запровадили|діють|вводимо|вводяться|впроваджено)\b"
HISTORY = r"\b(?:вчора|учора|раніше|торік|минул\w+|були|діяли|застосовували|архів\w*|позавчора|тому)\b"
SPLIT = re.compile(
    r"(?<!\bм)(?<!\bс)[.!]+(?!\d)|(?<=\?)\s+|[;\n]+|,\s*(?:а|але|проте|однак|натомість)\s+(?!також)"
    r"|,?\s+(?:і|та)\s+(?=(?:оновлено|скасовано|відновлено|запроваджено|введено|знеструмлено)\b)"
    r"|,\s*(?=(?:на|у|в)\s+(?:волин|" + OTHER + r"))", re.I)
MONTHS = "січня лютого березня квітня травня червня липня серпня вересня жовтня листопада грудня".split()


def geography(text, author):
    local = re.search(TOWN, text)
    volyn = re.search(VOLYN, text)
    other = re.search(OTHER, text)
    if re.search(r"крім волин|окрім волин|за винятком волин", text):
        return "other", "other"
    if other and (not (volyn or local) or re.search(r"волинськ\w+ ова", text)):
        return "other", "other"
    if local:
        return "volyn", "local"
    if volyn and not re.search(r"волинськ\w+ ова", text):
        return "volyn", "partial" if re.search(r"частин|частково|деяк", text) else "region"
    if re.search(r"україн|країн[іи]|всіх област|низці област|регіон", text):
        return "ukraine", "national"
    if volyn or "волиньобленерго" in text or author in LOCAL:
        return "volyn", "region"
    return "unknown", "unknown"


def event_time(text, msg):
    """Return (instant, calendar date). Do not invent midnight for date-only claims."""
    clock = re.search(r"\b([01]?\d|2[0-3]):([0-5]\d)\b", text)
    date = re.search(r"\b(\d\d?)\.(\d\d?)\.(\d{4})\b", text)
    named = re.search(r"\b(\d\d?) (" + "|".join(MONTHS) + r")(?: (\d{4}))?\b", text)
    if msg.event_at:
        return msg.event_at, None
    if date:
        base = datetime(int(date[3]), int(date[2]), int(date[1]), tzinfo=KYIV)
    elif named:
        if not named[3] and not msg.source_time:
            return None, None
        year = int(named[3]) if named[3] else msg.source_time.astimezone(KYIV).year
        base = datetime(year, MONTHS.index(named[2]) + 1, int(named[1]), tzinfo=KYIV)
    elif msg.source_time:
        base = msg.source_time.astimezone(KYIV)
        base += timedelta(days=1 if "завтра" in text else -1 if "чора" in text else 0)
    else:
        return None, None
    if not clock:
        return None, base.date() if date or named else None
    return base.replace(hour=int(clock[1]), minute=int(clock[2]), second=0, microsecond=0), None


def repeated_summary(heading, detail):
    """Keep both claims when a location, count or operational caveat differs."""
    first, second = heading.evidence.casefold(), detail.evidence.casefold()
    if heading.category not in (Category.DAMAGE_OUTAGE, Category.LOCAL_OUTAGE, Category.SCHEDULE_UPDATE):
        return first.strip(" .!") == second.strip(" .!")
    places = TOWN + "|" + OTHER + r"|\d+"
    if re.findall(places, first) != re.findall(places, second):
        return False
    def terms(fragment):
        return set(re.findall(r"\w+", fragment)) - {"частину", "частина", "частини"}
    left, right = terms(first), terms(second)
    common = len(left & right)
    return (left <= right or right <= left or
            common >= 4 and common >= .8*min(len(left), len(right)))


def classify(message: Message, *, as_of: datetime) -> list[Event]:
    """Use an explicit observation time so fixtures and replays are deterministic."""
    if as_of.utcoffset() is None:
        raise ValueError("Потрібен час із часовим поясом")
    events = []
    author = message.origin[0]
    previous_gav = False
    body = message.body
    # Separate a new regional claim even when the conjunction is omitted.
    body = re.sub(r"(?i)(\b(?:гав|відключення|скасовано|введено|діють))\s+(?:а|але|однак)\s+", r"\1; ", body)
    for raw in SPLIT.split(body):
        fragment = raw.strip()
        if not fragment:
            continue
        text = " ".join(fragment.casefold().split())
        def has(pattern):
            return re.search(pattern, text) is not None
        region, scope = geography(text, author)
        unbranded = re.sub(r'[«“"](?:волиньобленерго|укренерго|міненерго|волинська ова)[»”"]', "", text)
        quoted = bool(re.search('[«»“”"]', unbranded))
        try:
            when, day = event_time(text, message)
        except ValueError:
            events.append(Event(message, Category.UNKNOWN, region, scope, None, "low",
                                "Некоректна дата", fragment, True, quoted))
            continue
        anchor = when or message.source_time
        today = as_of.astimezone(KYIV).date()
        stale = (has(HISTORY) or bool(day and day < today)
                 or bool(message.published_date and message.published_date < today and (message.platform == "html" or not anchor))
                 or bool(anchor and as_of - anchor >= timedelta(hours=12)))
        future = (has(FUTURE) or bool(day and day > today)
                  or bool(anchor and anchor > as_of))
        negated = has(r"\b(?:не|нібито|фейк\w*|спрост\w*|неправд\w*|недостовір\w*|немає|відсутн\w*|запереч\w*)\b")
        gav = has(GAV) or (previous_gav and has(r"^(?:на|у|в) .{1,35}[-–—] (?:скасовано|введено|діють)$"))
        previous_gav = gav
        cancelled = has(CANCEL)
        schedule_mention = has(SCHEDULE)
        outage = has(OFF)
        restored = has(RESTORE)
        schedule = schedule_mention and has(r"онов\w+|оприлюд\w+|змін\w+|опублік\w+|складено")
        local = has(r"аварі[яїю]|обрив|пошкоджен\w* ліні")
        categories = []

        if region == "other":
            categories.append((Category.IRRELEVANT, "Інша територія"))
        elif negated and (gav or outage or restored or schedule or has(r"не відновл|не зажив")):
            categories.append((Category.UNKNOWN, "Заперечення або спростування"))
        else:
            if not gav and has(r"поза графіком"):
                category = Category.POTENTIAL_EMERGENCY if future else Category.UNKNOWN
                categories.append((category, "Поза графіком без прямої вказівки на ГАВ"))
            if gav:
                if ((cancelled and has(ACTIVE)) or schedule_mention
                        or has(r"\?|чутк|перевірте|чи діють|чи введено|скасовано (?:наказ|рішення|попередження)")
                        or (has(OTHER) and has(VOLYN) and has(r"знеструм|відновл|живлення|повідом|допомог"))):
                    categories.append((Category.UNKNOWN, "Суперечливі дії"))
                elif future and not (cancelled or has(r"скасу|скасов|знят|припин")):
                    categories.append((Category.POTENTIAL_EMERGENCY, "Умова або прогноз"))
                elif (future or stale or not anchor or region != "volyn" or scope == "local"
                      or has(r"попереджен|навчан|тренув|поширю\w+ інформац|відключення через сильн")
                      or len(re.findall(r"\b\d{1,2}:\d{2}\b", text)) > 1
                      or (not message.official and not (message.origin_link and author in CHANNELS.values()))
                      or has(r"через (?:негод|вітер|бурев|аварі)|скасують|скасувати|якби|начебто|приклад|цитат|зразок")
                      or has(r"\b(?:повідомлення|інформаці\w+) про (?:те, що )?.*скасован")
                      or (has(OTHER) and has(r"волиньобленерго|волинськ\w+ ова"))):
                    categories.append((Category.UNKNOWN, "Недостатньо доказів чинного обласного режиму"))
                elif cancelled:
                    categories.append((Category.EMERGENCY_CANCELLED, "Явне скасування ГАВ"))
                elif has(ACTIVE):
                    categories.append((Category.EMERGENCY_ACTIVE, "Явне застосування ГАВ"))
                else:
                    categories.append((Category.UNKNOWN, "Згадка без підтвердженої дії"))
            if schedule and not has(r"можлив|плану|якщо|оновлять"):
                categories.append((Category.SCHEDULE_UPDATE, "Публікація або зміна ГПВ"))
            if restored and not future:
                categories.append((Category.SUPPLY_RESTORED, "Підтверджене відновлення"))
            if outage and not future and (not restored or has(r"залиш\w* без|залишаються знеструм")):
                if has(r"обстріл|удар|атак|пошкодж|негод|бурев|вітер|бойов"):
                    categories.append((Category.DAMAGE_OUTAGE, "Знеструмлення через пошкодження"))
                elif local or scope == "local":
                    categories.append((Category.LOCAL_OUTAGE, "Локальна перерва"))
            elif local and not future and not restored and not negated and has(r"мереж|ліні|підстанц"):
                categories.append((Category.LOCAL_OUTAGE, "Аварія у мережі"))
            if not categories and (outage or restored or has(r"відновлювальн|відновленням? електро|відключ|зажив|тривають роботи з відновлення")):
                categories.append((Category.UNKNOWN, "Бракує підтвердження події"))

        for category, reason in categories:
            extent = "unspecified"
            if category == Category.SUPPLY_RESTORED:
                if has(r"частков|частин"):
                    extent = "partial"
                elif has(r"повністю|усім|всім|усіх|всіх"):
                    extent = "full"
            confidence = "high" if message.official else "medium"
            if stale or category == Category.UNKNOWN or region == "unknown":
                confidence = "low"
            events.append(Event(message, category, region, scope, when, confidence,
                                reason, fragment, stale, quoted, extent))
    if not events:
        category = Category.IRRELEVANT if message.body else Category.UNKNOWN
        events.append(Event(message, category, "unknown", "unknown", None, "low",
                            "Немає даних про подію", message.body, False, False))
    if message.title and message.text:
        # Suppress a summary repeated in the description, never opposite actions.
        headings = {}
        unique = []
        for event in events:
            scope = event.scope
            if event.category == Category.DAMAGE_OUTAGE and scope == "partial":
                scope = "region"
            key = (event.category, event.region, scope, event.event_at, event.extent,
                   event.stale, event.quoted, event.reason)
            if event.evidence in message.title:
                headings[key] = len(unique)
            elif key in headings and event.category not in (Category.UNKNOWN, Category.IRRELEVANT):
                index = headings[key]
                heading = unique[index]
                if repeated_summary(heading, event):
                    if event.scope == "partial" or (event.scope == heading.scope
                                                     and len(event.evidence) > len(heading.evidence)):
                        unique[index] = event
                    del headings[key]
                    continue
            unique.append(event)
        return unique
    return events
