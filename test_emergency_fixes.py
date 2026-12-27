"""Offline regression tests for the emergency pilot. No network or delivery."""
import base64
from dataclasses import replace
from datetime import timedelta
import gzip
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import Mock, patch

import emergency_articles as articles
import emergency_history as history
import emergency_monitor as mon
import emergency_store as store
import emergency_transfer as transfer
from emergency_links import canonical
from test_emergency_history import T, msg
from test_emergency_monitor import A, B, HTML, RSS, UKR, INTER, KMU, item, success, body, POST
import test_emergency_pilot as pilot

URLS = {RSS:pilot.URL, HTML:HTML.url+"26/12/24/",
        UKR:"https://www.ukrinform.ua/rubric-economy/123-volyn.html",
        INTER:"https://interfax.com.ua/news/general/123.html",
        KMU:"https://www.kmu.gov.ua/news/novyny-volyni"}


def fixture():
    db = history.initial()
    m = msg(publisher=A.publisher)
    history.advance(db, [m], T, project=lambda x: mon.public_message(x, x.revision))
    return dict(version=1, history=db, health={A.id:mon.update(A, {}, success(m), T)},
                alerts={}, journal=[])


def synthetic(size, random_ids):
    state = fixture()
    window = state["health"][A.id]["window"]
    remaining = size-len(store.serialize([state, []]))
    # A long list of SHA-256 IDs stresses entropy. Repeated journal rows stress inflation.
    if random_ids:
        count = (remaining-8)//67
        window.extend(history.digest(i) for i in range(count))
        remaining -= count*67
    else:
        event = dict(at=history.stamp(T), kind="GAP", detail="GAP", source=A.id)
        width = len(store.serialize(event))+1
        count = (remaining-8)//width
        state["journal"] = [event]*count
        remaining -= count*width-1
    while remaining:
        n = min(19, remaining)
        if 0 < remaining-n < 4:
            n -= 4
        window.append("7"*(n-3))
        remaining -= n
    store.validate(state)
    raw = store.serialize([state, []])
    assert len(raw) == size
    return raw


def capacity():
    for size in (75000,125000,250000,500000,1000000,2000000,transfer.MAX_JSON):
        for entropy in (False, True):
            raw = synthetic(size, entropy)
            zipped = gzip.compress(raw, mtime=0)
            length = len(base64.b64encode(zipped))
            parts = (length+transfer.WIDTH-1)//transfer.WIDTH
            if len(zipped) > transfer.MAX_GZIP:
                try:
                    transfer.pack(raw)
                except ValueError:
                    result = "limit"
                else:
                    raise AssertionError("overflow")
            else:
                with TemporaryDirectory() as tmp:
                    transfer.unpack(transfer.pack(raw), Path(tmp))
                    assert transfer.bundle(Path(tmp)) == raw
                result = "OK"
            print(size, entropy, len(zipped), length, parts, result)


