"""Cloud-only discovery (25 Nov 2026): the windows (every 3 hours since 30 Nov 2026), every site in the cloud, the job-search sites merged."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from devops import discovery_feeds as dfeeds
from devops import discovery_merge as dm
from devops import discovery_plan as dp
from devops import discovery_result as dr
from devops import discovery_slot as ds

UTC = timezone.utc


# -- the windows: every 3 hours, Central (30 Nov 2026), daylight saving followed ----------------------------------

CENTRAL = ds.TZ
WINDOWS = [(h, 0) for h in range(0, 24, 3)]
SEASONS = [(2026, 1, 15), (2026, 7, 15)]                       # standard time (UTC-6), daylight time (UTC-5)


def _central(y, m, d, h, mi=0):
    return datetime(y, m, d, h, mi, tzinfo=CENTRAL).astimezone(UTC)


@pytest.mark.parametrize("now, start", [
    (datetime(2026, 1, 15, 15, 0, tzinfo=UTC), datetime(2026, 1, 15, 15, 0, tzinfo=UTC)),   # 9:00 CST
    (datetime(2026, 7, 15, 14, 0, tzinfo=UTC), datetime(2026, 7, 15, 14, 0, tzinfo=UTC)),   # 9:00 CDT
    (datetime(2026, 1, 15, 18, 5, tzinfo=UTC), datetime(2026, 1, 15, 18, 0, tzinfo=UTC)),   # 12:05 CST
    (datetime(2026, 7, 15, 17, 0, tzinfo=UTC), datetime(2026, 7, 15, 17, 0, tzinfo=UTC)),   # 12:00 CDT
    (datetime(2026, 1, 15, 14, 55, tzinfo=UTC), datetime(2026, 1, 15, 15, 0, tzinfo=UTC)),  # 5 min early: the coming one
    (datetime(2026, 1, 15, 4, 0, tzinfo=UTC), datetime(2026, 1, 15, 3, 0, tzinfo=UTC)),     # 22:00 CST: the 21:00 one
    (datetime(2026, 1, 15, 6, 0, tzinfo=UTC), datetime(2026, 1, 15, 6, 0, tzinfo=UTC)),     # midnight CST: a new day
    (datetime(2026, 3, 8, 8, 0, tzinfo=UTC), datetime(2026, 3, 8, 8, 0, tzinfo=UTC)),       # 3:00 CDT, the DST day
    (datetime(2026, 3, 8, 7, 30, tzinfo=UTC), datetime(2026, 3, 8, 6, 0, tzinfo=UTC)),      # 1:30 CST, DST day: 0:00
    (datetime(2026, 11, 1, 8, 0, tzinfo=UTC), datetime(2026, 11, 1, 5, 0, tzinfo=UTC)),     # 2:00 CST, back: 0:00 CDT
    (datetime(2026, 11, 1, 9, 0, tzinfo=UTC), datetime(2026, 11, 1, 9, 0, tzinfo=UTC)),     # 3:00 CST, back
])
def test_a_run_belongs_to_the_latest_central_start_whatever_the_utc_offset(now, start):
    assert ds.slot_start(now) == start


@pytest.mark.parametrize("season", SEASONS)
@pytest.mark.parametrize("hour, minute", WINDOWS)
def test_every_three_hour_window_is_eligible_and_read_once(season, hour, minute):
    start = _central(*season, hour, minute)
    first = ds.decide("workflow_dispatch", "scheduler", start, [])
    assert first["go"] and first["slot"] == ds.label(start)
    read = [{"id": 1, "created": start, "scraped": True}]
    for late in (timedelta(minutes=0), timedelta(minutes=23), timedelta(minutes=90)):
        assert not ds.decide("workflow_dispatch", "scheduler", start + late, read)["go"]   # a duplicate: refused
        assert not ds.decide("schedule", "", start + late, read)["go"]
    # The next window is its own: the read before never stops it.
    nxt = start + timedelta(hours=3)
    assert ds.decide("workflow_dispatch", "scheduler", nxt, read)["go"]
    # Up to 2 hours in, an unread window is still read (a delayed fallback, a queued run); in its last hour, no.
    assert ds.decide("schedule", "", start + timedelta(minutes=119), [])["go"]
    assert not ds.decide("schedule", "", start + timedelta(minutes=125), [])["go"]


@pytest.mark.parametrize("day", [(2026, 3, 8), (2026, 11, 1)])
def test_every_window_on_the_daylight_saving_days_is_eligible(day):
    seen = set()
    for hour, minute in WINDOWS:
        start = _central(*day, hour, minute)
        d = ds.decide("workflow_dispatch", "scheduler", start, [])
        assert d["go"] and d["slot"] == ds.label(start)
        seen.add(d["slot"])
    assert len(seen) == 8                                          # 8 distinct windows, none merged into another


def test_the_job_search_sites_are_read_twice_a_day_only():
    for season in SEASONS:
        reads = [ds.decide("workflow_dispatch", "scheduler", _central(*season, h, m), [])["feeds"] for h, m in WINDOWS]
        assert sum(reads) == 2
        assert [WINDOWS[i] for i, r in enumerate(reads) if r] == [(9, 0), (12, 0)]
    # A run that stands down reads nothing at all; a development run reads them too.
    nine = _central(2026, 1, 15, 9)
    assert not ds.decide("schedule", "", nine, [{"id": 1, "created": nine, "scraped": True}])["feeds"]
    assert ds.decide("workflow_dispatch", "manual", _central(2026, 1, 15, 16), [])["feeds"]


def test_once_per_window_but_the_button_always_runs():
    start = datetime(2026, 11, 26, 15, 0, tzinfo=UTC)         # 9:00 CST
    later = datetime(2026, 11, 26, 16, 30, tzinfo=UTC)        # GitHub's schedule, late, same window
    read = [{"id": 1, "created": start, "scraped": True}]
    assert ds.decide("workflow_dispatch", "scheduler", start, [])["go"]
    assert not ds.decide("schedule", "", later, read)["go"]
    assert not ds.decide("workflow_dispatch", "scheduler", later, read)["go"]
    assert ds.decide("workflow_dispatch", "manual", later, read)["go"]
    assert ds.decide("workflow_dispatch", "", later, read)["go"]
    # A run that stopped at the check (nothing scraped), or the window before, does not count.
    assert ds.decide("schedule", "", later, [{"id": 2, "created": start, "scraped": False}])["go"]
    before = [{"id": 3, "created": datetime(2026, 11, 26, 12, 0, tzinfo=UTC), "scraped": True}]   # 6:00 CST
    assert ds.decide("schedule", "", later, before)["go"]


def _fallback_lines():
    import yaml
    wf = yaml.safe_load((Path(__file__).resolve().parents[2] / ".github" / "workflows" / "daily-scrape.yml").read_text())
    minute, hours = wf[True]["schedule"][0]["cron"].split()[:2]
    return int(minute), [int(h) for h in hours.split(",")]


@pytest.mark.parametrize("season", SEASONS + [(2026, 3, 8), (2026, 11, 1)])
def test_the_fallback_reads_every_window_once_and_its_other_season_line_never_reads_twice(season):
    minute, hours = _fallback_lines()
    day = datetime(*season, tzinfo=UTC)
    fires = [day + timedelta(hours=h, minutes=minute) for h in hours]
    fires += [f + timedelta(days=1) for f in fires]                # past midnight UTC: the windows of the evening
    read, taken = [], {}
    for now in sorted(fires):
        d = ds.decide("schedule", "", now, read)
        if d["go"]:
            assert d["slot"] not in taken                          # never a second read of a window
            taken[d["slot"]] = now
            read.append({"id": len(read), "created": now, "scraped": True})
    local_day = day.astimezone(CENTRAL).date() + timedelta(days=1)
    wanted = {ds.label(datetime(local_day.year, local_day.month, local_day.day, h, m, tzinfo=CENTRAL))
              for h, m in WINDOWS}
    assert wanted <= set(taken)                                    # every window of a whole local day is read


def test_the_fallback_lines_are_the_central_windows_in_both_seasons():
    minute, hours = _fallback_lines()
    assert minute == 23
    want = set()
    for season in SEASONS:
        want |= {_central(*season, h, m).hour for h, m in WINDOWS}
    assert sorted(want) == hours and len(hours) == 16


# -- every site in the cloud; a provider that refused its last run is only probed -------------------------------

def _rows(**sites):
    return [{"source": s, "slug": f"{s}{i}", "name": "", "board_url": "", "origin": "", "est_s": 2.0}
            for s, n in sites.items() for i in range(n)]


def test_workday_is_read_in_the_cloud_and_only_probed_while_it_refuses():
    lanes = dp.load_lanes()
    rows = _rows(workday=500, greenhouse=10)
    open_plan = dp.make_plan(rows, lanes)
    wd = [p for p in open_plan["partitions"] if p["provider"] == "workday"]
    assert len(wd) == 2 and all(p["quota"] == 0 and not p["probe"] for p in wd)
    assert open_plan["mac_lanes"] == {} and open_plan["boards"] == len(rows)
    blocked = dp.make_plan(rows, lanes, refused={"workday": 0.998, "greenhouse": 0.0})
    wd = [p for p in blocked["partitions"] if p["provider"] == "workday"]
    assert sum(p["quota"] for p in wd) == 10 and all(p["probe"] for p in wd)   # 40 a day as before: 8 runs
    assert blocked["boards"] == len(rows)                      # still planned and counted: deferred, never dropped
    assert all(m.get("probe") for m in dp.matrix(blocked) if m["provider"] == "workday")
    half = dp.make_plan(rows, lanes, refused={"workday": 0.5})
    assert all(p["quota"] == 0 for p in half["partitions"] if p["provider"] == "workday")


def test_the_refusal_share_comes_from_each_providers_latest_run(tmp_path):
    db = tmp_path / "jobs.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE scrape_log (id INTEGER PRIMARY KEY, run_id TEXT, source TEXT, company_slug TEXT, "
                "error_type TEXT)")
    rows = [("old", "workday", f"w{i}", None) for i in range(10)]
    rows += [("new", "workday", f"w{i}", "RateLimited" if i < 9 else None) for i in range(10)]
    rows += [("new", "lever", "l1", None)]
    con.executemany("INSERT INTO scrape_log (run_id, source, company_slug, error_type) VALUES (?, ?, ?, ?)", rows)
    con.commit()
    con.close()
    assert dp.refused_shares(db) == {"workday": 0.9, "lever": 0.0}
    assert dp.refused_shares(tmp_path / "none.db") == {}


# -- the job-search sites: exported, merged, signed -------------------------------------------------------------

SCHEMA = ("CREATE TABLE jobs (id INTEGER PRIMARY KEY, source TEXT, company_slug TEXT, external_id TEXT, title TEXT, "
          "found_at TEXT, last_seen_at TEXT, closed_at TEXT, is_open INTEGER, "
          "UNIQUE (source, company_slug, external_id))")


def _db(path: Path, jobs, boards=("greenhouse",)):
    con = sqlite3.connect(path)
    con.execute(SCHEMA)
    con.execute("CREATE TABLE companies (source TEXT, slug TEXT, last_scraped_at TEXT)")
    con.executemany("INSERT INTO companies VALUES (?, 'x', '')", [(b,) for b in boards])
    con.executemany("INSERT INTO jobs (source, company_slug, external_id, title, found_at, last_seen_at, closed_at, "
                    "is_open) VALUES (?, ?, ?, ?, ?, ?, ?, ?)", jobs)
    con.commit()
    con.close()


def test_only_the_sites_rows_this_job_touched_are_handed_on(tmp_path):
    db = tmp_path / "jobs.db"
    _db(db, [("adzuna", "acme", "1", "SRE", "2026-11-26 07:01:00", "2026-11-26 07:01:00", None, 1),        # new
             ("jooble", "beta", "2", "DevOps", "2026-11-01 00:00:00", "2026-11-26 07:02:00", None, 1),     # seen
             ("jooble", "gone", "3", "Old", "2026-10-01 00:00:00", "2026-11-04 00:00:00",
              "2026-11-26 07:03:00", 0),                                                                    # aged out
             ("jooble", "idle", "4", "Idle", "2026-11-20 00:00:00", "2026-11-20 00:00:00", None, 1),       # untouched
             ("greenhouse", "x", "5", "Board", "2026-11-26 07:01:00", "2026-11-26 07:01:00", None, 1)])    # a board's
    n, sources = dfeeds.export(db, tmp_path / "feeds.db", datetime(2026, 11, 26, 7, 0))
    assert (n, sources) == (3, ["adzuna", "jooble"])


def test_the_join_merges_the_sites_rows_and_never_a_boards(tmp_path):
    db = tmp_path / "jobs.db"
    _db(db, [("jooble", "beta", "2", "DevOps", "2026-11-01", "2026-11-20", None, 1),
             ("greenhouse", "x", "5", "Board", "2026-11-01", "2026-11-20", None, 1)])
    feeds = tmp_path / "feeds"
    feeds.mkdir()
    _db(feeds / "feeds.db", [("jooble", "beta", "2", "DevOps", "2026-11-01", "2026-11-26", None, 1),
                             ("adzuna", "acme", "1", "SRE", "2026-11-26", "2026-11-26", None, 1),
                             ("greenhouse", "x", "5", "CHANGED", "2026-11-01", "2026-11-26", None, 0)])
    (feeds / "feeds-report.json").write_text(json.dumps({
        "read": ["adzuna", "jooble"], "row_sources": ["adzuna", "jooble"], "minutes": 4.2,
        "sources": {"adzuna": {"status": "read", "new": 1, "seen": 0, "secret": "x"},
                    "alerts": {"status": "skipped", "why": "no dedicated job-alert mailbox is configured"}}}))
    got = dm.merge_feeds(db, feeds)
    assert got["arrived"] and (got["added"], got["updated"]) == (1, 1)
    assert "secret" not in json.dumps(got) and got["sources"]["alerts"]["status"] == "skipped"
    con = sqlite3.connect(db)
    assert con.execute("SELECT last_seen_at FROM jobs WHERE external_id = '2'").fetchone()[0] == "2026-11-26"
    assert con.execute("SELECT title, is_open FROM jobs WHERE source = 'greenhouse'").fetchone() == ("Board", 1)
    assert con.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 3
    con.close()
    assert dm.merge_feeds(db, tmp_path / "nothing")["arrived"] is False
    assert dm.merge_feeds(db, None)["arrived"] is False


def test_the_result_names_the_sites_read_and_rejects_a_board_site_among_them(tmp_path):
    db = tmp_path / "jobs.db"
    con = sqlite3.connect(db)
    con.executescript("CREATE TABLE companies (source TEXT, slug TEXT, last_scraped_at TEXT); "
                      "CREATE TABLE jobs (id INTEGER);"
                      "INSERT INTO companies VALUES ('greenhouse', 'a', '2026-11-26 07:30:00');")
    con.commit()
    con.close()
    manifest = {"plan_id": "", "partitions": [{"id": "greenhouse-1of1", "provider": "greenhouse", "run": True,
                                                "boards": [{"source": "greenhouse", "slug": "a"}]}]}
    manifest["plan_id"] = dr.plan_id_of([{"id": "greenhouse-1of1", "boards": [["greenhouse", "a"]]}])
    coverage = {"status": "COMPLETE", "partitions": [{"id": "greenhouse-1of1", "status": "COMPLETE", "reason": ""}]}
    outcomes = [["greenhouse", "a", "complete", "", "greenhouse-1of1"]]
    feeds = {"read": ["usajobs", "adzuna"], "row_sources": ["adzuna", "usajobs"]}
    result = dr.build(db, manifest, outcomes, coverage, "pw", started="2026-11-26T07:00:00Z", feeds=feeds)
    got = dr.verify(result, db, "pw")
    assert got["feeds_read"] == ["adzuna", "usajobs"] and got["feed_sources"] == {"adzuna", "usajobs"}
    bad = json.loads(json.dumps(result))
    bad["feeds"]["sources"].append("greenhouse")
    bad["signature"] = dr.sign(bad, "pw")
    with pytest.raises(dr.ResultError):
        dr.verify(bad, db, "pw")
    plain = dr.build(db, manifest, outcomes, coverage, "pw", started="2026-11-26T07:00:00Z")
    assert dr.verify(plain, db, "pw")["feed_sources"] == set()


# -- the workflow: started from the cloud, once per window, the sites' keys in one job only ----------------------

def test_the_workflow_runs_from_the_cloud_every_3_hours_with_the_keys_in_the_feeds_job_only():
    import yaml
    wf = yaml.safe_load((Path(__file__).resolve().parents[2] / ".github/workflows/daily-scrape.yml").read_text())
    on = wf.get("on") or wf.get(True)
    assert on["schedule"] == [{"cron": "23 0,2,3,5,6,8,9,11,12,14,15,17,18,20,21,23 * * *"}]
    assert on["workflow_dispatch"]["inputs"]["trigger"]["default"] == "manual"
    jobs = wf["jobs"]
    assert jobs["plan"]["permissions"] == {"contents": "read", "actions": "read"}
    assert jobs["scrape"]["if"] == "needs.plan.outputs.go == 'true'"
    assert jobs["feeds"]["if"] == "needs.plan.outputs.go == 'true' && needs.plan.outputs.feeds == 'true'"
    assert "needs.plan.outputs.go == 'true'" in jobs["join"]["if"]
    for name, job in jobs.items():
        text = json.dumps(job)
        assert ("ADZUNA_APP_KEY" in text) == (name == "feeds"), name
        assert ("ALERTS_MAIL_APP_PASSWORD" in text) == (name == "feeds"), name


def test_the_feeds_job_reads_what_has_keys_reports_the_rest_and_hands_on_its_rows(tmp_path, monkeypatch):
    from data_engineering.db import session as session_mod
    from data_engineering.db.models import Job
    from data_engineering.db.session import get_session, init_engine
    from data_engineering.scraper import adzuna
    from data_engineering.scraper import feeds as feeds_pkg

    url = f"sqlite:///{tmp_path / 'jobs.db'}"
    init_engine(url)
    try:
        def fake_feeds(cfg):
            with get_session() as s:
                s.add(Job(source="jooble", company="Acme", company_slug="acme", external_id="j1", title="SRE",
                          application_url="https://example.com/j1", content_hash="h", status="Not Applied"))
            return [feeds_pkg.FeedSummary("jooble", "Jooble", calls=2, found=5, matched=1, new=1),
                    feeds_pkg.FeedSummary("usajobs", "USAJobs", skipped="needs USAJOBS_API_KEY in .env"),
                    feeds_pkg.FeedSummary("themuse", "The Muse", calls=1, error="FetchError: HTTP 404")]
        monkeypatch.setattr(adzuna, "credentials", lambda: None)
        monkeypatch.setattr(feeds_pkg, "run_feeds", fake_feeds)
        from data_engineering.scraper import workable_feed
        monkeypatch.setattr(workable_feed, "run", lambda cfg, **kw: workable_feed.Summary(why="not in this test"))
        monkeypatch.delenv("MAIL_ADDRESS", raising=False)
        monkeypatch.delenv("MAIL_APP_PASSWORD", raising=False)

        class Cfg:
            database_url = url

            def get(self, key, default=None):
                return default

        report = dfeeds.run(Cfg(), tmp_path / "out")
    finally:
        session_mod._engine = None
        session_mod._SessionFactory = None
    assert report["read"] == ["jooble"]
    assert report["sources"]["adzuna"]["status"] == "skipped" and report["sources"]["themuse"]["status"] == "failed"
    assert report["sources"]["usajobs"]["status"] == "skipped" and report["sources"]["alerts"]["status"] == "skipped"
    assert report["sources"]["workable-feed"]["status"] == "skipped"
    assert (report["rows"], report["row_sources"]) == (1, ["jooble"])
    saved = json.loads((tmp_path / "out" / "feeds-report.json").read_text())
    assert saved["read"] == ["jooble"] and (tmp_path / "out" / "feeds.db").is_file()


def test_board_names_and_searched_titles_never_reach_the_public_job_log(tmp_path, monkeypatch, capfd):
    """The scrapers' own log lines name boards and titles; on a public repository the job log is public."""
    import logging

    from devops import discovery_worker as dw

    def noisy(*a, **k):
        logging.getLogger("data_engineering.scraper.runner").warning("FAILED secretboard/slug — 'secret title'")
        raise RuntimeError("stop")
    monkeypatch.setattr(dw, "run", noisy)
    manifest = tmp_path / "m.json"
    manifest.write_text(json.dumps({"partitions": [{"id": "p", "provider": "x", "boards": []}]}))
    dw.main(["--manifest", str(manifest), "--partition", "p", "--out", str(tmp_path / "out")])
    files = [h.baseFilename for h in logging.getLogger().handlers if isinstance(h, logging.FileHandler)]
    assert files == [str(tmp_path / "worker-private.log")]
    monkeypatch.setattr(dfeeds, "run", noisy)
    assert dfeeds.main(["--out", str(tmp_path / "out2")]) == 1
    seen = capfd.readouterr()
    assert "secret" not in seen.out + seen.err
    logging.basicConfig(force=True)                        # leave logging as other tests expect it


