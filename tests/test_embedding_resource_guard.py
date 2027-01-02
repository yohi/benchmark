import tempfile
import time
import unittest
from pathlib import Path

import retrieval_benchmark
from retrieval_benchmark import (
    EmbeddingResourceGuard,
    ResourceGuardStop,
    _read_embedding_host_counters,
    _resource_guard,
)

MIB = 1024**2
GIB = 1024**3
PAGE = 4096


def host(*, mem=20 * GIB, swap_used=0, swap_out_pages=0):
    return {
        "mem_available_bytes": mem,
        "swap_used_bytes": swap_used,
        "swap_out_bytes": swap_out_pages * PAGE,
    }


class ScriptedHost:
    def __init__(self, *samples):
        self.samples = list(samples)
        self.last = None

    def __call__(self):
        if self.samples:
            self.last = self.samples.pop(0)
        if isinstance(self.last, BaseException):
            raise self.last
        return dict(self.last)


def guard_with(*samples):
    reader = ScriptedHost(*samples)
    return EmbeddingResourceGuard(reader, start_sampler=False), reader


class SwapGrowthTests(unittest.TestCase):
    def test_small_kib_fluctuations_do_not_stop(self):
        base = 100 * MIB
        samples = [host(swap_used=base + k * 4096) for k in (0, 1, 0, 2, 1, 0, 3)]
        guard, _ = guard_with(*samples)
        for _ in range(len(samples) - 1):
            guard.sample()
        self.assertIsNone(guard.stop_reason)

    def test_growth_below_256_mib_does_not_stop(self):
        guard, _ = guard_with(host(), host(swap_used=256 * MIB - 1))
        guard.sample()
        self.assertIsNone(guard.stop_reason)

    def test_growth_exactly_256_mib_stops(self):
        guard, _ = guard_with(host(), host(swap_used=256 * MIB))
        with self.assertRaisesRegex(ResourceGuardStop, "Swap use grew"):
            guard.sample()

    def test_growth_above_256_mib_stops(self):
        guard, _ = guard_with(host(), host(swap_used=300 * MIB))
        with self.assertRaises(ResourceGuardStop):
            guard.sample()

    def test_nonzero_initial_swap_is_the_baseline(self):
        guard, _ = guard_with(host(swap_used=900 * MIB), host(swap_used=1000 * MIB))
        guard.sample()
        self.assertIsNone(guard.stop_reason)
        guard, _ = guard_with(host(swap_used=900 * MIB), host(swap_used=1156 * MIB))
        with self.assertRaises(ResourceGuardStop):
            guard.sample()

    def test_decrease_then_increase_is_measured_from_baseline(self):
        guard, _ = guard_with(
            host(swap_used=200 * MIB),
            host(swap_used=10 * MIB),  # swap-in: usage fell
            host(swap_used=200 * MIB),  # back to baseline, not above it
        )
        guard.sample()
        guard.sample()
        self.assertIsNone(guard.stop_reason)


