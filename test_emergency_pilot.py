import hashlib
from dataclasses import replace
from datetime import timedelta, datetime, timezone
import math
from pathlib import Path
from random import Random
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import Mock, patch

import emergency_articles as articles
import emergency_monitor as mon
import emergency_store as store
import emergency_transfer as transfer
from test_emergency_monitor import A, B, RSS, HTML, KMU, item, success, response
from test_emergency_history import msg, T

URL = "https://suspilne.media/volyn/123-abc/"
PAGE = "<p>На Волині через обстріли знеструмлено будинки</p>"


def simulate():
    rng = Random(51)
    for jitter in (0, 10, 30, 60):
        old, new = [], []
        h = {}
        for i in range(288):
            start = T + timedelta(seconds=300*i+rng.randint(0, jitter))
            actual = start + timedelta(seconds=1)
            if not old or start >= old[-1]+timedelta(seconds=300):
                old.append(actual)
            wait = mon.boundary_wait([A], {A.id:h}, start)
            if mon.due(A, h, start+timedelta(seconds=wait)):
                actual += timedelta(seconds=wait)
                new.append(actual)
                h = mon.update(A, h, mon.Result(error="NETWORK", attempted=mon.stamp(actual)), actual, start)
        def report(times):
            gaps = sorted(int((b-a).total_seconds()) for a,b in zip(times,times[1:]))
            return len(times), gaps[math.ceil(.95*len(gaps))-1]
        yield jitter, report(old), report(new)


