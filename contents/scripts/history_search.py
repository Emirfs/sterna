"""Full-text search over whole agent conversations.

`search` keeps `history-search.sqlite` in the state directory: what the user
and the assistant wrote in each transcript, cut into passages, under SQLite's
FTS5. It is only a cache of the transcripts, so a corrupt or outdated file is
deleted and built again.

A session's passages have consecutive rowids, `row << _SEQ_BITS | seq`; seq 0
holds its title. So a match names its session without a join, new turns add
passages without touching indexed ones, and only a passage is read back for a
snippet. Where SQLite lacks FTS5, `passages` is a plain table with the same
rows, and only the matching (`_scan`) differs.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sqlite3
import time
import unicodedata
from collections.abc import Callable, Container, Iterator
from pathlib import Path
from typing import BinaryIO, NamedTuple

import state_paths
import stretch_text

DB_NAME = "history-search.sqlite"
# The index of titles and prompts this one replaced.
_FORMER_INDEX = "history-index.json"
# Bump when the schema or what `_Transcript` extracts changes.
_VERSION = 2

# How long one search indexes before it answers. It always gets through at
# least one block, so a transcript bigger than the budget still advances.
BUDGET_SECONDS = 2.0
_BLOCK_BYTES = 4 * 1024 * 1024
PASSAGE_CHARS = 2000
# What the index keeps of one session: its first and last passages, about 1M
# characters each. The middle of a longer one is left out.
HEAD_PASSAGES = 500
TAIL_PASSAGES = 500
# bm25 weight of a word in the title against one in the conversation.
_TITLE_WEIGHT = 10.0
_SEQ_BITS = 20
# The most `_title_slot` reads of a first line.
_TITLE_SLOT_BYTES = 4096
_SNIPPET_BEFORE, _SNIPPET_AFTER = 40, 140


class Session(NamedTuple):
    provider: str
    sid: str
    path: str
    parser: str  # "claude", "codex" or "pi", which omp shares
    prompted: int  # ms; 0 when unknown
    title: str  # what the provider calls it, unless its transcript says


class Hit(NamedTuple):
    session: Session
    passage: str  # the best matching one; "" when only title, folder or id match


# ---------------------------------------------------------------------------
# Words
# ---------------------------------------------------------------------------

class _Fold(dict):
    """Lowercase without diacritics, one character for one, so positions in
    folded text are positions in the text."""

    def __missing__(self, code: int) -> int:
        base = "".join(c for c in unicodedata.normalize("NFD", chr(code)) if not unicodedata.combining(c))
        folded = base.lower()
        self[code] = ord(folded) if len(folded) == 1 else code
        return self[code]


_FOLD = _Fold()


def _fold(text: str) -> str:
    return text.lower() if text.isascii() else text.translate(_FOLD)


# What unicode61 takes for a word: letters and digits.
_TOKEN = re.compile(r"[^\W_]+")


class _Word(NamedTuple):
    text: str  # folded, as typed: matched anywhere in folder and id
    match: str  # as an FTS5 query; "" when no letter or digit is in it
    pattern: str  # the same as a regular expression over folded text


def _words(query: str) -> list[_Word]:
    """`query`'s words. The FTS5 form is built from letters and digits alone,
    in quotes, so none of its syntax can come from the user."""
    words = []
    for text in dict.fromkeys(_fold(unicodedata.normalize("NFC", query)).split()):
        tokens = _TOKEN.findall(text)
        words.append(_Word(
            text, f'"{" ".join(tokens)}"*' if tokens else "",
            r"(?<![^\W_])" + r"[\W_]+".join(map(re.escape, tokens)) if tokens else "",
        ))
    # Punctuation alone is indexed nowhere: beside real words it asks nothing.
    return [w for w in words if w.match] or words


def snippet(passage: str, query: str) -> list[str]:
    """An excerpt of `passage` where most words of `query` are, cut so every
    second string is a match: [text, match, text, …]. [] without a match."""
    patterns = [w.pattern for w in _words(query) if w.pattern]
    folded = _fold(passage)
    found = sorted(
        (m.start(), m.end(), i) for i, p in enumerate(patterns) for m in re.finditer(p, folded)
    )
    if not found:
        return []

    def within(first: int) -> set[int]:
        limit = found[first][0] + _SNIPPET_AFTER
        return {i for start, _end, i in found[first:first + 64] if start < limit}

    first = max(range(len(found)), key=lambda n: (len(within(n)), -n))
    anchor = found[first][0]
    start, end = max(0, anchor - _SNIPPET_BEFORE), min(len(passage), anchor + _SNIPPET_AFTER)
    # Cut between words where one ends near.
    if start:
        start = next((m.end() for m in re.finditer(r"\s", passage[start:anchor])), 0) + start
    if end < len(passage):
        space = passage.rfind(" ", found[first][1], end)
        end = space if space > 0 else max(end, found[first][1])
    parts, at = [("…" if start else "")], start
    for left, right, _i in found:
        if left < at or right > end:
            continue
        parts[-1] += passage[at:left]
        parts += [passage[left:right], ""]
        at = right
    parts[-1] += passage[at:end] + ("…" if end < len(passage) else "")
    return [part.replace("\n", " ") for part in parts]


# ---------------------------------------------------------------------------
# Transcripts
# ---------------------------------------------------------------------------

# Blocks agents put into a user's message.
_REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.DOTALL)
# Codex records what it adds to a prompt as user messages of their own.
_CODEX_INJECTED = re.compile(r"# AGENTS\.md instructions|<(?:[a-z]+(?:_[a-z]+)+|skill|image)[\s>]")
# Codex runs without a conversation to come back to.
_CODEX_HEADLESS = {"exec", "mcp"}
# An assistant record that holds text, as a part or as its whole content.
_SAYS = re.compile(rb'"text"|"content"\s*:\s*"')


def _parts(content: object, *kinds: str) -> list[str]:
    if isinstance(content, str):
        return [content]
    return [
        part["text"] for part in (content if isinstance(content, list) else [])
        if isinstance(part, dict) and part.get("type") in kinds and isinstance(part.get("text"), str)
    ]


def _clean(text: str) -> str:
    if not text.isascii():
        # A lone surrogate, which JSON can carry, is no storable text.
        text = unicodedata.normalize("NFC", text.encode("utf-8", "replace").decode())
    return " ".join(text.replace("\0", " ").split())


# Who said something, and its text parts.
_Turn = tuple[str, list[str]]


class _Transcript:
    """What to index of one transcript, fed line by line."""

    def __init__(self, parser: str, is_prompt: Callable[[str], bool]):
        self.feed = getattr(self, "_" + parser)
        self.is_prompt = is_prompt
        self.cwd = self.title = ""
        self.headless = False
        self.passages: list[str] = []
        self._open: list[str] = []
        self._size = 0

    def line(self, raw: bytes) -> None:
        try:
            role, texts = self.feed(raw) or ("", [])
        # A record of another shape. Nesting past the recursion limit raises RecursionError.
        except (ValueError, UnicodeError, RecursionError, TypeError, KeyError, AttributeError):
            return
        for text in texts:
            if role == "user":
                text = _REMINDER.sub(" ", text)
                if not self.is_prompt(text):
                    continue
            elif self.feed == self._pi:
                text = stretch_text.full_text(text)
            self._say(_clean(text))

    def _say(self, text: str) -> None:
        at = 0
        while at < len(text):
            room = PASSAGE_CHARS - self._size
            if len(text) - at <= room:
                self._open.append(text[at:])
                self._size += len(text) - at + 1
                break
            # Between words, unless one alone is longer than a passage.
            cut = text.rfind(" ", at, at + room)
            if cut <= at:
                cut = at if self._size else at + room
            if cut > at:
                self._open.append(text[at:cut])
            # `_clean` left single spaces.
            at = cut + text.startswith(" ", cut)
            self.flush()
        if self._size >= PASSAGE_CHARS:
            self.flush()

    def flush(self) -> None:
        if self._open:
            self.passages.append("\n".join(self._open))
        self._open, self._size = [], 0

    # Each parser drops most lines by a quoted word before the costly JSON
    # parse. A quote inside a JSON string is escaped, so `"toolResult"` as
    # bytes is always a whole key or value, never something someone wrote.

    def _pi(self, raw: bytes) -> _Turn | None:
        head = raw[:400]
        if b'"message"' in head:
            if b'"toolResult"' in head or (b'"assistant"' in head and not _SAYS.search(raw)):
                return
        elif not (b'"session' in head or b'"title' in head or b'"meta"' in head):
            return
        rec = json.loads(raw)
        kind = rec.get("type")
        if kind == "message":
            message = rec["message"]
            role = message.get("role")
            if role == "assistant" or role == "user" and message.get("attribution") != "agent":
                return role, _parts(message.get("content"), "text")
        elif kind in ("title", "title_change", "session", "session-meta", "session-start", "meta"):
            title = rec.get("title")
            if isinstance(title, str) and title.strip():
                self.title = _clean(title)[:4096]
            if kind not in ("title", "title_change") and isinstance(rec.get("cwd"), str):
                self.cwd = rec["cwd"][:4096]

    def _claude(self, raw: bytes) -> _Turn | None:
        if not (b'"user"' in raw or b'"ai-title"' in raw or (b'"assistant"' in raw and _SAYS.search(raw))):
            return
        rec = json.loads(raw)
        kind = rec.get("type")
        if kind == "ai-title":
            self.title = _clean(rec["aiTitle"])[:4096] or self.title
        elif kind in ("user", "assistant") and not rec.get("isSidechain"):
            if not self.cwd and isinstance(rec.get("cwd"), str):
                self.cwd = rec["cwd"][:4096]
            if not (rec.get("isMeta") or rec.get("isCompactSummary")):
                return kind, _parts(rec["message"].get("content"), "text")

    def _codex(self, raw: bytes) -> _Turn | None:
        head = raw[:400]
        if not (b'"session_meta"' in head or (b'"response_item"' in head and b'"message"' in head)):
            return
        rec = json.loads(raw)
        payload = rec["payload"]
        if rec.get("type") == "session_meta":
            # A fork repeats its parent's after its own.
            if not self.cwd:
                source = payload.get("source")
                # A subagent's names its parent in an object.
                self.headless = isinstance(source, dict) or source in _CODEX_HEADLESS
                self.cwd = payload["cwd"][:4096] if isinstance(payload.get("cwd"), str) else ""
        elif payload.get("type") == "message" and payload.get("role") in ("user", "assistant"):
            texts = _parts(payload.get("content"), "input_text", "output_text")
            if payload["role"] == "user":
                texts = [t for t in texts if not _CODEX_INJECTED.match(t.lstrip())]
            return payload["role"], texts


def _title_slot(source: BinaryIO) -> bytes:
    """omp's first line, which it rewrites in place for each new title."""
    source.seek(0)
    if source.read(16).startswith(b'{"type":"title"'):
        source.seek(0)
        return source.readline(_TITLE_SLOT_BYTES)
    return b""


