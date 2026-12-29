#!/usr/bin/env python3
"""Private library service, 2026-12-26. Input is a pinned hub binding.
Offline get and durable requests share a content-addressed metadata cache
with one scheduled Drive worker. Output is JSON and private audit receipts.
No user supplied paths or commands cross from the client into the worker.
"""

import argparse
import bisect
import contextlib
import hashlib
import heapq
import io
import json
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile
import time
import types

TTL = 900
MAX_REQUESTS = 4096
MAX_INDEX = 32 << 20
RESERVE = 45
BATCH = 64


class WindowLimit(RuntimeError):
    """The configured worker window cannot complete one verified unit."""


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def require(ok):
    if not ok:
        raise ValueError("Library verification failed")


def pinned(path, expected):
    path = Path(path)
    require(path.is_absolute() and path.resolve(strict=True) == path)
    info = path.lstat()
    require(
        stat.S_ISREG(info.st_mode)
        and info.st_nlink == 1
        and info.st_uid == os.getuid()
        and not info.st_mode & 0o022
        and info.st_size <= 4 << 20
    )
    raw = path.read_bytes()
    require(sha(raw) == expected)
    return raw


def load(binding):
    source = Path(__file__).absolute()
    pinned(source, source.parent.name)
    b = json.loads(pinned(binding, Path(binding).stem))
    cfg = json.loads(pinned(b["config"], b["config_sha256"]))
    release = Path(cfg["release"])
    require(sha(json.dumps(b["bundle"], sort_keys=True).encode()) == release.name)
    d = types.ModuleType("hub_drive")
    d.__file__ = str(release / "literature_drive_transfer.py")
    raw = pinned(d.__file__, b["bundle"]["literature_drive_transfer.py"])
    exec(compile(raw, d.__file__, "exec"), d.__dict__)
    cfg = d.validate_config(cfg)
    require(cfg["role"] == "hub")
    module = d.runtime_store(cfg)
    store = module.Store(cfg["root"])
    state = store.root / ".drive-transfer"
    for directory in (
        store.root,
        store.root / "records",
        store.root / "objects",
        store.root / "objects/sha256",
        store.root / ".stage",
        state,
    ):
        d.private_directory(directory)
    return Hub(d, module, store, cfg, state), b


