#!/usr/bin/env python3
"""Phase 1 (core extension) tests per design issue #9 §9."""
from __future__ import annotations

import fcntl
import json
import os
import random
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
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
        st_before = os.stat(p)
        with open(p, "w", encoding="utf-8") as f:
            f.write("## A\n\nv2\n")
        os.utime(p, ns=(st_before.st_atime_ns, st_before.st_mtime_ns))
        out = mkb.sync(src, self.db, "generic", checksum=False)
        self.assertEqual(out["unchanged"], 1)
        self.assertEqual(out["updated"], 0)
        out2 = mkb.sync(src, self.db, "generic", checksum=True)
        self.assertEqual(out2["updated"], 1)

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
            roll = rng.random()
            if roll < 0.08:
                lines.append('globs: ["app/[id]/page.tsx", "lib/*.ts"]')
            elif roll < 0.16:
                lines.append("globs: []")
            elif roll < 0.22:
                lines.append('g: ["a", "b"]')
            elif roll < 0.28:
                lines.append("globs: [[a, b]]")
            elif roll < 0.34:
                lines.extend(["desc: |+", "  line", ""])
            if rng.random() < 0.05:
                lines.append('bad: ["unclosed]')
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
            if 'globs: ["app/[id]/page.tsx"' in text and "unclosed" not in text:
                self.assertEqual(
                    meta.get("globs"),
                    ["app/[id]/page.tsx", "lib/*.ts"],
                )


class Phase1ReviewFixTests(unittest.TestCase):
    """§9 gaps closed after adversarial review round 1."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = os.path.join(self.tmp, "index.db")
        self.py = sys.executable
        self.script = str(REPO / "md_kb.py")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write(self, rel: str, content: str, base: str | None = None) -> str:
        root = base if base is not None else self.tmp
        path = os.path.join(root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        return path

    def test_sync_config_creates_db_when_missing(self):
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        self._write("a.md", "## A\n\nhello\n", base=src)
        cfg = os.path.join(self.tmp, "c.json")
        with open(cfg, "w") as f:
            json.dump(
                {
                    "db": self.db,
                    "sources": [
                        {"name": "s1", "path": src, "profile": "generic"}
                    ],
                },
                f,
            )
        out = mkb.sync(config=cfg)
        self.assertEqual(out["mode"], "full")
        self.assertTrue(os.path.isfile(self.db))

    def test_build_config_rejects_symlink_db_path(self):
        victim = os.path.join(self.tmp, "victim.db")
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        self._write("a.md", "## A\n\nx\n", base=src)
        mkb.build(src, victim, "generic")
        link = os.path.join(self.tmp, "link.db")
        os.symlink(victim, link)
        cfg = os.path.join(self.tmp, "c.json")
        with open(cfg, "w") as f:
            json.dump(
                {
                    "db": link,
                    "sources": [
                        {"name": "s1", "path": src, "profile": "generic"}
                    ],
                },
                f,
            )
        with self.assertRaises(mkb.MDKBError):
            mkb.build(config=cfg)

    def test_multisource_search_includes_source_when_unfiltered(self):
        s1 = os.path.join(self.tmp, "s1")
        s2 = os.path.join(self.tmp, "s2")
        os.makedirs(s1)
        os.makedirs(s2)
        self._write("a.md", "## A\n\nneedle one\n", base=s1)
        self._write("b.md", "## B\n\nneedle two\n", base=s2)
        cfg = os.path.join(self.tmp, "c.json")
        with open(cfg, "w") as f:
            json.dump(
                {
                    "db": self.db,
                    "sources": [
                        {"name": "alpha", "path": s1, "profile": "generic"},
                        {"name": "beta", "path": s2, "profile": "generic"},
                    ],
                },
                f,
            )
        mkb.build(config=cfg)
        hits = mkb.search(self.db, "needle")
        self.assertEqual(len(hits), 2)
        sources = {h["source"] for h in hits}
        self.assertEqual(sources, {"alpha", "beta"})
        hits_like = mkb.search(self.db, "ne")
        self.assertTrue(all("source" in h for h in hits_like))

    def _start_flock_barrier_workers(self, n: int, body: str) -> list[str]:
        lockfile = os.path.join(self.tmp, "sync.lock")
        ready = os.path.join(self.tmp, "sync.ready")
        open(lockfile, "w").close()
        open(ready, "w").close()
        script = (
            f"""
import fcntl, os, sys
sys.path.insert(0, {str(REPO)!r})
with open({ready!r}, "a") as _rf:
    _rf.write("w")
    _rf.flush()
    os.fsync(_rf.fileno())
with open({lockfile!r}, "w") as _lf:
    fcntl.flock(_lf.fileno(), fcntl.LOCK_EX)
