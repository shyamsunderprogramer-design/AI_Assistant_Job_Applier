"""Adaptive three-hour discovery (30 Nov 2026, the owner's policy): every 3 hours a run reads each site's share of its
daily reads -- the boards least recently tried first -- so no site is read more than its daily target, and no board is
starved, whatever the rounding or the size of the site. Made-up boards; nothing is fetched."""

from __future__ import annotations

import math
import random
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from devops import discovery_plan as dp
from devops import discovery_slot as ds
from devops.discovery_worker import order_by_turn

UTC = timezone.utc
CENTRAL = ZoneInfo("America/Chicago")
W = 8


def ref(i, source="greenhouse"):
    return SimpleNamespace(source=source, slug=f"b{i:05d}")


# -- the configuration --------------------------------------------------------------------------------------------

def test_the_policy_is_configured_not_hardcoded():
    lanes = dp.load_lanes()
    assert lanes["windows_per_day"] == W == len(ds.STARTS) and lanes["time_zone"] == "America/Chicago"
    rpd = {s: dp._lane(lanes, s)["reads_per_day"] for s in
           ("greenhouse", "lever", "ashby", "bamboohr", "jazzhr", "breezy", "teamtailor", "recruitee", "jobvite",
            "workday", "a-site-not-listed")}
    # Lever's own documentation allows scraping its published postings: 4. Greenhouse (rate limits unstated) and
    # Ashby (nothing stated) keep the conservative 2 until verified; every other site 2.
    assert rpd == {"greenhouse": 2, "lever": 4, "ashby": 2, "bamboohr": 2, "jazzhr": 2, "breezy": 2,
                   "teamtailor": 2, "recruitee": 2, "jobvite": 2, "workday": 2, "a-site-not-listed": 2}
    # Workable keeps its explicit quota (no more boards a day than 2 x 150); Workday its probe while refusing.
    assert dp._lane(lanes, "workable")["quota"] == 37 and dp._lane(lanes, "workday")["probe_quota"] == 10
    # Changing the file changes the plan: nothing about the targets is in the code.
    edited = {**lanes, "lanes": {**lanes["lanes"], "greenhouse": {**lanes["lanes"]["greenhouse"], "reads_per_day": 4}}}
    assert dp._lane(edited, "greenhouse")["reads_per_day"] == 4


# -- the windows ----------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("day", [(2026, 1, 15), (2026, 7, 15), (2026, 3, 8), (2026, 11, 1)])
def test_every_window_of_the_day_has_its_own_index_in_both_seasons_and_on_the_clock_change_days(day):
    lanes = dp.load_lanes()
    got = [dp.window_of(lanes, datetime(*day, h, 0, tzinfo=CENTRAL).astimezone(UTC))[0] for h in range(0, 24, 3)]
    assert got == list(range(W))
    # Matches the scheduler's own windows: a run at a window's start reads that window's share.
    for h, _ in ds.STARTS:
        start = datetime(*day, h, 0, tzinfo=CENTRAL).astimezone(UTC)
        assert dp.window_of(lanes, ds.slot_start(start))[0] == h // 3


# -- the shares: exact over a day, never starving, never over-reading --------------------------------------------------

@pytest.mark.parametrize("n", [0, 1, 2, 3, 4, 5, 7, 8, 9, 13, 100, 693, 1391, 4333, 10603])
@pytest.mark.parametrize("r", [1, 2, 3, 4])
def test_a_days_shares_add_up_to_boards_times_reads_exactly(n, r):
    shares = [dp.due_now(n, r, w, W) for w in range(W)]
    assert sum(shares) == n * r                                    # nothing lost or added by rounding
    assert all(0 <= s <= math.ceil(n * r / W) for s in shares)     # spread evenly, never a burst
    assert dp.due_now(n, W, 0, W) is None and dp.due_now(n, 0, 0, W) is None   # every board / no target