# -- window identity: decided when a run STARTS, from the runs that actually read (26 Nov 2026) -------------------

def test_window_identity_across_delays_queues_and_replaced_duplicates():
    nine = datetime(2026, 11, 27, 15, 0, tzinfo=UTC)          # 9:00 CST
    noon = datetime(2026, 11, 27, 18, 0, tzinfo=UTC)          # 12:00 CST
    # Delayed: GitHub's 18:23 UTC line, 40 min late (13:03 CST), reads the 12:00 window it fell into.
    d = ds.decide("schedule", "", datetime(2026, 11, 26, 19, 3, tzinfo=UTC), [])
    assert d["go"] and d["slot"] == "2026-11-26 12:00 CST"
    # A run queued behind a long 9:00 read and starting only after 12:00 serves 12:00 -- the window is taken when it
    # starts, not when it was queued -- and the 9:00 read beside it does not stop it.
    read_9 = [{"id": 1, "created": nine, "scraped": True}]
    d = ds.decide("workflow_dispatch", "scheduler", noon + timedelta(minutes=4), read_9)
    assert d["go"] and d["slot"].endswith("12:00 CST")
    # A queued duplicate replaced by a newer one (GitHub cancels the older PENDING run of the group): the newer one
    # still reads its window, because cancelled runs never count as a read.
    cancelled = []                                            # discovery_slot.others_in drops conclusion=cancelled
    assert ds.decide("workflow_dispatch", "scheduler", noon + timedelta(minutes=2), cancelled)["go"]
    # Its duplicate, starting after it read, stands down: no second read of the same window.
    read_12 = read_9 + [{"id": 2, "created": noon, "scraped": True}]
    assert not ds.decide("schedule", "", noon + timedelta(minutes=23), read_12)["go"]
    # A pending run of the NEXT window is never stopped by the earlier window's read.
    assert ds.decide("schedule", "", noon + timedelta(hours=3, minutes=23), read_12)["go"]


