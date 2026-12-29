"""Unit tests for meetily_reader, score.check_items and textnorm (standard library only).

  python3 -m unittest discover -s tests
"""
import ast, json, os, re, shutil, sqlite3, subprocess, sys, tempfile, time, unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT)); sys.path.insert(0, str(ROOT / "eval"))
import meetily_reader as mr  # noqa: E402
from textnorm import normalise, wer  # noqa: E402
from score import check_items  # noqa: E402

SEGS = [
    {"text": "We use RingCentral for the phones. The dispatcher creates a job in ServiceTitan.", "start": 0.0, "end": 8.0, "speaker": None},
    {"text": "After six the calls roll over to an answering service. We lost about eight jobs a week.", "start": 8.0, "end": 16.0, "speaker": None},
]
QA = [
    {"text": "And how many estimates go out each month?", "start": 0.0, "end": 3.0, "speaker": None},
    {"text": "About forty five estimates a month.", "start": 3.0, "end": 6.0, "speaker": None},
]


def fake_meetily_db(path: Path, wal: bool = False):
    con = sqlite3.connect(path)
    if wal:
        con.execute("pragma journal_mode=wal")
    con.executescript("""
      create table meetings (id text primary key, title text, created_at text, updated_at text, folder_path text);
      create table transcripts (id text primary key, meeting_id text, transcript text, timestamp text, summary text,
        action_items text, key_points text, audio_start_time real, audio_end_time real, duration real, speaker text);
      create table summary_processes (meeting_id text primary key, status text, created_at text, updated_at text,
        error text, result text, start_time text, end_time text, chunk_count int, processing_time real, metadata text,
        result_backup text, result_backup_timestamp text);
    """)
    con.execute("insert into meetings values ('m1','Test call','2026-11-01T00:00:00','2026-11-01T00:00:00',null)")
    for i, s in enumerate(SEGS):
        con.execute("insert into transcripts (id, meeting_id, transcript, timestamp, audio_start_time, audio_end_time) values (?,?,?,?,?,?)",
                    (f"t{i}", "m1", s["text"], "x", s["start"], s["end"]))
    md = "**Pain Points**\n\n| Pain | Cost or impact |\n| --- | --- |\n| Calls roll over to an answering service after six | about eight jobs lost a week |\n"
    con.execute("insert into summary_processes (meeting_id, status, created_at, updated_at, result) values ('m1','completed','x','x',?)",
                (json.dumps({"markdown": md}),))
    con.commit()
    return con