class CumulativeSwapOutTests(unittest.TestCase):
    def test_no_pswpout_change_does_not_stop(self):
        guard, _ = guard_with(host(swap_out_pages=10), host(swap_out_pages=10))
        guard.sample()
        self.assertIsNone(guard.stop_reason)

    def test_small_increase_does_not_stop(self):
        guard, _ = guard_with(host(swap_out_pages=0), host(swap_out_pages=1000))
        guard.sample()
        self.assertIsNone(guard.stop_reason)

    def test_cumulative_exactly_256_mib_stops(self):
        pages = 256 * MIB // PAGE
        guard, _ = guard_with(host(), host(swap_out_pages=pages))
        with self.assertRaisesRegex(ResourceGuardStop, "cumulative Swap Out"):
            guard.sample()

    def test_cumulative_just_below_256_mib_does_not_stop(self):
        pages = 256 * MIB // PAGE - 1
        guard, _ = guard_with(host(), host(swap_out_pages=pages))
        guard.sample()
        self.assertIsNone(guard.stop_reason)

    def test_swap_out_stops_even_when_swap_used_net_growth_is_small(self):
        # Swap-in offsets swap-out, so net usage stays flat while pswpout accumulates.
        pages = 256 * MIB // PAGE
        guard, _ = guard_with(host(swap_used=0, swap_out_pages=0),
                              host(swap_used=0, swap_out_pages=pages))
        with self.assertRaises(ResourceGuardStop):
            guard.sample()

    def test_baseline_is_not_reset_after_swap_in(self):
        pages_a = 200 * MIB // PAGE
        pages_b = 300 * MIB // PAGE
        guard, _ = guard_with(
            host(swap_used=100 * MIB, swap_out_pages=0),
            host(swap_used=10 * MIB, swap_out_pages=pages_a),  # swap-in reduced usage
            host(swap_used=10 * MIB, swap_out_pages=pages_b),  # total now 300 MiB out
        )
        guard.sample()
        with self.assertRaisesRegex(ResourceGuardStop, "cumulative Swap Out"):
            guard.sample()

    def test_counter_moving_backwards_stops(self):
        guard, _ = guard_with(host(swap_out_pages=500), host(swap_out_pages=400))
        with self.assertRaisesRegex(ResourceGuardStop, "moved backwards"):
            guard.sample()

    def test_page_size_is_taken_from_the_system_not_assumed(self):
        with tempfile.TemporaryDirectory(dir="/dev/shm") as tmp:
            meminfo = Path(tmp, "meminfo")
            vmstat = Path(tmp, "vmstat")
            meminfo.write_text(
                "MemAvailable: 20971520 kB\nSwapTotal: 1024 kB\nSwapFree: 1024 kB\n"
            )
            vmstat.write_text("pswpout 1000\n")
            at_16k = _read_embedding_host_counters(meminfo, vmstat, page_size=16384)
            at_4k = _read_embedding_host_counters(meminfo, vmstat, page_size=4096)
        self.assertEqual(at_16k["swap_out_bytes"], 1000 * 16384)
        self.assertEqual(at_4k["swap_out_bytes"], 1000 * 4096)

    def test_default_page_size_comes_from_sysconf(self):
        import os

        with tempfile.TemporaryDirectory(dir="/dev/shm") as tmp:
            meminfo = Path(tmp, "meminfo")
            vmstat = Path(tmp, "vmstat")
            meminfo.write_text(
                "MemAvailable: 20971520 kB\nSwapTotal: 1024 kB\nSwapFree: 1024 kB\n"
            )
            vmstat.write_text("pswpout 3\n")
            values = _read_embedding_host_counters(meminfo, vmstat)
        self.assertEqual(values["swap_out_bytes"], 3 * os.sysconf("SC_PAGE_SIZE"))