class Pilot(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.reader = Mock(return_value=(PAGE,1,0))
        self.post = replace(item(RSS), text="Знеструмлено низку областей", url=URL)

    def step(self, minute, pairs):
        def run(pending, end):
            return {s.id:pairs[s] for s in pending}
        return mon.cycle(self.folder, enabled=True, initialize=minute==0,
                         entries=list(pairs), run=run, reader=self.reader, now=T+timedelta(minutes=minute))

    def state(self):
        return store.read(self.folder)[0]

    def test_simulation(self):
        self.assertEqual(list(simulate()), [(0,(144,600),(288,300)),(10,(178,604),(288,308)),
                                            (30,(179,612),(288,322)),(60,(178,617),(260,574))])

    def test_slots(self):
        midnight = datetime(2027,1,1,tzinfo=timezone.utc)
        for s in (A, RSS, HTML, KMU):
            period = s.interval_minutes*60
            h = mon.update(s, {}, success(item(s)), midnight-timedelta(seconds=period-30))
            self.assertFalse(mon.due(s,h,midnight-timedelta(seconds=1)))
            self.assertTrue(mon.due(s,h,midnight))
            later = midnight+timedelta(days=12)
            self.assertTrue(mon.due(s,h,later))
            h = mon.update(s,h,success(item(s)),later)
            self.assertFalse(mon.due(s,h,later+timedelta(seconds=period-1)))
            self.assertFalse(mon.due(s,h,midnight))

    def test_retry(self):
        for code in (429,503,403):
            get = Mock(return_value=response(code,"650"))
            r = mon.poll(A,get)
            h = mon.update(A,{},r,T)
            self.assertFalse(mon.due(A,h,T+timedelta(seconds=649)))
            self.assertTrue(mon.due(A,h,T+timedelta(seconds=650)))
            self.assertEqual(r.requests,1)

    def test_budget(self):
        results = mon.parallel([A,B],time.monotonic()-1)
        r = self.step(0,{A:results[A.id],B:mon.Result(error="BUDGET",attempted=mon.stamp(T),requests=1)})
        stats = r["metrics"]
        self.assertEqual((stats["skipped"],stats["interrupted"],stats["requests"]),(1,1,1))
        self.assertTrue(stats["budget"])
        self.assertIsNone(self.state()["health"][A.id]["last_attempt"])
        self.assertEqual(self.step(1,{A:success(item(A)),B:success(item(B))})["checked"],[A.id])

    def test_worker_start(self):
        counters = [0]*4
        mon.bind(counters)
        with patch.object(mon.adapters,"fetch",side_effect=lambda url,get,strict_retry:
                          get(url).text), patch.object(mon,"poll", wraps=mon.poll) as worker:
            # Replace the transport before the observation callback is invoked.
            original = worker._mock_wraps
            worker.side_effect = lambda s,trace:original(s,Mock(return_value=response(429,"500")),trace)
            mon.timed_worker(worker,A,0,time.monotonic()+5)
        self.assertGreater(counters[0],0)
        self.assertEqual(counters[1:3],[1,500])

    def test_refusal_and_preserve(self):
        self.step(0,{A:success(msg(publisher=A.publisher))})
        r = self.step(800,{A:mon.Result(error="HTTP",http=403,requests=1)})
        self.assertTrue(r["metrics"]["all_down"])
        self.assertEqual(r["metrics"]["missed_slots"],159)
        self.assertEqual(r["metrics"]["success_age_seconds"][A.id],48000)
        self.assertEqual(r["status"]["mode"]["value"],"ACTIVE")
        self.assertTrue(r["status"]["mode"]["proof"])

    def test_paths(self):
        self.assertTrue(articles.allowed(RSS,URL))
        for url in (URL+"?token=x",URL+"#private",URL.replace("media","media@evil.com"),
                    URL.replace("https","http"),URL+"../",URL.replace("volyn","%2e%2e"),
                    URL.replace("media","media:443"),URL.replace("volyn","a/b")):
            self.assertFalse(articles.allowed(RSS,url))
        self.step(0,{RSS:success(replace(self.post,url=URL+"?key=x"))})
        self.reader.assert_not_called()

    def test_article_limit(self):
        html = replace(item(HTML),text="Без світла",url=HTML.url+"26/12/24/")
        kmu = replace(item(KMU),text="Без світла",url="https://www.kmu.gov.ua/news/test")
        r = self.step(0,{RSS:success(self.post,replace(self.post,message_id="2",url=URL.replace("123","234"))),
                         HTML:success(html),KMU:success(kmu)})
        self.assertEqual(r["metrics"]["article_requests"],2)
        self.assertEqual(len({c.args[0].split("/")[2] for c in self.reader.call_args_list}),2)

    def test_enrich_before_geo(self):
        self.step(0,{RSS:success(self.post)})
        self.step(15,{RSS:success(self.post)})
        rows = next(iter(self.state()["history"]["records"].values()))
        self.assertEqual(len(rows),1)
        self.assertTrue(rows[0]["message"]["supplemented"])
        self.assertFalse(rows[0]["changed"])
        self.reader.assert_called_once()
        self.step(30,{RSS:success(replace(self.post,text="Знеструмлено ще дві області"))})
        self.assertTrue(next(iter(self.state()["history"]["records"].values()))[-1]["changed"])
        self.assertEqual(self.reader.call_count,2)

    def test_late_supplement(self):
        m = replace(self.post,text="На Волині через обстріли знеструмлені будинки")
        with patch.object(mon.articles,"supplement",return_value=0):
            self.step(0,{RSS:success(m)})
        self.step(15,{RSS:success(m)})
        rows = next(iter(self.state()["history"]["records"].values()))
        self.assertEqual(len(rows),2)
        self.assertFalse(rows[-1]["changed"])

    def test_partial(self):
        self.reader.return_value = ("",1,0)
        for minute in (0,15):
            r = self.step(minute,{RSS:success(self.post)})
            self.assertTrue(r["metrics"]["incomplete"])
        self.reader.assert_called_once()

    def test_redirect(self):
        with patch.object(articles.requests,"get",return_value=response(302)) as get:
            self.assertEqual(articles.download(URL,[0,0]),"")
            get.assert_called_once_with(URL,timeout=4,allow_redirects=False,stream=True)

    def test_no_room(self):
        r = success(self.post)
        articles.supplement([RSS],{RSS.id:r},{"health":{}},time.monotonic()+2,self.reader)
        self.reader.assert_not_called()
        self.assertTrue(r.partial)

    def test_private(self):
        secret = "privateXYZ"
        m = replace(msg(publisher=A.publisher),message_id=secret,
                    url="https://user:privateXYZ@t.me/x?token=privateXYZ",
                    caption="Authorization: Bearer "+secret,title=secret)
        self.step(0,{A:success(m),B:mon.Result(error="NETWORK",detail=secret)})
        mon.fault(self.folder,"BUDGET",T)
        for name in store.FILES:
            self.assertNotIn(secret,(self.folder/name).read_text(encoding="utf8"))
        self.assertTrue(self.state()["history"]["status"]["mode"]["proof"])

    def test_foreign(self):
        (self.folder/"other").touch()
        with self.assertRaises(store.Conflict):
            self.step(0,{A:success(item(A))})

    def test_link(self):
        with patch.object(Path,"is_symlink",return_value=True):
            with self.assertRaises(store.Conflict):
                self.step(0,{A:success(item(A))})

    def test_bundle(self):
        self.step(0,{A:success(msg(publisher=A.publisher))})
        data = transfer.bundle(self.folder)
        with TemporaryDirectory() as d:
            transfer.unpack(transfer.pack(data),Path(d))
            self.assertEqual(transfer.bundle(Path(d)),data)
        with self.assertRaises(ValueError):
            transfer.unpack({"snapshot":"!"*100001},self.folder)

    def test_trial(self):
        self.check_trial(Path(__file__).parent)

    def check_trial(self, root):
        trial = (root/"templates"/"emergency-trial.yml").read_text(encoding="utf8")
        for word in ("contents: write","schedule:","push","emergency-state","secrets."):
            self.assertNotIn(word,trial)
        self.assertIn("persist-credentials: false",trial)
        self.assertEqual(hashlib.sha256(trial.encode()).hexdigest(), "2a8c93ee78625f8eb8c9f327566dae2c879fb4b7a5948cdd7a1e955565696954")
        workflows = root/".github/workflows"
        self.assertFalse((workflows/"emergency-monitor.yml").exists())
        copy = workflows/"emergency-trial.yml"
        self.assertFalse(copy.is_symlink())
        if copy.exists():
            self.assertEqual(copy.read_bytes(), (root/"templates/emergency-trial.yml").read_bytes())

    def test_tampered_snapshot(self):
        self.step(0,{A:success(msg(publisher=A.publisher))})
        state = self.state()
        state["health"][A.id]["headers"] = {"secret":"sensitive"}
        with self.assertRaises(ValueError):
            store.validate(state)
        state = self.state()
        next(iter(state["history"]["records"].values()))[0]["events"][0]["evidence"] = "sensitive"
        with self.assertRaises(ValueError):
            store.validate(state)
        (self.folder/"faults.json").write_text('[{"kind":"BUDGET","extra":1}]',encoding="utf8")
        with self.assertRaises(ValueError):
            self.state()

    def test_retry_from_article(self):
        self.reader.return_value = ("",1,1100)
        self.step(0,{RSS:success(self.post)})
        self.assertEqual(self.step(15,{RSS:success(self.post)})["checked"],[])
        self.assertEqual(self.step(20,{RSS:success(self.post)})["checked"],[RSS.id])
        self.reader.assert_called_once()

    def test_cache_survives_eviction(self):
        self.step(0,{RSS:success(self.post)})
        self.step(15,{RSS:success(item(RSS,2))})
        self.step(30,{RSS:success(self.post)})
        self.reader.assert_called_once()

    def test_queued_without_request(self):
        results = mon.parallel([A],time.monotonic()+3,worker=offline_no_start)
        self.assertTrue(results[A.id].queued)
        self.assertIsNone(results[A.id].attempted)
        self.assertEqual(results[A.id].requests,0)

    def test_first_checkpoint(self):
        branch = self.folder / "branch"
        branch.mkdir()
        (branch/"README.md").touch()
        path = self.folder / "isolated"
        with patch.dict(transfer.os.environ, FIRST="true", DATA=str(path)):
            transfer.transfer("prepare",branch)
            self.folder = path
            self.step(0,{A:success(item(A))})
            data = {k.upper():v for k,v in transfer.pack(transfer.bundle(path)).items()}
            with patch.dict(transfer.os.environ, data):
                transfer.transfer("commit-ready",branch)
                self.assertEqual((path/"HEAD.json").read_bytes(),(branch/"HEAD.json").read_bytes())
                with self.assertRaises(ValueError):
                    transfer.transfer("commit-ready",branch)


def offline_no_start(source):
    return mon.Result(error="BUDGET")
