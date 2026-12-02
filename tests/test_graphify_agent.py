"""Offline regression checks for the optional Graphify Local Agent CLI adapter."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "graphify_agent.sh"


class GraphifyAgentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.repo = root / "repository"
        self.repo.mkdir()
        (self.repo / "code.ts").write_text("export function apple() { return 1; }\n")
        self.cache = root / "cache"
        self.log = root / "arguments.log"
        self.fake = root / "fake-graphify"
        self.fake.write_text(
            "#!/bin/sh\n"
            "set -eu\n"
            "printf \"%s\\n\" \"$*\" >> \"$FAKE_LOG\"\n"
            "test \"$GRAPHIFY_BACKEND\" = none\n"
            "test \"$GRAPHIFY_QUERY_LOG_DISABLE\" = 1\n"
            "case \"$1\" in\n"
            "  --version) echo \"graphify test\" ;;\n"
            "  extract)\n"
            "    test \"$3\" = --out\n"
            "    test \"$5\" = --code-only\n"
            "    mkdir -p \"$4/graphify-out\"\n"
            "    SHA=$(git -C \"$2\" rev-parse HEAD 2>/dev/null || true)\n"
            "    printf '{\"built_at_commit\":\"%s\",\"nodes\":[{\"id\":\"production1\",\"source_file\":\"src/example.ts\",\"label\":\"example\"},{\"id\":\"test1\",\"source_file\":\"test/unit/test_example.ts\",\"label\":\"test example\"},{\"id\":\"test2\",\"source_file\":\"apps/mobile/src/model.test.ts\",\"label\":\"colocated test\"}],\"links\":[{\"source\":\"production1\",\"target\":\"test1\",\"confidence\":\"EXTRACTED\"}]}\\n' \"$SHA\" > \"$4/graphify-out/graph.json\"\n"
            "    ;;\n"
            "  cluster-only)\n"
            "    test \"$3\" = --no-viz\n"
            "    test \"$4\" = --no-label\n"
            "    printf \"report\\n\" > \"$2/graphify-out/GRAPH_REPORT.md\" ;;\n"
            "  query)\n"
            "    if [ \"$3\" = --seed ]; then test \"$5\" = --graph; else test \"$3\" = --graph; fi\n"
            "    echo \"query result\" ;;\n"
            "  explain) test \"$3\" = --graph; echo \"explain result\" ;;\n"
            "  path) test \"$4\" = --graph; echo \"path result\" ;;\n"
            "  *) exit 33 ;;\n"
            "esac\n"
        )
        self.fake.chmod(0o700)
        self.env = {
            **os.environ,
            "GRAPHIFY_CLI": str(self.fake),
            "GRAPHIFY_CACHE_ROOT": str(self.cache),
            "FAKE_LOG": str(self.log),
        }

    def run_adapter(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["/bin/sh", str(SCRIPT), *args],
            text=True,
            capture_output=True,
            env=self.env,
            timeout=15,
            check=False,
        )

    def test_version_and_missing_graph(self) -> None:
        version = self.run_adapter("version")
        self.assertEqual(version.returncode, 0, version.stderr)
        self.assertIn("graphify test", version.stdout)
        status = self.run_adapter("status", str(self.repo))
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIn("INDEXED=false", status.stdout)
        missing = self.run_adapter("query", str(self.repo), "apple")
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("index missing", missing.stderr)

    def test_index_and_queries_off_repository(self) -> None:
        indexed = self.run_adapter("index", str(self.repo))
        self.assertEqual(indexed.returncode, 0, indexed.stderr)
        self.assertIn("GRAPHIFY_AGENT_INDEX=PASS", indexed.stdout)
        self.assertFalse((self.repo / "graphify-out").exists())
        self.assertEqual(
            self.run_adapter("query", str(self.repo), "apple").returncode,
            0,
        )
        self.assertEqual(
            self.run_adapter("explain", str(self.repo), "apple").returncode,
            0,
        )
        self.assertEqual(
            self.run_adapter("path", str(self.repo), "apple", "banana").returncode,
            0,
        )
        self.assertIn("INDEXED=true", self.run_adapter("status", str(self.repo)).stdout)
        status = self.run_adapter("status", str(self.repo)).stdout
        self.assertIn("PRODUCTION_GRAPH=true", status)
        location = next(line.split("=", 1)[1] for line in status.splitlines()
                        if line.startswith("GRAPH="))
        production = json.loads(
            (Path(location).parent / "production-graph.json").read_text()
        )
        self.assertEqual([node["id"] for node in production["nodes"]], ["production1"])
        self.assertEqual(production["links"], [])
        self.assertIn("extract ", self.log.read_text())

    def test_split_reuses_existing_graph_without_reextracting(self) -> None:
        first = self.run_adapter("index", str(self.repo))
        self.assertEqual(first.returncode, 0, first.stderr)
        before = self.log.read_text()
        split = self.run_adapter("split", str(self.repo))
        self.assertEqual(split.returncode, 0, split.stderr)
        self.assertIn("GRAPHIFY_AGENT_SPLIT=PASS", split.stdout)
        self.assertEqual(before, self.log.read_text())
        self.assertIn("PRODUCTION_GRAPH=true",
                      self.run_adapter("status", str(self.repo)).stdout)

    def test_impact_requires_clean_fresh_graph_and_repo_file(self) -> None:
        def git(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                ["git", "-C", str(self.repo), *args],
                check=True, capture_output=True, text=True, timeout=15,
            )

        git("init", "-q")
        git("add", ".")
        git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
            "commit", "-qm", "baseline")
        indexed = self.run_adapter("index", str(self.repo))
        self.assertEqual(indexed.returncode, 0, indexed.stderr)
        self.assertIn("FRESHNESS=FRESH", self.run_adapter("status", str(self.repo)).stdout)
        impact = self.run_adapter("impact", str(self.repo), "code.ts")
        self.assertEqual(impact.returncode, 0, impact.stderr)
        self.assertIn("IMPACT_SOURCE=code.ts", impact.stdout)
        self.assertIn("graph neighborhood --seed code.ts", self.log.read_text())
        self.assertNotEqual(
            self.run_adapter("impact", str(self.repo), "../outside.ts").returncode, 0
        )
        (self.repo / "code.ts").write_text("changed\n")
        self.assertIn("FRESHNESS=DIRTY_UNVERIFIED",
                      self.run_adapter("status", str(self.repo)).stdout)
        self.assertNotEqual(self.run_adapter("impact", str(self.repo), "code.ts").returncode,
                            0)
        git("add", ".")
        git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
            "commit", "-qm", "changed")
        self.assertIn("FRESHNESS=STALE", self.run_adapter("status", str(self.repo)).stdout)
        self.assertNotEqual(self.run_adapter("impact", str(self.repo), "code.ts").returncode,
                            0)

    def test_rejects_relative_or_missing_repository(self) -> None:
        self.assertNotEqual(self.run_adapter("index", "relative").returncode, 0)
        self.assertNotEqual(
            self.run_adapter("index", str(self.repo / "does-not-exist")).returncode, 0
        )
        self.env["GRAPHIFY_CACHE_ROOT"] = str(self.repo / "output")
        invalid = self.run_adapter("index", str(self.repo))
        self.assertNotEqual(invalid.returncode, 0)
        self.assertIn("cache root cannot be inside", invalid.stderr)


if __name__ == "__main__":
    unittest.main()