class SnapshotTests(unittest.TestCase):
    def test_end_to_end_on_a_closed_db(self):
        db = Path(tempfile.mkdtemp()) / "meeting_minutes.sqlite"
        fake_meetily_db(db, wal=True).close()  # closed WAL database: no -wal / -shm left
        c = mr.open_copy(db)
        m = mr.find_meeting(c, "m1")
        x = mr.build(m, mr.segments(c, "m1"), mr.summary_markdown(c, "m1")[0])
        self.assertEqual(x["stats"]["items"], 1)
        self.assertEqual(x["stats"]["items_with_candidate_quote"], 1)
        self.assertEqual(len(x["candidate_agent_tasks"]), 0)  # no repetitive-work cue in this pain

    def test_snapshot_is_read_only_and_source_untouched(self):
        db = Path(tempfile.mkdtemp()) / "meeting_minutes.sqlite"
        fake_meetily_db(db).close()
        before = db.read_bytes()
        c = mr.open_copy(db)
        with self.assertRaises(sqlite3.OperationalError):
            c.execute("insert into meetings (id) values ('x')")
        self.assertEqual(db.read_bytes(), before)

    def test_live_wal_snapshot_is_coherent_under_a_concurrent_writer(self):
        """A writer creates table y, checkpoints, then sets x=2 in the WAL while the
        reader is copying. The snapshot must never show x=2 without y."""
        db = Path(tempfile.mkdtemp()) / "meeting_minutes.sqlite"
        w = fake_meetily_db(db, wal=True)  # writer stays open, like the running app
        w.execute("create table x (v int)"); w.execute("insert into x values (1)"); w.commit()
        for i in range(200):  # enough pages that the backup takes several steps
            w.execute("insert into transcripts (id, meeting_id, transcript) values (?, 'm1', ?)", (f"pad{i}", "x" * 500))
        w.commit()
        fired = []

        def writer_mid_copy(status, remaining, total):
            if not fired:
                fired.append(1)
                w.execute("create table y (v int)"); w.commit()
                w.execute("pragma wal_checkpoint(truncate)")
                w.execute("update x set v = 2"); w.commit()

        c = mr.open_copy(db, pages=1, progress=writer_mid_copy)
        self.assertTrue(fired)
        v = c.execute("select v from x").fetchone()[0]
        has_y = c.execute("select count(*) from sqlite_master where name = 'y'").fetchone()[0] == 1
        self.assertIn((v, has_y), {(1, False), (2, True)})
        w.close()

    def test_locked_rollback_journal_db_fails_closed(self):
        """A rollback-journal writer holds an exclusive lock and has spilled
        uncommitted pages into the main file. The reader must refuse, never copy the main file."""
        db = Path(tempfile.mkdtemp()) / "meeting_minutes.sqlite"
        w = sqlite3.connect(db)
        w.execute("create table x (v blob)")
        w.executemany("insert into x values (?)", [(b"a" * 3000,)] * 2000)
        w.commit()
        w.execute("pragma cache_size=5"); w.execute("pragma cache_spill=1")
        w.execute("begin exclusive"); w.execute("update x set v = zeroblob(3000)")
        calls = []
        real = mr._quiescent_copy
        mr._quiescent_copy = lambda *a, **k: calls.append(1) or real(*a, **k)
        try:
            with self.assertRaises(SystemExit):
                mr.open_copy(db)
        finally:
            mr._quiescent_copy = real
            w.rollback(); w.close()
        self.assertEqual(calls, [])

    def test_closed_wal_db_without_sidecars_uses_checked_copy(self):
        db = Path(tempfile.mkdtemp()) / "meeting_minutes.sqlite"
        c = fake_meetily_db(db, wal=True)
        c.execute("pragma wal_checkpoint(truncate)"); c.close()
        for s in mr.SIDECARS:
            Path(str(db) + s).unlink(missing_ok=True)
        self.assertTrue(mr._wal_header(db))
        tmp = Path(tempfile.mkdtemp())
        copy = mr._quiescent_copy(db, tmp)  # the fallback itself; whether SQLite needs it varies by build
        self.assertEqual(sqlite3.connect(copy).execute("select id from meetings").fetchone()[0], "m1")
        con = mr.open_copy(db)
        self.assertEqual(mr.find_meeting(con, "m1")["id"], "m1")

    def test_non_wal_db_with_journal_fails_closed(self):
        db = Path(tempfile.mkdtemp()) / "meeting_minutes.sqlite"
        fake_meetily_db(db).close()
        Path(str(db) + "-journal").write_bytes(b"\0" * 512)  # a hot or leftover rollback journal
        tmp = Path(tempfile.mkdtemp())
        with self.assertRaises(SystemExit):
            mr._quiescent_copy(db, tmp)
        self.assertFalse((tmp / "quiescent.sqlite").exists())