def _digest(source: BinaryIO, start: int, end: int) -> hashlib.sha1:
    """Of the bytes from `start` to `end`. All of them, as a transcript may be
    rewritten anywhere; only one that changed is read again for this. SHA-1
    is the fastest here on the first index, which hashes everything."""
    digest = hashlib.sha1(usedforsecurity=False)
    source.seek(start)
    while start < end and (data := source.read(min(_BLOCK_BYTES, end - start))):
        digest.update(data)
        start += len(data)
    return digest


def _line_blocks(source: BinaryIO, offset: int, size: int) -> Iterator[bytes]:
    """`source` from `offset` in blocks of whole lines; a last line without
    its newline is still being written and left out."""
    source.seek(offset)
    held: list[bytes] = []
    while offset < size:
        data = source.read(min(_BLOCK_BYTES, size - offset))
        if not data:
            return
        offset += len(data)
        end = data.rfind(b"\n") + 1
        if end:
            yield b"".join(held) + data[:end]
            held = []
        held.append(data[end:])


# ---------------------------------------------------------------------------
# Index
# ---------------------------------------------------------------------------

class _Row(NamedTuple):
    id: int | None  # None until stored
    path: str
    size: int  # with mtime_ns, the file as last seen: unchanged, it isn't opened
    mtime_ns: int
    done: int  # whether it was read to its end then
    offset: int  # up to where it was read
    fingerprint: str
    next_seq: int
    cwd: str
    own_title: str  # its transcript's
    title: str  # the one passage 0 holds
    headless: int


