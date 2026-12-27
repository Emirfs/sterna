"""The full-text index of history_search over small transcripts."""
from __future__ import annotations

import json
import os
import stat
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "contents" / "scripts"))
import history_search  # noqa: E402
import state_paths  # noqa: E402
import sterna_agents  # noqa: E402


def said(role: str, text: str) -> dict:
    return {"type": "message", "message": {"role": role, "content": [{"type": "text", "text": text}]}}


class SearchTests(unittest.TestCase):
    fts5 = True

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.state = self.root / "state"
        self.sessions: dict[str, history_search.Session] = {}
        if not self.fts5:
            self.enterContext(mock.patch.object(history_search, "_has_fts5", return_value=False))

    def write(self, sid: str, *records: dict, at: int = 1000, title: str = "", cwd: str = "/work/app") -> Path:
        path = self.root / f"{sid}.jsonl"
        lines = [{"type": "session", "id": sid, "cwd": cwd}, *records]
        path.write_text("".join(json.dumps(line, separators=(",", ":")) + "\n" for line in lines))
        os.utime(path, (at, at))
        self.sessions[sid] = history_search.Session("omp", sid, str(path), "pi", at * 1000, title)
        return path

    def raw(self, query: str) -> tuple[list[history_search.Hit], int, int]:
        return history_search.search(
            query, list(self.sessions.values()), self.state, sterna_agents._is_real_user_prompt)

    def search(self, query: str) -> list[str]:
        hits, _searched, pending = self.raw(query)
        self.assertEqual(pending, 0)
        return [hit.session.sid for hit in hits]

    def test_words_said_mid_conversation_are_found_with_their_passage(self) -> None:
        filler = [said("assistant", f"filler {i} " + "lorem " * 200) for i in range(200)]
        self.write("long", said("user", "start"), *filler[:100],
                   said("assistant", "The walrus migration needs a rollback plan."), *filler[100:])
        self.write("other", said("user", "walrus only"))
        hits, searched, pending = self.raw("rollb WALRUS")
        self.assertEqual(([h.session.sid for h in hits], searched, pending), (["long"], 2, 0))
        shown = history_search.snippet(hits[0].passage, "rollb WALRUS")
        self.assertEqual(shown[1::2], ["walrus", "rollb"])
        self.assertIn("walrus migration needs a rollback plan.", "".join(shown))

    def test_a_title_outranks_a_mention_and_newer_wins_a_tie(self) -> None:
        self.write("titled", said("user", "hello"), at=100, title="Walrus migration")
        self.write("mention", said("user", "the walrus " + "and more " * 50), at=300)
        self.write("same", said("user", "the walrus " + "and more " * 50), at=200)
        self.assertEqual(self.search("walrus"), ["titled", "mention", "same"])
        # A provider's rename reaches the index without a change to the file.
        self.sessions["titled"] = self.sessions["titled"]._replace(title="Seal migration")
        self.assertEqual(self.search("walrus"), ["mention", "same"])
        self.assertEqual(self.search("seal"), ["titled"])

    def test_accents_and_case_do_not_matter(self) -> None:
        self.write("hu", said("user", "Az árvíztűrő tükörfúrógép mentése kész"))
        for query in ("arvizturo tukorfuro", "ÁRVÍZTŰRŐ", "mentes", "mente\u0301se"):
            self.assertEqual(self.search(query), ["hu"], query)
        self.assertEqual(history_search.snippet("Az árvíztűrő gép", "arvizturo"), ["Az ", "árvíztűrő", " gép"])

    def test_a_query_is_words_never_syntax(self) -> None:
        self.write("a", said("user", 'say "foo-bar" OR (baz) title:x near'), title="t")
        for query in ('"foo', "foo-bar", "OR", "(baz)", "foo*", '"', "title:x", "say NEAR", "foo - baz", "^say"):
            hits = self.search(query)
            self.assertEqual(hits, [] if query == '"' else ["a"], query)
        for query in ("foo NOT baz", "missing OR foo", "body:foo", "bar-foo", "oo"):
            self.assertEqual(self.search(query), [], query)

    def test_folder_and_id_match_anywhere_beside_words_said(self) -> None:
        self.write("abc-123", said("user", "deploy it"), cwd="/work/Webshop")
        self.write("def-456", said("user", "deploy it"), cwd="/work/api")
        self.assertEqual(self.search("bshop deploy"), ["abc-123"])
        self.assertEqual(self.search("f-45"), ["def-456"])

    def test_a_long_message_splits_between_words_into_full_passages(self) -> None:
        transcript = history_search._Transcript("pi", lambda _text: True)
        words = [f"word{i}" for i in range(3000)] + ["x" * 5000, "end"]
        transcript._say(" ".join(words))
        transcript.flush()
        passages = transcript.passages
        self.assertLessEqual(max(map(len, passages)), history_search.PASSAGE_CHARS)
        self.assertEqual("".join("".join(passages).split()), "".join(words))
        self.assertTrue(" ".join(words).startswith(passages[0] + " "), "cut a word")

    def test_only_what_people_and_agents_said_is_indexed(self) -> None:
        self.write(
            "s",
            {"type": "message", "message": {"role": "toolResult", "content": [{"type": "text", "text": "tooloutput"}]}},
            {"type": "message", "message": {"role": "assistant", "content": [
                {"type": "thinking", "thinking": "pondering"},
                {"type": "toolCall", "name": "bash", "arguments": {"text": "toolinput"}},
                {"type": "text", "text": "spoken \"toolResult\""}]}},
            {"type": "custom_message", "customType": "advisor", "content": "injected"},
            said("user", "<system-reminder>reminder</system-reminder> typed"),
            said("user", "<task-notification>notified</task-notification>"),
        )
        for word in ("tooloutput", "pondering", "toolinput", "injected", "reminder", "notified"):
            self.assertEqual(self.search(word), [], word)
        self.assertEqual(self.search("spoken typed toolresult"), ["s"])

    def test_claude_and_codex_transcripts(self) -> None:
        def add(sid: str, parser: str, *records: dict) -> None:
            path = self.root / f"{sid}.jsonl"
            path.write_text("".join(json.dumps(r) + "\n" for r in records))
            self.sessions[sid] = history_search.Session("claude", sid, str(path), parser, 1, "")

        def claude(kind: str, content: object, **more: object) -> dict:
            return {"type": kind, "cwd": "/w", "message": {"role": kind, "content": content}, **more}

        add("cl", "claude", claude("user", "typed"), claude("user", "meta", isMeta=True),
            claude("user", "summary", isCompactSummary=True), claude("assistant", "side", isSidechain=True),
            claude("user", [{"type": "tool_result", "content": [{"type": "text", "text": "output"}]}]),
            claude("assistant", [{"type": "text", "text": "answer"}]), {"type": "ai-title", "aiTitle": "Named"})
        self.assertEqual(self.search("typed answer named"), ["cl"])
        for word in ("meta", "summary", "side", "output"):
            self.assertEqual(self.search(word), [], word)
        add("plain", "claude", claude("assistant", "wholestring"))
        self.assertEqual(self.search("wholestring"), ["plain"])

        def codex(role: str, text: str) -> dict:
            return {"type": "response_item", "payload": {"type": "message", "role": role, "content": [
                {"type": "output_text" if role == "assistant" else "input_text", "text": text}]}}

        for sid, source in (("tui", "cli"), ("run", "exec"), ("sub", {"subagent": "review"})):
            add(sid, "codex", {"type": "session_meta", "payload": {"id": sid, "cwd": "/w", "source": source}},
                codex("developer", "permissions"), codex("user", "# AGENTS.md instructions for /w\nrules"),
                codex("user", "<environment_context>shell</environment_context>"),
                codex("user", "question"), codex("assistant", "reply"))
        self.assertEqual(self.search("question reply"), ["tui"])
        self.assertEqual(self.raw("question")[1], 3, "counted runs that can't match")
        add("odd", "codex", {"type": "session_meta", "payload": {"id": "odd", "cwd": [], "source": "cli"}},
            codex("user", "oddity"))
        self.assertEqual(self.search("oddity"), ["odd"])
        add("unread", "codex", {"type": "session_meta", "payload": {"id": "unread", "cwd": "/w", "source": "exec"}})
        with mock.patch.object(history_search, "_index_transcript"):
            self.assertEqual(self.raw("unread")[0], [], "offered a run before reading what it is")
        for word in ("permissions", "rules", "shell"):
            self.assertEqual(self.search(word), [], word)

    def test_appended_lines_are_read_from_where_the_last_search_stopped(self) -> None:
        path = self.write("a", said("user", "first"))
        self.assertEqual(self.search("first"), ["a"])
        line = json.dumps(said("user", "second"))
        with path.open("a") as out:
            out.write(line[:20])  # still being written
        self.assertEqual(self.search("second"), [])
        with path.open("a") as out:
            out.write(line[20:] + "\n")
        blocks = history_search._line_blocks
        with mock.patch.object(history_search, "_line_blocks", side_effect=blocks) as read:
            self.assertEqual(self.search("first second"), ["a"])
            self.assertEqual(read.call_args.args[1], path.read_bytes().index(line.encode()))
            read.reset_mock()
            self.search("first")
            read.assert_not_called()

    def test_a_rewritten_transcript_is_indexed_anew(self) -> None:
        self.write("a", said("user", "original words"), said("user", "tail"))
        self.assertEqual(self.search("original"), ["a"])
        self.write("a", said("user", "replaced words, more of them"), said("user", "tail"), at=2000)
        self.assertEqual(self.search("original"), [])
        self.assertEqual(self.search("replaced"), ["a"])
        self.write("a", at=3000)
        self.assertEqual(self.search("replaced"), [])

    def test_a_change_of_the_same_length_mid_transcript_is_indexed_anew(self) -> None:
        filler = [said("user", f"filler {n} " + "x" * 90) for n in range(100)]
        path = self.write("a", *filler, said("user", "walrus"), *filler)
        self.assertEqual(self.search("walrus"), ["a"])
        path.write_bytes(path.read_bytes().replace(b"walrus", b"badger"))
        os.utime(path, (2000, 2000))
        self.assertEqual(self.search("walrus"), [])
        self.assertEqual(self.search("badger"), ["a"])

    def test_a_new_title_in_omps_title_line_does_not_reread_the_transcript(self) -> None:
        def slot(title: str) -> bytes:
            return (json.dumps({"type": "title", "title": title}, separators=(",", ":")).ljust(99) + "\n").encode()

        path = self.write("a", said("user", "body"))
        path.write_bytes(slot("Before") + path.read_bytes())
        self.assertEqual(self.search("before body"), ["a"])
        path.write_bytes(slot("After") + path.read_bytes()[100:])
        os.utime(path, (2000, 2000))
        with mock.patch.object(history_search._Transcript, "_say") as say:
            self.assertEqual(self.search("after body"), ["a"])
            say.assert_not_called()
        self.assertEqual(self.search("before"), [])

    def test_a_removed_transcript_leaves_the_index(self) -> None:
        path = self.write("a", said("user", "secretword"))
        self.write("b", said("user", "hello"))
        self.assertEqual(self.search("secretword"), ["a"])
        path.unlink()
        self.assertEqual(self.search("secretword"), [])
        con = history_search._connect(self.state / history_search.DB_NAME, self.fts5, create=False)
        self.addCleanup(con.close)
        self.assertEqual(con.execute("SELECT COUNT(*) FROM passages").fetchone(), (1,))
        self.assertEqual(con.execute("SELECT COUNT(*) FROM sessions").fetchone(), (1,))

    def test_a_search_over_budget_answers_with_the_newest_and_goes_on(self) -> None:
        for i in range(3):
            self.write(f"s{i}", *(said("user", f"walrus {n} " + "x" * 90) for n in range(4)), at=100 + i)
        with (mock.patch.object(history_search, "BUDGET_SECONDS", 0.0),
              mock.patch.object(history_search, "_BLOCK_BYTES", 300)):
            seen = []
            for _ in range(100):  # one block a call, less than one transcript
                hits, searched, pending = self.raw("walrus")
                self.assertEqual(searched + pending, 3)
                seen.append(([h.session.sid for h in hits], pending))
                if not pending:
                    break
        self.assertEqual(seen[0], (["s2"], 3))
        self.assertIn((["s2", "s1"], 2), [(sorted(hits, reverse=True), left) for hits, left in seen])
        self.assertEqual((sorted(seen[-1][0]), seen[-1][1]), (["s0", "s1", "s2"], 0))
        self.assertEqual(sorted(self.search("walrus 3")), ["s0", "s1", "s2"])

    def test_a_transcript_that_can_not_be_read_is_not_waited_for(self) -> None:
        self.write("a", said("user", "word"))
        self.write("b", said("user", "word"))
        opened = open

        def refuse(path: object, *args: object, **kwargs: object) -> object:
            if str(path).endswith("a.jsonl"):
                raise PermissionError
            return opened(path, *args, **kwargs)

        with mock.patch("builtins.open", refuse):
            self.assertEqual(self.search("word"), ["b"])

    def test_a_very_long_session_keeps_both_ends(self) -> None:
        with (mock.patch.object(history_search, "PASSAGE_CHARS", 20),
              mock.patch.object(history_search, "HEAD_PASSAGES", 2),
              mock.patch.object(history_search, "TAIL_PASSAGES", 2)):
            path = self.write("a", *(said("user", f"word{n:02} " + "y" * 12) for n in range(10)))

            def kept() -> list[int]:
                return [n for n in range(13) if self.search(f"word{n:02}")]

            self.assertEqual(kept(), [0, 1, 8, 9])
            with path.open("a") as out:
                for n in range(10, 13):
                    out.write(json.dumps(said("user", f"word{n:02} " + "y" * 12)) + "\n")
            self.assertEqual(kept(), [0, 1, 11, 12])

    def test_a_corrupt_or_foreign_index_is_built_again(self) -> None:
        self.write("a", said("user", "word"))
        self.assertEqual(self.search("word"), ["a"])
        db = self.state / history_search.DB_NAME
        db.write_bytes(b"not a database" * 100)
        self.assertEqual(self.search("word"), ["a"])
        data = bytearray(db.read_bytes())
        data[4096:] = b"\xff" * (len(data) - 4096)
        db.write_bytes(data)
        self.assertEqual(self.search("word"), ["a"])
        with mock.patch.object(history_search, "_VERSION", 99):
            self.assertEqual(self.search("word"), ["a"])

    def test_a_full_disk_keeps_the_index(self) -> None:
        self.write("a", said("user", "word"))
        self.assertEqual(self.search("word"), ["a"])
        full = sqlite3.OperationalError("database or disk is full")
        with mock.patch.object(history_search, "_update", side_effect=full), self.assertRaises(sqlite3.OperationalError):
            self.raw("word")
        with mock.patch.object(history_search, "_index_transcript") as read:
            self.assertEqual(self.search("word"), ["a"])
            read.assert_not_called()

    def test_while_another_call_indexes_a_search_reads_what_is_there(self) -> None:
        self.write("a", said("user", "word"))
        self.state.mkdir()
        with open(self.state / (history_search.DB_NAME + ".lock"), "a") as held:
            state_paths.lock(held)
            self.assertEqual(self.raw("word"), ([], 0, 1))
        self.assertEqual(self.search("word"), ["a"])
        self.write("b", said("user", "word"))
        with open(self.state / (history_search.DB_NAME + ".lock"), "a") as held:
            state_paths.lock(held)
            con = history_search._connect(self.state / history_search.DB_NAME, self.fts5, create=False)
            self.addCleanup(con.close)
            con.execute("BEGIN IMMEDIATE")
            started = time.monotonic()
            hits, searched, pending = self.raw("word")
            self.assertLess(time.monotonic() - started, 2)
            self.assertEqual(([h.session.sid for h in hits], searched, pending), (["a"], 1, 1))

    def test_the_index_is_private_and_replaces_the_former_one(self) -> None:
        self.state.mkdir()
        former = self.state / "history-index.json"
        former.write_text("{}")
        self.write("a", said("user", "word"))
        self.search("word")
        self.assertFalse(former.exists())
        if os.name == "posix":
            for path in self.state.iterdir():
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600, path.name)


class SearchWithoutFts5Tests(SearchTests):
    """The same answers where Python's SQLite was built without FTS5."""

    fts5 = False


class SnippetTests(unittest.TestCase):
    def test_an_excerpt_shows_the_place_with_most_words(self) -> None:
        passage = "alpha " + "x " * 200 + "then alpha\nmeets beta here " + "y " * 200
        shown = history_search.snippet(passage, "beta alpha")
        self.assertEqual(shown[1::2], ["alpha", "beta"])
        self.assertTrue(shown[0].startswith("…") and shown[-1].endswith("…"))
        self.assertIn("then alpha meets beta here", "".join(shown))
        self.assertLess(len("".join(shown)), 250)
        self.assertEqual(history_search.snippet(passage, "gamma"), [])


if __name__ == "__main__":
    unittest.main()