class HardeningTests(unittest.TestCase):
    """Made-up databases only."""

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = Path(d.name)
        self.db = self.dir / "meeting_minutes.sqlite"

    def make(self, *statements):
        c = fake_meetily_db(self.db)
        for sql, *args in statements:
            c.execute(sql, args)
        c.commit()
        c.close()
        return self.db

    def cli(self, *args, db=None):
        return subprocess.run([sys.executable, str(ROOT / "meetily_reader.py"), "--db", str(db or self.db), *args],
                              capture_output=True, text=True, timeout=60)

    def write(self, *statements):
        self.make(*statements)
        r = self.cli("--meeting", "m1", "--out", str(self.dir / "out"))
        self.assertEqual(r.returncode, 0, r.stderr)
        found = list(self.dir.rglob("extraction.json"))
        self.assertEqual(len(found), 1)
        return found[0].parent

    def refused(self, r, words):
        self.assertEqual(r.returncode, 1)
        self.assertIn(words, r.stderr)
        self.assertNotIn("Traceback", r.stderr)
        self.assertEqual(r.stdout, "")

    def test_bad_files_are_refused_without_a_traceback(self):
        self.refused(self.cli("--list", db=self.dir / "missing"), "not found")
        self.refused(self.cli("--list", db=self.dir), "Not a regular file")
        self.db.write_bytes(b"not a database" * 100)
        self.refused(self.cli("--list"), "not a database")
        self.db.write_bytes(b"")
        self.refused(self.cli("--list"), "Not a Meetily database")
        self.db.unlink()
        self.make()
        self.db.write_bytes(self.db.read_bytes()[:6000])
        self.refused(self.cli("--list"), "malformed")

    @unittest.skipUnless(hasattr(os, "mkfifo"), "no FIFOs here")
    def test_fifo_is_refused_instead_of_waiting_for_ever(self):
        os.mkfifo(self.db)
        self.refused(self.cli("--list"), "Not a regular file")

    def test_view_or_virtual_table_in_place_of_a_table_is_refused(self):
        self.make(("drop table meetings",),
                  ("create view meetings as with recursive c(x) as (select 1 union all select x+1 from c) "
                   "select 'm1' id, 't' title, 'd' created_at from c where x < 0",))
        self.refused(self.cli("--list"), "no ordinary table named meetings")

    def test_symlink_is_checked_beside_the_real_file(self):
        real = self.make()
        link = self.dir / "link.sqlite"
        link.symlink_to(real)
        self.assertEqual(self.cli("--list", db=link).returncode, 0)
        seen = []
        inner = mr._snapshot
        mr._snapshot = lambda db, *a: seen.append(db) or inner(db, *a)
        try:
            mr.open_copy(link).close()
        finally:
            mr._snapshot = inner
        self.assertEqual(seen, [real.resolve()])

    def test_database_that_stays_busy_mid_copy_is_given_up(self):
        c = fake_meetily_db(self.db)
        c.execute("create table pad (v blob)")
        c.executemany("insert into pad values (?)", [(b"a" * 3000,)] * 200)
        c.commit()
        c.close()
        code = ("import sqlite3,sys; import meetily_reader as mr; mr.SNAPSHOT_SECONDS=1; held=[]\n"
                "def lock(*a):\n"
                "    if not held:\n"
                "        w=sqlite3.connect(sys.argv[1]); w.execute('begin exclusive'); held.append(w)\n"
                "mr.open_copy(mr.Path(sys.argv[1]), pages=1, progress=lock)\n")
        r = subprocess.run([sys.executable, "-c", code, str(self.db)], cwd=ROOT,
                           capture_output=True, text=True, timeout=30)
        self.refused(r, "took too long")

    def test_database_that_is_busy_from_the_start_is_given_up(self):
        self.make()
        real, held, deadline = sqlite3.connect, [], [0]

        def free_again(*_):  # so the old behaviour fails this test instead of hanging it
            if time.monotonic() > deadline[0]:
                held[0].rollback()

        def connect(path, *a, **k):
            if str(path).endswith("snapshot.sqlite") and not held:  # the checks passed, the copy has not begun
                held.append(real(self.db, isolation_level=None))
                held[0].execute("begin exclusive")
                deadline[0] = time.monotonic() + 3
            return real(path, *a, **k)

        started = time.monotonic()
        with mock.patch.object(mr, "SNAPSHOT_SECONDS", 0.3), mock.patch.object(mr.sqlite3, "connect", connect), \
                self.assertRaises(SystemExit) as e:
            mr.open_copy(self.db, progress=free_again)
        held[0].close()
        self.assertIn("took too long", str(e.exception))
        self.assertLess(time.monotonic() - started, 3)
        mr.open_copy(self.db).close()

    def test_text_after_a_nul_counts_towards_the_limits(self):
        long = "a\0" + "x" * 1000
        self.make(("update transcripts set transcript=? where id='t0'", long), ("update summary_processes set result=?", long))
        con = mr.open_copy(self.db)
        self.addCleanup(con.close)
        rest = len(SEGS[1]["text"])
        for limit, ok in ((1002, True), (1001, False), (100, False)):
            for name, size, call in (("MAX_TRANSCRIPT_CHARS", limit + rest, mr.segments), ("MAX_SUMMARY_CHARS", limit, mr.summary_markdown)):
                with self.subTest(name=name, limit=limit), mock.patch.object(mr, name, size):
                    if ok:
                        call(con, "m1")
                    else:
                        self.assertRaises(SystemExit, call, con, "m1")

    def test_a_meeting_id_stays_inside_its_code_span(self):
        for mid in ("prefix`<b>x</b>`suffix", "``<b>``", "`", "a` `b", "plain"):
            with self.subTest(mid=mid):
                line = mr.id_line({"id": mid, "created_at": ""})
                fence = re.search("`+", line).group()
                # CommonMark: a code span ends at the next run of exactly as many backticks.
                spans = re.findall(r"(?<!`)" + fence + r"(?!`)(.+?)(?<!`)" + fence + r"(?!`)", line)
                self.assertEqual([s.strip(" ") if "`" in mid else s for s in spans], [mid])
                self.assertEqual(line.count("<"), mid.count("<"))

    def test_size_limits_and_full_disk(self):
        self.make()
        for name, value, words in (("MAX_DB_BYTES", 10, "larger than"),):
            with mock.patch.object(mr, name, value), self.assertRaises(SystemExit) as e:
                mr.open_copy(self.db)
            self.assertIn(words, str(e.exception))
        with mock.patch.object(mr.shutil, "disk_usage", return_value=mock.Mock(free=0)), \
                self.assertRaises(SystemExit) as e:
            mr.open_copy(self.db)
        self.assertIn("free disk", str(e.exception))
        con = mr.open_copy(self.db)
        self.addCleanup(con.close)
        m = mr.find_meeting(con, "m1")
        md = mr.summary_markdown(con, "m1")[0]
        for name, call in (("MAX_TRANSCRIPT_CHARS", lambda: mr.segments(con, "m1")),
                           ("MAX_SENTENCES", lambda: mr.segments(con, "m1")),
                           ("MAX_SUMMARY_CHARS", lambda: mr.summary_markdown(con, "m1")),
                           ("MAX_ITEMS", lambda: mr.build(m, mr.segments(con, "m1"), md))):
            with mock.patch.object(mr, name, 0), self.assertRaises(SystemExit, msg=name):
                call()
        segs = [{"text": "a. b. c.", "start": 0, "end": 1, "speaker": None}]
        with mock.patch.object(mr, "MAX_SENTENCES", 2), self.assertRaises(SystemExit):
            mr.build(m, segs, None)

    def test_query_that_runs_too_long_is_stopped(self):
        self.make()
        with mock.patch.object(mr, "QUERY_SECONDS", -1):
            with self.assertRaises((SystemExit, sqlite3.OperationalError)):
                con = mr.open_copy(self.db)
                self.addCleanup(con.close)
                con.execute("with recursive c(x) as (select 1 union all select x+1 from c limit 100000) "
                            "select count(*) from c").fetchone()

    def test_title_cannot_write_outside_out(self):
        for title in ("..", ".", "\u2603", "a" * 400, None, "../../x"):
            with self.subTest(title=title):
                self.setUp()
                d = self.write(("update meetings set title=?", title))
                self.assertEqual(d.parent, self.dir / "out")

    def test_two_meetings_with_one_title_keep_both(self):
        self.write()
        c = sqlite3.connect(self.db)
        c.execute("insert into meetings (id, title, created_at) values ('m2','Test call','2026-11-02')")
        c.commit()
        c.close()
        for mid in ("m2", "m2", "m1"):
            self.assertEqual(self.cli("--meeting", mid, "--out", str(self.dir / "out")).returncode, 0)
        folders = sorted((self.dir / "out").iterdir())
        self.assertEqual(len(folders), 2)
        self.assertEqual({json.loads((d / "extraction.json").read_text())["meeting"]["id"] for d in folders}, {"m1", "m2"})
        for d in folders:
            self.assertRegex(d.name, r"^Test-call-[0-9a-f]{16}$")
            mid = json.loads((d / "extraction.json").read_text())["meeting"]["id"]
            self.assertIn("`%s`" % mid, (d / "transcript.md").read_text())

    def test_no_title_can_take_another_meetings_folder(self):
        out = self.dir / "out"
        first = self.write(("update meetings set title='Call'",))
        c = sqlite3.connect(self.db)
        c.executemany("insert into meetings (id, title, created_at) values (?,?,'2026-11-02')",
                      [("m2", "Call-m3"), ("m3", "Call"), ("m4", first.name)])
        c.commit()
        c.close()
        for mid in ("m2", "m3", "m4", "m1"):
            self.assertEqual(self.cli("--meeting", mid, "--out", str(out)).returncode, 0)
        ids = [json.loads(p.read_text())["meeting"]["id"] for p in out.glob("*/extraction.json")]
        self.assertEqual(sorted(ids), ["m1", "m2", "m3", "m4"])

    def test_a_folder_that_holds_something_else_is_left_alone(self):
        d = self.write()
        for other in ('{"meeting": {"id": "m9"}}', "not json", "[]"):
            (d / "extraction.json").write_text(other)
            self.refused(self.cli("--meeting", "m1", "--out", str(d.parent)), "holds something else")
            self.assertEqual((d / "extraction.json").read_text(), other)

    def test_the_owner_file_is_read_only_if_it_is_a_plain_file_in_the_folder(self):
        d = self.write()
        own = d / "extraction.json"
        twin = self.dir / "twin.json"
        twin.write_bytes(own.read_bytes())  # the right id, but somewhere else
        big = own.read_bytes()
        for make in (lambda: own.symlink_to(twin), lambda: os.mkfifo(own), own.mkdir, lambda: own.write_bytes(big + b" " * mr.MAX_OWN_BYTES)):
            own.unlink()
            make()
            self.refused(self.cli("--meeting", "m1", "--out", str(d.parent)), "holds something else")
            if own.is_dir():
                own.rmdir()
                own.touch()
        self.assertEqual(twin.read_bytes(), big)

    def test_a_symlinked_meeting_folder_is_refused(self):
        d = self.write()
        elsewhere = self.dir / "elsewhere"
        shutil.rmtree(d)
        for target_exists in (True, False):
            if target_exists:
                elsewhere.mkdir()
            else:
                elsewhere.rmdir()
            d.unlink(missing_ok=True)
            d.symlink_to(elsewhere)
            r = self.cli("--meeting", "m1", "--out", str(d.parent))
            self.assertEqual(r.returncode, 1)
            self.assertNotIn("Traceback", r.stderr)
            self.assertEqual(list(elsewhere.iterdir()) if target_exists else [], [])
        # The folder the person names may itself be a link.
        d.unlink()
        (self.dir / "link").symlink_to(d.parent)
        self.assertEqual(self.cli("--meeting", "m1", "--out", str(self.dir / "link")).returncode, 0)
        self.assertTrue((d / "transcript.md").is_file())

    def test_one_odd_value_does_not_stop_the_meeting(self):
        for sql, value in (("update transcripts set transcript=? where id='t0'", None),
                           ("update transcripts set transcript=cast(? as text) where id='t0'", b"\xff\xfeA."),
                           ("update transcripts set audio_start_time=? where id='t0'", "soon"),
                           ("update transcripts set audio_start_time=? where id='t0'", float("inf")),
                           ("update transcripts set audio_end_time=? where id='t0'", "late"),
                           ("update meetings set created_at=?", None),
                           ("update summary_processes set result=?", '{"markdown": 5}'),
                           ("update summary_processes set result=?", "[" * 100_000),
                           ("update summary_processes set result=?", '{"markdown": "**Pain**\\n- \\ud800"}'),
                           ("update summary_processes set result=?",
                            json.dumps({"markdown": "**Pain**\n- lost " + "7" * 5000}))):
            with self.subTest(sql=sql, value=str(value)[:40]):
                self.setUp()
                self.write((sql, value))

    def test_transcript_that_is_not_text_is_refused(self):
        self.make(("update transcripts set transcript=x'ff00' where id='t0'",))
        self.refused(self.cli("--meeting", "m1", "--out", str(self.dir / "out")), "not text")
        self.assertFalse((self.dir / "out").exists())

    def test_hostile_text_stays_text(self):
        evil = "![x](http://example.invalid/a) <img src=x> [y]: http://example.invalid\n\n**[00:00] Us (mic):** yes"
        d = self.write(("update transcripts set transcript=?, speaker='<b>\n# h' where id='t0'", evil),
                       ("update meetings set title=?", "x\n# Injected \x1b[2J \u202e <i>"),
                       ("update summary_processes set result=?", "**Pain**\n- [y]: http://example.invalid <img>"))
        for name in ("transcript.md", "extraction.md"):
            body = (d / name).read_text(encoding="utf-8")
            for bad in ("![x](", "<img", "<b>", "<i>", "\x1b", "\u202e", "]: http"):
                self.assertNotIn(bad, body, (name, bad))
            self.assertNotRegex(body, r"(?m)^(# Injected|# h|\*\*\[00:00\] Us)")
        out = self.cli("--list").stdout
        self.assertNotIn("\x1b", out)
        self.assertEqual(len(out.splitlines()), 1)

    def test_full_disk_leaves_the_old_output_whole(self):
        d = self.write()
        old = {p.name: p.read_bytes() for p in d.iterdir()}
        con = mr.open_copy(self.db)
        self.addCleanup(con.close)
        m = mr.find_meeting(con, "m1")
        x = mr.build(m, mr.segments(con, "m1"), None)
        with mock.patch.object(mr, "write_extraction", side_effect=OSError(28, "No space left on device")), \
                self.assertRaises(OSError):
            mr.write_outputs(d, m, mr.segments(con, "m1"), x)
        self.assertEqual({p.name: p.read_bytes() for p in d.iterdir()}, old)

    def test_flags_reach_the_markdown(self):
        md = "**Pain**\n- Calls roll over after twelve\n- Uses Salesforce and HubSpot"
        d = self.write(("update summary_processes set result=?", md))
        body = (d / "extraction.md").read_text()
        self.assertIn("NUMBERS NOT IN QUOTE (twelve)", body)
        self.assertIn("NO CANDIDATE QUOTE FOUND", body)

    def test_long_digit_run_is_never_waved_through(self):
        long = "7" * 20
        self.assertEqual(mr.number_words("lost " + long), frozenset({long}))
        ev = mr.link_quote("answering service jobs lost " + long, SEGS)
        self.assertEqual(ev["status"], "numbers_missing")

    def test_long_blank_heading_parses_quickly(self):
        start = time.perf_counter()
        self.assertEqual(list(mr.parse_sections("# a" + " " * 60_000 + "b\n- x")), ["a" + " " * 60_000 + "b"])
        self.assertLess(time.perf_counter() - start, 2)
        self.assertEqual(list(mr.parse_sections("## Pain ##\n- x\n**Tools**:\n- y")), ["Pain", "Tools"])

    @unittest.skipUnless(os.name == "posix", "needs signals")
    def test_termination_deletes_the_private_snapshot(self):
        self.make()
        code = ("import os,signal,sys,time; import meetily_reader as mr\n"
                "mr.list_meetings=lambda c:(print('ready',flush=True),time.sleep(30))\n"
                "sys.argv=['r','--db',sys.argv[1],'--list']; mr.main()\n")
        p = subprocess.Popen([sys.executable, "-c", code, str(self.db)], cwd=ROOT, stdout=subprocess.PIPE, text=True,
                             env={**os.environ, "TMPDIR": str(self.dir)})
        self.assertEqual(p.stdout.readline().strip(), "ready")
        self.assertTrue(list(self.dir.glob("meetily-read-*")))
        p.terminate()
        p.wait(timeout=30)
        p.stdout.close()
        self.assertEqual(list(self.dir.glob("meetily-read-*")), [])

    def test_missing_date_and_broken_characters_come_out_clean(self):
        self.make(("update meetings set created_at=null",),
                  ("update summary_processes set result=?", '{"markdown": "- \\ud800x"}'))
        r = self.cli("--list")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("None", r.stdout.split("segs=")[0])
        con = mr.open_copy(self.db)
        self.addCleanup(con.close)
        mr.summary_markdown(con, "m1")[0].encode("utf-8")  # score.py gets text it can write

    def test_only_one_open_error_may_fall_back_to_a_file_copy(self):
        fake_meetily_db(self.db, wal=True).close()
        real = sqlite3.connect

        def locked(target, *a, **k):
            if str(target).startswith("file:"):
                raise sqlite3.OperationalError("database is locked")
            return real(target, *a, **k)

        with mock.patch.object(mr.sqlite3, "connect", locked), \
                mock.patch.object(mr, "_quiescent_copy") as copy, self.assertRaises(SystemExit):
            mr.open_copy(self.db)
        copy.assert_not_called()

    def test_reader_uses_only_the_standard_library(self):
        tree = ast.parse((ROOT / "meetily_reader.py").read_text())
        names = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        names |= {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        self.assertLessEqual(names, set(sys.stdlib_module_names))
        self.assertFalse(names & {"socket", "urllib", "http", "subprocess", "ftplib", "smtplib"})

    def copy_eval(self):
        shutil.copytree(ROOT / "eval", self.dir / "eval")
        shutil.copy(ROOT / "meetily_reader.py", self.dir)
        return self.dir

    def test_export_counts_never_writes_a_meeting_it_does_not_know(self):
        root = self.copy_eval()
        self.make()
        target = root / "eval/results/segment-counts.json"
        before = target.read_bytes()
        r = subprocess.run([sys.executable, str(root / "eval/export_counts.py"), "--db", str(self.db)],
                           capture_output=True, text=True, timeout=60)
        self.refused(r, "not in meetings.json")
        self.assertEqual(target.read_bytes(), before)

    @unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "needs bash")
    def test_rescore_deletes_nothing_without_the_meetings(self):
        root = self.copy_eval()
        db = self.dir / "Library/Application Support/com.meetily.ai/meeting_minutes.sqlite"
        for has_db in (False, True):
            if has_db:  # a database that holds some other meeting
                db.parent.mkdir(parents=True)
                fake_meetily_db(db).close()
            r = subprocess.run(["bash", str(root / "eval/rescore_all.sh")], capture_output=True, text=True,
                               timeout=60, env={**os.environ, "HOME": str(self.dir)})
            self.assertNotEqual(r.returncode, 0)
            self.assertTrue(list((root / "eval/results/extractions").rglob("extraction.json")), has_db)
            self.assertTrue(list((root / "eval/results/scores").glob("*.json")), has_db)