def _has_fts5() -> bool:
    with contextlib.closing(sqlite3.connect(":memory:")) as con:
        try:
            con.execute("CREATE VIRTUAL TABLE t USING fts5(x)")
        except sqlite3.OperationalError:
            return False
    return True


class _Stale(Exception):
    """The database is missing, or another version or SQLite build wrote it."""


def _connect(path: Path, fts: bool, create: bool) -> sqlite3.Connection:
    if create:
        # SQLite gives its -wal and -shm files the database's permissions.
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            state_paths.make_private(fd)
        finally:
            os.close(fd)
    elif not path.exists():
        raise _Stale
    version = _VERSION * 2 + fts
    con = sqlite3.connect(path, timeout=5, isolation_level=None)
    try:
        if create:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("BEGIN IMMEDIATE")
            con.execute(
                "CREATE TABLE sessions (id INTEGER PRIMARY KEY, path TEXT UNIQUE, size INTEGER,"
                " mtime_ns INTEGER, done INTEGER, offset INTEGER, fingerprint TEXT,"
                " next_seq INTEGER, cwd TEXT, own_title TEXT, title TEXT, headless INTEGER)"
            )
            con.execute(
                "CREATE VIRTUAL TABLE passages USING fts5"
                "(title, body, tokenize = 'unicode61 remove_diacritics 2')" if fts else
                "CREATE TABLE passages (rowid INTEGER PRIMARY KEY, title TEXT, body TEXT)"
            )
            con.execute(f"PRAGMA user_version = {version}")
            con.execute("COMMIT")
        elif con.execute("PRAGMA user_version").fetchone()[0] != version:
            raise _Stale
        con.execute("PRAGMA synchronous=OFF")  # only a cache
        return con
    except BaseException:
        con.close()
        raise


