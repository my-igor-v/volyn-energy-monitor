import unittest
from unittest.mock import Mock
from dataclasses import replace
from datetime import timedelta
from email.utils import format_datetime
from datetime import datetime, timezone
import requests

from emergency_classifier import classify, relation, Category
from emergency_sources import batch, collect, fetch, sources, parse, FetchError, retry_delay, preview
from contextlib import redirect_stdout
from io import StringIO

TG, UKR, OVA, VOE, SUS, INFO, INTER, KMU = sources()
POST = """<div data-post="energyofukraine/8557">
<a class="tgme_widget_message_photo_wrap"></a>
<div class="tgme_widget_message_text js-message_text">Через обстріли <b>на Волині</b> знеструмлено будинки</div>
<time datetime="2026-12-26T07:33:00Z"></time></div>"""
NEWS = '<a href="/pro-tovarystvo/novyny/26/12/24/">24.12.26 - Привітання</a>'
ITEM = """<item><title>На Волині введено ГАВ</title>
<link>https://suspilne.media/1470187-x/</link><guid>1470187</guid>
<description><![CDATA[<p>Про це повідомило <a href="https://t.me/energyofukraine/8557">Міненерго</a></p>]]></description>
<pubDate>Sat, 26 Dec 2026 10:14:38 +0200</pubDate></item>"""


def feed(items):
    return '<rss xmlns="http://backend.userland.com/rss2"><channel>' + items + '</channel></rss>'


def response(code, retry=None):
    obj = requests.Response()
    obj.status_code = code
    obj._content = b"ok"
    obj._content_consumed = True
    if retry:
        obj.headers["Retry-After"] = retry
    return obj


