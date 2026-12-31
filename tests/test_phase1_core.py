#!/usr/bin/env python3
"""Phase 1 (core extension) tests per design issue #9 §9."""
from __future__ import annotations

import json
import os
import random
import shutil
import sqlite3
import stat
import sys
import tempfile
import unittest
from io import StringIO
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

import md_kb as mkb  # noqa: E402


class Phase1CoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = os.path.join(self.tmp, "index.db")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write(self, rel: str, content: str, base: str | None = None) -> str:
        root = base if base is not None else self.tmp
        path = os.path.join(root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        return path

    def test_schema_v2_and_orphan_free_after_sync_update(self):
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        self._write("a.md", "# A\n\n## S\n\none\n", base=src)
        mkb.build(src, self.db, "generic")
        con = sqlite3.connect(self.db)
        self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], 2)
        con.close()
        self._write("a.md", "# A\n\n## S\n\ntwo\n", base=src)
        mkb.sync(src, self.db, "generic")
        con = sqlite3.connect(self.db)
        orphans = con.execute(
            "SELECT COUNT(*) FROM sections_fts f "
            "LEFT JOIN sections s ON s.id=f.rowid WHERE s.id IS NULL"
        ).fetchone()[0]
        self.assertEqual(orphans, 0)
        bodies = [r[0] for r in con.execute("SELECT body FROM sections")]
        self.assertTrue(any("two" in b for b in bodies))
        con.close()

    def test_section_id_not_reused_after_replace(self):
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        self._write("a.md", "## A\n\nx\n", base=src)
        mkb.build(src, self.db, "generic")
        con = sqlite3.connect(self.db)
        old_id = con.execute("SELECT id FROM sections").fetchone()[0]
        con.close()
        self._write("a.md", "## B\n\ny\n", base=src)
        mkb.sync(src, self.db, "generic")
        con = sqlite3.connect(self.db)
        new_id = con.execute("SELECT id FROM sections").fetchone()[0]
        self.assertGreater(new_id, old_id)
        self.assertIsNone(con.execute("SELECT 1 FROM sections WHERE id=?", (old_id,)).fetchone())
        con.close()

    def test_new_db_mode_0o600(self):
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        self._write("2026-01-01.md", "## A\n\nx\n", base=src)
        mkb.build(src, self.db, "daily")
        mode = os.stat(self.db).st_mode & 0o777
        self.assertEqual(mode, 0o600)

    def test_user_version_99_not_overwritten(self):
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        mkb.build(src, self.db, "generic")
        con = sqlite3.connect(self.db)
        con.execute("PRAGMA user_version = 99")
        con.commit()
        con.close()
        with self.assertRaises(mkb.MDKBError):
            mkb.sync(src, self.db, "generic")

    def test_non_sqlite_target_rejected(self):
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        self._write("a.md", "## A\n\nx\n", base=src)
        bad = os.path.join(self.tmp, "notdb.txt")
        with open(bad, "w") as f:
            f.write("plain text\n")
        with self.assertRaises(mkb.MDKBError):
            mkb.build(src, bad, "generic")

    def test_sync_checksum_detects_same_mtime_size_change(self):
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        p = self._write("a.md", "## A\n\nv1\n", base=src)
        mkb.build(src, self.db, "generic")
        with open(p, "w", encoding="utf-8") as f:
            f.write("## A\n\nv2\n")
        st = os.stat(p)
        os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
        out = mkb.sync(src, self.db, "generic")
        self.assertEqual(out["updated"], 1)
        out2 = mkb.sync(src, self.db, "generic", checksum=True)
        self.assertEqual(out2["unchanged"], 1)

    def test_sync_zero_write_shortcut(self):
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        self._write("a.md", "## A\n\nx\n", base=src)
        mkb.build(src, self.db, "generic")
        before = os.path.getmtime(self.db)
        out = mkb.sync(src, self.db, "generic")
        self.assertEqual(out["added"], 0)
        self.assertEqual(out["updated"], 0)
        self.assertEqual(out["deleted"], 0)
        after = os.path.getmtime(self.db)
        self.assertEqual(before, after)

    def test_daily_skips_prefix_filename_invalid_date_null(self):
        root = os.path.join(self.tmp, "daily")
        os.makedirs(root)
        self._write("2026-01-15-note.md", "## X\n\nnope\n", base=root)
        self._write("2026-02-30.md", "## Bad\n\nbad\n", base=root)
        self._write("2026-01-16.md", "## Ok\n\nok\n", base=root)
        out = mkb.build(root, self.db, "daily")
        self.assertEqual(out["files"], 2)
        con = sqlite3.connect(self.db)
        paths = {r[0] for r in con.execute("SELECT path FROM docs")}
        self.assertIn("2026-02-30.md", paths)
        self.assertNotIn("2026-01-15-note.md", paths)
        d = con.execute("SELECT date FROM docs WHERE path='2026-02-30.md'").fetchone()[0]
        self.assertIsNone(d)
        con.close()

    def test_search_source_and_date_filters(self):
        cfg_path = os.path.join(self.tmp, "md-kb.json")
        d1 = os.path.join(self.tmp, "s1")
        d2 = os.path.join(self.tmp, "s2")
        os.makedirs(d1)
        os.makedirs(d2)
        self._write("2026-01-10.md", "## A\n\nneedle alpha\n", base=d1)
        self._write("b.md", "## B\n\nneedle beta\n", base=d2)
        with open(cfg_path, "w") as f:
            json.dump(
                {
                    "db": self.db,
                    "sources": [
                        {"name": "one", "path": d1, "profile": "daily"},
                        {"name": "two", "path": d2, "profile": "generic"},
                    ],
                },
                f,
            )
        mkb.build(config=cfg_path)
        hits = mkb.search(self.db, "needle", source="two")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["source"], "two")
        hits2 = mkb.search(
            self.db,
            "needle",
            source="one",
            date_from="2026-01-10",
            date_to="2026-01-10",
        )
        self.assertEqual(len(hits2), 1)
        self.assertEqual(hits2[0].get("source"), "one")
        with self.assertRaises(mkb.MDKBError):
            mkb.search(self.db, "x", date_from="2026-01-11", date_to="2026-01-01")

    def test_load_config_rejects_unknown_keys_and_overlap(self):
        p = os.path.join(self.tmp, "c.json")
        a = os.path.join(self.tmp, "a")
        b = os.path.join(self.tmp, "a", "nested")
        os.makedirs(b)
        with open(p, "w") as f:
            json.dump(
                {
                    "db": self.db,
                    "sources": [
                        {"name": "a", "path": a, "profile": "generic"},
                        {"name": "b", "path": b, "profile": "generic"},
                    ],
                },
                f,
            )
        with self.assertRaises(mkb.MDKBError):
            mkb.load_config(p)
        with open(p, "w") as f:
            json.dump({"db": self.db, "sources": [], "oops": 1}, f)
        with self.assertRaises(mkb.MDKBError):
            mkb.load_config(p)

    def test_optional_source_skipped_in_build_config(self):
        miss = os.path.join(self.tmp, "missing")
        ok = os.path.join(self.tmp, "ok")
        os.makedirs(ok)
        self._write("x.md", "## X\n\nok\n", base=ok)
        cfg = os.path.join(self.tmp, "c.json")
        with open(cfg, "w") as f:
            json.dump(
                {
                    "db": self.db,
                    "sources": [
                        {
                            "name": "gone",
                            "path": miss,
                            "profile": "generic",
                            "optional": True,
                        },
                        {"name": "here", "path": ok, "profile": "generic"},
                    ],
                },
                f,
            )
        out = mkb.build(config=cfg)
        self.assertEqual(len(out["skipped_sources"]), 1)
        self.assertEqual(out["skipped_sources"][0]["reason"], "missing_root")

    def test_agent_docs_default_include(self):
        repo = os.path.join(self.tmp, "repo")
        os.makedirs(repo)
        self._write("AGENTS.md", "# Root\n\n## R\n\nroot agent\n", base=repo)
        self._write(
            ".agents/rules/x.md",
            "# R\n\n## Rule\n\nrule hit\n",
            base=repo,
        )
        self._write(
            ".cursor/rules/r.mdc",
            "---\nalwaysApply: true\nglobs: [\"**/*.ts\"]\n---\n\n## C\n\ncursor rule\n",
            base=repo,
        )
        self._write(".agents/skills/s/SKILL.md", "## S\n\nskip\n", base=repo)
        os.makedirs(os.path.join(repo, ".git"), exist_ok=True)
        self._write(".git/config", "git\n", base=repo)
        mkb.build(repo, self.db, "agent-docs")
        con = sqlite3.connect(self.db)
        paths = {r[0] for r in con.execute("SELECT path FROM docs")}
        con.close()
        self.assertIn("AGENTS.md", paths)
        self.assertTrue(any(".agents/rules/" in p for p in paths))
        self.assertTrue(any(p.endswith(".mdc") for p in paths))
        self.assertFalse(any(".agents/skills/" in p for p in paths))
        self.assertFalse(any(".git/" in p for p in paths))

    def test_frontmatter_flow_array_and_inline_comment(self):
        meta, _, _ = mkb.parse_frontmatter_and_body(
            '---\nalwaysApply: true # note\nglobs: ["**/*.ts", "**/*.tsx"]\n---\n'
        )
        self.assertTrue(meta["alwaysApply"])
        self.assertEqual(meta["globs"], ["**/*.ts", "**/*.tsx"])
        meta2, _, _ = mkb.parse_frontmatter_and_body(
            '---\nurl: https://example.com#anchor\n---\n'
        )
        self.assertEqual(meta2["url"], "https://example.com#anchor")

    def test_library_build_no_stdout(self):
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        self._write("a.md", "## A\n\nx\n", base=src)
        buf = StringIO()
        with mock.patch.object(sys, "stdout", buf):
            mkb.build(src, self.db, "generic")
        self.assertEqual(buf.getvalue(), "")

    def test_glob_double_star(self):
        self.assertTrue(mkb._glob_path_match("docs/**/*.md", "docs/a/b.md"))
        self.assertTrue(mkb._glob_path_match(".agents/rules/**/*.md", ".agents/rules/a.md"))
        self.assertFalse(mkb._glob_path_match("docs/**/*.md", "other/x.md"))

    def test_v1_db_sync_triggers_rebuild_to_v2_with_0o600(self):
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        self._write("a.md", "# T\n\n## S\n\none\n", base=src)
        con = sqlite3.connect(self.db)
        con.executescript(
            """
            PRAGMA foreign_keys = ON;
            CREATE TABLE docs (
                id INTEGER PRIMARY KEY,
                path TEXT UNIQUE NOT NULL,
                title TEXT NOT NULL,
                date TEXT,
                meta TEXT
            );
            CREATE TABLE sections (
                id INTEGER PRIMARY KEY,
                doc_id INTEGER NOT NULL REFERENCES docs(id) ON DELETE CASCADE,
                title TEXT NOT NULL,
                start_line INTEGER NOT NULL,
                end_line INTEGER NOT NULL,
                body TEXT NOT NULL
            );
            CREATE VIRTUAL TABLE sections_fts USING fts5(
                title, body, tokenize='trigram'
            );
            PRAGMA user_version = 1;
            """
        )
        con.execute(
            "INSERT INTO docs(id,path,title,date,meta) VALUES(1,'a.md','T',NULL,'{}')"
        )
        con.execute(
            "INSERT INTO sections(doc_id,title,start_line,end_line,body) "
            "VALUES(1,'S',3,4,'one')"
        )
        con.execute(
            "INSERT INTO sections_fts(rowid, title, body) VALUES(1,'S','one')"
        )
        con.commit()
        con.close()
        os.chmod(self.db, 0o644)
        mkb.sync(src, self.db, "generic")
        self.assertEqual(os.stat(self.db).st_mode & 0o777, 0o600)
        con2 = sqlite3.connect(self.db)
        self.assertEqual(con2.execute("PRAGMA user_version").fetchone()[0], 2)
        self.assertGreater(
            con2.execute("SELECT COUNT(*) FROM sections").fetchone()[0], 0
        )
        con2.close()

    def test_v2_explicit_build_preserves_existing_db_mode(self):
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        self._write("a.md", "## A\n\nx\n", base=src)
        mkb.build(src, self.db, "generic")
        os.chmod(self.db, 0o644)
        mkb.build(src, self.db, "generic")
        self.assertEqual(os.stat(self.db).st_mode & 0o777, 0o644)

    def test_build_config_mutex_rejected(self):
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        cfg = os.path.join(self.tmp, "c.json")
        with open(cfg, "w") as f:
            json.dump(
                {"db": self.db, "sources": [{"name": "x", "path": src, "profile": "generic"}]},
                f,
            )
        with self.assertRaises(mkb.MDKBError):
            mkb.build(src, self.db, "generic", config=cfg)

    def test_sync_partial_source_leaves_other_sources(self):
        d1 = os.path.join(self.tmp, "s1")
        d2 = os.path.join(self.tmp, "s2")
        os.makedirs(d1)
        os.makedirs(d2)
        self._write("only.md", "## A\n\nalpha\n", base=d1)
        self._write("only.md", "## B\n\nbeta\n", base=d2)
        cfg = os.path.join(self.tmp, "c.json")
        with open(cfg, "w") as f:
            json.dump(
                {
                    "db": self.db,
                    "sources": [
                        {"name": "one", "path": d1, "profile": "generic"},
                        {"name": "two", "path": d2, "profile": "generic"},
                    ],
                },
                f,
            )
        mkb.build(config=cfg)
        self._write("only.md", "## A\n\nalpha changed\n", base=d1)
        mkb.sync(config=cfg, source="one")
        con = sqlite3.connect(self.db)
        b1 = con.execute(
            "SELECT body FROM sections s JOIN docs d ON d.id=s.doc_id "
            "WHERE d.source='one'"
        ).fetchone()[0]
        b2 = con.execute(
            "SELECT body FROM sections s JOIN docs d ON d.id=s.doc_id "
            "WHERE d.source='two'"
        ).fetchone()[0]
        con.close()
        self.assertIn("changed", b1)
        self.assertIn("beta", b2)

    def test_optional_false_missing_root_errors_on_sync_config(self):
        miss = os.path.join(self.tmp, "missing")
        ok = os.path.join(self.tmp, "ok")
        ok2 = os.path.join(self.tmp, "ok2")
        os.makedirs(ok)
        os.makedirs(ok2)
        self._write("x.md", "## X\n\nx\n", base=ok)
        self._write("y.md", "## Y\n\ny\n", base=ok2)
        cfg = os.path.join(self.tmp, "c.json")
        with open(cfg, "w") as f:
            json.dump(
                {
                    "db": self.db,
                    "sources": [
                        {"name": "gone", "path": miss, "profile": "generic"},
                        {"name": "here", "path": ok, "profile": "generic"},
                    ],
                },
                f,
            )
        cfg2 = os.path.join(self.tmp, "c2.json")
        with open(cfg2, "w") as f:
            json.dump(
                {
                    "db": self.db,
                    "sources": [
                        {"name": "gone", "path": ok2, "profile": "generic"},
                        {"name": "here", "path": ok, "profile": "generic"},
                    ],
                },
                f,
            )
        mkb.build(config=cfg2)
        shutil.rmtree(ok2)
        with open(cfg2, "w") as f:
            json.dump(
                {
                    "db": self.db,
                    "sources": [
                        {"name": "gone", "path": ok2, "profile": "generic"},
                        {"name": "here", "path": ok, "profile": "generic"},
                    ],
                },
                f,
            )
        with self.assertRaises(mkb.MDKBError):
            mkb.sync(config=cfg2)

    def test_build_config_all_optional_missing_errors(self):
        miss = os.path.join(self.tmp, "nope")
        cfg = os.path.join(self.tmp, "c.json")
        with open(cfg, "w") as f:
            json.dump(
                {
                    "db": self.db,
                    "sources": [
                        {
                            "name": "gone",
                            "path": miss,
                            "profile": "generic",
                            "optional": True,
                        },
                    ],
                },
                f,
            )
        with self.assertRaises(mkb.MDKBError):
            mkb.build(config=cfg)

    def test_frontmatter_block_scalar_chomping(self):
        text = (
            "---\n"
            "desc: |-\n"
            "  line one\n"
            "  line two\n"
            "plain: |\n"
            "  x\n"
            "---\n"
        )
        meta, _, n = mkb.parse_frontmatter_and_body(text)
        self.assertGreater(n, 0)
        self.assertEqual(meta["desc"], "line one\nline two")
        self.assertEqual(meta["plain"], "x\n")

    def test_claude_memory_filename_date_extraction(self):
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        self._write("2026-03-01-note.md", "## A\n\nhit\n", base=src)
        self._write("2026-03-0150.md", "## B\n\nnope\n", base=src)
        mkb.build(src, self.db, "claude-memory")
        con = sqlite3.connect(self.db)
        d1 = con.execute(
            "SELECT date FROM docs WHERE path='2026-03-01-note.md'"
        ).fetchone()[0]
        d2 = con.execute(
            "SELECT date FROM docs WHERE path='2026-03-0150.md'"
        ).fetchone()[0]
        con.close()
        self.assertEqual(d1, "2026-03-01")
        self.assertIsNone(d2)

    def test_search_source_empty_string_omits_source_field(self):
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        self._write("a.md", "## A\n\nneedle\n", base=src)
        mkb.build(src, self.db, "generic")
        with_filter = mkb.search(self.db, "needle", source="")
        plain = mkb.search(self.db, "needle")
        self.assertEqual(len(with_filter), 1)
        self.assertEqual(len(plain), 1)
        self.assertNotIn("source", with_filter[0])
        self.assertNotIn("source", plain[0])

    def test_bulk_section_replace_no_fts_orphans(self):
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        lines = ["# Big\n"]
        for i in range(120):
            lines.append(f"## Sec{i}\n\nbody {i}\n")
        self._write("big.md", "".join(lines), base=src)
        mkb.build(src, self.db, "generic")
        lines2 = ["# Big\n", "## Only\n\nsolo\n"]
        self._write("big.md", "".join(lines2), base=src)
        mkb.sync(src, self.db, "generic")
        con = sqlite3.connect(self.db)
        orphans = con.execute(
            "SELECT COUNT(*) FROM sections_fts f "
            "LEFT JOIN sections s ON s.id=f.rowid WHERE s.id IS NULL"
        ).fetchone()[0]
        self.assertEqual(orphans, 0)
        titles = {r[0] for r in con.execute("SELECT title FROM sections")}
        con.close()
        self.assertIn("Only", titles)
        self.assertLessEqual(len(titles), 2)

    def test_frontmatter_fuzz_property(self):
        rng = random.Random(20261231)
        for _ in range(500):
            lines = ["---"]
            nkeys = rng.randint(0, 6)
            for k in range(nkeys):
                lines.append(f"k{k}: {rng.randint(0, 9)}")
            if rng.random() < 0.1:
                lines.append("globs: []")
            if rng.random() < 0.1:
                lines.append('g: ["a", "b"]')
            lines.append("---")
            body_lines = rng.randint(0, 5)
            for _b in range(body_lines):
                lines.append(f"body line {rng.randint(0, 99)}")
            text = "\n".join(lines) + "\n"
            try:
                meta, body, n = mkb.parse_frontmatter_and_body(text)
            except Exception as e:
                self.fail(f"parser raised: {e}")
            self.assertGreaterEqual(n, 0)
            self.assertLessEqual(n, len(text.splitlines()))
            if n:
                self.assertTrue(meta)


if __name__ == "__main__":
    unittest.main()