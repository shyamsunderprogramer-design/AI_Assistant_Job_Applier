"""Discovery partitions: every board of the GitHub fetch assigned to exactly one independent partition (Nov 2026).

The four-part fetch (devops/fetch_parts.py) split whole job SITES four ways and failed as one: a slow or
rate-limited site held back, or failed, the others. Here each job site is its own lane -- never two sites in one
partition -- and a big site's boards are split over a few partitions, balanced by how long each board itself took
last time (scrape_log), longest first. Each partition runs on its own machine, from its own copy of the saved
database, and hands back only its own boards' rows (devops/discovery_worker.py); a failed or rate-limited partition
leaves the others' work intact (devops/discovery_merge.py).

Politeness does not grow with the matrix. Each site has a budget (devops/discovery_lanes.json): the most of its boards
read at the same moment across ALL its partitions. A one-host site (Greenhouse: every board on one API host) can be
split over at most `budget` machines, each keeping the 1.5 s gap to that host (README §C5); a site with a host per
employer (Workday, BambooHR) shares its budget among its partitions. Asking for 12 or 16 partitions spreads boards over
more machines; it never raises a budget.

The plan is deterministic: the same database and lane file give the same partitions, ids and plan id, whatever the
order rows come back in. Standard library only: the planning job runs before any package is installed.

    python -m devops.discovery_plan plan --db data/jobs.db --boards-csv backend/config/boards.csv --out manifest.json
    python -m devops.discovery_plan estimate --db data/jobs.db [--target-total 12] [--budget-minutes 15]
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
from datetime import datetime, timezone
import re
import sqlite3
import statistics
import sys
from pathlib import Path

SCHEMA = 1
LANES = Path(__file__).with_name("discovery_lanes.json")
DEFAULT_S = 2.0                  # a board never read before, on a site with no history either
NAME = re.compile(r"^[a-z0-9_-]+$")


def load_lanes(path: Path | None = None) -> dict:
    data = json.loads(Path(path or LANES).read_text())
    if not isinstance(data.get("lanes"), dict):
        raise ValueError("the lane file has no lanes")
    return data


def _lane(lanes: dict, provider: str) -> dict:
    found = dict(lanes["lanes"].get(provider) or {})
    found.setdefault("partitions", 1)
    found.setdefault("max_partitions", 1)
    found.setdefault("budget", int(lanes.get("default_one_partition_budget", 6)))
    found.setdefault("one_host", False)
    found.setdefault("lane", "cloud")
    found.setdefault("quota", 0)
    # A provider that refused nearly every board of its last cloud run (HTTP 429 through every retry) is asked only
    # `probe_quota` boards, the least recently read first, until it answers again -- never hammered while it says
    # no, never dropped (Nov 2026: Workday refused nearly every board asked from GitHub from late November).
    found.setdefault("probe_quota", 0)
    found.setdefault("probe_when_refused", 0.9)
    # How many times a day each of the site's boards is read (30 Nov 2026, the owner's policy: the cloud runs every
    # 3 hours, and not every site needs every run). Each run reads its share -- the boards least recently tried
    # first -- so the day's shares add up to boards x reads_per_day exactly (`due_now`). At windows_per_day or more,
    # every board every run. An explicit `quota` (Workable) or a probe (a refusing site) takes precedence.
    found.setdefault("reads_per_day", lanes.get("default_reads_per_day", 0) or 0)
    return found


def window_of(lanes: dict, now: datetime | None = None) -> tuple[int, int]:
    """(this run's window of the day, 0-based; how many windows a day), by the local clock of the schedule
    (America/Chicago): 3-hour windows give 0 for 0:00-2:59, ... 7 for 21:00-23:59, whatever the daylight saving."""
    from zoneinfo import ZoneInfo
    per_day = max(1, int(lanes.get("windows_per_day", 1) or 1))
    local = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo(lanes.get("time_zone", "America/Chicago")))
    return min(per_day - 1, (local.hour * 60 + local.minute) * per_day // (24 * 60)), per_day


def due_now(boards: int, reads_per_day: float, window: int, per_day: int) -> int | None:
    """How many of `boards` this window reads, for each to be read `reads_per_day` times a day: the window's exact
    share, floor(n r (w+1) / W) - floor(n r w / W), so no rounding is lost or added over a day -- a site of one board
    read twice a day is read in two windows, not every run (never starved, never over-read). None: every board."""
    if not reads_per_day or reads_per_day >= per_day:
        return None
    total = boards * float(reads_per_day)
    return int(math.floor(total * (window + 1) / per_day + 1e-9) - math.floor(total * window / per_day + 1e-9))


def refused_shares(db_path: Path | None) -> dict[str, float]:
    """For each provider: the share of its boards its latest cloud run left RateLimited, from the saved scrape log
    (the cloud's own memory between runs). Empty with no database or no log."""
    if db_path is None or not Path(db_path).exists():
        return {}
    shares = {}
    with sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name = 'scrape_log'").fetchone():
            return {}
        for source, run_id in db.execute(
                "SELECT s.source, s.run_id FROM scrape_log s JOIN "
                "(SELECT MAX(id) AS id FROM scrape_log GROUP BY source) n ON s.id = n.id"):
            total, refused = db.execute(
                "SELECT COUNT(*), SUM(error_type = 'RateLimited') FROM scrape_log WHERE source = ? AND run_id = ?",
                (source, run_id)).fetchone()
            if total:
                shares[source] = (refused or 0) / total
    return shares


def cooling(db_path: Path | None, now: datetime | None = None) -> dict[str, dict]:
    """Sites still cooling off at `now` (the saved database's provider_state, devops/discovery_merge.py):
    {site: {"until": ISO time, "reason": ...}}. None, or no such table (an older database or a cold start): {}."""
    if db_path is None or not Path(db_path).exists():
        return {}
    stamp = (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")
    with sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name = 'provider_state'").fetchone():
            return {}
        return {src: {"until": until, "reason": reason or ""} for src, until, reason in db.execute(
            "SELECT source, cool_until, reason FROM provider_state WHERE cool_until IS NOT NULL AND cool_until > ?",
            (stamp,))}


def quota_of(lane: dict, refused: float | None) -> tuple[int, bool]:
    """(boards to ask this run, 0 for all; whether it is a probe of a provider that refused its last run)."""
    if lane["probe_quota"] and refused is not None and refused >= float(lane["probe_when_refused"]):
        return int(lane["probe_quota"]), True
    return int(lane["quota"] or 0), False


def mac_lane(lanes: dict, provider: str) -> bool:
    """Whether the site is read on the Mac instead of in the cloud fetch (lane "mac")."""
    return _lane(lanes, provider)["lane"] == "mac"


def cap_of(lane: dict) -> int:
    """The most partitions a site may be split into: never more machines on a one-host site than its budget."""
    cap = max(1, int(lane["max_partitions"]))
    return min(cap, max(1, int(lane["budget"]))) if lane["one_host"] else cap


def workers_of(lane: dict, partitions: int, index: int = 1) -> int:
    """Boards read at once in partition `index` of `partitions`: one at a time on a one-host site; else the
    site's budget shared out whole -- 6 over 4 partitions is 2, 2, 1, 1 -- so splitting never lowers, nor raises,
    how many of its boards are read at once in total (at least one per partition)."""
    if lane["one_host"]:
        return 1
    budget, k = max(1, int(lane["budget"])), max(1, partitions)
    return max(1, budget // k + (1 if index <= budget % k else 0))


def boards(db_path: Path | None, boards_csv: Path | None = None) -> list[dict]:
    """Every eligible board: the active ones in the saved database, and the board list's ones it does not hold yet
    (a board deactivated there stays out). Each with its estimated reading time in seconds."""
    rows, seen = [], set()
    history: dict[tuple, float] = {}
    if db_path is not None and Path(db_path).exists():
        with sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True) as db:
            for source, slug, name, url, origin, active in db.execute(
                    "SELECT source, slug, name, board_url, origin, active FROM companies"):
                seen.add((source, slug))
                if active and NAME.match(source or ""):
                    rows.append({"source": source, "slug": slug, "name": name or slug, "board_url": url or "",
                                 "origin": origin or ""})
            has_log = db.execute("SELECT 1 FROM sqlite_master WHERE name = 'scrape_log'").fetchone()
            if has_log:
                # Each board's latest SUCCESSFUL reading time, in one pass (a lookup per row took 4.5 minutes on a
                # large log). Not its latest row: a refused or failed board's row is the time it took to be turned
                # away, a fraction of a second -- 391 refused Greenhouse boards looked that fast, and the split
                # put all of them in one partition, twice as long as the rest (run 45939682664, 27 Nov 2026).
                for source, slug, seconds in db.execute(
                        "SELECT s.source, s.company_slug, s.duration_seconds FROM scrape_log s JOIN "
                        "(SELECT MAX(id) AS id FROM scrape_log WHERE ok = 1 GROUP BY source, company_slug) newest "
                        "ON s.id = newest.id"):
                    if seconds is not None:
                        history[(source, slug)] = float(seconds)
    if boards_csv is not None and Path(boards_csv).exists():
        with open(boards_csv, newline="", encoding="utf-8") as handle:
            for row in csv.DictReader(handle):
                key = ((row.get("source") or "").strip().lower(), (row.get("slug") or "").strip())
                if key in seen or not key[1] or not NAME.match(key[0]):
                    continue
                seen.add(key)
                rows.append({"source": key[0], "slug": key[1], "name": (row.get("name") or key[1]).strip(),
                             "board_url": (row.get("board_url") or "").strip(),
                             "origin": (row.get("origin") or "imported").strip() or "imported"})
    turns = last_turns(db_path)
    for r in rows:
        r["turn"] = turns.get((r["source"], r["slug"]))
    typical: dict[str, float] = {}
    for source in {r["source"] for r in rows}:
        known = [s for (src, _), s in history.items() if src == source]
        typical[source] = statistics.median(known) if known else DEFAULT_S
    for r in rows:
        r["est_s"] = round(history.get((r["source"], r["slug"]), typical[r["source"]]), 3)
    return rows


def _instant(stamp: str | None) -> str | None:
    """A stored time (naive UTC, or ISO with an offset) as one comparable form: naive UTC, ISO, microseconds."""
    if not stamp:
        return None
    try:
        when = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo:
        when = when.astimezone(timezone.utc).replace(tzinfo=None)
    return when.isoformat(timespec="microseconds")


def last_turns(db_path: Path | None) -> dict[tuple, str]:
    """When each board was last TRIED -- read (companies.last_scraped_at), failed (scrape_log) or refused (the merge's
    board_turns: a refused board left for later is in neither) -- the latest of the three (30 Nov 2026). The order
    the daily targets take boards in: never tried first, then the longest since tried."""
    out: dict[tuple, str] = {}
    if db_path is None or not Path(db_path).exists():
        return out

    def keep(source, slug, stamp):
        when = _instant(stamp)
        if when and (out.get((source, slug)) is None or when > out[(source, slug)]):
            out[(source, slug)] = when
    with sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True) as db:
        names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        def columns(table):
            return {r[1] for r in db.execute(f"PRAGMA table_info({table})")} if table in names else set()
        if {"source", "slug", "last_scraped_at"} <= columns("companies"):      # an older or bare copy: no turns
            for row in db.execute("SELECT source, slug, last_scraped_at FROM companies"):
                keep(*row)
        if {"source", "company_slug", "created_at"} <= columns("scrape_log"):
            for row in db.execute("SELECT source, company_slug, MAX(created_at) FROM scrape_log "
                                  "GROUP BY source, company_slug"):
                keep(*row)
        if {"source", "slug", "tried_at"} <= columns("board_turns"):
            for row in db.execute("SELECT source, slug, tried_at FROM board_turns"):
                keep(*row)
    return out


def _turn_key(board: dict) -> tuple:
    return (board.get("turn") is not None, board.get("turn") or "", board["slug"])


def _lane_minutes(costs: list[float], lane: dict, partitions: int) -> float:
    """About how long a site takes split `partitions` ways: its boards' time shared by every board read at once,
    and never less than its longest single board."""
    if not costs:
        return 0.0
    at_once = partitions if lane["one_host"] else max(partitions, int(lane["budget"]))
    return max(max(costs), sum(costs) / at_once) / 60


def counts(by_site: dict[str, list[dict]], lanes: dict, target_total: int | None = None) -> dict[str, int]:
    """How many partitions each site gets: its lane's number (never past its cap), then -- when a total is asked
    for -- one more at a time to the site that would still take longest and may grow. Deterministic."""
    out = {s: min(max(1, int(_lane(lanes, s)["partitions"])), cap_of(_lane(lanes, s))) for s in by_site}
    if target_total:
        while sum(out.values()) < target_total:
            def gain(s):
                costs, lane = [b["est_s"] for b in by_site[s]], _lane(lanes, s)
                return _lane_minutes(costs, lane, out[s]) - _lane_minutes(costs, lane, out[s] + 1)
            # Only a split that makes the site faster: within the same budget, more partitions of a site with a
            # host per employer only spread the same boards-at-once thinner.
            growable = [s for s in out if out[s] < cap_of(_lane(lanes, s)) and gain(s) > 0.05]
            if not growable:
                break
            site = max(sorted(growable), key=lambda s: _lane_minutes([b["est_s"] for b in by_site[s]],
                                                                    _lane(lanes, s), out[s]))
            out[site] += 1
    return out


def _split(site_boards: list[dict], k: int) -> list[list[dict]]:
    """Longest first into the partition with the least time so far (ties: the lower index); every board once."""
    parts: list[list[dict]] = [[] for _ in range(k)]
    load = [0.0] * k
    for board in sorted(site_boards, key=lambda b: (-b["est_s"], b["slug"])):
        i = min(range(k), key=lambda j: (load[j], j))
        parts[i].append(board)
        load[i] += board["est_s"]
    return [sorted(p, key=lambda b: b["slug"]) for p in parts]


def plan_id_of(partitions: list[dict]) -> str:
    """A fingerprint of who reads what: the same assignment, the same id."""
    canon = [[p["id"], [[b["source"], b["slug"]] for b in p["boards"]]] for p in partitions]
    return hashlib.sha256(json.dumps(canon, separators=(",", ":")).encode()).hexdigest()[:16]


def make_plan(rows: list[dict], lanes: dict, target_total: int | None = None,
              budget_minutes: float | None = None, only: set[str] | None = None,
              refused: dict[str, float] | None = None, cooling_sites: dict[str, dict] | None = None,
              now: datetime | None = None) -> dict:
    """The manifest: every board in exactly one partition of its own site. `only` (partition ids or site names)
    keeps those partitions to run; the rest are listed as not to run, so a subset is never taken for a full scan."""
    by_site: dict[str, list[dict]] = {}
    on_mac: dict[str, int] = {}
    for r in rows:
        if mac_lane(lanes, r["source"]):
            on_mac[r["source"]] = on_mac.get(r["source"], 0) + 1   # read on the Mac: counted, not partitioned
            continue
        by_site.setdefault(r["source"], []).append(r)
    how_many = counts(by_site, lanes, target_total)
    window, per_day = window_of(lanes, now)
    partitions = []
    for site in sorted(by_site):
        lane = _lane(lanes, site)
        k = how_many[site]
        quota, probe = quota_of(lane, (refused or {}).get(site))
        site_rows = [{k_: v for k_, v in b.items() if k_ != "turn"} | {"_turn": b.get("turn")} for b in by_site[site]]
        due_site = None if (quota or probe) else due_now(len(site_rows), lane["reads_per_day"], window, per_day)
        if due_site is None:
            groups = [(g, None) for g in _split(site_rows, k)]
        else:
            # This window's share of the site's daily reads, chosen across the WHOLE site (never per partition: a
            # board moving between partitions as reading times change must not lose or gain turns): never tried
            # first, then the longest since tried. Split for balance; the rest spread over the partitions, listed
            # (planned, counted, deferred by quota -- never dropped, never closed).
            order = sorted(site_rows, key=lambda b: _turn_key({"turn": b["_turn"], "slug": b["slug"]}))
            now_due, later = order[:due_site], sorted(order[due_site:], key=lambda b: b["slug"])
            firsts = _split(now_due, k)
            groups = [(firsts[j] + later[j::k], len(firsts[j])) for j in range(k)]
        for i, (group, due) in enumerate(groups, start=1):
            if not group:
                continue
            group = [{k_: v for k_, v in b.items() if k_ != "_turn"} for b in group]
            work = group if due is None else group[:due]
            pid = f"{site}-{i}of{k}"
            w = workers_of(lane, k, i)
            partitions.append({"id": pid, "provider": site, "index": i, "of": k, "workers": w,
                               "one_host": bool(lane["one_host"]),
                               "quota": max(1, quota // k) if quota else 0, "probe": probe,
                               # This window's share of the site's daily reads: the partition's FIRST `due` boards
                               # (None: no daily target here -- every board, or the explicit quota/probe above).
                               "due": due,
                               "est_minutes": (round(_lane_minutes([b["est_s"] for b in work], lane, 1)
                                                     if lane["one_host"] else
                                                     max(max(b["est_s"] for b in work),
                                                         sum(b["est_s"] for b in work) / w) / 60, 1)
                                               if work else 0.0),
                               "boards": group})
            if lane.get("max_rps"):
                # The site's request-rate cap, shared by all its readers on every runner: each reader (one client,
                # however many worker threads) keeps at least partitions / max_rps seconds between any two requests.
                # Rounded UP to the millisecond: rounding to the nearest let 11 readers send 6.006 a second (27 Nov).
                partitions[-1]["min_interval_s"] = math.ceil(k / float(lane["max_rps"]) * 1000) / 1000
            if lane.get("in_run_retry") is False:
                partitions[-1]["in_run_retry"] = False
            if site in (cooling_sites or {}):
                # Cooling off after refusing (or a Retry-After): planned, so every board is accounted for and
                # kept, but none is asked until then (devops/discovery_worker.py).
                partitions[-1]["cooling_until"] = cooling_sites[site]["until"]
            if lane.get("queue_minutes"):
                # The site's last MEASURED partition minutes (lanes file): what the matrix is ordered by, where the
                # estimate from board times misleads (refusal waits, a quota, per-posting requests).
                partitions[-1]["queue_minutes"] = float(lane["queue_minutes"])
    for p in partitions:
        p["run"] = not only or p["id"] in only or p["provider"] in only
    budget = float(budget_minutes if budget_minutes is not None else lanes.get("time_budget_minutes", 150))
    manifest = {"schema": SCHEMA, "plan_id": plan_id_of(partitions), "budget_minutes": budget,
                "boards": sum(len(p["boards"]) for p in partitions), "partitions": partitions,
                "mac_lanes": dict(sorted(on_mac.items())), "window": {"index": window, "of": per_day}}
    check_assignment(rows, manifest, lanes)
    return manifest


def check_assignment(rows: list[dict], manifest: dict, lanes: dict) -> None:
    """Every eligible board in exactly one lane: one cloud partition of its own site, or its site's Mac lane.
    Raises ValueError otherwise -- a plan that loses or doubles a board is never run."""
    where: dict[tuple, str] = {}
    for p in manifest["partitions"]:
        for b in p["boards"]:
            key = (b["source"], b["slug"])
            if key in where:
                raise ValueError("a board is in two partitions")
            if b["source"] != p["provider"]:
                raise ValueError("a partition mixes job sites")
            where[key] = p["id"]
    eligible = {(r["source"], r["slug"]) for r in rows}
    cloud = {k for k in eligible if not mac_lane(lanes, k[0])}
    if set(where) != cloud:
        raise ValueError("the cloud partitions do not hold exactly the cloud lanes' boards")
    mac = {}
    for source, _ in eligible - cloud:
        mac[source] = mac.get(source, 0) + 1
    if mac != manifest.get("mac_lanes", {}):
        raise ValueError("the Mac lanes' counts do not match their boards")


def matrix(manifest: dict) -> list[dict]:
    """What the public workflow log may show of the plan: ids, sites and counts -- never a board."""
    # Longest first (26 Nov 2026): GitHub starts a matrix in its order, at most max-parallel at once; a long
    # partition queued behind short ones would finish last. Ties by id, so the order is stable.
    run = sorted((p for p in manifest["partitions"] if p.get("run", True)),
                 key=lambda p: (-float(p.get("queue_minutes") or p.get("est_minutes") or 0), p["id"]))
    return [{"id": p["id"], "provider": p["provider"], "boards": len(p["boards"]), "workers": p["workers"],
             "est_minutes": p["est_minutes"], **({"quota": p["quota"]} if p.get("quota") else {}),
             **({"probe": True} if p.get("probe") else {})}
            for p in run]


def bundles(manifest: dict, per_runner: int = 3) -> list[dict]:
    """The machines (26 Nov 2026): logical partitions grouped onto GitHub runners, each partition still its own
    reader -- its own process, its own copy of the database, its own client keeping the per-host gap. Never two
    partitions of one site on one runner, so no site is asked from one machine (one address) more often than before.
    As many runners as the most-split site needs, or enough for `per_runner` readers each; longest partitions placed
    first, each on the runner with the fewest readers so far. Counts and ids only: safe for the public log."""
    run = sorted((p for p in manifest["partitions"] if p.get("run", True)),
                 key=lambda p: (-float(p.get("queue_minutes") or p.get("est_minutes") or 0), p["id"]))
    if not run:
        return []
    per_site: dict[str, int] = {}
    for p in run:
        per_site[p["provider"]] = per_site.get(p["provider"], 0) + 1
    n = max(max(per_site.values()), -(-len(run) // max(1, per_runner)))
    groups: list[list[dict]] = [[] for _ in range(n)]
    for p in run:
        free = [g for g in groups if all(q["provider"] != p["provider"] for q in g)]
        min(free, key=lambda g: (len(g), groups.index(g))).append(p)
    out = []
    for i, g in enumerate(groups, start=1):
        out.append({"id": f"r{i:02d}", "parts": " ".join(p["id"] for p in g),
                    "boards": sum(len(p["boards"]) for p in g),
                    "est_minutes": max(float(p.get("queue_minutes") or p.get("est_minutes") or 0) for p in g)})
    return out


def finish_estimate(partition: dict, budget_minutes: float) -> tuple[float, int]:
    """(minutes to read every board, boards read within the budget), from each board's own last time: one board
    at a time on one host, else the partition's workers taking the next board as each frees up."""
    import heapq
    workers = 1 if partition["one_host"] else max(1, partition["workers"])
    free = [0.0] * workers
    done_in, end = 0, 0.0
    for board in sorted(partition["boards"], key=lambda b: b["slug"]):
        start = heapq.heappop(free)
        stop = start + board["est_s"]
        heapq.heappush(free, stop)
        end = max(end, stop)
        if stop <= budget_minutes * 60:
            done_in += 1
    return end / 60, done_in


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    sub = ap.add_subparsers(dest="command", required=True)
    for name in ("plan", "estimate"):
        p = sub.add_parser(name)
        p.add_argument("--db", type=Path, default=Path("data/jobs.db"))
        p.add_argument("--boards-csv", type=Path, default=None)
        p.add_argument("--lanes", type=Path, default=LANES)
        p.add_argument("--target-total", default="")
        p.add_argument("--budget-minutes", default="")
        p.add_argument("--only", default="", help="partition ids or job sites to run, comma-separated")
    sub.choices["plan"].add_argument("--out", type=Path, required=True)
    args = ap.parse_args(argv)
    lanes = load_lanes(args.lanes)
    target = int(args.target_total) if str(args.target_total).strip().isdigit() else None
    budget = float(args.budget_minutes) if str(args.budget_minutes).strip() else None
    only = {x.strip() for x in args.only.split(",") if x.strip()} or None
    refused = refused_shares(args.db)
    if not Path(args.db).exists():
        # A cold start (26 Nov 2026): the saved database, and with it each site's last refusal, is gone. A site that
        # is probed while it refuses (Workday) is probed now too -- never asked for every board on no evidence.
        refused = {site: 1.0 for site, lane in lanes.get("lanes", {}).items() if lane.get("probe_quota")}
        print("cold_start=true")
    cool = cooling(args.db)
    manifest = make_plan(boards(args.db, args.boards_csv), lanes, target, budget, only, refused, cool)
    if args.command == "plan":
        args.out.write_text(json.dumps(manifest, separators=(",", ":")))
        print("matrix=" + json.dumps(matrix(manifest), separators=(",", ":")))
        print("runners=" + json.dumps(bundles(manifest, int(lanes.get("readers_per_runner", 3))), separators=(",", ":")))
        print(f"plan_id={manifest['plan_id']}")
        print(f"budget={int(manifest['budget_minutes'])}")
        print(f"{len(manifest['partitions'])} partitions, {manifest['boards']:,} boards, plan {manifest['plan_id']}"
              + "".join(f"; {n:,} {site} boards on the Mac lane" for site, n in manifest["mac_lanes"].items())
              + "".join(f"; {p['id']} asks only {p['quota']} boards (it refused its last run)"
                        for p in manifest["partitions"] if p.get("probe") and not p.get("cooling_until"))
              + "".join(f"; {site} is cooling off until {c['until']} ({c['reason']}): none of its boards is asked"
                        for site, c in sorted(cool.items())),
              file=sys.stderr)
        return 0
    b = manifest["budget_minutes"]
    print(f"{'partition':<18}{'boards':>8}{'workers':>8}{'est min':>9}{'in ' + str(int(b)) + ' min':>12}")
    for p in manifest["partitions"]:
        total, within = finish_estimate(p, b)
        print(f"{p['id']:<18}{len(p['boards']):>8}{p['workers']:>8}{total:>9.1f}{within:>12,}")
    longest = max((finish_estimate(p, b)[0] for p in manifest["partitions"]), default=0.0)
    within = sum(finish_estimate(p, b)[1] for p in manifest["partitions"])
    print(f"longest partition about {longest:.0f} min; {within:,} of {manifest['boards']:,} boards within {b:.0f} min")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