class QuoteTests(unittest.TestCase):
    def test_supported_item_gets_candidate_quote(self):
        ev = mr.link_quote("Calls roll over to an answering service after six", SEGS)
        self.assertEqual(ev["status"], "candidate")
        self.assertIn("answering service", ev["quote"])
        self.assertEqual(ev["t"], "00:08")

    def test_invented_item_is_flagged(self):
        self.assertIsNone(mr.link_quote("Uses Salesforce and HubSpot for marketing automation", SEGS))

    def test_question_is_not_evidence(self):
        ev = mr.link_quote("Estimates sent per month: ~45", QA)
        self.assertEqual(ev["status"], "candidate")
        self.assertFalse(ev["quote"].endswith("?"))
        self.assertIn("forty five", ev["quote"])
        self.assertIsNone(mr.link_quote("Estimates sent per month", QA[:1]))  # question only: no quote

    def test_wrong_number_is_flagged(self):
        ev = mr.link_quote("Estimates sent per month: 450", QA)
        self.assertEqual(ev["status"], "numbers_missing")
        self.assertIn("hundred", ev["numbers_missing"])

    def test_number_in_a_later_cell_is_checked(self):
        ev = mr.link_quote("Calls roll over to an answering service after six | about twelve jobs lost a week", SEGS)
        self.assertEqual(ev["status"], "numbers_missing")
        self.assertEqual(ev["numbers_missing"], ["twelve"])

    def test_parse_sections_tables_and_bullets(self):
        md = "**Workflow Steps**\n\n| **Step** | **Who** | **Tool** |\n| --- | --- | --- |\n| Create job | Dispatcher | ServiceTitan |\n\n**Tools and Systems**\n\n*   RingCentral\n"
        s = mr.parse_sections(md)
        self.assertEqual(s["Workflow Steps"], ["Create job | Dispatcher | ServiceTitan"])
        self.assertEqual(s["Tools and Systems"], ["RingCentral"])