"""
            + body
        )
        lf = open(lockfile, "w")
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        procs = [
            subprocess.Popen(
                [self.py, "-c", script],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for _ in range(n)
        ]
        deadline = time.time() + 30.0
        while os.path.getsize(ready) < n and time.time() < deadline:
            time.sleep(0.01)
        self.assertGreaterEqual(
            os.path.getsize(ready),
            n,
            "workers did not reach flock before parent release",
        )
        fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
        lf.close()
        outs: list[str] = []
        for p in procs:
            out, err = p.communicate(timeout=120)
            self.assertEqual(p.returncode, 0, err)
            outs.append(out.strip())
        return outs

    def test_parallel_sync_no_integrity_error(self):
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        mkb.build(src, self.db, "generic")
        for i in range(80):
            self._write(
                f"f{i:03d}.md",
                f"## H{i}\n\n" + ("word " * 50) + "\n",
                base=src,
            )
        body = f"""
import md_kb as m
try:
    r = m.sync({src!r}, {self.db!r}, "generic")
    print("OK", r["added"], r["updated"], r["deleted"], r["unchanged"], r["files"])
except Exception as e:
    print("ERR", type(e).__name__, e)
"""
        lines = self._start_flock_barrier_workers(2, body)
        for line in lines:
            self.assertTrue(line.startswith("OK "), line)
        added_sum = sum(int(line.split()[1]) for line in lines)
        self.assertEqual(added_sum, 80)
        con = sqlite3.connect(self.db)
        self.assertEqual(con.execute("SELECT COUNT(*) FROM docs").fetchone()[0], 80)
        con.close()

    def test_sync_batch_commit_survives_midway_failure(self):
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        mkb.build(src, self.db, "generic")
        for i in range(65):
            self._write(f"f{i:03d}.md", f"## H{i}\n\nbody\n", base=src)
        orig = mkb._apply_doc_change
        count = [0]

        def fail_at_55(*a, **kw):
            count[0] += 1
            if count[0] == 55:
                raise RuntimeError("injected")
            return orig(*a, **kw)

        with mock.patch.object(mkb, "_apply_doc_change", side_effect=fail_at_55):
            with self.assertRaises(RuntimeError):
                mkb.sync(src, self.db, "generic")
        con = sqlite3.connect(self.db)
        n = con.execute("SELECT COUNT(*) FROM docs").fetchone()[0]
        con.close()
        self.assertEqual(n, 50)
        out = mkb.sync(src, self.db, "generic")
        self.assertEqual(out["added"], 15)
        con = sqlite3.connect(self.db)
        self.assertEqual(con.execute("SELECT COUNT(*) FROM docs").fetchone()[0], 65)
        con.close()

    def test_sync_busy_then_recovers(self):
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        self._write("a.md", "## A\n\nhello\n", base=src)
        mkb.build(src, self.db, "generic")
        self._write("b.md", "## B\n\nworld\n", base=src)
        locker = sqlite3.connect(self.db, isolation_level=None)
        locker.execute("BEGIN EXCLUSIVE")
        with mock.patch.object(mkb, "_BUSY_TIMEOUT_MS", 80):
            with self.assertRaises(mkb.MDKBError) as ctx:
                mkb.sync(src, self.db, "generic")
        self.assertIn("busy", str(ctx.exception).lower())
        locker.execute("ROLLBACK")
        locker.close()
        out = mkb.sync(src, self.db, "generic")
        self.assertEqual(out["added"], 1)

    def test_touch_only_updates_mtime_counts_unchanged(self):
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        p = self._write("a.md", "## A\n\nhello\n", base=src)
        mkb.build(src, self.db, "generic")
        st = os.stat(p)
        os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
        out = mkb.sync(src, self.db, "generic")
        self.assertEqual(out["unchanged"], 1)
        self.assertEqual(out["updated"], 0)

    def test_last_updated_at_only_for_changed_sources(self):
        s1 = os.path.join(self.tmp, "s1")
        s2 = os.path.join(self.tmp, "s2")
        os.makedirs(s1)
        os.makedirs(s2)
        self._write("a.md", "## A\n\none\n", base=s1)
        self._write("b.md", "## B\n\ntwo\n", base=s2)
        cfg = os.path.join(self.tmp, "c.json")
        with open(cfg, "w") as f:
            json.dump(
                {
                    "db": self.db,
                    "sources": [
                        {"name": "s1", "path": s1, "profile": "generic"},
                        {"name": "s2", "path": s2, "profile": "generic"},
                    ],
                },
                f,
            )
        mkb.build(config=cfg)
        con = sqlite3.connect(self.db)
        con.execute(
            "UPDATE sources SET last_updated_at = '2020-01-01T00:00:00Z'"
        )
        con.commit()
        s2_before = con.execute(
            "SELECT last_updated_at FROM sources WHERE name='s2'"
        ).fetchone()[0]
        con.close()
        self._write("a.md", "## A\n\none modified\n", base=s1)
        mkb.sync(config=cfg)
        con = sqlite3.connect(self.db)
        s1_after = con.execute(
            "SELECT last_updated_at FROM sources WHERE name='s1'"
        ).fetchone()[0]
        s2_after = con.execute(
            "SELECT last_updated_at FROM sources WHERE name='s2'"
        ).fetchone()[0]
        con.close()
        self.assertNotEqual(s1_after, "2020-01-01T00:00:00Z")
        self.assertEqual(s2_after, s2_before)

    def test_empty_source_root_drift_updates_sources_row(self):
        r1 = os.path.join(self.tmp, "r1")
        r2 = os.path.join(self.tmp, "r2")
        os.makedirs(r1)
        cfg = os.path.join(self.tmp, "c.json")
        with open(cfg, "w") as f:
            json.dump(
                {
                    "db": self.db,
                    "sources": [
                        {"name": "s1", "path": r1, "profile": "generic"}
                    ],
                },
                f,
            )
        mkb.build(config=cfg)
        os.makedirs(r2)
        with open(cfg, "w") as f:
            json.dump(
                {
                    "db": self.db,
                    "sources": [
                        {"name": "s1", "path": r2, "profile": "generic"}
                    ],
                },
                f,
            )
        mkb.sync(config=cfg)
        con = sqlite3.connect(self.db)
        stored = con.execute(
            "SELECT root FROM sources WHERE name='s1'"
        ).fetchone()[0]
        con.close()
        self.assertEqual(stored, os.path.realpath(r2))

    def test_agent_docs_uppercase_extensions(self):
        repo = os.path.join(self.tmp, "repo")
        os.makedirs(os.path.join(repo, ".cursor", "rules"), exist_ok=True)
        os.makedirs(os.path.join(repo, "docs"), exist_ok=True)
        self._write(".cursor/rules/UPPER.MDC", "## Up\n\nupper\n", base=repo)
        self._write("docs/guide.MD", "## G\n\nguide\n", base=repo)
        mkb.build(repo, self.db, "agent-docs")
        con = sqlite3.connect(self.db)
        paths = {r[0] for r in con.execute("SELECT path FROM docs")}
        con.close()
        self.assertIn("docs/guide.MD", paths)
        self.assertTrue(any(p.endswith("UPPER.MDC") for p in paths))

    def test_include_matches_root_readme_only(self):
        self.assertTrue(mkb._include_matches("README.md", "README.md"))
        self.assertTrue(mkb._include_matches("README.MD", "README.md"))
        self.assertFalse(mkb._include_matches("sub/README.md", "README.md"))

    def test_cli_sync_source_empty_rejected(self):
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        self._write("a.md", "## A\n\nhi\n", base=src)
        r = subprocess.run(
            [self.py, self.script, "sync", src, self.db, "--profile", "generic", "--source", ""],
            capture_output=True,
            text=True,
        )
        self.assertEqual(r.returncode, 2)
        self.assertIn("--source requires --config", r.stderr)

    def test_build_db_path_validates_suffix(self):
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        self._write("a.md", "## A\n\nhi\n", base=src)
        with self.assertRaises(mkb.MDKBError):
            mkb.build(src, os.path.join(self.tmp, "notdb.txt"), "generic")

    def test_load_config_extensions_normalized_in_json(self):
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        cfg = os.path.join(self.tmp, "c.json")
        with open(cfg, "w") as f:
            json.dump(
                {
                    "db": self.db,
                    "sources": [
                        {
                            "name": "s1",
                            "path": src,
                            "profile": "generic",
                            "extensions": [".MD"],
                        }
                    ],
                },
                f,
            )
        c = mkb.load_config(cfg)
        self.assertEqual(c.sources[0].extensions, (".md",))
        self.assertIn('".md"', c.sources[0].config_json)

    def test_frontmatter_adversarial_shapes_no_raise(self):
        cases = [
            (
                '---\nglobs: ["unclosed]\n---\n',
                lambda m: m.get("globs") == '["unclosed]',
            ),
            ("---\nglobs: [[a, b]]\n---\n", lambda m: m.get("globs") == "[[a, b]]"),
            (
                "---\ndesc: |+\n  hello\n\n\n---\n",
                lambda m: m.get("desc") == "hello\n\n\n",
            ),
            (
                "---\ndesc: >+\n  hello\n\n---\n",
                lambda m: m.get("desc") == "hello\n\n",
            ),
            (
                '---\nglobs: ["app/[id]/page.tsx", "lib/*.ts"]\n---\n',
                lambda m: m.get("globs")
                == ["app/[id]/page.tsx", "lib/*.ts"],
            ),
        ]
        for txt, check in cases:
            meta, _, n = mkb.parse_frontmatter_and_body(txt)
            self.assertIsInstance(meta, dict)
            self.assertGreaterEqual(n, 0)
            self.assertTrue(check(meta), meta)

    def test_sort_date_deterministic_with_source_tiebreak(self):
        s1 = os.path.join(self.tmp, "s1")
        s2 = os.path.join(self.tmp, "s2")
        os.makedirs(s1)
        os.makedirs(s2)
        self._write("same.md", "## S\n\nshared token\n", base=s1)
        self._write("same.md", "## S\n\nshared token\n", base=s2)
        cfg = os.path.join(self.tmp, "c.json")
        with open(cfg, "w") as f:
            json.dump(
                {
                    "db": self.db,
                    "sources": [
                        {
                            "name": "aaa",
                            "path": s1,
                            "profile": "generic",
                            "date_source": "none",
                        },
                        {
                            "name": "bbb",
                            "path": s2,
                            "profile": "generic",
                            "date_source": "none",
                        },
                    ],
                },
                f,
            )
        mkb.build(config=cfg)
        con = sqlite3.connect(self.db)
        con.execute("UPDATE docs SET date='2026-01-01' WHERE path='same.md'")
        con.commit()
        con.close()
        hits = mkb.search(self.db, "shared", sort="date")
        self.assertEqual([h["source"] for h in hits], ["aaa", "bbb"])

    def test_config_drift_profile_reparse_docs(self):
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        self._write(
            "2026-05-01-note.md",
            "---\nname: CustomMemTitle\ndate: 2026-05-01\n---\n\n## Sec\n\nhello\n",
            base=src,
        )
        cfg = os.path.join(self.tmp, "c.json")
        with open(cfg, "w") as f:
            json.dump(
                {
                    "db": self.db,
                    "sources": [
                        {
                            "name": "s1",
                            "path": src,
                            "profile": "generic",
                            "date_source": "none",
                        }
                    ],
                },
                f,
            )
        mkb.build(config=cfg)
        with open(cfg, "w") as f:
            json.dump(
                {
                    "db": self.db,
                    "sources": [
                        {
                            "name": "s1",
                            "path": src,
                            "profile": "claude-memory",
                            "date_source": "auto",
                        }
                    ],
                },
                f,
            )
        out = mkb.sync(config=cfg)
        self.assertEqual(out["updated"], 1)
        con = sqlite3.connect(self.db)
        title, dt = con.execute(
            "SELECT title, date FROM docs WHERE path=?",
            ("2026-05-01-note.md",),
        ).fetchone()
        con.close()
        self.assertEqual(title, "CustomMemTitle")
        self.assertEqual(dt, "2026-05-01")

    def test_touch_only_preserves_last_updated_at(self):
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        p = self._write("a.md", "## A\n\nhello\n", base=src)
        mkb.build(src, self.db, "generic")
        con = sqlite3.connect(self.db)
        con.execute(
            "UPDATE sources SET last_updated_at = '2020-01-01T00:00:00Z'"
        )
        con.commit()
        con.close()
        st = os.stat(p)
        os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
        mkb.sync(src, self.db, "generic")
        con = sqlite3.connect(self.db)
        lu = con.execute("SELECT last_updated_at FROM sources").fetchone()[0]
        con.close()
        self.assertEqual(lu, "2020-01-01T00:00:00Z")

    def test_parallel_sync_with_readonly_search(self):
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        self._write("a.md", "## A\n\nparallel keyword\n", base=src)
        mkb.build(src, self.db, "generic")
        self._write("b.md", "## B\n\nparallel keyword two\n", base=src)
        lockfile = os.path.join(self.tmp, "sync.lock")
        open(lockfile, "w").close()
        sync_code = f"""
