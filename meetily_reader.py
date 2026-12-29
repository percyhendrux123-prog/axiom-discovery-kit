#!/usr/bin/env python3
"""meetily_reader.py: pull a finished Meetily Community meeting into Axiom's discovery format.

Reads Meetily's local SQLite database through one coherent read-only snapshot (SQLite backup API,
never a file-by-file copy of the database and its WAL) and writes, per meeting:
  transcript.md   time-stamped transcript with the source of each line (mic = us, system = them)
  extraction.md   process map, volumes, tools, pain list, next steps and candidate agent tasks,
                  each item paired with a CANDIDATE quote: the closest transcript sentence(s) by
                  word overlap that is not a bare question and that contains every number the item
                  states. A candidate quote is a lexical match, not proof. Check every item.
  extraction.json same content, machine readable

Python 3.10+, standard library only.

  python3 meetily_reader.py --list
  python3 meetily_reader.py --meeting "<id or part of the title>" --out ./out
"""
import argparse, atexit, functools, hashlib, json, math, os, re, shutil, signal, sqlite3, stat, sys, tempfile, time
from pathlib import Path

DEFAULT_DB = Path.home() / "Library/Application Support/com.meetily.ai/meeting_minutes.sqlite"
STOP = set("""a an the and or but if of to in on at for with by from is are was were be been it its
this that these those we you they he she i our your their my me us them do does did so as not no
just about into then than there here what when who how all any each can will would could should
have has had get gets got one up out over per like really very""".split())
# Repetitive, rules-following work an operational agent could own (matched on word starts).
TASK_CUES = re.compile(r"\b(call(s|ing)? back|callback|follow(s|ing)?[ -]?up|schedul|remind|enter(s|ed|ing)?\b|"
                       r"status|update|messag|email|text(s|ed|ing)?\b|book(s|ed|ing)?\b|intake|triag|approv|"
                       r"clos(e|ed|es|ing)\b|assign|respon|confirm|log(s|ged|ging)?\b|track)", re.I)
SPEAKER = {"mic": "Us (mic)", "system": "Them (system)"}
CANDIDATE_NOTE = ("A candidate quote is the closest transcript sentence(s) by word overlap that is not a bare "
                  "question and contains every number the item states. It is not proof: check every item "
                  "against its quote, and check every next-step owner (Meetily records no speaker).")


# ---------- database ----------

SIDECARS = ("-wal", "-shm", "-journal")
FAIL_CLOSED = ("Quit Meetily, or wait a moment, and try again. Nothing was read.")
# Limits far above a real meeting. Anything past them stops the run instead of filling the disk or running for hours.
MAX_DB_BYTES = 2 * 1024 ** 3
MAX_TRANSCRIPT_CHARS = 500_000
MAX_SENTENCES = 10_000
MAX_SUMMARY_CHARS = 200_000
MAX_ITEMS = 300
MAX_OWN_BYTES = 64 * 1024 ** 2  # of an extraction.json this script wrote
SQLITE_DONE = 101
SNAPSHOT_SECONDS = 60
COPY_PAGES = 25_000  # per step, about 100 MB; the time limit is checked between steps
QUERY_SECONDS = 60
TABLES = ("meetings", "transcripts", "summary_processes")
UNSEEN = re.compile(r"[\x00-\x20\x7f-\x9f\u200b-\u200f\u2028-\u202e\u2066-\u2069\ud800-\udfff]+")


def oneline(value) -> str:
    """Database text as one line of plain characters: no line breaks, terminal codes or bidi overrides."""
    return UNSEEN.sub(" ", str(value)).strip()


def md_safe(text) -> str:
    """Stop database text from becoming HTML, an image or a link when the Markdown is previewed."""
    return str(text).replace("<", "&lt;").replace("![", "!\\[").replace("](", "]\\(").replace("]:", "]\\:")


def md_code(text) -> str:
    """Text as a Markdown code span, fenced by one more backtick than the longest run inside it."""
    fence = "`" * (max(map(len, re.findall("`+", text)), default=0) + 1)
    pad = " " if "`" in text else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def _wal_header(path: Path) -> bool:
    """True if the SQLite header says WAL mode (file format write/read versions both 2)."""
    with open(path, "rb") as f:
        h = f.read(20)
    return len(h) == 20 and h[:16] == b"SQLite format 3\x00" and h[18] == 2 and h[19] == 2