def _rebuild(path: Path, fts: bool) -> sqlite3.Connection:
    for name in (path.name, path.name + "-wal", path.name + "-shm", _FORMER_INDEX):
        path.with_name(name).unlink(missing_ok=True)
    return _connect(path, fts, create=True)


def _rowids(row_id: int, first: int, stop: int) -> tuple[int, int]:
    """The rowids of passages `first` up to `stop`, for BETWEEN."""
    return row_id << _SEQ_BITS | first, (row_id << _SEQ_BITS | stop) - 1


_DELETE = "DELETE FROM passages WHERE rowid BETWEEN ? AND ?"
_INSERT = "INSERT INTO passages (rowid, title, body) VALUES (?, ?, ?)"


def _index_transcript(
    con: sqlite3.Connection, session: Session, row: _Row | None, stat: os.stat_result,
    deadline: float, is_prompt: Callable[[str], bool],
) -> None:
    """Read on in one transcript until its end or `deadline`. Writes nothing
    when reading fails (OSError)."""
    said = _Transcript(session.parser, is_prompt)
    with open(session.path, "rb") as source:
        slot = _title_slot(source)
        digest = _digest(source, len(slot), row.offset if row else 0)
        rewritten = row is not None and (row.offset > stat.st_size or row.fingerprint != digest.hexdigest())
        start = row is not None and not rewritten
        offset, seq, done = (row.offset, row.next_seq, True) if start else (0, 1, True)
        if start:
            said.cwd, said.title, said.headless = row.cwd, row.own_title, bool(row.headless)
            if slot:
                said.line(slot)
        else:
            digest = _digest(source, 0, 0)
        for block in _line_blocks(source, offset, stat.st_size):
            for raw in block.split(b"\n"):
                if raw:
                    said.line(raw)
            digest.update(block[max(0, len(slot) - offset):])
            offset += len(block)
            if said.headless:
                said.passages, said._open = [], []
                break
            if time.monotonic() >= deadline:
                done = offset >= stat.st_size
                break
        said.flush()
        fingerprint = digest.hexdigest()
    if rewritten:
        con.execute(_DELETE, _rowids(row.id, 0, row.next_seq))
    next_seq = seq + len(said.passages)
    row = _Row(
        row.id if row else None, session.path, stat.st_size, stat.st_mtime_ns, done, offset, fingerprint, next_seq,
        _storable(said.cwd), said.title, row.title if start else "", said.headless,
    )
    row = row._replace(id=con.execute(
        f"INSERT OR REPLACE INTO sessions VALUES ({', '.join('?' * len(row))})", row,
    ).lastrowid)
    # The first seq of the kept end; what lies between the ends goes.
    tail = max(1 + HEAD_PASSAGES, next_seq - TAIL_PASSAGES)
    if seq > 1 + HEAD_PASSAGES:
        con.execute(_DELETE, _rowids(row.id, 1 + HEAD_PASSAGES, min(tail, seq)))
    con.executemany(_INSERT, (
        (row.id << _SEQ_BITS | at, "", text)
        for at, text in enumerate(said.passages, seq)
        if at <= HEAD_PASSAGES or at >= tail
    ))
    _set_title(con, row, "" if said.headless else said.title or _clean(session.title))