class Hub:
    def __init__(self, d, module, store, cfg, state):
        self.d, self.module, self.store, self.cfg, self.state = (
            d,
            module,
            store,
            cfg,
            state,
        )
        self.base = state / "service-v1"
        self.requests = self.base / "requests"
        self.events = self.base / "runs"
        self.index = self.base / "index.json"
        self.intent = self.base / "publishing.json"
        self.nodes = [cfg["node"]] + cfg["peers"]
        self.key = sha(
            d.encoded(
                [cfg[k] for k in ("node", "peers", "remote", "folder_id", "team_drive")]
            )
        )
        self.stats = {
            "schema_version": 1,
            "started_at": d.utc_now(),
            "start": time.time(),
            "phase": "preflight",
            "added_to_manifest": 0,
            "imported": 0,
            "requested": 0,
            "lock_wait_seconds": 0,
            "calls": {},
            "timings": {},
        }

    def directories(self, create=False):
        for path in (self.base, self.requests, self.events, self.base / "priority"):
            if create:
                path.mkdir(mode=0o700, exist_ok=True)
            self.d.private_directory(path)

    def read(self, path, default=None):
        # A simultaneous os.replace can invalidate read_file's inode check.
        # Retry only a replacement, retaining all ownership and content checks.
        for attempt in range(3):
            try:
                before = path.lstat()
            except FileNotFoundError:
                return default
            try:
                raw = self.d.read_file(path, MAX_INDEX, mode=0o600)
            except (FileNotFoundError, self.d.TransferError):
                if attempt == 2 or not stat.S_ISREG(before.st_mode):
                    raise
                try:
                    after = path.lstat()
                except FileNotFoundError:
                    return default
                if os.path.samestat(before, after):
                    raise
                continue
            return self.d.parsed(raw)

    def write(self, path, data):
        raw = self.d.encoded(data)
        require(len(raw) <= MAX_INDEX)
        self.d.persisted(path, raw)

    def request(self, identifier, kind, obj=None, *, stored=False):
        # Older clients bounded the raw spelling only. Permit canonical
        # expansions of those requests to drain, without admitting new ones.
        bound = 3 * 2048 + 6 if stored else 2048
        require(
            kind in self.module.KINDS
            and isinstance(identifier, str)
            and len(identifier) <= bound
        )
        canonical = self.module.normalize_identifier(identifier)
        require(len(canonical) <= bound)
        return {
            "identifier": canonical,
            "kind": kind,
            "object": self.d.digest(obj) if obj is not None else None,
        }

    def queue(self, q):
        key = sha(self.d.encoded(q))
        path = self.requests / (key + ".json")
        # This short critical section never takes the transfer lock.
        with self.d.operation_lock(self.requests, wait_seconds=2):
            if os.path.lexists(path):
                require(self.read(path) == q)
            else:
                require(sum(1 for _ in self.requests.glob("*.json")) < MAX_REQUESTS)
                self.write(path, q)
        return key

    def pending(self):
        result = []

        def entries():
            for path in self.requests.glob("*.json"):
                try:
                    yield path.lstat().st_mtime_ns, path
                except FileNotFoundError:
                    continue

        # Drain even a queue left above the cap by a previous client.
        for modified, path in heapq.nsmallest(MAX_REQUESTS, entries()):
            q = self.read(path)
            if q is None and not os.path.lexists(path):
                continue
            require(
                path.name == sha(self.d.encoded(q)) + ".json"
                and q
                == self.request(q["identifier"], q["kind"], q["object"], stored=True)
            )
            result.append((modified, path, q))
        return result

    def cached(self):
        # Cache canonical record bytes by hash independently of object presence.
        # Derive membership from the same immutable manifest format as Drive.
        data = self.read(self.index)
        if not data:
            return {}, {}, False
        require(data["binding"] == self.key and set(data["members"]) == set(self.nodes))
        hashes = set()
        for node, items in data["members"].items():
            require(items == sorted(set(items)))
            manifest = {
                "schema_version": 1,
                "node": node,
                "record_schema_versions": [1, 2],
                "records": items,
            }
            require(sha(self.d.encoded(manifest)) == self.d.digest(data["heads"][node]))
            hashes.update(self.d.digest(x) for x in items)
        records = self.d.checked_records(self.module, data["records"])
        require(records.keys() <= hashes)
        self.confirmed = set(data["members"][self.cfg["node"]])
        fresh = records.keys() == hashes and 0 <= time.time() - data["at"] <= TTL
        return records, data["heads"], fresh

    @staticmethod
    def matches(records, q):
        return {
            k: r
            for k, r in records.items()
            if r["kind"] == q["kind"]
            and q["identifier"] in r["identifiers"]
            and (q["object"] is None or r["object_sha256"] == q["object"])
        }

    def lookup(self, q, local_only=False):
        # No provider config, authentication, process, or transfer lock required.
        local = self.store.records()
        matches = self.matches(local, q)
        cached, heads, fresh = self.cached()
        remote = self.matches(cached, q)
        variants = {r["object_sha256"] for r in [*matches.values(), *remote.values()]}
        if len(variants) > 1:
            return {"status": "ambiguous", "versions": len(variants)}, 4
        if matches:
            record = next(iter(matches.values()))
            if self.d.have_object(self.store, record):
                path = self.store.object_path(record["object_sha256"])
                return {
                    "status": "ok",
                    "operation": "get",
                    "node": self.cfg["node"],
                    "scope": "local-cache",
                    "local_path": str(path),
                    "object_sha256": record["object_sha256"],
                    "catalog_records": len(local),
                    "downloaded_objects": 0,
                    "uploaded_objects": 0,
                    "transferred_bytes": 0,
                }, 0
        if fresh and not variants:
            return {"status": "missing", "verified_snapshot": heads}, 1
        if local_only:
            return {"status": "uncached", "index_complete": fresh}, 3
        key = self.queue(q)
        recent = self.read(self.base / "latest.json", {})
        reason = recent.get("reason")
        status = "network_unavailable" if reason == "network_unavailable" else "pending"
        return {
            "status": status,
            "request": key,
            "queued": True,
            "worker_reason": reason,
        }, 3

    def phase(self, name):
        self.stats["phase"] = name

    def snapshot(self):
        self.phase("heads")
        self.members, self.heads = {}, {}
        for node in self.nodes:
            items, head = self.d.read_manifest_head(self.cloud, node)
            require(head is not None)
            self.members[node] = set(items)
            self.heads[node] = self.d.parsed(head)["manifest_sha256"]
            if node == self.cfg["node"]:
                self.head = head
        self.own = self.members[self.cfg["node"]]
        self.advertised = set.union(*self.members.values())
        self.stats.update(
            starting_published_records=len(self.own),
            starting_manifest_sha256=self.heads[self.cfg["node"]],
        )
        self.phase("metadata")
        self.meta = self.cloud.record_metadata(self.advertised)
        require(self.advertised == self.meta.keys())
        cached, _, _ = self.cached()
        self.catalog = {}
        for k, (size, digest) in self.meta.items():
            require(not digest or digest == k)
            r = self.local_records.get(k) or cached.get(k)
            if r and digest:
                require(len(self.module.canonical_bytes(r)) == size)
                self.catalog[k] = r
        # Missing provider checksums always require fresh canonical bytes.
        self.unchecked = {k for k, v in self.meta.items() if not v[1]}
        self.reconcile()

    def reconcile(self):
        tx = self.read(self.intent)
        if not tx:
            return
        require(tx["binding"] == self.key)
        before = set(tx["before"])
        expected = set(tx["added"])
        require(
            before <= self.own
            and (not self.own.intersection(expected) or expected <= self.own)
        )
        self.stats["recovered"] = len(expected & self.own)
        self.write(self.intent, {})

    def save_index(self):
        # Entries were hash-checked on admission. Check cross-entry consistency
        # without reparsing the entire store at each incremental checkpoint.
        sizes = {}
        for record in self.catalog.values():
            length = record["size_bytes"]
            require(sizes.setdefault(record["object_sha256"], length) == length)
        self.write(
            self.index,
            {
                "binding": self.key,
                "at": self.snapshot_time,
                "heads": self.heads,
                "members": {n: sorted(items) for n, items in self.members.items()},
                "records": self.catalog,
            },
        )
        self.stats.update(
            indexed=len(self.catalog),
            unindexed=len(self.advertised - self.catalog.keys()),
        )

    def hydrate(self, count):
        self.phase("index")
        missing = self.advertised - self.catalog.keys()
        keys = (sorted(self.unchecked & missing) + sorted(missing - self.unchecked))[
            :count
        ]
        if keys:
            sizes = {k + ".json": self.meta[k][0] for k in keys}
            with self.download("records", sizes) as folder:
                batch = {}
                for k in keys:
                    raw = self.d.read_file(folder / (k + ".json"), self.d.MAX_RECORD)
                    r = self.d.parsed(raw)
                    require(
                        self.module.canonical_bytes(r) == raw
                        and self.module.record_hash(r) == k
                    )
                    batch[k] = r
                self.catalog.update(batch)
        self.save_index()
        return len(keys)

    def left(self):
        return self.cloud.deadline - time.monotonic()

    def account(self):
        self.stats.update(
            published_records=len(self.own),
            manifest_sha256=self.heads[self.cfg["node"]],
            remaining_incoming_records=len(self.incoming),
            remaining_publication_records=len(self.outgoing),
        )

    def discover(self):
        self.incoming = self.advertised - self.local_records.keys()
        for k in self.advertised & self.local_records.keys():
            if not self.store.has_object_file(self.local_records[k]["object_sha256"]):
                self.incoming.add(k)
        # A local-only record is not a remote promise. Leave it pending if
        # its payload is absent or unsafe, and never open it for upload.
        self.blocked = set()
        self.unsafe_objects = set()
        for k in self.local_records.keys() - self.advertised:
            obj = self.local_records[k]["object_sha256"]
            try:
                present = self.store.has_object_file(obj)
            except self.module.StoreError:
                # Peer records can share this destination. Only missing
                # payloads can be restored safely by installing peer bytes.
                self.unsafe_objects.add(obj)
                present = False
            if not present:
                self.blocked.add(k)
        self.outgoing = (self.local_records.keys() | self.advertised) - self.own
        self.stats.update(
            blocked_local_records=len(self.blocked),
            starting_incoming_records=len(self.incoming),
            starting_publication_records=len(self.outgoing),
        )
        self.account()

    def copy(self, section, folder, sizes, upload=False):
        require(section in ("records", "objects/sha256") and 0 < len(sizes) <= BATCH)
        ceiling = (
            self.d.MAX_RECORD if section == "records" else self.cfg["max_object_bytes"]
        )
        for name, size in sizes.items():
            self.d.check_remote_path(section + "/" + name)
            require(type(size) is int and 0 <= size <= ceiling)
        total = sum(sizes.values())
        require(total <= self.cfg["max_run_bytes"] - self.cloud.transferred)
        require(
            shutil.disk_usage(self.state).free >= self.cfg["min_free_bytes"] + 2 * total
        )
        remote = self.cfg["remote"] + ":" + section
        ends = [str(folder), remote] if upload else [remote, str(folder)]
        with self.d.staged(self.state) as (path, f):
            f.write(("\n".join(sorted(sizes)) + "\n").encode("ascii"))
            f.flush()
            args = [
                "copy",
                *ends,
                "--files-from-raw",
                str(path),
                "--no-traverse",
                "--checkers",
                "4",
                "--transfers",
                "4",
                "--max-transfer",
                str(total + 1),
                "--cutoff-mode",
                "hard",
                "--no-update-modtime",
                "--checksum",
            ]
            if upload:
                args.append("--immutable")
            self.cloud.account(total)
            self.copy_name = ("upload_" if upload else "download_") + section.split(
                "/"
            )[0]
            try:
                if self.cloud.run(args, io.BytesIO(), 1024):
                    raise self.d.TransferError(
                        "Remote upload failed"
                        if upload
                        else "Remote read failed or exceeded its bound"
                    )
            finally:
                self.copy_name = None

    @contextlib.contextmanager
    def download(self, section, sizes):
        with tempfile.TemporaryDirectory(dir=self.state) as name:
            folder = Path(name)
            if sizes:
                self.copy(section, folder, sizes)
                require(set(p.name for p in folder.iterdir()) == sizes.keys())
                for item, size in sizes.items():
                    path = folder / item
                    require(
                        self.d.real_path(path).st_size == size
                        and self.d.file_hash(path, size) == item.split(".")[0]
                    )
            yield folder

    def put(self, section, sources):
        if not sources:
            return
        sizes = {name: path.stat().st_size for name, path in sources.items()}
        require(
            shutil.disk_usage(self.state).free
            >= self.cfg["min_free_bytes"] + 3 * sum(sizes.values())
        )
        with tempfile.TemporaryDirectory(dir=self.state) as name:
            folder = Path(name)
            for item, path in sources.items():
                self.d.check_remote_path(section + "/" + item)
                target = folder / item
                self.d.real_path(path)
                shutil.copyfile(path, target, follow_symlinks=False)
                require(self.d.file_hash(target, sizes[item]) == item.split(".")[0])
            self.copy(section, folder, sizes, True)
        # The checkpoint can only include bytes re-opened from the remote.
        with self.download(section, sizes):
            pass

    def prioritize(self, k):
        folder = self.base / "priority"
        path = folder / (k + ".json")
        marker = {"record": k}
        # Never hold the transfer lock on behalf of an offline client.
        with self.d.operation_lock(self.base, wait_seconds=2):
            current = self.read(path)
            if current is not None:
                require(current == marker)
            elif sum(1 for _ in folder.glob("*.json")) >= MAX_REQUESTS:
                return False
            else:
                self.write(path, marker)
        return True

    def priorities(self):
        keys = []
        with self.d.operation_lock(self.base, wait_seconds=2):
            for path in sorted((self.base / "priority").glob("*.json")):
                k = self.d.digest(path.stem)
                require(self.read(path) == {"record": k})
                if k not in self.local_records:
                    # An import may have completed after this run's snapshot.
                    continue
                if (k in self.own and k in self.catalog) or (
                    self.local_records[k]["size_bytes"] > self.cfg["max_object_bytes"]
                ):
                    path.unlink()
                elif k not in self.own and k not in self.blocked:
                    keys.append(k)
        return keys

    def choose(self):
        self.phase("queue")
        self.serviced = []
        priority = set()
        self.stats["requested"] = 0
        targets = self.priorities()
        # Do not make new head claims on an unrestored hub.
        restore = self.incoming & self.own
        if restore:
            yield from sorted(restore & self.catalog.keys())
            return
        for k in targets:
            priority.add(k)
            self.stats["requested"] += 1
            yield k
        if self.catalog.keys() == self.advertised:
            records = {**self.catalog, **self.local_records}
            for _, path, q in self.pending():
                matches = self.matches(records, q)
                variants = {r["object_sha256"] for r in matches.values()}
                if len(variants) != 1:
                    # The client derives the result from this complete snapshot.
                    self.serviced.append((path, q))
                    continue
                available = (matches.keys() & self.local_records.keys()) - self.blocked
                if available and self.d.have_object(
                    self.store, matches[min(available)]
                ):
                    self.serviced.append((path, q))
                    continue
                peers = matches.keys() & self.catalog.keys()
                if not peers:
                    continue
                k = min(peers)
                self.serviced.append((path, q))
                if k not in priority:
                    priority.add(k)
                    self.stats["requested"] += 1
                    yield k
        incoming = sorted(
            (self.incoming & self.catalog.keys()) - priority, reverse=True
        )
        outgoing = sorted(
            self.outgoing - self.incoming - priority - self.blocked, reverse=True
        )
        position = len(priority)
        while incoming or outgoing:
            if incoming and (not outgoing or position % 2 == 0):
                yield incoming.pop()
            else:
                yield outgoing.pop()
            position += 1

    def finish_requests(self):
        for path, q in self.serviced:
            matches = self.matches({**self.catalog, **self.local_records}, q)
            variants = {r["object_sha256"] for r in matches.values()}
            if len(variants) == 1 and not any(
                k in self.local_records
                and k not in self.blocked
                and self.d.have_object(self.store, r)
                for k, r in matches.items()
            ):
                continue
            with self.d.operation_lock(self.requests, wait_seconds=2):
                if self.read(path) == q:
                    path.unlink()

    def manifest_bytes(self, records):
        return self.d.encoded(
            {
                "schema_version": 1,
                "node": self.cfg["node"],
                "record_schema_versions": [1, 2],
                "records": sorted(records),
            }
        )

    def fit(self, chosen, limit):
        """Only charge slots to work that fits, including checkpoint readbacks."""
        remaining = self.cfg["max_run_bytes"] - self.cloud.transferred
        accepted = []
        deferred = 0
        manifest = self.manifest_bytes(self.own)
        # Each new digest adds 64 bytes, two quotes and at most one comma.
        # Read old head once, upload and read back the new one (same width).
        checkpoint = 2 * len(manifest) + 3 * len(self.head)
        cost = 0
        publishing = False
        for k in chosen:
            r = self.catalog[k] if k in self.incoming else self.local_records[k]
            if r["object_sha256"] in self.unsafe_objects:
                continue
            size = r["size_bytes"]
            additional = size
            if k in self.outgoing:
                if k not in self.advertised:
                    additional = 2 * (size + len(self.module.canonical_bytes(r)))
                additional += 2 * 67 + (0 if publishing else checkpoint)
            if size > self.cfg["max_object_bytes"] or cost + additional > remaining:
                deferred += 1
                continue
            accepted.append(k)
            cost += additional
            publishing |= k in self.outgoing
            if len(accepted) == limit:
                break
        self.stats["deferred_for_bytes"] = deferred
        if deferred and not accepted:
            raise WindowLimit("publication_byte_limit")
        return accepted

    def verify_settled(self, limit):
        """Rotate bounded integrity checks over a settled store."""
        self.phase("verify_local")
        cursor = self.base / "verified-through.json"
        keys = sorted(self.own)
        offset = bisect.bisect(keys, self.read(cursor, {}).get("record", ""))
        verified = []
        for k in (keys[offset:] + keys[:offset])[:limit]:
            if self.left() < RESERVE:
                break
            require(self.d.have_object(self.store, self.local_records[k]))
            verified.append(k)
        self.stats.update(
            verified_records=len(verified), fully_verified=len(verified) == len(keys)
        )
        if verified:
            self.write(cursor, {"record": verified[-1]})

    def transfer(self, chosen):
        self.phase("incoming")
        batch = {k: self.catalog[k] for k in chosen if k in self.incoming}
        objects = {r["object_sha256"]: r["size_bytes"] for r in batch.values()}
        with self.download("objects/sha256", objects) as folder:
            for obj in objects:
                self.store.install_object(folder / obj, obj)
        if batch:
            self.store.install_records(list(batch.values()))
            for k, r in batch.items():
                path = self.store.root / "records" / (k + ".json")
                require(
                    self.d.read_file(path, self.d.MAX_RECORD)
                    == self.module.canonical_bytes(r)
                    and self.d.have_object(self.store, r)
                )
                self.local_records[k] = r
            self.incoming.difference_update(batch)
            self.stats["imported"] = len(batch)
            self.account()
        self.finish_requests()
        publish = self.outgoing.intersection(chosen)
        if not publish or self.left() < RESERVE + 30:
            return
        self.phase("objects")
        sources, records, existing = {}, {}, {}
        for k in sorted(publish):
            r = self.local_records[k]
            obj = r["object_sha256"]
            require(self.d.have_object(self.store, r))
            if k not in self.advertised:
                records[k + ".json"] = self.store.root / "records" / (k + ".json")
                sources[obj] = self.store.object_path(obj)
            elif obj not in objects:
                existing[obj] = r["size_bytes"]
        with self.download("objects/sha256", existing):
            pass
        self.put("objects/sha256", sources)
        self.phase("records")
        if self.left() < RESERVE + 20:
            return
        self.put("records", records)
        if self.left() < RESERVE:
            return
        self.phase("publish")
        require(((self.own | publish) & self.advertised) <= self.catalog.keys())
        self.stats["intended_manifest_sha256"] = sha(
            self.manifest_bytes(self.own | publish)
        )
        self.write(
            self.intent,
            {"before": sorted(self.own), "added": sorted(publish), "binding": self.key},
        )
        # The single writer lock serializes all writers of this node. Abort on drift.
        require(
            self.cloud.read(self.d.remote_path("head", node=self.cfg["node"]), 2048)
            == self.head
        )
        digest, self.head = self.d.publish_manifest(
            self.cloud, self.cfg["node"], self.own | publish, self.head
        )
        self.heads[self.cfg["node"]] = digest
        self.own.update(publish)
        self.advertised.update(publish)
        self.catalog.update({k: self.local_records[k] for k in publish})
        self.outgoing.difference_update(publish)
        self.stats["added_to_manifest"] = len(publish)
        self.account()
        self.write(self.intent, {})
        self.save_index()
        with self.d.operation_lock(self.base, wait_seconds=2):
            for k in publish:
                path = self.base / "priority" / (k + ".json")
                if self.read(path) == {"record": k}:
                    path.unlink()

    def transport(self):
        hub = self

        class Timed(self.d.RcloneTransport):
            def run(self, args, output, limit):
                started = time.monotonic()
                try:
                    return super().run(args, output, limit)
                finally:
                    label = (
                        getattr(hub, "copy_name", None) or self.last_call or "preflight"
                    )
                    t = hub.stats["timings"]
                    t.setdefault(label, []).append(round(time.monotonic() - started, 3))
                    hub.stats.update(
                        last_call=label,
                        last_exit=self.last_exit,
                        transferred_bytes=self.transferred,
                    )

        return Timed(self.cfg, self.state)

    def run(self, limit, pages, index_batch, check_only=False, *, lease=None):
        self.phase("lock")
        wait = time.monotonic()
        try:
            with contextlib.ExitStack() as local:
                owner = lease if lease is not None else local
                owner.enter_context(
                    self.d.operation_lock(self.state, self.cfg["lock_wait_seconds"])
                )
                self.stats["lock_acquired"] = True
                self.stats["lock_wait_seconds"] = round(time.monotonic() - wait, 3)
                # Another owner may have imported and published while we waited.
                # Read after handoff, before starting the provider budget.
                self.phase("local")
                start = time.monotonic()
                self.local_records = self.store.records()
                self.stats["local_seconds"] = round(time.monotonic() - start, 3)
                self.cloud = self.transport()
                self.snapshot_time = time.time()
                self.snapshot()
                self.discover()
                # Hashless entries have to be read afresh in the same run.
                # Reserve a slot for forward progress on cold hashed entries.
                needed = len(self.unchecked) + int(
                    bool(self.advertised - self.catalog.keys() - self.unchecked)
                )
                if needed > pages * index_batch:
                    self.stats["required_metadata_slots"] = needed
                    raise WindowLimit("metadata_page_limit")
                for _ in range(pages):
                    if self.left() < RESERVE + 70 or not self.hydrate(index_batch):
                        break
                    if self.catalog.keys() == self.advertised:
                        break
                if check_only:
                    require(self.catalog.keys() == self.advertised)
                    return
                if limit and self.left() > RESERVE + 70:
                    self.transfer(self.fit(self.choose(), limit))
                if (
                    not self.incoming
                    and not self.outgoing
                    and not self.stats.get("unindexed", True)
                ):
                    self.verify_settled(limit)
                self.stats["budget_remaining"] = round(self.left(), 3)
        finally:
            if self.stats["phase"] == "lock":
                self.stats["lock_wait_seconds"] = round(time.monotonic() - wait, 3)
            self.stats["calls"] = {k: len(v) for k, v in self.stats["timings"].items()}

    def worker(self, limit, pages, index_batch):
        # Retain ownership through both receipt writes, even on failure.
        with contextlib.ExitStack() as lease:
            return self._attempt(lease, limit, pages, index_batch)

    def _attempt(self, lease, limit, pages, index_batch):
        s = self.stats
        s.update(limit=limit, status="failed", pid=os.getpid(), lock_acquired=False)
        try:
            self.d.inspect_auth(self.cfg)
            self.run(limit, pages, index_batch, lease=lease)
            left = s["remaining_incoming_records"] or s["remaining_publication_records"]
            s["status"] = "partial"
            if not left and not s.get("unindexed", True):
                s["status"] = "ok" if s.get("fully_verified") else "catalog_current"
            elif s.get("blocked_local_records"):
                s["reason"] = "blocked_local_payload"
            s["phase"] = "complete"
        except Exception as exc:
            s.update(self.d.failure_fields(exc))
            tb = exc.__traceback__
            while tb and tb.tb_next:
                tb = tb.tb_next
            if tb and Path(tb.tb_frame.f_code.co_filename).name in (
                "literature_service.py",
                "literature_drive_transfer.py",
                "literature_store.py",
            ):
                s["location"] = [
                    Path(tb.tb_frame.f_code.co_filename).name,
                    tb.tb_lineno,
                ]
            if isinstance(exc, WindowLimit):
                s["reason"] = str(exc)
            elif s["reason"] in (
                "remote_read_failed",
                "remote_upload_failed",
                "remote_listing_failed",
                "command_timeout",
                "process_timeout",
            ):
                s["detail"] = s["reason"]
                s["reason"] = "network_unavailable"
            elif s["reason"] in ("operation_failed", "transfer_check_failed"):
                s["reason"] = "integrity_failure"
        s.update(
            finished_at=self.d.utc_now(),
            elapsed_seconds=round(time.time() - s["start"], 3),
            queue_depth=len(list(self.requests.glob("*.json"))),
        )
        self.write(self.events / ("%d-%d.json" % (time.time_ns(), os.getpid())), s)
        if s["lock_acquired"]:
            self.write(self.base / "latest.json", s)
        return s, int(s["status"] == "failed")

    def report(self):
        runs = [self.read(path) for path in sorted(self.events.glob("*.json"))[-200:]]
        last = self.read(self.base / "latest.json", {})
        hour = [r for r in runs if time.time() - r["start"] <= 3600]
        return {
            "status": "ok",
            "latest": last,
            "queue_depth": sum(1 for _ in self.requests.glob("*.json")),
            "last_hour": {
                "runs": len(hour),
                "failures": sum(r["status"] == "failed" for r in hour),
                "added": sum(r["added_to_manifest"] for r in hour),
                "imported": sum(r["imported"] for r in hour),
            },
        }