def _simulate(n, r, days, failing=frozenset(), added=None, missed=frozenset(), site="greenhouse", est=None):
    """Windows run one after another through the real planner (the site's real partition count -- Greenhouse 11);
    each partition reads its first `due` boards and every board asked gets its turn stamped (read or failed alike).
    Reading times change from run to run (`est`), so boards move between partitions as they do on GitHub.
    Returns the boards and each one's read windows."""
    lanes = dp.load_lanes()
    lanes = {**lanes, "lanes": {**lanes["lanes"], site: {**lanes["lanes"].get(site, {}), "reads_per_day": r}}}
    rng = random.Random(n * 31 + r)
    rows = [{"source": site, "slug": f"b{i:05d}", "name": "", "board_url": "", "origin": "", "est_s": 2.0,
             "turn": None} for i in range(n)]
    reads = {}
    for k in range(days * W):
        if added and k in added:
            rows += [{"source": site, "slug": f"b{len(rows) + j:05d}", "name": "", "board_url": "", "origin": "",
                      "est_s": 2.0, "turn": None} for j in range(added[k])]
        if k in missed:
            continue
        for row in rows:
            row["est_s"] = round(rng.uniform(0.5, 9.0), 3) if est is None else est
        stamp = datetime(2026, 12, 1, tzinfo=CENTRAL) + timedelta(hours=3 * k)
        plan = dp.make_plan(rows, lanes, now=stamp.astimezone(UTC))
        assert plan["window"]["index"] == k % W
        by_slug = {row["slug"]: row for row in rows}
        for part in plan["partitions"]:
            for b in part["boards"][:part["due"]]:
                by_slug[b["slug"]]["turn"] = stamp.astimezone(UTC).replace(tzinfo=None).isoformat(timespec="microseconds")
                reads.setdefault(b["slug"], []).append(k)
    return [SimpleNamespace(slug=row["slug"]) for row in rows], reads


