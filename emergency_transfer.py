"""Local snapshot handoff. No Git credentials, network or shell commands."""
import base64
import gzip
import hashlib
import zlib
import json
import os
from pathlib import Path
import sys
import time
from tempfile import TemporaryDirectory

import emergency_store as store


def bundle(folder):
    state, _, damaged = store.read(folder)
    if damaged:
        raise ValueError("Потрібні обидві копії")
    faults = folder / "faults.json"
    return store.serialize([state, json.loads(faults.read_bytes()) if faults.exists() else []])


PARTS = 15
WIDTH = 30400
MAX_GZIP = WIDTH * PARTS // 4 * 3
MAX_JSON = 4_000_000


def pack(raw):
    if not raw or len(raw) > MAX_JSON:
        raise ValueError("JSON limit")
    compressed = gzip.compress(raw, mtime=0)
    if len(compressed) > MAX_GZIP:
        raise ValueError("gzip limit")
    data = base64.b64encode(compressed).decode("ascii")
    chunks = [data[i:i+WIDTH] for i in range(0, len(data), WIDTH)]
    meta = [len(chunks), len(data), len(compressed), len(raw),
            hashlib.sha256(raw).hexdigest(), hashlib.sha256(compressed).hexdigest()]
    return {"snapshot": json.dumps(meta, separators=(",", ":")),
            **{f"part{i}": f"{i:02}:{chunk}" for i, chunk in enumerate(chunks)}}


def restore(fields):
    if not isinstance(fields, dict):
        raise ValueError("snapshot fields")
    header = fields.get("snapshot", "")
    if not isinstance(header, str) or len(header) > 200:
        raise ValueError("manifest")
    meta = json.loads(header)
    if not isinstance(meta, list) or len(meta) != 6:
        raise ValueError("manifest fields")
    count, length, size, plain, digest, transport_digest = meta
    if (any(type(n) is not int for n in (count, length, size, plain))
            or not 1 <= count <= PARTS or not 0 < plain <= MAX_JSON
            or not 0 < size <= MAX_GZIP or length != 4*((size+2)//3)
            or count != (length+WIDTH-1)//WIDTH
            or set(fields) != {"snapshot", *(f"part{i}" for i in range(count))}):
        raise ValueError("snapshot limits")
    pieces = []
    for i in range(count):
        part = fields[f"part{i}"]
        if not isinstance(part, str) or not part.startswith(f"{i:02}:") or len(part) != 3+min(WIDTH, length-i*WIDTH):
            raise ValueError("missing or reordered part")
        pieces.append(part[3:])
    encoded = "".join(pieces)
    data = base64.b64decode(encoded, validate=True)
    if len(data) != size or base64.b64encode(data).decode() != encoded:
        raise ValueError("invalid length or encoding")
    if hashlib.sha256(data).hexdigest() != transport_digest:
        raise ValueError("corrupt gzip")
    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        raw = decoder.decompress(data, plain+1)
    except zlib.error as exc:
        raise ValueError("invalid gzip") from exc
    if (len(raw) != plain or not decoder.eof or decoder.unused_data or decoder.unconsumed_tail
            or hashlib.sha256(raw).hexdigest() != digest):
        raise ValueError("invalid snapshot")
    return raw


def unpack(payload, folder):
    raw = restore(payload)
    state, faults = json.loads(raw)
    store.validate(state)
    with TemporaryDirectory() as tmp:
        stage = Path(tmp)
        store.save(stage, state, None)
        if faults:
            store.atomic(stage / "faults.json", store.serialize(faults))
        if bundle(stage) != raw:
            raise ValueError("Noncanonical snapshot")
        install(stage, folder)


def install(stage, folder):
    # HEAD is the commit point. Never replace the last valid old copy first.
    files = ("faults.json", "state.json", "HEAD.json", "backup.json")
    prior = {name: (folder/name).read_bytes() for name in files if (folder/name).exists()}
    if "faults.json" in prior and not (stage/"faults.json").exists():
        raise ValueError("Missing journal")
    if prior:
        with TemporaryDirectory() as tmp:
            for name, content in prior.items():
                store.atomic(Path(tmp)/name, content)
            old, _, damaged = store.read(Path(tmp))
            if damaged and prior.get("state.json") == store.serialize(old):
                files = ("faults.json", "backup.json", "HEAD.json", "state.json")
            current = store.read(stage)[0]
            if (old["history"]["as_of"] or "") > (current["history"]["as_of"] or ""):
                raise ValueError("Stale snapshot")
    changed = []
    try:
        for name in files:
            if (stage/name).exists():
                store.atomic(folder/name, (stage/name).read_bytes())
                changed.append(name)
    except Exception:
        for name in reversed(changed):
            if name in prior:
                store.atomic(folder/name, prior[name])
            else:
                (folder/name).unlink(missing_ok=True)
        raise


def transfer(mode, branch):
    files = set()
    for p in branch.iterdir():
        if p.name == ".git":
            continue
        if (p.name not in (*store.FILES, "README.md") or p.is_symlink()
                or not p.is_file() or p.stat().st_nlink != 1):
            raise ValueError("Сторонній шлях")
        files.add(p.name)
    first = os.getenv("FIRST") == "true"
    if first != (files == {"README.md"}):
        raise ValueError("Режим ініціалізації не відповідає гілці")
    if mode == "prepare":
        folder = Path(os.environ["DATA"])
        folder.mkdir()
        for name in files - {"README.md"}:
            store.atomic(folder / name, (branch / name).read_bytes())
    elif mode == "commit-ready":
        fields = {"snapshot": os.environ["SNAPSHOT"]}
        for i in range(PARTS):
            if value := os.getenv(f"PART{i}"):
                fields[f"part{i}"] = value
        start = time.monotonic()
        unpack(fields, branch)
        print(f"restore_seconds={time.monotonic()-start:.4f}")
    else:
        raise ValueError("Unknown transfer mode")


def export(folder, output):
    start = time.monotonic()
    raw = bundle(folder)
    fields = pack(raw)
    count, length, size, plain, _, _ = json.loads(fields["snapshot"])
    utf16 = sum(len(f"{key}={value}\n".encode("utf-16-le")) for key, value in fields.items())
    print(f"JSON={plain} gzip={size} base64={length} parts={count} UTF16={utf16} "
          f"usage={max(size/MAX_GZIP, plain/MAX_JSON):.1%} pack_seconds={time.monotonic()-start:.4f}")
    if max(size/MAX_GZIP, plain/MAX_JSON) >= 0.8:
        print("::warning::Emergency snapshot at least 80% full")
    with open(output, "a", encoding="ascii") as out:
        for key, value in fields.items():
            print(f"{key}={value}", file=out)


if __name__ == "__main__":
    if sys.argv[1] == "export":
        export(Path(os.environ["DATA"]), os.environ["GITHUB_OUTPUT"])
    else:
        transfer(sys.argv[1], Path("emergency-data"))