def test_the_concurrency_group_never_cancels_a_running_read():
    import yaml
    wf = yaml.safe_load((Path(__file__).resolve().parents[2] / ".github" / "workflows" / "daily-scrape.yml").read_text())
    assert wf["concurrency"]["cancel-in-progress"] is False


def test_cancelled_runs_are_never_counted_as_a_read(monkeypatch):
    runs = {"workflow_runs": [{"id": 10, "conclusion": "cancelled", "created_at": "2026-11-27T17:00:05Z"},
                              {"id": 11, "conclusion": None, "created_at": "2026-11-27T17:00:09Z"}]}
    jobs = {"jobs": [{"name": "scrape greenhouse-1of3", "conclusion": "skipped"}]}
    monkeypatch.setattr(ds, "_gh", lambda path: runs if "/runs?" in path else jobs)
    got = ds.others_in("o/r", datetime(2026, 11, 27, 16, 50, tzinfo=UTC), "12")
    assert [r["id"] for r in got] == [11] and not got[0]["scraped"]


def test_a_development_run_always_runs_and_never_counts_as_a_windows_read(monkeypatch):
    runs = {"workflow_runs": [
        {"id": 20, "conclusion": "success", "created_at": "2026-11-27T15:00:40Z",
         "display_title": "Daily scrape [development run]"},
        {"id": 21, "conclusion": "success", "created_at": "2026-11-27T15:01:00Z", "display_title": "Daily scrape"}]}
    jobs = {"jobs": [{"name": "scrape greenhouse-1of3", "conclusion": "success"}]}
    monkeypatch.setattr(ds, "_gh", lambda path: runs if "/runs?" in path else jobs)
    got = ds.others_in("o/r", datetime(2026, 11, 27, 14, 50, tzinfo=UTC), "99")
    assert [r["id"] for r in got] == [21]                       # the development run is not a read
    runs["workflow_runs"].pop()                                 # only the development run read this window
    got = ds.others_in("o/r", datetime(2026, 11, 27, 14, 50, tzinfo=UTC), "99")
    assert ds.decide("workflow_dispatch", "scheduler", datetime(2026, 11, 27, 15, 2, tzinfo=UTC), got)["go"]
    # And a development run itself always runs, whatever was read.
    assert ds.decide("workflow_dispatch", "manual", datetime(2026, 11, 27, 15, 2, tzinfo=UTC),
                     [{"id": 21, "created": datetime(2026, 11, 27, 7, 1, tzinfo=UTC), "scraped": True}])["go"]


def test_the_workflow_names_a_run_started_by_hand_a_development_run():
    import yaml
    wf = yaml.safe_load((Path(__file__).resolve().parents[2] / ".github" / "workflows" / "daily-scrape.yml").read_text())
    assert ds.DEV_MARK in wf["run-name"] and "inputs.trigger != 'scheduler'" in wf["run-name"]