@pytest.mark.parametrize("n", [1, 2, 3, 5, 7, 31, 500])
@pytest.mark.parametrize("r", [2, 4])
def test_every_board_gets_its_daily_reads_evenly_spaced_and_none_waits_for_ever(n, r):
    boards, reads = _simulate(n, r, days=4)
    for b in boards:
        got = reads.get(b.slug, [])
        per_day = [sum(1 for k in got if k // W == d) for d in range(4)]
        assert per_day[1:] == [r] * 3, (b.slug, per_day)           # exactly its target, day after day
        gaps = [b2 - a for a, b2 in zip(got, got[1:])]
        assert max(gaps) <= math.ceil(W / r) + 1                     # never waits much past its turn


def test_boards_that_always_fail_wait_their_turn_and_never_take_the_others_places():
    failing = {f"b{i:05d}" for i in range(0, 40)}                   # 40 of 100 always refused or failing
    boards, reads = _simulate(100, 2, days=3, failing=failing)
    for b in boards:
        assert sum(1 for k in reads.get(b.slug, []) if k >= W) == 4  # 2 a day on days 2 and 3, failing or not


def test_new_boards_are_read_first_and_the_rest_still_get_their_turn():
    boards, reads = _simulate(200, 2, days=3, added={W + 2: 30})
    new = [b for b in boards if int(b.slug[1:]) >= 200]
    assert all(reads[b.slug][0] == W + 2 for b in new)              # their first window
    assert all(len(reads.get(b.slug, [])) >= 5 for b in boards[:200])   # the others never starve


def test_missed_windows_delay_boards_but_lose_none():
    missed = set(range(W, 2 * W))                                    # a whole day of runs that never happened
    boards, reads = _simulate(120, 2, days=4, missed=missed)
    for b in boards:
        got = reads[b.slug]
        assert not any(k in missed for k in got)
        after = [k for k in got if k >= 2 * W]
        assert after and after[0] < 2 * W + W // 2                   # the longest-waiting go first when runs resume


def test_the_rotation_orders_never_tried_then_longest_since_tried_then_slug():
    a, b, c, d = ref(1), ref(2), ref(3), ref(4)
    t = datetime(2026, 12, 1)
    last_read = {(a.source, a.slug): t - timedelta(days=5), (b.source, b.slug): t - timedelta(hours=1)}
    last_tried = {(a.source, a.slug): t, (c.source, c.slug): t - timedelta(hours=9)}   # a: failed just now
    asked, later = order_by_turn([a, b, c, d], last_read, last_tried, 2)
    assert [x.slug for x in asked] == [d.slug, c.slug] and [x.slug for x in later] == [b.slug, a.slug]


# -- the plan -------------------------------------------------------------------------------------------------------

def _rows(**sites):
    return [{"source": s, "slug": f"{s}{i}", "name": "", "board_url": "", "origin": "", "est_s": 2.0}
            for s, n in sites.items() for i in range(n)]


def test_the_plan_gives_each_partition_its_windows_share_and_keeps_workable_and_workday_as_before():
    lanes = dp.load_lanes()
    rows = _rows(greenhouse=4333, lever=1391, ashby=1569, bamboohr=600, workable=1290, workday=2891, jobvite=537)
    day = []
    for h in range(0, 24, 3):
        plan = dp.make_plan(rows, lanes, now=datetime(2026, 12, 1, h, 0, tzinfo=CENTRAL).astimezone(UTC))
        assert plan["window"] == {"index": h // 3, "of": W}
        day.append(plan)
    for site, r in (("greenhouse", 2), ("lever", 4), ("ashby", 2), ("bamboohr", 2), ("workday", 2), ("jobvite", 2)):
        n = sum(1 for x in rows if x["source"] == site)
        total = sum(p["due"] for plan in day for p in plan["partitions"] if p["provider"] == site)
        assert total == n * r, site                                   # the site's daily target, exactly
    for plan in day:
        wk = [p for p in plan["partitions"] if p["provider"] == "workable"]
        assert wk[0]["quota"] == 37 and wk[0]["due"] is None          # its explicit quota, as before
        assert plan["boards"] == len(rows)                            # every board planned and counted
    refused = dp.make_plan(rows, lanes, refused={"workday": 0.99}, now=datetime(2026, 12, 1, 15, tzinfo=UTC))
    wd = [p for p in refused["partitions"] if p["provider"] == "workday"]
    assert all(p["probe"] and p["due"] is None for p in wd) and sum(p["quota"] for p in wd) == 10


def test_a_day_asks_each_site_no_more_boards_than_before_except_where_the_policy_allows():
    """Before 30 Nov 2026 every board was read twice a day (two windows). Now: the same for every site but Lever."""
    lanes = dp.load_lanes()
    counts = {"greenhouse": 4333, "lever": 1391, "ashby": 1569, "bamboohr": 10603, "jazzhr": 3125, "breezy": 2109,
              "teamtailor": 816, "recruitee": 693, "jobvite": 537, "workday": 2891}
    for site, n in counts.items():
        r = dp._lane(lanes, site)["reads_per_day"]
        day = sum(dp.due_now(n, r, w, W) for w in range(W))
        assert day == n * r and (day <= 2 * n or site == "lever")
    workable_day = W * dp._lane(lanes, "workable")["quota"]
    assert workable_day <= 2 * 150                                    # 296 <= 300 a day, as before


def test_a_cooling_site_still_reads_nothing_and_a_development_plan_still_reads_shares():
    lanes = dp.load_lanes()
    rows = _rows(greenhouse=40, lever=20)
    plan = dp.make_plan(rows, lanes, cooling_sites={"lever": {"until": "2099-01-01T00:00:00+00:00", "reason": "429"}},
                        now=datetime(2026, 12, 1, 15, tzinfo=UTC))
    assert all(p.get("cooling_until") for p in plan["partitions"] if p["provider"] == "lever")
    gh = [p for p in plan["partitions"] if p["provider"] == "greenhouse"]
    assert sum(p["due"] for p in gh) == dp.due_now(40, 2, 3, W)        # the site's share, chosen site-wide


def test_the_due_boards_are_chosen_site_wide_never_tried_first_then_the_longest_since_tried():
    lanes = dp.load_lanes()
    t = "2026-12-01T00:00:00.000000"
    rows = [{"source": "greenhouse", "slug": f"g{i:03d}", "name": "", "board_url": "", "origin": "", "est_s": 1.0 + i,
             "turn": None if i < 5 else f"2026-11-{10 + i % 20:02d}T00:00:00.000000"} for i in range(120)]
    plan = dp.make_plan(rows, lanes, now=datetime(2026, 12, 1, 9, tzinfo=CENTRAL).astimezone(UTC))
    due = {b["slug"] for p in plan["partitions"] for b in p["boards"][:p["due"]]}
    want = dp.due_now(120, 2, 3, W)
    assert len(due) == want
    order = sorted(rows, key=lambda r: (r["turn"] is not None, r["turn"] or "", r["slug"]))
    assert due == {r["slug"] for r in order[:want]}                  # exactly the longest-waiting, across partitions
    assert {f"g{i:03d}" for i in range(5)} <= due                    # never tried: first
    assert all("turn" not in b and "_turn" not in b for p in plan["partitions"] for b in p["boards"])
    assert plan["boards"] == 120                                     # every board still planned and counted


def test_the_turns_come_from_reads_failures_and_refusals_alike(tmp_path):
    import sqlite3
    db = tmp_path / "jobs.db"
    con = sqlite3.connect(db)
    con.executescript("""
        CREATE TABLE companies (source TEXT, slug TEXT, name TEXT, board_url TEXT, origin TEXT, active INTEGER,
                                last_scraped_at TEXT);
        CREATE TABLE scrape_log (id INTEGER PRIMARY KEY, source TEXT, company_slug TEXT, ok INTEGER,
                                 duration_seconds REAL, created_at TEXT);
        CREATE TABLE board_turns (source TEXT, slug TEXT, tried_at TEXT, PRIMARY KEY (source, slug));
        INSERT INTO companies VALUES ('greenhouse', 'read', '', '', 's', 1, '2026-11-30 10:00:00.000000');
        INSERT INTO companies VALUES ('greenhouse', 'failed', '', '', 's', 1, '2026-11-01 10:00:00.000000');
        INSERT INTO companies VALUES ('greenhouse', 'refused', '', '', 's', 1, '2026-11-01 10:00:00.000000');
        INSERT INTO companies VALUES ('greenhouse', 'new', '', '', 's', 1, NULL);
        INSERT INTO scrape_log VALUES (1, 'greenhouse', 'failed', 0, 1.0, '2026-11-30 11:00:00.000000');
        INSERT INTO board_turns VALUES ('greenhouse', 'refused', '2026-11-30T18:00:00+00:00');
    """)
    con.commit()
    con.close()
    turns = dp.last_turns(db)
    assert turns[("greenhouse", "read")] == "2026-11-30T10:00:00.000000"
    assert turns[("greenhouse", "failed")] == "2026-11-30T11:00:00.000000"      # its failure, not its old read
    assert turns[("greenhouse", "refused")] == "2026-11-30T18:00:00.000000"     # its refusal (UTC, offset dropped)
    assert ("greenhouse", "new") not in turns
    rows = {r["slug"]: r for r in dp.boards(db)}
    assert rows["new"]["turn"] is None and rows["refused"]["turn"] == "2026-11-30T18:00:00.000000"


def test_a_bare_or_older_database_still_plans_every_board_as_never_tried(tmp_path):
    import sqlite3
    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE companies (source, slug, name, board_url, origin, active)")
    con.execute("INSERT INTO companies VALUES ('greenhouse', 'a', 'A', '', '', 1)")
    con.commit()
    con.close()
    assert dp.last_turns(db) == {} and dp.boards(db)[0]["turn"] is None