def _no_sidecars(db: Path) -> bool:
    return not any(Path(str(db) + s).exists() for s in SIDECARS)


def _quiescent_copy(db: Path, tmp: Path, tries: int = 3) -> Path:
    """Copy a closed WAL-mode database. This is the one case where SQLite's read-only open fails
    with nothing wrong: a WAL database with no -shm cannot be opened read-only.

    The boundary is narrow on purpose. A WAL-mode database never holds uncommitted data in its main
    file: writers append to -wal, and only a checkpoint (which needs -wal) changes the main file.
    So the header must say WAL, no -wal / -shm / -journal may exist before or after the copy, size
    and mtime must not move, and the copy's header must still say WAL. Anything else fails closed."""
    for _ in range(tries):
        if not (_no_sidecars(db) and _wal_header(db)):
            break
        before = os.stat(db)
        dst = tmp / "quiescent.sqlite"
        shutil.copy2(db, dst)
        after = os.stat(db)
        if (before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns) \
                and _no_sidecars(db) and _wal_header(dst):
            return dst
    sys.exit("Could not take a coherent snapshot of Meetily's database (in use or changed while "
             "being read). " + FAIL_CLOSED)


def open_copy(db: Path, pages: int = COPY_PAGES, progress=None) -> sqlite3.Connection:
    """Return a read-only connection to one coherent snapshot of the Meetily database.

    While Meetily runs, the source is opened in SQLite's read-only mode and copied with the backup
    API. Backup reads pages under SQLite's own locking and restarts if another connection commits
    mid-copy, so the snapshot is always a state that really existed. When Meetily is closed, a
    WAL-mode file with no -shm cannot be opened read-only, so the single main file is copied under the
    narrow checks in _quiescent_copy. Every other open error (locked, rollback journal present, not a
    WAL file) fails closed. The original database is never opened for writing.
    `pages` / `progress` pass through to Connection.backup (the tests use them to interleave a writer).
    A symlink is followed once, so the sidecar checks look beside the real file."""
    try:
        db = db.resolve(strict=True)
    except (OSError, RuntimeError):
        sys.exit(f"Meetily database not found: {db}")
    if not db.is_file():
        sys.exit(f"Not a regular file: {db}. Nothing was read.")
    try:
        return _snapshot(db, pages, progress)
    except (sqlite3.Error, OSError) as e:
        sys.exit(f"Could not read Meetily's database safely ({e}). " + FAIL_CLOSED)