def _storable(text: str) -> str:
    return text.encode("utf-8", "replace").decode()


def _set_title(con: sqlite3.Connection, row: _Row, title: str) -> None:
    if title == row.title:
        return
    con.execute(_DELETE, _rowids(row.id, 0, 1))
    if title:
        con.execute(_INSERT, (row.id << _SEQ_BITS, title, ""))
    con.execute("UPDATE sessions SET title=? WHERE id=?", (title, row.id))


def _rows(con: sqlite3.Connection) -> dict[str, _Row]:
    return {row.path: row for row in map(_Row._make, con.execute(f"SELECT {', '.join(_Row._fields)} FROM sessions"))}


def _update(
    con: sqlite3.Connection, sessions: list[Session], stats: dict[str, os.stat_result],
    is_prompt: Callable[[str], bool],
) -> set[str]:
    """Index what changed, newest first, for `BUDGET_SECONDS`. Returns the
    transcripts that couldn't be read, which waiting won't help."""
    unreadable = set()
    deadline = time.monotonic() + BUDGET_SECONDS
    con.execute("BEGIN IMMEDIATE")
    try:
        rows = _rows(con)
        for session in sessions:
            row = rows.get(session.path)
            if row and not row.own_title and not row.headless and row.title != (title := _clean(session.title)):
                _set_title(con, row, title)
                rows[session.path] = row._replace(title=title)
        for session in _due(sessions, stats, rows):
            try:
                _index_transcript(con, session, rows.get(session.path), stats[session.path], deadline, is_prompt)
            except OSError:
                unreadable.add(session.path)
            if time.monotonic() >= deadline:
                break
        for path, row in rows.items():
            if time.monotonic() >= deadline:
                break
            # A session its provider stopped listing may be listed again.
            if path not in stats and not os.path.exists(path):
                con.execute(_DELETE, _rowids(row.id, 0, row.next_seq))
                con.execute("DELETE FROM sessions WHERE id=?", (row.id,))
        con.execute("COMMIT")
    except BaseException:
        with contextlib.suppress(sqlite3.Error):
            con.execute("ROLLBACK")
        raise
    return unreadable


def _due(
    sessions: list[Session], stats: dict[str, os.stat_result], rows: dict[str, _Row],
) -> list[Session]:
    def current(session: Session) -> bool:
        row, stat = rows.get(session.path), stats[session.path]
        return row is not None and bool(row.done) and (row.size, row.mtime_ns) == (stat.st_size, stat.st_mtime_ns)

    return [session for session in sessions if not current(session)]


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------

# Session row id → its best score, lower first, and best matching passage's rowid.
_Scores = dict[int, tuple[float, int]]


def _match(con: sqlite3.Connection, words: list[_Word]) -> tuple[list[set[int]], _Scores]:
    """The sessions each word is in, and what passages score for all of them."""
    holders = [
        {i for (i,) in con.execute(
            f"SELECT DISTINCT rowid >> {_SEQ_BITS} FROM passages WHERE passages MATCH ?", (word.match,),
        )} for word in words
    ]
    scores: _Scores = {}
    # bm25() works only where it reads the match itself, hence the inner LIMIT,
    # which keeps SQLite from merging the two queries.
    for row_id, titled, passage, score in con.execute(
        f"SELECT id >> {_SEQ_BITS} AS session, id & {(1 << _SEQ_BITS) - 1} = 0 AS titled, id, MIN(score) FROM"
        f" (SELECT rowid AS id, bm25(passages, {_TITLE_WEIGHT}, 1.0) AS score"
        "   FROM passages WHERE passages MATCH ? LIMIT -1) GROUP BY session, titled",
        (" OR ".join(word.match for word in words),),
    ):
        best, shown = scores.get(row_id, (0.0, 0))
        scores[row_id] = min(best, score), shown if titled else passage
    return holders, scores