class SourceTests(unittest.TestCase):
    def test_config(self):
        self.assertEqual([s.interval_minutes for s in sources()], [5,5,5,15,15,15,15,30])
        self.assertEqual(sum(s.official for s in sources()), 5)

    def test_caption(self):
        (m,), skipped = parse(TG, POST)
        self.assertTrue(m.caption)
        self.assertEqual(m.published_at.hour, 9)
        self.assertEqual(m.published_at.utcoffset(), timedelta(hours=2))
        self.assertEqual(classify(m, as_of=m.published_at)[0].category, Category.DAMAGE_OUTAGE)
        self.assertEqual(skipped, 0)

    def test_revisions(self):
        (m,), _ = parse(TG, POST + POST)
        edit = POST.replace("будинки", "села").replace("<time ", '<time data-edited="2026-12-26T10:00:00+02:00" ')
        (n,), _ = parse(TG, edit)
        self.assertEqual(relation(m, n), "EDIT")
        self.assertEqual(n.edited_at.hour, 10)
        with self.assertRaises(ValueError):
            parse(TG, POST + edit)

    def test_reactions_and_edit_marker(self):
        markup = POST.replace("<time", '<div>🔥21</div><span class="tgme_widget_message_meta">edited </span><time')
        (m,), _ = parse(TG, markup)
        self.assertNotIn("🔥", m.body)
        self.assertTrue(m.edit_marked)
        self.assertIsNone(m.edited_at)

    def test_original_in_same_batch(self):
        rows = list(batch([SUS, TG], Mock(side_effect=[feed(ITEM), POST])))
        copy, original = rows[0][1][0], rows[1][1][0]
        self.assertEqual(copy.original_published_at, original.published_at)
        self.assertEqual(copy.published_at.hour, 10)
        self.assertEqual(relation(copy, original), "REPRINT")

    def test_console(self):
        console = StringIO()
        with redirect_stdout(console):
            preview([SUS, TG], Mock(side_effect=[FetchError("403"), POST]))
        for value in ["403", "DAMAGE_OUTAGE", "volyn", TG.id, "09:33", "https://t.me/energyofukraine/8557"]:
            self.assertIn(value, console.getvalue())

    def test_article(self):
        rss = feed(ITEM.replace("На Волині введено ГАВ", "Через обстріли є знеструмлення")
                   .replace("energyofukraine", "unrelated"))
        page = ('<p>Про це повідомило <a href="http://t.me/energyofukraine/8557">Міненерго</a></p>'
                '<p>На Волині через обстріли знеструмлено будинки</p>')
        for article in [page, FetchError("403")]:
            (_, (m,), warning), = collect([SUS], Mock(side_effect=[rss, article]))
            if article == page:
                self.assertEqual(m.origin, ("minenergo", "8557"))
                self.assertIn("Волині", m.body)
                self.assertFalse(warning)
            else:
                self.assertTrue(warning)
                self.assertFalse(m.origin_link)

    def test_other_cities(self):
        (m,), _ = parse(TG, POST)
        for city in ["Миколаєва", "Дніпро"]:
            other = replace(m, caption=f"{city} без світла через атаку")
            self.assertEqual(classify(other, as_of=m.published_at)[0].region, "other")

    def test_date_only(self):
        (m,), _ = parse(VOE, NEWS)
        self.assertEqual(str(m.published_date), "2026-12-24")
        self.assertIsNone(m.published_at)
        self.assertEqual(m.title, "Привітання")
        self.assertEqual(relation(m, m), "SAME")

    def test_html_article(self):
        page = NEWS.replace("Привітання", "Застосовано ГАВ")
        (_, (m,), _), = batch([VOE], Mock(side_effect=[page, "<p>На Волині введено ГАВ</p>"]))
        self.assertEqual(m.text, "На Волині введено ГАВ")
        self.assertIsNone(m.published_at)

    def test_rss(self):
        (m,), bad = parse(SUS, feed(ITEM + "<item/>"))
        self.assertEqual(bad, 1)
        self.assertFalse(m.official)
        self.assertEqual(m.origin, ("minenergo", "8557"))
        self.assertIsNone(m.source_time)
        self.assertEqual(m.published_at.hour, 10)
        self.assertEqual(m.message_id, "1470187")

    def test_unrelated_links(self):
        for item in [ITEM.replace("energyofukraine", "fake"), ITEM.replace("повідомило", "текст"),
                     ITEM.replace("Міненерго</a>", "https://t.me/energyofukraine/8557</a>")]:
            (m,), _ = parse(SUS, feed(item))
            self.assertFalse(m.origin_link)
            self.assertFalse(m.official)

    def test_bad_data(self):
        for s, body in [(SUS, "<rss>"), (SUS, feed("")), (SUS, feed(ITEM.replace("+0200", ""))),
                        (TG, POST[:-7]), (TG, ""), (UKR, POST), (VOE, "captcha"),
                        (VOE, NEWS.replace("24.12", "99.12"))]:
            with self.subTest(s=s.id), self.assertRaises(Exception):
                parse(s, body)

    def test_isolation(self):
        get = Mock(side_effect=[POST, FetchError("403"), NEWS, feed(ITEM)])
        result = list(collect([TG, UKR, replace(OVA, enabled=False), VOE, SUS], get))
        self.assertEqual([len(row[1]) for row in result], [1,0,1,1])
        self.assertEqual(get.call_count, 4)

    def test_errors(self):
        for code, retry in [(403, None), (429, "120"), (503, "60"), (302, None)]:
            get = Mock(return_value=response(code, retry))
            with self.assertRaises(FetchError):
                fetch(TG.url, get=get, sleep=Mock())
            self.assertEqual(get.call_count, 1)
        date = format_datetime(datetime.now(timezone.utc) + timedelta(minutes=1))
        self.assertGreater(retry_delay(date), 50)

    def test_retry(self):
        for first in [requests.Timeout(), response(500), response(429,"1")]:
            get = Mock(side_effect=[first, response(200)])
            sleep = Mock()
            self.assertEqual(fetch(TG.url, get=get, sleep=sleep), "ok")
            sleep.assert_called_once_with(1)
            self.assertEqual(get.call_count, 2)
        get = Mock(side_effect=requests.ConnectionError())
        with self.assertRaises(FetchError):
            fetch(TG.url, get=get, sleep=Mock())
        self.assertEqual(get.call_count, 2)
