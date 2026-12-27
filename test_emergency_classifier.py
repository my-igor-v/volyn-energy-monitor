import unittest
from dataclasses import replace
from datetime import datetime, timedelta

from emergency_classifier import Category as C, KYIV, Message, classify, relation

NOW = datetime(2026, 12, 26, 9, 33, tzinfo=KYIV)
MIN = Message("minenergo", "telegram", "8557", NOW,
              "Через обстріли на ранок знеструмлена частина споживачів в м.Київ, "
              "а також у Волинській, Житомирській та Запорізькій областях.",
              "https://t.me/energyofukraine/8557", official=True)
MODES = {C.EMERGENCY_ACTIVE, C.EMERGENCY_CANCELLED}


def events(text, **kwargs):
    return classify(replace(MIN, text=text, **kwargs), as_of=NOW)


class ClassifierTests(unittest.TestCase):
    def test_voe_headline(self):
        observed = datetime(2025, 10, 16, 19, tzinfo=KYIV)
        # Replay time is synthetic. The headline supplies the actual start.
        msg = Message("volynoblenergo", "html", "16-1", observed,
                      "З 18:30 16.10.2025 на території Волинської області застосовано ГАВ",
                      "https://energy.volyn.ua/pro-tovarystvo/novyny/25/10/16-1/", official=True)
        event, = classify(msg, as_of=observed)
        self.assertEqual(event.category, C.EMERGENCY_ACTIVE)
        self.assertEqual(event.event_at, observed.replace(hour=18, minute=30))
        self.assertTrue(classify(msg, as_of=NOW)[0].stale)

    def test_ministry(self):
        event, = classify(MIN, as_of=NOW)
        self.assertEqual((event.category, event.region, event.scope),
                         (C.DAMAGE_OUTAGE, "volyn", "partial"))
        self.assertIsNone(event.event_at)
        self.assertEqual(event.confidence, "high")

    def test_reprints(self):
        copies = []
        for publisher, uid, delay in (("suspilne", "1470187", 41),
                                      ("ukrinform", "4199066", 54),
                                      ("interfax", "1258163", 64)):
            copy = Message(publisher, "rss", uid, NOW + timedelta(minutes=delay),
                           "За даними Міненерго, " + MIN.text,
                           original_url=MIN.url.replace("https:", "http:"),
                           original_published_at=NOW)
            self.assertEqual(copy.origin, ("minenergo", "8557"))
            self.assertEqual(copy.source_time, NOW)
            self.assertEqual(relation(MIN, copy), "REPRINT")
            self.assertEqual(classify(copy, as_of=copy.published_at)[0].category, C.DAMAGE_OUTAGE)
            self.assertIsNone(replace(copy, original_published_at=None).source_time)
            copies.append(copy)
        self.assertEqual(relation(copies[0], copies[2]), "REPRINT")

    def test_geography(self):
        for region in ["На Волині", "Волинська ОВА повідомляє", "Волиньобленерго",
                       "Волинь", "У Волинській області", "У Київській, Волинській та Львівській областях"]:
            with self.subTest(region=region):
                self.assertEqual(events(region + " — запроваджено ГАВ")[0].category, C.EMERGENCY_ACTIVE)
        self.assertEqual(events("На Київщині діють ГАВ")[0].category, C.IRRELEVANT)
        self.assertEqual(events("По всій Україні введено ГАВ")[0].region, "ukraine")

    def test_local(self):
        event, = events("У Луцьку аварія на лінії, мешканці без світла")
        self.assertEqual((event.category, event.scope), (C.LOCAL_OUTAGE, "local"))

    def test_cancel(self):
        self.assertEqual(events("На Волині аварійні відключення скасовано")[0].category,
                         C.EMERGENCY_CANCELLED)

    def test_recovery(self):
        for word, extent in [("частково", "partial"), ("повністю", "full")]:
            event, = events(f"На Волині {word} відновлено електропостачання")
            self.assertEqual((event.category, event.extent), (C.SUPPLY_RESTORED, extent))

    def test_forecast(self):
        for s in ["На Волині можливі відключення поза графіком",
                  "На Волині з 11:00 введено ГАВ", "Якщо буде дефіцит, на Волині введуть ГАВ"]:
            self.assertEqual(events(s)[0].category, C.POTENTIAL_EMERGENCY)

    def test_schedule(self):
        self.assertEqual(events("Оновлено графіки погодинних відключень на завтра")[0].category,
                         C.SCHEDULE_UPDATE)

    def test_mixed(self):
        for text in ["У Києві діють ГАВ, а на Волині ГАВ скасовано",
                     "У Києві діють ГАВ, на Волині — скасовано"]:
            self.assertEqual([e.category for e in events(text)], [C.IRRELEVANT, C.EMERGENCY_CANCELLED])
        result = events("На Волині діють ГАВ. У Ковелі через обстріл знеструмлено будинки.")
        self.assertEqual([e.category for e in result], [C.EMERGENCY_ACTIVE, C.DAMAGE_OUTAGE])

    def test_conflict(self):
        both = events("На Волині введено ГАВ. На Волині ГАВ скасовано.")
        self.assertEqual({e.category for e in both}, MODES)
        self.assertEqual(events("На Волині введено й скасовано ГАВ")[0].category, C.UNKNOWN)

    def test_expiry(self):
        msg = replace(MIN, text="На Волині діють ГАВ")
        event, = classify(msg, as_of=NOW + timedelta(hours=12))
        self.assertTrue(event.stale)
        self.assertEqual(event.category, C.UNKNOWN)

    def test_no_false_modes(self):
        for text in [
            "На Волині ГАВ не введено", "На Волині ГАВ не скасовано",
            "В Україні введено ГАВ", "На Волині немає ГАВ",
            "На Волині введено ГАВ?", "Чи скасовано ГАВ на Волині?",
            "На Волині ГАВ будуть скасовані", "На Волині ГАВ скасують",
            "На Волині вчора введено ГАВ", "На Волині 15.11.2025 введено ГАВ",
            "Волинська ОВА повідомила про ГАВ у Києві",
            "На Волині аварійні відключення через негоду",
            "На Волині тривають роботи з відновлення електропостачання",
            "У Харківській області діють ГАВ. Волині передали обладнання",
            "У Києві запроваджено ГАВ, а на Волині частково відновлено живлення",
            "На Волині можливе введення ГАВ", "На Волині опубліковано ГПВ",
            "На Волині діють відключення поза графіком",
            "На Волині скасовано відключення поза графіком",
            "15 грудня на Волині застосовано ГАВ",
            "Скасовано рішення про введення ГАВ на Волині",
            "Волиньобленерго повідомляє про те, що в Києві діють ГАВ",
            "На Волині частково відновлено живлення а у Києві діють ГАВ",
            "Спростовано фейк «на Волині введено ГАВ»", MIN.text, ""]:
            with self.subTest(text=text):
                self.assertFalse(MODES.intersection(e.category for e in events(text)))

    def test_untrusted_quote(self):
        event, = events("«На Волині введено ГАВ»", publisher="media", official=False)
        self.assertTrue(event.quoted)
        self.assertEqual(event.category, C.UNKNOWN)

    def test_activity_is_not_restoration(self):
        for text in ["Тривають роботи з відновлення на Волині",
                     "На Волині електропостачання не відновлено",
                     "На Волині працюють над відновленням електропостачання"]:
            self.assertEqual(events(text)[0].category, C.UNKNOWN)

    def test_edited_post_reclassified(self):
        initial = replace(MIN, text="На Волині введено ГАВ")
        edit = replace(initial, text="UPD На Волині ГАВ скасовано", edited_at=NOW)
        self.assertEqual(relation(initial, edit), "EDIT")
        self.assertEqual(classify(edit, as_of=NOW)[0].category, C.EMERGENCY_CANCELLED)

    def test_original_link_in_text(self):
        article = Message("media", "html", "314", NOW, MIN.text + " " + MIN.url)
        self.assertEqual(article.origin, ("minenergo", "8557"))
        self.assertIsNone(article.source_time)
        self.assertEqual(relation(article, MIN), "REPRINT")

    def test_irrelevant(self):
        self.assertEqual(events("На Волинь передали обладнання")[0].category, C.IRRELEVANT)

    def test_versions(self):
        self.assertEqual(relation(MIN, MIN), "SAME")
        self.assertEqual(relation(MIN, replace(MIN, text="UPD На Волині ГАВ скасовано")), "EDIT")
        copy = replace(MIN, platform="whatsapp", message_id="17", url="")
        self.assertEqual(relation(MIN, copy), "REPRINT")
        self.assertEqual(relation(MIN, replace(copy, publisher="media")), "POSSIBLE_COPY")
        self.assertEqual(relation(MIN, replace(copy, published_at=NOW + timedelta(days=1))), "DISTINCT")

    def test_caption_and_time(self):
        self.assertEqual(events("", caption="На Волині введено ГАВ")[0].category, C.EMERGENCY_ACTIVE)
        self.assertEqual(events("На Волині 31.02.2026 введено ГАВ")[0].category, C.UNKNOWN)
        with self.assertRaises(ValueError):
            replace(MIN, published_at=NOW.replace(tzinfo=None))


if __name__ == "__main__":
    unittest.main()
