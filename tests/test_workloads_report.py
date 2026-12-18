import copy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))

import benchmark
import report
from workloads import ansi_text, default_workloads, plain_text, seq_bytes


class WorkloadTest(unittest.TestCase):
    def test_fixtures_are_deterministic(self):
        self.assertEqual(hashlib.sha256(plain_text(100_000)).hexdigest(),
                         hashlib.sha256(plain_text(100_000)).hexdigest())
        self.assertEqual(len(plain_text(100_000)), 100_000)
        ansi = ansi_text(100_000)
        self.assertTrue(ansi.endswith(b"\n"))
        self.assertIn(b"\x1b[", ansi)

    def test_seq_byte_count_matches_coreutils(self):
        output = subprocess.run(["seq", "1", "12345"], capture_output=True, check=True).stdout
        self.assertEqual(seq_bytes(12345), len(output))

    def test_default_workloads_write_checksummed_fixtures(self):
        with tempfile.TemporaryDirectory() as directory:
            workloads, checksums = default_workloads(Path(directory), scale=0.01)
            self.assertEqual([w.name for w in workloads], list(report.WORKLOADS))
            for name, digest in checksums.items():
                self.assertEqual(hashlib.sha256((Path(directory) / name).read_bytes()).hexdigest(), digest)


class ShimTest(unittest.TestCase):
    def render(self, directory):
        shim = Path(directory) / "bin/bash"
        shim.parent.mkdir()
        shim.write_text(benchmark.SHIM.format(real_bash=benchmark.REAL_BASH, directory=directory))
        shim.chmod(0o755)
        return shim

    def test_shim_passes_through_non_interactive_and_command_invocations(self):
        with tempfile.TemporaryDirectory() as directory:
            shim = self.render(directory)
            (Path(directory) / "armed").touch()
            result = subprocess.run([str(shim), "-c", "echo passthrough"], capture_output=True, text=True, check=True)
            self.assertEqual(result.stdout, "passthrough\n")
            result = subprocess.run([str(shim)], input="echo piped\n", capture_output=True, text=True, check=True)
            self.assertEqual(result.stdout, "piped\n")
            self.assertFalse((Path(directory) / "claimed").exists())


def workload(name, **overrides):
    values = {"name": name, "description": name, "bytes": 1000, "shellSeconds": 1.0, "settleSeconds": 0.5,
              "endToEndSeconds": 1.5, "throughputMiBps": 0.1, "editorCpuSeconds": 0.7, "editorCpuPercent": 46.0,
              "baselinePssBytes": 1, "peakPssBytes": 2 * 1048576}
    values.update(overrides)
    return values


def result(editor):
    return {"editor": editor, "protocol": {}, "host": {},
            "trials": [{"valid": True, "readiness": {"terminalSize": "20x80"},
                        "workloads": [workload(name) for name in report.WORKLOADS]}]}


class ReportTest(unittest.TestCase):
    editors = [{"id": "a", "name": "A", "version": "1", "terminal": {"kind": "integrated"}},
               {"id": "b", "name": "B <x>", "version": "2", "terminal": {"kind": "standalone"}}]

    def write(self, root, editor, data):
        path = root / f"terminal-{editor['id']}/results.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(data))

    def test_complete_matrix_builds_escaped_report(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for editor in self.editors:
                self.write(root / "in", editor, result(editor))
            results = report.load_results(root / "in", self.editors)
            report.build_report(results, root / "out", "https://example.invalid/run", "abc")
            page = (root / "out/index.html").read_text()
            self.assertIn("B &lt;x&gt;", page)
            self.assertNotIn("B <x>", page)
            self.assertTrue(json.loads((root / "out/report.json").read_text())["complete"])

    def test_missing_editor_or_invalid_trial_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write(root, self.editors[0], result(self.editors[0]))
            with self.assertRaises(ValueError):
                report.load_results(root, self.editors)
        bad = result(self.editors[0])
        bad["trials"][0]["valid"] = False
        with self.assertRaises(ValueError):
            report.validate_result(bad, "a")
        for field, value in (("endToEndSeconds", 0.5), ("throughputMiBps", float("nan")), ("bytes", True)):
            bad = copy.deepcopy(result(self.editors[0]))
            bad["trials"][0]["workloads"][0][field] = value
            with self.assertRaises(ValueError, msg=field):
                report.validate_result(bad, "a")


if __name__ == "__main__":
    unittest.main()
