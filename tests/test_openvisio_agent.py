"""Offline unit tests for the exact-repository, no-MCP OpenVisio adapter."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "openvisio_agent.py"


class OpenVisioAgentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.repo = root / "repository"
        self.repo.mkdir()
        (self.repo / "main.ts").write_text("export function heartbeat() { return true; }\n")
        subprocess.run(["git", "-C", str(self.repo), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "add", "."], check=True)
        subprocess.run(
            ["git", "-C", str(self.repo), "-c", "user.name=Test",
             "-c", "user.email=test@example.invalid", "commit", "-qm", "baseline"],
            check=True,
        )
        self.cache = root / "cache"
        self.log = root / "commands.log"
        self.fake = root / "fake-openvisio"
        self.fake.write_text(
            "#!/bin/sh\nset -eu\n"
            "printf '%s\\n' \"$*\" >> \"$FAKE_LOG\"\n"
            "case \"$1\" in\n"
            "  skeleton)\n"
            "    test \"$2\" = \"$EXPECTED_REPO\"\n"
            "    test \"$3\" = --budget=1200\n"
            "    case \"$4\" in --task=*) ;; *) exit 42 ;; esac\n"
            "    printf 'src/main.ts:1 heartbeat\n' ;;\n"
            "  export)\n"
            "    test \"$2\" = \"$EXPECTED_REPO\"\n"
            "    case \"$3\" in --out=*) printf '{\\\"files\\\": []}\\n' > \"${3#--out=}\" ;; *) exit 43 ;; esac ;;\n"
            "  *) exit 41 ;;\n"
            "esac\n"
        )
        self.fake.chmod(0o700)
        self.env = {
            **os.environ,
            "OPENVISIO_CLI": str(self.fake),
            "OPENVISIO_CACHE_ROOT": str(self.cache),
            "EXPECTED_REPO": str(self.repo.resolve()),
            "FAKE_LOG": str(self.log),
        }

    def invoke(self, action, repo=None, *extras):
        return subprocess.run(
            [sys.executable, str(SCRIPT), action, str(repo or self.repo), *extras],
            capture_output=True, text=True, timeout=18, env=self.env,
        )

    def commit(self):
        subprocess.run(["git", "-C", str(self.repo), "add", "."], check=True)
        subprocess.run(
            ["git", "-C", str(self.repo), "-c", "user.name=Test",
             "-c", "user.email=test@example.invalid", "commit", "-qm", "change"],
            check=True,
        )

    def test_scoped_skeleton_and_no_init_mcp_or_watch(self):
        result = self.invoke("skeleton", None, "PowerCycleCoordinator heartbeat")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("heartbeat", result.stdout)
        self.assertIn("OPENVISIO_SKELETON=PASS", result.stdout)
        self.assertIn("skeleton ", self.log.read_text())
        self.assertNotIn("mcp", self.log.read_text())
        self.assertNotIn("init", self.log.read_text())
        self.assertFalse((self.repo / ".mcp.json").exists())
        self.assertFalse((self.repo / ".openvisio").exists())

    def test_export_external_cache_and_staleness(self):
        result = self.invoke("export")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("OPENVISIO_EXPORT=PASS", result.stdout)
        self.assertFalse((self.repo / ".openvisio").exists())
        self.assertIn("FRESHNESS=FRESH", self.invoke("status").stdout)
        (self.repo / "main.ts").write_text("dirty change\n")
        self.assertIn("FRESHNESS=DIRTY_UNVERIFIED", self.invoke("status").stdout)
        self.assertNotEqual(self.invoke("export").returncode, 0)
        self.commit()
        self.assertIn("FRESHNESS=STALE", self.invoke("status").stdout)

    def test_requires_exact_root_and_external_cache(self):
        self.assertNotEqual(self.invoke("status", self.repo / "main.ts").returncode, 0)
        self.assertNotEqual(self.invoke("status", self.repo / "subdir").returncode, 0)
        relative = subprocess.run(
            [sys.executable, str(SCRIPT), "skeleton", "relative", "query"],
            capture_output=True, text=True, env=self.env, timeout=10,
        )
        self.assertNotEqual(relative.returncode, 0)
        self.env["OPENVISIO_CACHE_ROOT"] = str(self.repo / "cache")
        unsafe = self.invoke("export")
        self.assertNotEqual(unsafe.returncode, 0)
        self.assertIn("cache root cannot be inside", unsafe.stderr)

    def test_status_without_export(self):
        status = self.invoke("status")
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIn("FRESHNESS=MISSING", status.stdout)


if __name__ == "__main__":
    unittest.main()
