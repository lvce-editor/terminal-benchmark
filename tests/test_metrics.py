from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))

from metrics import CpuAccumulator, descendants, editor_pids, parse_stat, read_pss_kib, snapshot, utilization


def stat_line(pid, ppid, utime, stime, name="x"):
    return f"{pid} ({name}) S {ppid} " + "0 " * 9 + f"{utime} {stime} " + "0 " * 10


class MetricsTest(unittest.TestCase):
    def test_parse_stat_handles_parentheses_in_names(self):
        self.assertEqual(parse_stat(stat_line(5, 1, 7, 3, name="a) (b")), (1, 10))

    def test_shell_subtree_is_excluded_from_editor(self):
        processes = {1: (0, 0), 10: (1, 5), 11: (10, 5), 12: (11, 5), 13: (12, 5), 14: (10, 5)}
        self.assertEqual(descendants(processes, 10), {10, 11, 12, 13, 14})
        # 12 is the benchmark shell, 13 is `cat` running in it.
        self.assertEqual(editor_pids(processes, 10, 12), {10, 11, 14})
        self.assertEqual(editor_pids(processes, 10, None), {10, 11, 12, 13, 14})

    def test_accumulator_counts_deltas_and_new_processes(self):
        accumulator = CpuAccumulator()
        self.assertEqual(accumulator.add({1: (0, 100)}, {1}), 0)
        # pid 1 used 5 ticks; pid 2 was born during the measurement with 3 ticks.
        self.assertEqual(accumulator.add({1: (0, 105), 2: (1, 3)}, {1, 2}), 8)
        # pid 2 exited; its last observation is kept.
        self.assertEqual(accumulator.add({1: (0, 106)}, {1}), 9)

    def test_backwards_counter_is_rejected(self):
        accumulator = CpuAccumulator()
        accumulator.add({1: (0, 10)}, {1})
        with self.assertRaises(ValueError):
            accumulator.add({1: (0, 9)}, {1})

    def test_snapshot_and_pss_read_fake_proc(self):
        with tempfile.TemporaryDirectory() as directory:
            proc = Path(directory)
            (proc / "7").mkdir()
            (proc / "7/stat").write_text(stat_line(7, 1, 4, 2))
            (proc / "7/smaps_rollup").write_text("Rss: 100 kB\nPss: 64 kB\n")
            (proc / "self").mkdir()
            self.assertEqual(snapshot(proc), {7: (1, 6)})
            self.assertEqual(read_pss_kib(7, proc), 64)
            self.assertIsNone(read_pss_kib(8, proc))

    def test_utilization_defines_one_cpu_as_100_percent(self):
        self.assertEqual(utilization(100, 1, 100), 100)
        self.assertEqual(utilization(50, 2, 100), 25)
        with self.assertRaises(ValueError):
            utilization(1, 0, 100)


if __name__ == "__main__":
    unittest.main()