def _scan(con: sqlite3.Connection, words: list[_Word]) -> tuple[list[set[int]], _Scores]:
    """`_match` without FTS5: every passage read, scored by how many words it holds."""
    patterns = [re.compile(word.pattern) for word in words]
    holders: list[set[int]] = [set() for _ in words]
    scores: _Scores = {}
    shown: dict[int, float] = {}
    for rowid, title, body in con.execute("SELECT rowid, title, body FROM passages"):
        text = _fold(title or body)
        found = [i for i, pattern in enumerate(patterns) if pattern.search(text)]
        if not found:
            continue
        row_id = rowid >> _SEQ_BITS
        for i in found:
            holders[i].add(row_id)
        score = -len(found) * (_TITLE_WEIGHT if title else 1.0)
        best, passage = scores.get(row_id, (0.0, 0))
        if not title and score < shown.get(row_id, 0.0):
            shown[row_id], passage = score, rowid
        scores[row_id] = min(best, score), passage
    return holders, scores


def _hits(con: sqlite3.Connection, fts: bool, words: list[_Word], sessions: list[Session], rows: dict[str, _Row]) -> list[Hit]:
    if all(word.match for word in words):
        holders, scores = (_match if fts else _scan)(con, words)
    else:
        holders, scores = [set() for _ in words], {}
    ranked = []
    for session in sessions:
        row = rows.get(session.path)
        # Only its transcript tells a Codex run without a conversation.
        if row.headless if row else session.parser == "codex":
            continue
        place = _fold(f"{row.cwd if row else ''}\n{session.sid}")
        if all(row and row.id in held or word.text in place for word, held in zip(words, holders)):
            ranked.append((scores.get(row.id, (0.0, 0)) if row else (0.0, 0), session))
    # Best first, then newest, as `sessions` comes.
    ranked.sort(key=lambda hit: hit[0][0])
    hits = []
    for (_score, passage), session in ranked:
        text = con.execute("SELECT body FROM passages WHERE rowid=?", (passage,)).fetchone() if passage else None
        hits.append(Hit(session, text[0] if text else ""))
    return hits


def search(
    query: str, sessions: list[Session], directory: Path, is_prompt: Callable[[str], bool],
) -> tuple[list[Hit], int, int]:
    """The `sessions` whose title, conversation, folder or id holds every word
    of `query`, best first; how many were searched; and how many the index in
    `directory` still lacks or holds in part.

    Conversations and titles match by the start of a word, whatever its case
    and accents; folder and id anywhere. Each call first indexes what changed,
    for `BUDGET_SECONDS`; of concurrent calls one does, and the others search
    what is there. `is_prompt` tells what a user typed from what an agent put
    into their messages."""
    words = _words(query)
    stats = {}
    for session in sessions:
        # SQLite takes no path that is not Unicode.
        with contextlib.suppress(OSError, UnicodeEncodeError):
            session.path.encode()
            stats[session.path] = os.stat(session.path)
    sessions = sorted(
        (s for s in sessions if s.path in stats),
        key=lambda s: max(stats[s.path].st_mtime_ns // 1_000_000, s.prompted), reverse=True,
    )
    path, fts = directory / DB_NAME, _has_fts5()

    def answer(con: sqlite3.Connection, unreadable: Container[str] = ()) -> tuple[list[Hit], int, int]:
        rows = _rows(con)
        due = {s.path for s in _due(sessions, stats, rows)}
        searched = sum(s.path not in due and not rows[s.path].headless for s in sessions)
        return _hits(con, fts, words, sessions, rows), searched, len(due.difference(unreadable))

    def update() -> tuple[list[Hit], int, int]:
        try:
            con = _connect(path, fts, create=False)
        except _Stale:
            con = _rebuild(path, fts)
        with contextlib.closing(con):
            return answer(con, _update(con, sessions, stats, is_prompt))

    directory.mkdir(parents=True, exist_ok=True)
    with open(directory / (DB_NAME + ".lock"), "a") as held:
        state_paths.make_private(held.fileno())
        if not state_paths.lock(held, blocking=False):
            try:
                with contextlib.closing(_connect(path, fts, create=False)) as con:
                    return answer(con)
            except (_Stale, sqlite3.Error):
                # The call that holds the lock is building it.
                return [], 0, len(sessions)
        try:
            return update()
        except sqlite3.OperationalError:
            raise  # a full disk or an I/O error: the index itself is fine
        except sqlite3.DatabaseError:
            # Corrupt: start over from the transcripts.
            path.unlink(missing_ok=True)
            return update()