def _snapshot(db: Path, pages: int, progress) -> sqlite3.Connection:
    size = sum(p.stat().st_size for p in (db, Path(str(db) + "-wal")) if p.exists())
    if size > MAX_DB_BYTES:
        sys.exit(f"Meetily's database is larger than {MAX_DB_BYTES} bytes. Nothing was read.")
    if shutil.disk_usage(tempfile.gettempdir()).free < 2 * size:
        sys.exit("Not enough free disk space for a private snapshot. Nothing was read.")
    tmp = Path(tempfile.mkdtemp(prefix="meetily-read-"))
    atexit.register(shutil.rmtree, tmp, True)
    deadline = time.monotonic() + SNAPSHOT_SECONDS

    def step(status, remaining, total):
        # sqlite3 retries a busy source for ever; this is the only way out.
        if progress:
            progress(status, remaining, total)
        # `remaining` is 0 while the source is still locked, so only the status says it is done.
        if status != SQLITE_DONE and time.monotonic() > deadline:
            raise TimeoutError("the snapshot took too long; the database stayed busy")

    try:
        src = sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True, timeout=min(5, SNAPSHOT_SECONDS))
        src.execute("select count(*) from sqlite_master").fetchone()
    except sqlite3.OperationalError as e:
        # Fail closed. Only "unable to open" on a closed WAL database with no sidecar files may fall
        # back to a file copy. A locked database, a rollback journal or any other error stops here.
        if "unable to open database file" not in str(e) or not (_no_sidecars(db) and _wal_header(db)):
            sys.exit(f"Could not read Meetily's database safely ({e}). " + FAIL_CLOSED)
        src = sqlite3.connect(_quiescent_copy(db, tmp))  # a private temp copy; the source is untouched
    snap = tmp / "snapshot.sqlite"
    out = sqlite3.connect(snap)
    try:
        src.backup(out, pages=pages, progress=step)
        out.execute("pragma journal_mode=delete")  # the snapshot then opens read-only with no sidecar files
    finally:
        src.close()
        out.close()
    con = sqlite3.connect(f"{snap.as_uri()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    con.text_factory = lambda b: b.decode("utf-8", "replace")  # one bad byte must not hide every meeting
    con.execute("pragma trusted_schema=off")
    stop = time.monotonic() + QUERY_SECONDS
    con.set_progress_handler(lambda: time.monotonic() > stop, 10_000)
    for name in TABLES:
        row = con.execute("select type, sql from sqlite_master where name = ?", (name,)).fetchone()
        # A view or virtual table under one of these names could run anything, for ever.
        if not row or row["type"] != "table" or row["sql"].upper().startswith("CREATE VIRTUAL"):
            sys.exit(f"Not a Meetily database: no ordinary table named {name}. Nothing was read.")
    return con


def list_meetings(con):
    q = """select m.id, substr(m.title, 1, 300) as title, substr(m.created_at, 1, 40) as created_at,
                  (select count(*) from transcripts t where t.meeting_id = m.id) as segs,
                  (select status from summary_processes s where s.meeting_id = m.id) as summary
           from meetings m where typeof(m.id) = 'text' order by m.created_at"""
    return [{**dict(r), "title": oneline(r["title"] or "") or "Untitled",
             "created_at": oneline(r["created_at"] or ""), "summary": oneline(r["summary"] or "none")}
            for r in con.execute(q)]


def find_meeting(con, key):
    rows = list_meetings(con)
    exact = [r for r in rows if r["id"] == key]
    if exact:
        return exact[0]
    hits = [r for r in rows if key.lower() in (r["title"] or "").lower()]
    if len(hits) != 1:
        sys.exit(f"'{key}' matched {len(hits)} meetings; use --list and pass the id")
    return hits[0]


def seconds(value):
    ok = isinstance(value, (int, float)) and math.isfinite(value) and 0 <= value < 1e7
    return value if ok else None


def segments(con, mid):
    # Bytes, because SQLite's length() of a text stops at the first NUL. A character is at most 4 bytes.
    count, size = con.execute("select count(*), coalesce(sum(length(cast(transcript as blob))), 0) from transcripts "
                              "where meeting_id = ?", (mid,)).fetchone()
    if count > MAX_SENTENCES or size > 4 * MAX_TRANSCRIPT_CHARS:
        sys.exit(f"This meeting's transcript is too large ({count} segments, {size} bytes). Nothing was written.")
    rows = con.execute("""select transcript, timestamp, audio_start_time, audio_end_time, speaker
                          from transcripts where meeting_id = ?
                          order by coalesce(audio_start_time, 0), timestamp""", (mid,)).fetchall()
    chars = sum(len(r["transcript"]) for r in rows if isinstance(r["transcript"], str))
    if chars > MAX_TRANSCRIPT_CHARS:
        sys.exit(f"This meeting's transcript is too large ({count} segments, {chars} characters). Nothing was written.")
    out = []
    for r in rows:
        if r["transcript"] is None:
            continue
        if not isinstance(r["transcript"], str):
            sys.exit("A transcript row holds something that is not text. Nothing was written.")
        text = oneline(r["transcript"])
        if text:
            out.append({"text": text, "start": seconds(r["audio_start_time"]), "end": seconds(r["audio_end_time"]),
                        "speaker": oneline(r["speaker"]) if isinstance(r["speaker"], str) else None,
                        "wallclock": r["timestamp"]})
    return out


def summary_markdown(con, mid):
    r = con.execute("select status, length(cast(result as blob)) as n from summary_processes where meeting_id = ?",
                    (mid,)).fetchone()
    if not r:
        return None, None
    status = oneline(r["status"] or "") or None
    too_large = f"This meeting's summary is too large ({r['n']} bytes). Nothing was written."
    if (r["n"] or 0) > 4 * MAX_SUMMARY_CHARS:
        sys.exit(too_large)
    result = con.execute("select result from summary_processes where meeting_id = ?", (mid,)).fetchone()["result"]
    if isinstance(result, str) and len(result) > MAX_SUMMARY_CHARS:
        sys.exit(too_large)
    if not result or not isinstance(result, str):
        return None, status
    try:
        data = json.loads(result)
        md = data.get("markdown") if isinstance(data, dict) else None
    except (json.JSONDecodeError, RecursionError):
        md = result
    if not isinstance(md, str):
        return None, status
    return md.encode("utf-8", "replace").decode("utf-8"), status


# ---------- parsing the summary ----------

def parse_sections(md: str) -> dict:
    """Split summary markdown into {section title: [items]} (handles **Title**, # Title, tables, bullets)."""
    sections, cur = {}, "_preamble"
    for line in md.splitlines():
        s = line.strip()
        # One group per heading style; trimming is done in Python, because a regex that trims
        # trailing blanks itself takes seconds on a long run of them.
        m = re.match(r"^(?:#{1,4}(.+)|\*\*(.+?)\*\*:?)$", s)
        if m:
            title = m.group(2) or m.group(1).strip().rstrip("#")
            cur = title.strip().strip("*").strip()
            sections.setdefault(cur, [])
            continue
        if not s or re.match(r"^\|?\s*:?-{2,}", s):
            continue
        if s.startswith("|"):
            cells = [c.strip().strip("*").strip() for c in s.strip("|").split("|")]
            if all(c.lower() in ("step", "who", "tool", "pain", "cost or impact", "owner", "action", "when",
                                 "deliverable", "due date", "concern", "impact", "") for c in cells):
                continue  # header row
            item = " | ".join(c for c in cells if c)
        else:
            item = re.sub(r"^(?:[-*•]|\d+[.)])\s*", "", s)
        if item:
            sections.setdefault(cur, []).append(item)
    return sections


def pick(sections, *keys):
    out = []
    for title, items in sections.items():
        if any(k in title.lower() for k in keys):
            out += items
    return out


# ---------- candidate quotes ----------

def stem(w):
    for suf in ("ing", "ed", "s"):
        if len(w) > 4 and w.endswith(suf):
            return w[: -len(suf)]
    return w


@functools.lru_cache(maxsize=1 << 16)  # every item looks at the same transcript spans
def toks(text):
    return tuple(stem(w) for w in re.findall(r"[a-z0-9]+", text.lower().replace(",", "")) if w not in STOP)


def fmt_t(sec):
    if sec is None:
        return "--:--"
    sec = int(sec)
    return f"{sec // 60:02d}:{sec % 60:02d}"


ONES = ("zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen "
        "sixteen seventeen eighteen nineteen").split()
TENS = "_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()
NUMWORDS = set(ONES[1:]) | set(TENS[2:]) | {"hundred", "thousand", "million", "half", "dozen"}


def num2words(n: int) -> str:
    if n < 20:
        return ONES[n]
    if n < 100:
        return TENS[n // 10] + ("" if n % 10 == 0 else " " + ONES[n % 10])
    if n < 1000:
        return ONES[n // 100] + " hundred" + ("" if n % 100 == 0 else " " + num2words(n % 100))
    if n < 1_000_000:
        return num2words(n // 1000) + " thousand" + ("" if n % 1000 == 0 else " " + num2words(n % 1000))
    return num2words(n // 1_000_000) + " million" + ("" if n % 1_000_000 == 0 else " " + num2words(n % 1_000_000))


@functools.lru_cache(maxsize=1 << 16)
def number_words(text: str) -> frozenset:
    """Every number word a text states, with digits spelled out ("$450" -> four, hundred, fifty).
    A run of more than 12 digits is kept as digits, so it only matches the same digits."""
    long_runs = set()

    def spell(m):
        digits = m.group(0).replace(",", "")
        if len(digits) > 12:
            long_runs.add(digits)
            return " "
        return " " + num2words(int(digits)) + " "

    t = re.sub(r"\d[\d,]*", spell, text.lower())
    t = re.sub(r"\ba (hundred|thousand|million)\b", r"one \1", t)  # "a hundred" == 100
    return frozenset({w for w in re.findall(r"[a-z]+", t) if w in NUMWORDS} | long_runs)


def item_numbers(item: str) -> set:
    """Numbers an extracted item asserts, from all of its cells. A cell that is only a step number is
    skipped, and a bare "one" is not checked ("one-page", "one lane" are wording, not quantities)."""
    cells = [c for c in item.replace("*", "").split(" | ") if not re.fullmatch(r"\s*\d+[.)]?\s*", c)]
    return number_words(" ".join(cells)) - {"one"}


def sentences(segs):
    """Split segments into sentences; each sentence gets a time interpolated inside its segment."""
    out = []
    for s in segs:
        parts = [p.strip() for p in re.split(r"(?<=[.?!])\s+", s["text"]) if p.strip()]
        total = sum(len(p) for p in parts) or 1
        start, end = s["start"], s["end"]
        done = 0
        for p in parts:
            t = None if start is None else start + ((end or start) - start) * done / total
            out.append({"text": p, "start": t, "speaker": s["speaker"], "question": p.endswith("?")})
            done += len(p)
    return out


def link_quote(item, segs, min_score=0.34, sents=None):
    """Find a CANDIDATE quote for an extracted item: the best 1 to 3 consecutive transcript sentences.

    Word match: table rows are matched on their first cell (the step or pain itself). A span needs
    >= min_score of the item's content words, or >= 4 of them for long paraphrased items.
    Checks: a span made only of questions is never used, and every number stated anywhere in the
    item (all cells) must appear in the span. If no word-matching span holds all the numbers, the
    closest one is returned with status "numbers_missing" and the missing numbers, so the item is
    flagged for a human. Even status "candidate" is only a word match, not proof."""
    first = item.split(" | ")[0].replace("*", "")
    want = set(toks(first)) or set(toks(item))
    if not want:
        return None
    need = item_numbers(item)
    sents = sents if sents is not None else sentences(segs)
    best = best_ok = None  # (score, start index, span)
    for i in range(len(sents)):
        for span in (1, 2, 3):
            if i + span > len(sents):
                continue
            chunk = sents[i:i + span]
            if all(s["question"] for s in chunk):
                continue  # a question is not evidence for its own answer
            text = " ".join(s["text"] for s in chunk)
            hit = want & set(toks(text))
            score = (len(hit) + sum(1 for w in hit if w.isdigit())) / (len(want) + sum(1 for w in want if w.isdigit()))
            score -= 0.04 * (span - 1)  # prefer the shortest quote that carries the evidence
            if len(hit) >= 4:
                score = max(score, min_score)
            if score < min_score:
                continue
            if best is None or score > best[0]:
                best = (score, i, span)
            if need <= number_words(text) and (best_ok is None or score > best_ok[0]):
                best_ok = (score, i, span)
    chosen, status = (best_ok, "candidate") if best_ok else (best, "numbers_missing")
    if chosen is None:
        return None
    score, i, span = chosen
    seg = sents[i:i + span]
    quote = " ".join(s["text"] for s in seg)
    return {"t": fmt_t(seg[0]["start"]), "speaker": seg[0]["speaker"], "score": round(score, 2),
            "status": status, "numbers_missing": sorted(need - number_words(quote)), "quote": quote}


def build(meeting, segs, md):
    secs = parse_sections(md) if md else {}
    groups = {
        "process_map": pick(secs, "workflow", "process"),
        "volumes": pick(secs, "volume", "timing"),
        "tools": pick(secs, "tool", "system"),
        "pains": pick(secs, "pain", "risk", "concern"),
        "outcome": pick(secs, "outcome", "goal", "success"),
        "decision_makers": pick(secs, "decision"),
        "next_steps": pick(secs, "next step", "action"),
    }
    out = {"meeting": {k: meeting[k] for k in ("id", "title", "created_at")}, "summary_present": bool(md)}
    sents = sentences(segs)
    total = sum(len(items) for items in groups.values())
    if total > MAX_ITEMS or len(sents) > MAX_SENTENCES:
        sys.exit(f"Too much to check ({total} items, {len(sents)} sentences). Nothing was written.")
    for g, items in groups.items():
        # next-step rows start with the owner; match on the action instead
        key = (lambda it: it.split(" | ", 1)[-1]) if g == "next_steps" else (lambda it: it)
        out[g] = [{"item": it, "evidence": link_quote(key(it), segs, sents=sents)} for it in items]
    tasks = []
    for src in ("pains", "process_map"):
        for row in out[src]:
            first = row["item"].split(" | ")[0]
            if first.lower().startswith("customer"):
                continue  # what the customer does is the trigger, not the work
            ok = bool(row["evidence"]) and row["evidence"]["status"] == "candidate"
            if TASK_CUES.search(row["item"]) and ok and first not in {t["task"][22:] for t in tasks}:
                tasks.append({"task": "Candidate agent task: " + row["item"].split(" | ")[0],
                              "from": src, "evidence": row["evidence"]})
    out["candidate_agent_tasks"] = tasks
    allrows = [r for g in groups for r in out[g]]
    out["stats"] = {
        "items": len(allrows),
        "items_with_candidate_quote": sum(1 for r in allrows if r["evidence"] and r["evidence"]["status"] == "candidate"),
        "items_numbers_missing": [r["item"] for r in allrows if r["evidence"] and r["evidence"]["status"] == "numbers_missing"],
        "items_without_quote": [r["item"] for r in allrows if not r["evidence"]],
        "note": CANDIDATE_NOTE,
    }
    return out


# ---------- output ----------

def write_transcript(meeting, segs, path):
    lines = [f"# {md_safe(meeting['title'])}", "", id_line(meeting),
             "Source labels: mic = our side, system = the other side of the call. Community edition has no speaker names.", ""]
    for s in segs:
        who = SPEAKER.get(s['speaker'], s['speaker'] or 'unlabeled')
        lines.append(f"**[{fmt_t(s['start'])}] {md_safe(who)}:** {md_safe(s['text'])}")
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")


def id_line(meeting):
    return f"Meetily meeting id {md_code(oneline(meeting['id']))}, created {md_safe(meeting['created_at'])}."


def write_extraction(x, path):
    def block(title, rows, key="item"):
        L = [f"## {title}", ""]
        if not rows:
            return L + ["_Nothing extracted._", ""]
        for n, r in enumerate(rows, 1):
            ev = r["evidence"]
            L.append(f"{n}. {md_safe(oneline(r[key]))}")
            who = md_safe(SPEAKER.get(ev["speaker"], ev["speaker"] or "")) if ev else ""
            if ev and ev["status"] == "candidate":
                L.append(f"   > Candidate quote, verify. [{ev['t']}] {who}: \"{md_safe(ev['quote'])}\" (word match {ev['score']})")
            elif ev:
                L.append(f"   > NUMBERS NOT IN QUOTE ({', '.join(ev['numbers_missing'])}). Closest words "
                         f"[{ev['t']}]: \"{md_safe(ev['quote'])}\". Check this item by hand.")
            else:
                L.append("   > NO CANDIDATE QUOTE FOUND. Check this item by hand before using it.")
        return L + [""]
    st = x["stats"]
    L = [f"# Discovery extraction: {md_safe(x['meeting']['title'])}", "",
         f"Items: {st['items']}. Candidate quote found: {st['items_with_candidate_quote']}. "
         f"Numbers not in quote: {len(st['items_numbers_missing'])}. No quote: {len(st['items_without_quote'])}.", "",
         CANDIDATE_NOTE, ""]
    if not x["summary_present"]:
        L += ["_No Meetily summary yet. Generate one with the Axiom Discovery template, then re-run._", ""]
    L += block("Process map (as described)", x["process_map"])
    L += block("Volumes and timing", x["volumes"])
    L += block("Tools and systems", x["tools"])
    L += block("Pain list", x["pains"])
    L += block("Desired outcome", x["outcome"])
    L += block("Decision makers", x["decision_makers"])
    L += block("Next steps", x["next_steps"])
    L += block("Candidate agent tasks (for Axiom to judge; one lane per engagement)", x["candidate_agent_tasks"], key="task")
    path.write_text("\n".join(L), encoding="utf-8")


def slug(text):
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", text)[:100].strip("-.")


def out_dir(out: Path, meeting) -> Path:
    """A folder directly under `out`, named by title and by a hash of the whole meeting id, so a title
    such as ".." cannot leave it and no two meetings share one."""
    tag = hashlib.sha256(meeting["id"].encode("utf-8", "surrogatepass")).hexdigest()[:16]
    return out / f"{slug(meeting['title']) or 'meeting'}-{tag}"


def _owner(folder: int):
    """The meeting id in the folder's own extraction.json: None without that file, False if it is not
    a plain file of ours. Read through the open folder, never through a link, a pipe or without a limit."""
    try:
        fd = os.open("extraction.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
    except FileNotFoundError:
        return None
    except OSError:
        return False
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        return False
    with os.fdopen(fd, "rb") as f:
        raw = f.read(MAX_OWN_BYTES + 1)
    try:
        return len(raw) <= MAX_OWN_BYTES and json.loads(raw)["meeting"]["id"]
    except (ValueError, KeyError, TypeError, RecursionError):
        return False


def _open_plain_folder(d: Path) -> int:
    """A handle on `d` itself. A symlink there would send the files somewhere else."""
    seen = os.lstat(d)
    if stat.S_ISDIR(seen.st_mode):
        fd = os.open(d, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        if os.path.samestat(seen, os.fstat(fd)):
            return fd
        os.close(fd)
    sys.exit(f"{d} is not a plain folder. Nothing was written.")


def write_outputs(d: Path, meeting, segs, x):
    """Write all three files beside the folder first, so a full disk leaves no half file."""
    d.mkdir(parents=True, exist_ok=True)
    folder = _open_plain_folder(d)
    try:
        if _owner(folder) not in (None, meeting["id"]):
            sys.exit(f"{d} holds something else. Move it away and try again. Nothing was written.")
        part = Path(tempfile.mkdtemp(prefix=".part-", dir=d.parent))
        try:
            write_transcript(meeting, segs, part / "transcript.md")
            (part / "extraction.json").write_text(json.dumps(x, indent=1), encoding="utf-8")
            write_extraction(x, part / "extraction.md")
            for name in ("transcript.md", "extraction.json", "extraction.md"):
                os.replace(part / name, name, dst_dir_fd=folder)
        finally:
            shutil.rmtree(part, ignore_errors=True)
    finally:
        os.close(folder)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--meeting")
    ap.add_argument("--out", type=Path, default=Path("out"))
    a = ap.parse_args()
    for sig in ("SIGTERM", "SIGHUP"):  # exit normally, so the private snapshot is deleted
        if hasattr(signal, sig):
            signal.signal(getattr(signal, sig), lambda n, _: sys.exit(128 + n))
    try:
        run(a)
    except (sqlite3.Error, OSError) as e:
        sys.exit(f"Stopped ({e}). No output file was left half written.")


def run(a):
    con = open_copy(a.db)
    if a.list or not a.meeting:
        for r in list_meetings(con):
            print(f"{oneline(r['id'])}  {r['created_at'][:19]}  segs={r['segs']:<4} summary={r['summary']}  {r['title']}")
        return
    m = find_meeting(con, a.meeting)
    segs = segments(con, m["id"])
    md, status = summary_markdown(con, m["id"])
    x = build(m, segs, md)
    x["summary_status"] = status
    x["summary_markdown"] = md
    d = out_dir(a.out, m)
    write_outputs(d, m, segs, x)
    st = x["stats"]
    print(f"wrote {d}/transcript.md, extraction.md, extraction.json ({len(segs)} segments; "
          f"candidate quote for {st['items_with_candidate_quote']}/{st['items']} items, "
          f"{len(st['items_numbers_missing'])} with numbers not in the quote, {len(st['items_without_quote'])} with none)")


if __name__ == "__main__":
    main()