import fcntl, os, sys
sys.path.insert(0, {str(REPO)!r})
import md_kb as m
with open({lockfile!r}, "w") as _lf:
    fcntl.flock(_lf.fileno(), fcntl.LOCK_EX)
m.sync({src!r}, {self.db!r}, "generic")
print("SYNC_DONE")
"""
        read_code = f"""
import sys
sys.path.insert(0, {str(REPO)!r})
import md_kb as m
for _ in range(30):
    m.search({self.db!r}, "keyword", limit=5)
print("READ_DONE")
"""
        lf = open(lockfile, "w")
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        ps = subprocess.Popen(
            [self.py, "-c", sync_code], stdout=subprocess.PIPE, text=True
        )
        pr = subprocess.Popen(
            [self.py, "-c", read_code], stdout=subprocess.PIPE, text=True
        )
        fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
        lf.close()
        out_s = ps.communicate(timeout=60)[0]
        out_r = pr.communicate(timeout=60)[0]
        self.assertIn("SYNC_DONE", out_s)
        self.assertIn("READ_DONE", out_r)

    def test_sync_batch_lock_midway_preserves_added_total(self):
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        mkb.build(src, self.db, "generic")
        for i in range(65):
            self._write(f"f{i:03d}.md", f"## H{i}\n\nbody\n", base=src)
        orig = mkb._apply_doc_change
        count = [0]
        fired = [False]

        def lock_once(*a, **kw):
            count[0] += 1
            if count[0] == 55 and not fired[0]:
                fired[0] = True
                raise sqlite3.OperationalError("database is locked")
            return orig(*a, **kw)

        with mock.patch.object(mkb, "_apply_doc_change", side_effect=lock_once):
            out = mkb.sync(src, self.db, "generic")
        self.assertEqual(out["added"], 65)
        self.assertEqual(out["unchanged"], 0)

    def test_sync_unchanged_independent_of_other_mutations(self):
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        for i in range(10):
            self._write(f"f{i:02d}.md", f"## H{i}\n\nbody {i}\n", base=src)
        mkb.build(src, self.db, "generic")
        for i in range(3):
            self._write(f"new{i:02d}.md", f"## N{i}\n\nnew {i}\n", base=src)
        out1 = mkb.sync(src, self.db, "generic")
        self.assertEqual(
            (out1["added"], out1["unchanged"], out1["files"]), (3, 10, 13)
        )
        for i in range(2):
            self._write(f"f{i:02d}.md", f"## H{i}\n\nupdated {i}\n", base=src)
        out2 = mkb.sync(src, self.db, "generic")
        self.assertEqual(
            (out2["updated"], out2["unchanged"], out2["files"]), (2, 11, 13)
        )
        for i in range(4):
            os.remove(os.path.join(src, f"f{i:02d}.md"))
        out3 = mkb.sync(src, self.db, "generic")
        self.assertEqual(
            (out3["deleted"], out3["unchanged"], out3["files"]), (4, 9, 9)
        )

    def test_block_scalar_chomping_matrix(self):
        text = "---\ndesc: |+\n  hello\n---\n"
        self.assertEqual(
            mkb.parse_frontmatter_and_body(text)[0]["desc"], "hello\n"
        )
        blanks = "---\ndesc: |+\n\n\n---\n"
        self.assertEqual(
            mkb.parse_frontmatter_and_body(blanks)[0]["desc"], "\n\n"
        )
        folded = "---\ndesc: >+\n  hello\n\n\n---\n"
        self.assertEqual(
            mkb.parse_frontmatter_and_body(folded)[0]["desc"], "hello\n\n\n"
        )
        for chomp, blanks, expected in (
            ("|", 0, "hello\n"),
            ("|-", 0, "hello"),
            ("|", 1, "hello\n"),
            (">", 0, "hello\n"),
            (">-", 0, "hello"),
            (">+", 0, "hello\n"),
            (">+", 1, "hello\n\n"),
            (">+", 2, "hello\n\n\n"),
            ("|+", 1, "hello\n\n"),
            ("|+", 2, "hello\n\n\n"),
        ):
            pad = "\n" * blanks
            text = f"---\nk: {chomp}\n  hello\n{pad}---\n"
            self.assertEqual(
                mkb.parse_frontmatter_and_body(text)[0]["k"],
                expected,
                msg=f"{chomp!r} blanks={blanks}",
            )
        for chomp, blanks, expected in (
            ("|+", 0, ""),
            (">+", 0, ""),
            ("|+", 1, "\n"),
            (">+", 1, "\n"),
            ("|+", 2, "\n\n"),
            (">+", 2, "\n\n"),
        ):
            pad = "\n" * blanks
            text = f"---\nk: {chomp}\n{pad}---\n"
            self.assertEqual(
                mkb.parse_frontmatter_and_body(text)[0]["k"],
                expected,
                msg=f"{chomp!r} blanks={blanks}",
            )

    def test_cli_config_empty_string_mutex(self):
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        self._write("a.md", "## A\n\nhello\n", base=src)
        for cmd in (
            ["build", src, self.db, "--profile", "generic", "--config", ""],
            ["sync", src, self.db, "--profile", "generic", "--config", ""],
        ):
            r = subprocess.run(
                [self.py, self.script, *cmd],
                capture_output=True,
                text=True,
            )
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)

    def test_sync_config_optional_missing_keeps_db_rows(self):
        present = os.path.join(self.tmp, "present")
        os.makedirs(present)
        self._write("a.md", "## A\n\nstay\n", base=present)
        missing = os.path.join(self.tmp, "gone")
        os.makedirs(missing)
        cfg = os.path.join(self.tmp, "c.json")
        with open(cfg, "w") as f:
            json.dump(
                {
                    "db": self.db,
                    "sources": [
                        {"name": "p", "path": present, "profile": "generic"},
                        {
                            "name": "m",
                            "path": missing,
                            "profile": "generic",
                            "optional": True,
                        },
                    ],
                },
                f,
            )
        mkb.build(config=cfg)
        shutil.rmtree(missing)
        out = mkb.sync(config=cfg)
        self.assertEqual(out["skipped_sources"], [{"name": "m", "reason": "missing_root"}])
        con = sqlite3.connect(self.db)
        self.assertEqual(
            con.execute("SELECT COUNT(*) FROM sources").fetchone()[0], 2
        )

    def test_sync_unknown_partial_source_errors(self):
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        self._write("a.md", "## A\n\nx\n", base=src)
        cfg = os.path.join(self.tmp, "c.json")
        with open(cfg, "w") as f:
            json.dump(
                {
                    "db": self.db,
                    "sources": [
                        {"name": "s1", "path": src, "profile": "generic"}
                    ],
                },
                f,
            )
        mkb.build(config=cfg)
        with self.assertRaises(mkb.MDKBError):
            mkb.sync(config=cfg, source="no_such_source")

    def test_full_sync_prunes_source_removed_from_config(self):
        s1 = os.path.join(self.tmp, "s1")
        s2 = os.path.join(self.tmp, "s2")
        os.makedirs(s1)
        os.makedirs(s2)
        self._write("a.md", "## A\n\none\n", base=s1)
        self._write("b.md", "## B\n\ntwo\n", base=s2)
        cfg = os.path.join(self.tmp, "c.json")
        with open(cfg, "w") as f:
            json.dump(
                {
                    "db": self.db,
                    "sources": [
                        {"name": "one", "path": s1, "profile": "generic"},
                        {"name": "two", "path": s2, "profile": "generic"},
                    ],
                },
                f,
            )
        mkb.build(config=cfg)
        with open(cfg, "w") as f:
            json.dump(
                {
                    "db": self.db,
                    "sources": [
                        {"name": "one", "path": s1, "profile": "generic"},
                    ],
                },
                f,
            )
        mkb.sync(config=cfg)
        con = sqlite3.connect(self.db)
        names = {
            r[0]
            for r in con.execute("SELECT name FROM sources").fetchall()
        }
        docs = con.execute("SELECT source, path FROM docs").fetchall()
        con.close()
        self.assertEqual(names, {"one"})
        self.assertEqual(docs, [("one", "a.md")])

    def test_sync_corrupt_db_non_destructive(self):
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        self._write("a.md", "## A\n\nhello\n", base=src)
        mkb.build(src, self.db, "generic")
        con = sqlite3.connect(self.db)
        con.execute("DROP TABLE docs")
        con.commit()
        ver_before = con.execute("PRAGMA user_version").fetchone()[0]
        con.close()
        with self.assertRaises(mkb.MDKBError):
            mkb.sync(src, self.db, "generic")
        con = sqlite3.connect(self.db)
        self.assertEqual(con.execute("PRAGMA user_version").fetchone()[0], ver_before)
        con.close()

    def test_search_date_range_excludes_null_dates(self):
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        self._write("2026-02-30.md", "## Bad\n\nx\n", base=src)
        self._write("2026-03-01-note.md", "## Ok\n\ny\n", base=src)
        mkb.build(src, self.db, "claude-memory")
        hits = mkb.search(self.db, "x", date_from="2026-01-01", date_to="2026-12-31")
        self.assertEqual(len(hits), 0)
        hits2 = mkb.search(
            self.db, "y", date_from="2026-03-01", date_to="2026-03-01"
        )
        self.assertEqual(len(hits2), 1)

    def test_mdc_bare_filename_title_nonempty(self):
        src = os.path.join(self.tmp, "src")
        rules = os.path.join(src, ".cursor", "rules")
        os.makedirs(rules)
        self._write(".mdc", "## FromDotMdc\n\nbody\n", base=rules)
        mkb.build(src, self.db, "agent-docs")
        con = sqlite3.connect(self.db)
        title = con.execute("SELECT title FROM docs").fetchone()[0]
        con.close()
        self.assertTrue(title)
        self.assertEqual(title, ".mdc")

    def test_load_config_rejects_bare_string_and_bad_optional(self):
        bad = os.path.join(self.tmp, "bad.json")
        with open(bad, "w") as f:
            json.dump({"db": self.db, "sources": "oops"}, f)
        with self.assertRaises(mkb.MDKBError):
            mkb.load_config(bad)
        with open(bad, "w") as f:
            json.dump(
                {
                    "db": self.db,
                    "sources": [
                        {
                            "name": "s1",
                            "path": self.tmp,
                            "profile": "generic",
                            "optional": "yes",
                        }
                    ],
                },
                f,
            )
        with self.assertRaises(mkb.MDKBError):
            mkb.load_config(bad)
        with open(bad, "w") as f:
            json.dump(
                {
                    "db": self.db,
                    "sources": [
                        {"name": "dup", "path": self.tmp, "profile": "generic"},
                        {"name": "dup", "path": self.tmp, "profile": "generic"},
                    ],
                },
                f,
            )
        with self.assertRaises(mkb.MDKBError):
            mkb.load_config(bad)

    def test_frontmatter_single_quote_backslash_and_inline_comment(self):
        text = "---\nglobs: ['C:\\dir\\', '[x]']\n---\n"
        self.assertEqual(
            mkb.parse_frontmatter_and_body(text)[0]["globs"],
            ["C:\\dir\\", "[x]"],
        )
        text2 = "---\nk: 'C:\\dir\\' # comment\n---\n"
        self.assertEqual(
            mkb.parse_frontmatter_and_body(text2)[0]["k"],
            "C:\\dir\\",
        )
        text3 = '---\nk: "a\\\\" # comment\n---\n'
        self.assertEqual(
            mkb.parse_frontmatter_and_body(text3)[0]["k"],
            "a\\\\",
        )

    def _assert_scope_identity(self, out: dict) -> None:
        self.assertEqual(
            out["unchanged"] + out["added"] + out["updated"],
            out["files"],
        )

    def test_sync_reconcile_identity_concurrent_delete(self):
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        for i in range(10):
            self._write(f"f{i:02d}.md", f"## H{i}\n\nbody {i}\n", base=src)
        mkb.build(src, self.db, "generic")
        for i in range(4):
            os.remove(os.path.join(src, f"f{i:02d}.md"))
        orig_plan, fired = mkb._plan_incremental_sync, [False]

        def race_del(*a, **kw):
            res = orig_plan(*a, **kw)
            if not fired[0]:
                fired[0] = True
                mkb.sync(src, self.db, "generic")
            return res

        with mock.patch.object(
            mkb, "_plan_incremental_sync", side_effect=race_del
        ):
            out = mkb.sync(src, self.db, "generic")
        self.assertEqual(
            (out["unchanged"], out["files"], out["deleted"]),
            (6, 6, 0),
        )
        self._assert_scope_identity(out)

    def test_sync_reconcile_identity_concurrent_update(self):
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        for i in range(5):
            self._write(f"f{i:02d}.md", f"## H{i}\n\nv1 {i}\n", base=src)
        mkb.build(src, self.db, "generic")
        for i in range(3):
            self._write(f"f{i:02d}.md", f"## H{i}\n\nv2 {i}\n", base=src)
        orig_plan, fired = mkb._plan_incremental_sync, [False]

        def race_upd(*a, **kw):
            res = orig_plan(*a, **kw)
            if not fired[0]:
                fired[0] = True
                mkb.sync(src, self.db, "generic")
            return res

        with mock.patch.object(
            mkb, "_plan_incremental_sync", side_effect=race_upd
        ):
            out = mkb.sync(src, self.db, "generic")
        self.assertEqual((out["unchanged"], out["files"]), (5, 5))
        self._assert_scope_identity(out)

    def test_sync_reconcile_identity_after_batch_rollback(self):
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        mkb.build(src, self.db, "generic")
        for i in range(10):
            self._write(f"f{i:02d}.md", f"## H{i}\n\nbody\n", base=src)
        orig_apply, calls, fired = mkb._apply_doc_change, [0], [False]

        def lock_at_5(*a, **kw):
            calls[0] += 1
            if calls[0] == 5 and not fired[0]:
                fired[0] = True
                raise sqlite3.OperationalError("database is locked")
            return orig_apply(*a, **kw)

        orig_plan, plan_n = mkb._plan_incremental_sync, [0]

        def plan_hook(*a, **kw):
            plan_n[0] += 1
            if plan_n[0] == 2:
                with mock.patch.object(mkb, "_apply_doc_change", orig_apply), mock.patch.object(
                    mkb, "_plan_incremental_sync", orig_plan
                ):
                    mkb.sync(src, self.db, "generic")
            return orig_plan(*a, **kw)

        with mock.patch.object(
            mkb, "_apply_doc_change", side_effect=lock_at_5
        ), mock.patch.object(
            mkb, "_plan_incremental_sync", side_effect=plan_hook
        ):
            out = mkb.sync(src, self.db, "generic")
        self.assertEqual((out["unchanged"], out["files"]), (10, 10))
        self._assert_scope_identity(out)

    def test_config_drift_with_touch_syncs_mtime(self):
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        p = self._write("a.md", "# FixedTitle\n\n## H\n\nbody\n", base=src)
        cfg = os.path.join(self.tmp, "c.json")
        with open(cfg, "w") as f:
            json.dump(
                {
                    "db": self.db,
                    "sources": [
                        {"name": "s1", "path": src, "profile": "generic"}
                    ],
                },
                f,
            )
        mkb.build(config=cfg)
        st = os.stat(p)
        os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
        with open(cfg, "w") as f:
            json.dump(
                {
                    "db": self.db,
                    "sources": [
                        {
                            "name": "s1",
                            "path": src,
                            "profile": "claude-memory",
                        }
                    ],
                },
                f,
            )
        mkb.sync(config=cfg)
        con = sqlite3.connect(self.db)
        db_mtime = con.execute("SELECT mtime_ns FROM docs").fetchone()[0]
        con.close()
        self.assertEqual(db_mtime, os.stat(p).st_mtime_ns)

    def test_load_config_rejects_unknown_source_entry_key(self):
        cfg = os.path.join(self.tmp, "c.json")
        with open(cfg, "w") as f:
            json.dump(
                {
                    "db": self.db,
                    "sources": [
                        {
                            "name": "s1",
                            "path": self.tmp,
                            "profile": "generic",
                            "unknown_field": True,
                        }
                    ],
                },
                f,
            )
        with self.assertRaises(mkb.MDKBError):
            mkb.load_config(cfg)

    def test_generic_exclude_tmp_directory(self):
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        self._write("keep.md", "## Keep\n\nyes\n", base=src)
        tmp_dir = os.path.join(src, "tmp")
        os.makedirs(tmp_dir)
        self._write("skip.md", "## Skip\n\nno\n", base=tmp_dir)
        cfg = os.path.join(self.tmp, "c.json")
        with open(cfg, "w") as f:
            json.dump(
                {
                    "db": self.db,
                    "sources": [
                        {
                            "name": "s1",
                            "path": src,
                            "profile": "generic",
                            "exclude": ["tmp"],
                        }
                    ],
                },
                f,
            )
        mkb.build(config=cfg)
        con = sqlite3.connect(self.db)
        paths = [r[0] for r in con.execute("SELECT path FROM docs").fetchall()]
        con.close()
        self.assertEqual(paths, ["keep.md"])

    def test_agent_docs_collects_dot_claude_rules(self):
        src = os.path.join(self.tmp, "src")
        rules = os.path.join(src, ".claude", "rules")
        os.makedirs(rules)
        self._write("note.md", "## Rule\n\nfrom claude rules\n", base=rules)
        mkb.build(src, self.db, "agent-docs")
        con = sqlite3.connect(self.db)
        paths = [r[0] for r in con.execute("SELECT path FROM docs").fetchall()]
        con.close()
        self.assertTrue(
            any(p.replace("\\", "/").endswith(".claude/rules/note.md") for p in paths)
        )

    def test_sync_no_write_locked_count_is_mdkberror(self):
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        self._write("a.md", "## A\n\nhello\n", base=src)
        mkb.build(src, self.db, "generic")
        locker = sqlite3.connect(self.db, isolation_level=None)
        orig_ro, call_n = mkb.connect_readonly, [0]

        def lock_after_ro_open(p):
            c = orig_ro(p)
            call_n[0] += 1
            if call_n[0] == 2 and not locker.in_transaction:
                locker.execute("BEGIN EXCLUSIVE")
            return c

        try:
            with mock.patch.object(mkb, "_BUSY_TIMEOUT_MS", 50), mock.patch.object(
                mkb, "connect_readonly", side_effect=lock_after_ro_open
            ):
                with self.assertRaises(mkb.MDKBError):
                    mkb.sync(src, self.db, "generic")
        finally:
            try:
                locker.execute("ROLLBACK")
            except sqlite3.OperationalError:
                pass
            locker.close()

    def test_library_apis_stdout_silent(self):
        src = os.path.join(self.tmp, "src")
        os.makedirs(src)
        self._write("a.md", "## A\n\nhello world\n", base=src)
        cfg = os.path.join(self.tmp, "c.json")
        with open(cfg, "w") as f:
            json.dump(
                {
                    "db": self.db,
                    "sources": [
                        {"name": "s1", "path": src, "profile": "generic"}
                    ],
                },
                f,
            )
        buf = StringIO()
        with mock.patch.object(sys, "stdout", buf):
            mkb.load_config(cfg)
            mkb.build(config=cfg)
            mkb.sync(config=cfg)
            hits = mkb.search(self.db, "hello")
            sec = mkb.get(self.db, hits[0]["id"])
            mkb.stats(self.db)
        self.assertEqual(buf.getvalue(), "")
        self.assertIsNotNone(sec)


if __name__ == "__main__":
    unittest.main()