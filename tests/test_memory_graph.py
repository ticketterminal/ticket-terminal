import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))

import memory_analysis


class MemoryRepositoryGraphTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        links = " ".join(f"[[memory-{i}]]" for i in range(10))
        (self.root / "hub.md").write_text(
            "---\nname: hub\ndescription: Main system map\nmetadata:\n  type: reference\n---\n" + links
        )
        for i in range(10):
            ticket = " https://jira.example.com/browse/DEMO-123" if i == 0 else ""
            (self.root / f"memory-{i}.md").write_text(
                f"---\ndescription: Ticket knowledge {i}\nmetadata:\n  type: project\n---\n"
                f"Influx and deployment details {i} using AES-256. [[hub]]{ticket}\n"
            )

    def tearDown(self):
        self.temp.cleanup()

    def test_graph_uses_git_history_and_marks_repository_hubs(self):
        git_output = (
            "@@newsha\t2026-11-19T10:00:00+02:00\tUpdate memory\n\n"
            "memory-0.md\n\n"
            "@@oldsha\t2026-10-01T09:00:00+03:00\tCreate corpus\n\n"
            "hub.md\nmemory-0.md\n"
        )
        completed = subprocess.CompletedProcess([], 0, git_output, "")
        with patch.object(memory_analysis, "_memory_dir", return_value=self.root), \
             patch.object(memory_analysis.subprocess, "run", return_value=completed) as run:
            graph = memory_analysis.read_graph()

        by_id = {node["id"]: node for node in graph["nodes"]}
        self.assertEqual(graph["source"], "git")
        self.assertTrue(by_id["hub"]["isHub"])
        self.assertFalse(by_id["memory-0"]["isHub"])
        self.assertEqual(by_id["memory-0"]["createdAt"], "2026-10-01T09:00:00+03:00")
        self.assertEqual(by_id["memory-0"]["updatedAt"], "2026-11-19T10:00:00+02:00")
        self.assertIn("Influx and deployment", by_id["memory-0"]["searchText"])
        self.assertEqual(by_id["memory-0"]["ticketRefs"], [{
            "key": "DEMO-123", "url": "https://jira.example.com/browse/DEMO-123",
        }])
        self.assertEqual(run.call_args.args[0][0], "git")

    def test_unversioned_directory_does_not_invent_dates_from_mtime(self):
        failed = subprocess.CompletedProcess([], 128, "", "not a repository")
        with patch.object(memory_analysis, "_memory_dir", return_value=self.root), \
             patch.object(memory_analysis.subprocess, "run", return_value=failed):
            graph = memory_analysis.read_graph()
        self.assertEqual(graph["source"], "unversioned")
        self.assertNotIn("createdAt", graph["nodes"][0])


if __name__ == "__main__":
    unittest.main()