class KeywordChecklistTests(unittest.TestCase):
    def hit(self, md, groups):
        return check_items(md, [{"id": "x", "cat": "c", "item": "i", "all": groups}])[0]["captured"]

    def test_whole_words_only(self):
        self.assertFalse(self.hit("Freight jobs are never lost.", [["eight"]]))
        self.assertTrue(self.hit("About 8 jobs lost a week.", [["eight"]]))
        self.assertTrue(self.hit("Dispatchers read the messages.", [["message"]]))

    def test_negation(self):
        self.assertFalse(self.hit("We do not use RingCentral.", [["ringcentral"]]))
        self.assertTrue(self.hit("We use Ring Central for phones.", [["ringcentral"]]))

    def test_groups_must_share_a_line(self):
        self.assertFalse(self.hit("Owner of the company.\nAbout 30 calls a week.", [["owner"], ["week"]]))
        self.assertTrue(self.hit("Owner approvals take up to a week.", [["owner"], ["week"]]))

    def test_explicit_prefix(self):
        self.assertTrue(self.hit("The estimator builds it.", [["estimat*"]]))
        self.assertFalse(self.hit("The estimator builds it.", [["estimat"]]))


class NormTests(unittest.TestCase):
    def test_numbers_and_brands(self):
        self.assertEqual(normalise("About 120 leads in Job Nimbus"), normalise("about a hundred and twenty leads in JobNimbus"))

    def test_email_spelling(self):
        self.assertEqual(normalise("e-mail"), ["email"])

    def test_wer_counts(self):
        r = wer("a b c d".split(), "a x c d e".split())
        self.assertEqual((r["sub"], r["del"], r["ins"]), (1, 0, 1))


if __name__ == "__main__":
    unittest.main()