def client(hub, b, argv):
    action = argv[0] if argv else ""
    if action == "get":
        p = argparse.ArgumentParser(allow_abbrev=False)
        p.add_argument("--id", required=True)
        p.add_argument("--kind", required=True, choices=hub.module.KINDS)
        p.add_argument("--sha256")
        p.add_argument("--local-only", action="store_true")
        args = p.parse_args(argv[1:])
        return hub.lookup(hub.request(args.id, args.kind, args.sha256), args.local_only)
    if action == "service-status":
        return hub.report(), 0
    if action in ("ingest", "ingest-artifact") and "--defer" not in argv:
        # The existing importer verifies object and record and writes its pending receipt.
        argv = [action, "--defer", *argv[1:]]
    if action == "sync" and any(
        arg.split("=")[0] == "--record-sha256" for arg in argv[1:]
    ):
        p = argparse.ArgumentParser(allow_abbrev=False)
        p.add_argument("--record-sha256", required=True)
        k = hub.d.digest(p.parse_args(argv[1:]).record_sha256)
        local = hub.store.records()
        require(k in local)
        if local[k]["size_bytes"] > hub.cfg["max_object_bytes"]:
            return {
                "status": "object_too_large",
                "queued": False,
                "record_sha256": k,
            }, 1
        require(hub.d.have_object(hub.store, local[k]))
        cache, heads, _ = hub.cached()
        if k in cache and k in hub.confirmed:
            return {
                "status": "ok",
                "scope": "single-record",
                "record_sha256": k,
                "verified_manifest": heads[hub.cfg["node"]],
            }, 0
        if not hub.prioritize(k):
            return {"status": "priority_full", "queued": False, "record_sha256": k}, 1
        return {"status": "pending", "queued": True, "record_sha256": k}, 2
    pinned(b["legacy"], b["legacy_sha256"])
    os.execve(
        b["legacy"], [b["legacy"], *argv], {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}
    )


def main(args):
    os.umask(0o077)
    try:
        binding, role, *argv = args
        hub, b = load(binding)
        if role == "prepare":
            hub.directories(True)
            return {"status": "ready", "catalog_records": len(hub.store.records())}, 0
        hub.directories()
        if role == "client":
            return client(hub, b, argv)
        require(role == "worker")
        p = argparse.ArgumentParser(allow_abbrev=False)
        p.add_argument("--limit", type=int, choices=range(0, 21), required=True)
        p.add_argument("--pages", type=int, choices=range(1, 33), default=1)
        p.add_argument(
            "--page-size", type=int, choices=range(1, BATCH + 1), default=BATCH
        )
        opts = p.parse_args(argv)
        return hub.worker(opts.limit, opts.pages, opts.page_size)
    except Exception as exc:
        return {"status": "integrity_failure", "error_type": type(exc).__name__}, 5


if __name__ == "__main__":
    result, code = main(sys.argv[1:])
    print(
        json.dumps(result, sort_keys=True),
        file=sys.stderr if code not in (0, 2) else sys.stdout,
    )
    raise SystemExit(code)