class MemAvailableAndMonitoringTests(unittest.TestCase):
    def test_mem_available_below_minimum_stops(self):
        guard, _ = guard_with(host(mem=20 * GIB), host(mem=8 * GIB - 1))
        with self.assertRaisesRegex(ResourceGuardStop, "MemAvailable"):
            guard.sample()

    def test_preflight_requires_minimum_mem_available(self):
        with self.assertRaisesRegex(ResourceGuardStop, "8 GiB"):
            EmbeddingResourceGuard(ScriptedHost(host(mem=7 * GIB)), start_sampler=False)

    def test_reader_failure_fails_closed(self):
        guard, _ = guard_with(host(), RuntimeError("boom"))
        with self.assertRaisesRegex(ResourceGuardStop, "monitoring failed"):
            guard.sample()
        self.assertIn("monitoring failed", guard.stop_reason)

    def test_resource_stop_reader_error_is_kept(self):
        guard, _ = guard_with(host(), ResourceGuardStop("monitoring value missing: pswpout"))
        with self.assertRaisesRegex(ResourceGuardStop, "pswpout"):
            guard.sample()

    def test_invalid_values_stop(self):
        for bad in ({"mem_available_bytes": None, "swap_used_bytes": 0, "swap_out_bytes": 0},
                    {"mem_available_bytes": 20 * GIB, "swap_used_bytes": -1, "swap_out_bytes": 0},
                    {"mem_available_bytes": 20 * GIB, "swap_used_bytes": 0}):
            with self.subTest(bad=bad):
                guard, _ = guard_with(host(), bad)
                with self.assertRaisesRegex(ResourceGuardStop, "invalid|monitoring"):
                    guard.sample()

    def test_missing_fields_in_proc_files_stop(self):
        with tempfile.TemporaryDirectory(dir="/dev/shm") as tmp:
            meminfo = Path(tmp, "meminfo")
            vmstat = Path(tmp, "vmstat")
            meminfo.write_text("MemAvailable: 20971520 kB\nSwapTotal: 1024 kB\n")
            vmstat.write_text("pswpout 1\n")
            with self.assertRaisesRegex(ResourceGuardStop, "SwapFree"):
                _read_embedding_host_counters(meminfo, vmstat, page_size=4096)
            meminfo.write_text("MemAvailable: 20971520 kB\nSwapTotal: 1024 kB\nSwapFree: 1024 kB\n")
            vmstat.write_text("pgfault 1\n")
            with self.assertRaisesRegex(ResourceGuardStop, "pswpout"):
                _read_embedding_host_counters(meminfo, vmstat, page_size=4096)
            with self.assertRaisesRegex(ResourceGuardStop, "monitoring unavailable"):
                _read_embedding_host_counters(Path(tmp, "absent"), vmstat, page_size=4096)

    def test_swap_free_above_total_is_anomalous(self):
        with tempfile.TemporaryDirectory(dir="/dev/shm") as tmp:
            meminfo = Path(tmp, "meminfo")
            vmstat = Path(tmp, "vmstat")
            meminfo.write_text("MemAvailable: 20971520 kB\nSwapTotal: 1 kB\nSwapFree: 2 kB\n")
            vmstat.write_text("pswpout 1\n")
            with self.assertRaisesRegex(ResourceGuardStop, "exceeds"):
                _read_embedding_host_counters(meminfo, vmstat, page_size=4096)


class SamplerAndLifetimeTests(unittest.TestCase):
    def test_background_sampler_detects_growth_during_a_blocking_call(self):
        reader = ScriptedHost(host(), host(swap_used=300 * MIB), host(swap_used=300 * MIB))
        guard = EmbeddingResourceGuard(reader, sample_interval_seconds=0.01)
        try:
            deadline = time.monotonic() + 5
            while guard.stop_reason is None and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertIn("Swap use grew", guard.stop_reason or "")
            with self.assertRaises(ResourceGuardStop):
                guard.sample()
        finally:
            guard.close()

    def test_stopped_guard_keeps_the_first_reason(self):
        guard, _ = guard_with(host(), host(swap_used=300 * MIB), host(mem=1))
        with self.assertRaises(ResourceGuardStop) as first:
            guard.sample()
        with self.assertRaises(ResourceGuardStop) as second:
            guard.sample()
        self.assertEqual(str(first.exception), str(second.exception))

    def test_close_stops_the_sampler_thread(self):
        guard = EmbeddingResourceGuard(ScriptedHost(host()), sample_interval_seconds=0.01)
        guard.close()
        self.assertFalse(guard._thread.is_alive())


class OtherSuitesAndIdentityTests(unittest.TestCase):
    def test_shared_guard_default_behaviour_is_unchanged(self):
        import inspect

        self.assertEqual(
            inspect.signature(_resource_guard).parameters["minimum_mem_bytes"].default,
            8 * GIB,
        )

    def test_embedding_policy_records_the_guard_conditions(self):
        guard = retrieval_benchmark.EXPECTED_POLICY["embedding"]["resource_guard"]
        self.assertEqual(guard["minimum_mem_available_bytes"], 8 * GIB)
        self.assertEqual(guard["maximum_swap_growth_bytes"], 256 * MIB)
        self.assertEqual(guard["maximum_cumulative_swap_out_bytes"], 256 * MIB)
        self.assertEqual(guard["swap_counter_scope"], "host")
        self.assertFalse(guard["baseline_reset_during_run"])
        self.assertEqual(guard["monitoring_failure_policy"], "fail_closed")

    def test_reranking_suite_still_uses_the_shared_guard(self):
        import inspect

        source = inspect.getsource(retrieval_benchmark)
        self.assertEqual(source.count("resource_check = _resource_guard()"), 1)


if __name__ == "__main__":
    unittest.main()