class Transfer(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        store.save(self.folder, fixture(), None)
        self.prior = transfer.bundle(self.folder)

    def reject(self, fields):
        with self.assertRaises(ValueError):
            transfer.unpack(fields, self.folder)
        self.assertEqual(transfer.bundle(self.folder), self.prior)

    def test_parts(self):
        fields = transfer.pack(synthetic(500000, True))
        self.assertIn("part3", fields)
        for bad in (dict(fields, part0=fields["part1"]),
                    dict(fields, part0=fields["part1"], part1=fields["part0"]),
                    dict(fields, part0="00:!"+fields["part0"][4:]),
                    dict(fields, part14="14:AAAA"),
                    {k:v for k,v in fields.items() if k != "part1"}):
            self.reject(bad)
        for i in range(6):
            meta = json.loads(fields["snapshot"])
            meta[i] = meta[i]+1 if i < 4 else "0"*64
            self.reject(dict(fields, snapshot=json.dumps(meta)))

    def test_gzip_header(self):
        fields = transfer.pack(self.prior)
        data = bytearray(base64.b64decode(fields["part0"][3:]))
        data[4] ^= 1  # mtime changes without changing JSON or gzip CRC
        self.assertEqual(gzip.decompress(data),self.prior)
        self.reject(dict(fields,part0="00:"+base64.b64encode(data).decode()))

    def test_limits(self):
        self.assertRaises(ValueError, transfer.pack, b"x"*(transfer.MAX_JSON+1))
        self.assertRaises(ValueError, transfer.pack, synthetic(1000000, True))
        fields = transfer.pack(b"x"*transfer.MAX_JSON)
        meta = json.loads(fields["snapshot"])
        meta[3] = 500
        self.reject(dict(fields, snapshot=json.dumps(meta)))
        self.reject(transfer.pack(b'[{"version":0},[]]'))

    def test_export_prepare_commit(self):
        from contextlib import redirect_stdout
        from io import StringIO
        import os
        raw = synthetic(590000, True)
        transfer.unpack(transfer.pack(raw), self.folder)
        with TemporaryDirectory() as tmp:
            dest = Path(tmp)/"runner"
            output = Path(tmp)/"outputs"
            with patch.dict(os.environ, FIRST="false", DATA=str(dest)):
                transfer.transfer("prepare",self.folder)
                self.assertEqual(transfer.bundle(dest),raw)
                log = StringIO()
                with redirect_stdout(log):
                    transfer.export(dest,output)
                self.assertIn("::warning::",log.getvalue())
                fields = dict(line.split("=",1) for line in output.read_text().splitlines())
                self.assertEqual(len(fields),transfer.PARTS+1)
                self.assertLess(len(output.read_text().encode("utf-16-le")),920000)
                with patch.dict(os.environ,{k.upper():v for k,v in fields.items()}):
                    with redirect_stdout(log):
                        transfer.transfer("commit-ready",self.folder)
                self.assertEqual(transfer.bundle(self.folder),raw)

    def test_rollback(self):
        fields = transfer.pack(synthetic(125000, True))
        atomic = store.atomic
        def fail(path, raw):
            if path == self.folder/"backup.json":
                raise OSError("disk")
            atomic(path, raw)
        with patch.object(store,"atomic",fail), self.assertRaises(OSError):
            transfer.unpack(fields, self.folder)
        self.assertEqual(transfer.bundle(self.folder),self.prior)

    def test_caches_revisions_proof(self):
        state = fixture()
        for s in URLS:
            h = mon.update(s, {}, success(item(s)), T)
            h["articles"] = {history.digest([s.id,i]):"NO_INFO" for i in range(256)}
            state["health"][s.id] = h
        db = state["history"]
        old = db["status"]["mode"]["proof"][0]
        for i in range(1, 301):
            m = msg(text=f"На Волині введено ГАВ. Зведення {i}", publisher=A.publisher)
            history.ingest(db, [m], T, [], project=lambda x: mon.public_message(x,x.revision))
        before = store.serialize([state, []])
        transfer.unpack(transfer.pack(before),self.folder)
        self.assertEqual(transfer.bundle(self.folder),before)
        self.assertEqual(len(next(iter(db["records"].values()))),301)
        history.prune(db,T+timedelta(days=31))
        self.assertEqual(next(iter(db["records"].values()))[0]["id"],old)
        # Add many independent evidence references for serialization stress.
        for i in range(2, 202):
            m = msg(i, publisher=A.publisher)
            history.ingest(db,[m],T,[],project=lambda x: mon.public_message(x,x.revision))
        db["status"]["mode"]["proof"].extend(v[0]["id"] for v in list(db["records"].values())[1:])
        raw = store.serialize([state, []])
        transfer.unpack(transfer.pack(raw),self.folder)
        self.assertEqual(transfer.bundle(self.folder),raw)


class Articles(unittest.TestCase):
    def setUp(self):
        self.state = {"health":{}}
        self.reader = Mock(return_value=("<p>Інші новини</p>",1,0,200,25))

    def step(self, minute, sites=(RSS,)):
        now = T+timedelta(minutes=minute)
        results = {}
        for s in sites:
            m = replace(item(s, minute+1, minute), text=f"Знеструмлено місто {minute}",url=URLS[s])
            results[s.id] = success(m)
        count = articles.supplement(sites, results, self.state, time.monotonic()+20,
                                    self.reader, now=now)
        self.assertLessEqual(count,2)
        for s in sites:
            h = self.state["health"]
            h[s.id] = mon.update(s,h.get(s.id,{}),results[s.id],now)
        return results[RSS.id]

    def test_rotation(self):
        for i in range(6):
            self.step(30*i,tuple(URLS))
        urls = [c.args[0] for c in self.reader.call_args_list]
        self.assertEqual(len(urls),12)
        self.assertEqual(set(urls[:6]),set(URLS.values()))
        self.assertTrue(all(urls.count(u)>=2 for u in URLS.values()))

    def test_priority(self):
        first = replace(item(RSS),url=pilot.URL,text="Без світла")
        local = replace(first,text="На Волині аварійні відключення",url=pilot.URL.replace("123","321"))
        old = replace(local,published_at=T-timedelta(days=30),url=pilot.URL.replace("123","555"))
        r = success(first,old,local)
        articles.supplement([RSS],{RSS.id:r},self.state,time.monotonic()+8,self.reader,now=T)
        self.reader.assert_called_once()
        self.assertEqual(self.reader.call_args.args[0], local.url)
        self.assertEqual(r.outcomes, {"DEFERRED":2,"NO_INFO":1})

    def test_pause(self):
        self.reader.return_value = ("",1,0,403,0)
        self.assertEqual(self.step(0).outcomes["FORBIDDEN"],1)
        self.assertTrue(mon.due(RSS,self.state["health"][RSS.id],T+timedelta(minutes=15)))
        self.assertEqual(self.step(15).outcomes["COOLDOWN"],1)
        self.step(60)
        self.step(1455)
        self.assertEqual(self.reader.call_count,2)
        self.step(1500)
        self.assertEqual(self.reader.call_count,3)

    def test_retry(self):
        self.reader.return_value = ("",1,9000,429,0)
        self.assertEqual(self.step(0).outcomes["RATE_LIMIT"],1)
        self.assertFalse(mon.due(RSS,self.state["health"][RSS.id],T+timedelta(minutes=120)))
        self.reader.return_value = ("",1,0,0,0)
        self.assertTrue(self.step(150).outcomes["NETWORK"])
        self.step(165)
        self.reader.return_value = ("<html></html>",1,0,200,13)
        self.assertTrue(self.step(180).outcomes["PARSE"])
        self.reader.return_value = (pilot.PAGE,1,0,200,99)
        self.assertTrue(self.step(540).outcomes["USEFUL"])
        self.assertEqual(self.reader.call_count,4)

    def test_retry_same_revision(self):
        self.reader.return_value = ("",1,0,0,0)
        with TemporaryDirectory() as tmp:
            for minute in (0,15,30):
                if minute == 30:
                    self.reader.return_value = (pilot.PAGE,1,0,200,123)
                post = replace(item(RSS),url=pilot.URL,text="Знеструмлено низку областей")
                result = mon.cycle(tmp,enabled=True,initialize=minute==0,entries=[RSS],
                                   run=lambda *_:{RSS.id:success(post)},reader=self.reader,
                                   now=T+timedelta(minutes=minute))
                self.assertEqual(result["metrics"]["unfinished"],0)
            self.assertEqual(self.reader.call_count,2)
            self.assertEqual(result["metrics"]["article_bytes"],123)
            self.assertEqual(result["metrics"]["article_outcomes"][RSS.id],{"USEFUL":1})
            self.assertTrue(store.read(Path(tmp))[0]["history"]["records"])

    def test_bytes(self):
        result = mon.poll(A,get=Mock(return_value=body(POST)))
        self.assertEqual(result.body_bytes,len(POST.encode()))
        self.assertEqual(result.requests,1)


class Evidence(unittest.TestCase):
    def test_urls(self):
        for s,url in URLS.items():
            self.assertEqual(canonical(s.publisher,s.platform,url+"?key=hidden#x"),url)
            for bad in (url.replace("://","://user@"),url.replace("://","://other."),
                        url.replace("ua/","ua:8080/").replace("media/","media:8080/"),
                        url+"../",url+"%20"):
                self.assertFalse(canonical(s.publisher,s.platform,bad))
        for slug in ("private-abc","token-abc","a"*40,"abc123secret","123456789012"):
            self.assertFalse(canonical("suspilne","rss",pilot.URL.replace("abc",slug)))

    def test_validate(self):
        state = fixture()
        m = replace(item(RSS),url=pilot.URL+"?token=xyz",text="На Волині знеструмлено село")
        history.ingest(state["history"],[m],T,[],project=lambda x:mon.public_message(x,x.revision))
        store.validate(state)
        row = list(state["history"]["records"].values())[-1][0]
        self.assertEqual(row["message"]["url"],pilot.URL)
        row["message"]["url"] += "#x"
        self.assertRaises(ValueError,store.validate,state)

    def test_negation_and_status(self):
        state = fixture()
        db = state["history"]
        m = msg(2, "На Волині ГАВ не скасовано", minutes=1, publisher=A.publisher)
        history.advance(db,[m],T+timedelta(minutes=1),project=lambda x:mon.public_message(x,x.revision))
        store.validate(state)
        self.assertEqual(db["status"]["mode"]["value"],"ACTIVE")
        self.assertIn("заперечення", list(db["records"].values())[-1][0]["events"][0]["evidence"])

    def test_titles(self):
        title = "«Волиньобленерго» інформує про оновлені графіки погодинного відключення"
        m = replace(item(HTML),title=title,text="",published_at=None,published_date=T.date()-timedelta(days=90))
        event = mon.classify(m,as_of=T)[0]
        self.assertFalse(event.quoted)
        self.assertTrue(event.stale)
        self.assertFalse(history.advance(history.initial(),[m],T)["new_events"])
        m = replace(item(RSS),title="На Волині через обстріли знеструмлено будинки",
                    text="На Волині через обстріли знеструмлено частину будинків")
        self.assertEqual(len(mon.classify(m,as_of=T)),1)

    def test_reported_duplicate(self):
        m = replace(item(RSS),title="Через атаку РФ знеструмлено частину Кривого Рогу",
                    text="Частину Кривого Рогу знеструмлено через атаку на енергооб’єкт")
        self.assertEqual(len(mon.classify(m,as_of=T)),1)
        m = replace(m,title="У Луцьку через обстріли знеструмлено будинки",
                    text="У Ковелі через обстріли знеструмлено будинки")
        self.assertEqual(len(mon.classify(m,as_of=T)),2)

    def test_copy_and_damage(self):
        db = history.initial()
        history.advance(db,[msg(),msg(2,publisher=B.publisher)],T)
        self.assertEqual(len(db["status"]["mode"]["proof"]),1)
        damage = msg(3,"На Волині пошкоджено об’єкт енергетики",minutes=1)
        for initial, expected in ((db,"ACTIVE"),(history.initial(),"UNKNOWN")):
            history.advance(initial,[damage],T+timedelta(minutes=1))
            self.assertEqual(initial["status"]["mode"]["value"],expected)

    def test_trial_copy(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copytree(Path(__file__).parent/"templates",root/"templates")
            folder = root/".github/workflows"
            folder.mkdir(parents=True)
            check = pilot.Pilot().check_trial
            check(root)
            dest = folder/"emergency-trial.yml"
            shutil.copyfile(root/"templates"/dest.name,dest)
            check(root)
            original = dest.read_bytes()
            for change in (b"# modified",b"permissions: write-all",b"on: [schedule]",b"${{ secrets.TEST }}"):
                dest.write_bytes(original+b"\n"+change)
                self.assertRaises(AssertionError,check,root)
            dest.write_bytes(original)
            (folder/"emergency-monitor.yml").touch()
            self.assertRaises(AssertionError,check,root)


if __name__ == "__main__":
    capacity()
