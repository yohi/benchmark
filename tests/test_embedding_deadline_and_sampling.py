"""Deadline propagation (F-040-02) and ordered concurrent sampling (F-040-03).

Offline only: a fixed fake clock, synthetic vectors and in-process threads.
"""

import threading
import time
import unittest

import retrieval_benchmark

MODEL = {
    "id": "bge-m3",
    "query_prefix": "",
    "document_prefix": "",
    "normalize_embeddings": True,
}


def _cases(count=30):
    return [
        {"id": f"Q{i:02}", "path": f"src/{i}.py", "anchor": f"anchor-{i}", "query": f"q{i}"}
        for i in range(count)
    ]


def _chunks(cases):
    return [
        {"id": f"chunk-{index}", "path": case["path"], "content": case["anchor"]}
        for index, case in enumerate(cases)
    ]


class FakeClock:
    def __init__(self, now=0.0):
        self.now = now

    def __call__(self):
        return self.now


def _vector(index):
    vector = [0.0] * 30
    vector[index] = 1.0
    return vector


class AbsoluteDeadlineTests(unittest.TestCase):
    def test_response_arriving_after_absolute_deadline_is_not_adopted(self):
        cases = _cases()
        clock = FakeClock(0.0)
        calls = []

        def embed_texts(texts, deadline):
            calls.append(texts)
            clock.now += 2.0  # each embedding call takes 2 s of fake time
            return [_vector(0) for _ in texts]

        corpus = {"chunks": _chunks(cases)[:3], "manifest_sha256": "f" * 64}
        with self.assertRaises(TimeoutError):
            retrieval_benchmark.run_embedding_model(
                MODEL,
                cases,
                corpus,
                embed_texts,
                request_timeout_seconds=120,
                model_timeout_seconds=1000,
                clock=clock,
                deadline=3.0,
            )
        # Chunk 1 ends at t=2 (adopted), chunk 2 ends at t=4 > 3 (rejected); no third request.
        self.assertEqual(len(calls), 2)

    def test_absolute_deadline_is_not_re_derived_from_entry_time(self):
        cases = _cases()
        # Entry at t=100 with a relative budget of 10 s would allow until t=110, but the
        # shared absolute deadline is t=5, so the first chunk request must already be refused.
        clock = FakeClock(100.0)
        calls = []

        def embed_texts(texts, deadline):
            calls.append(deadline)
            return [_vector(0) for _ in texts]

        corpus = {"chunks": _chunks(cases)[:2], "manifest_sha256": "f" * 64}
        with self.assertRaises(TimeoutError):
            retrieval_benchmark.run_embedding_model(
                MODEL,
                cases,
                corpus,
                embed_texts,
                request_timeout_seconds=120,
                model_timeout_seconds=10,
                clock=clock,
                deadline=5.0,
            )
        self.assertEqual(calls, [])

    def test_query_after_deadline_is_not_scored_and_rest_is_not_run(self):
        cases = _cases()
        clock = FakeClock(0.0)
        query_calls = []

        def embed_texts(texts, deadline):
            if texts[0].startswith("q"):
                query_calls.append(texts[0])
                clock.now += 2.0
                return [_vector(int(texts[0][1:]))]
            return [_vector(int(texts[0].rsplit("-", 1)[1]))]

        result = retrieval_benchmark.run_embedding_model(
            MODEL,
            cases,
            {"chunks": _chunks(cases)[:30], "manifest_sha256": "f" * 64},
            embed_texts,
            request_timeout_seconds=120,
            model_timeout_seconds=1000,
            clock=clock,
            deadline=5.0,
        )
        # Queries finish at t=2 and t=4; the third query would finish at t=6 > 5.
        self.assertEqual(len(query_calls), 3)
        self.assertEqual(result["execution_status"], "PARTIAL")
        self.assertEqual(result["details"][2]["failure_code"], "TIMEOUT")
        self.assertIsNone(result["details"][2]["rank"])
        self.assertEqual(
            [row["failure_code"] for row in result["details"][3:5]],
            ["MODEL_TIMEOUT", "MODEL_TIMEOUT"],
        )
        self.assertEqual(len(result["details"]), 30)

    def test_relative_budget_still_works_when_no_absolute_deadline_is_given(self):
        cases = _cases()
        clock = FakeClock(0.0)

        def embed_texts(texts, deadline):
            clock.now += 0.0
            if texts[0].startswith("q"):
                return [_vector(int(texts[0][1:]))]
            return [_vector(int(texts[0].rsplit("-", 1)[1]))]

        result = retrieval_benchmark.run_embedding_model(
            MODEL,
            cases,
            {"chunks": _chunks(cases), "manifest_sha256": "f" * 64},
            embed_texts,
            request_timeout_seconds=120,
            model_timeout_seconds=3600,
            clock=clock,
        )
        self.assertEqual(result["execution_status"], "SUCCESS")
        self.assertEqual(result["completed_cases"], 30)


IDENTITY_MODEL = {**MODEL, "tag": "bge-m3", "digest": "sha256:" + "0" * 64}


class ModelIdentityDeadlineTests(unittest.TestCase):
    class _Client:
        def __init__(self):
            self.deadlines = []

        def verify_identity(self, model, *, deadline=None):
            self.deadlines.append(deadline)
            return "sha256:" + "0" * 64, {"version": "0.40.26"}

    def test_identity_request_never_outlives_the_remaining_suite_deadline(self):
        client = self._Client()
        clock = FakeClock(100.0)
        retrieval_benchmark.verify_model_identity(
            client, IDENTITY_MODEL, request_timeout_seconds=120,
            absolute_deadline=105.0, clock=clock,
        )
        # Per-request budget would allow 220; the absolute suite deadline caps it at 105.
        self.assertEqual(client.deadlines, [105.0])

    def test_identity_request_uses_per_request_budget_when_it_is_the_tighter_bound(self):
        client = self._Client()
        clock = FakeClock(100.0)
        retrieval_benchmark.verify_model_identity(
            client, IDENTITY_MODEL, request_timeout_seconds=10,
            absolute_deadline=5000.0, clock=clock,
        )
        self.assertEqual(client.deadlines, [110.0])

    def test_no_identity_request_is_issued_after_the_deadline(self):
        client = self._Client()
        with self.assertRaises(TimeoutError):
            retrieval_benchmark.verify_model_identity(
                client, IDENTITY_MODEL, request_timeout_seconds=120,
                absolute_deadline=50.0, clock=FakeClock(50.0),
            )
        self.assertEqual(client.deadlines, [])


class OrderedConcurrentSamplingTests(unittest.TestCase):
    def test_concurrent_samples_of_monotonic_counters_never_stop_falsely(self):
        counter_lock = threading.Lock()
        counter = [0]

        def reader():
            with counter_lock:
                counter[0] += 1
                value = counter[0]
            # Widen the window between reading and judging so that an unordered judge would
            # see a stale value after a newer one.
            time.sleep(0.0002)
            return {
                "mem_available_bytes": 40 * 1024**3,
                "swap_used_bytes": 0,
                "swap_out_bytes": value * 4096,
            }

        guard = retrieval_benchmark.EmbeddingResourceGuard(reader, start_sampler=False)
        errors = []

        def worker():
            try:
                for _ in range(200):
                    guard.sample()
            except retrieval_benchmark.ResourceGuardStop as exc:  # pragma: no cover - failure path
                errors.append(str(exc))

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        self.assertEqual(errors, [])
        self.assertIsNone(guard.stop_reason)
        self.assertEqual(guard.observation()["samples"], 1 + 400)

    def test_real_backwards_counter_is_still_rejected(self):
        # Baseline read at construction (5), one normal sample (5), then a real regression (3).
        values = iter([5, 5, 3])

        def reader():
            return {
                "mem_available_bytes": 40 * 1024**3,
                "swap_used_bytes": 0,
                "swap_out_bytes": next(values) * 4096,
            }

        guard = retrieval_benchmark.EmbeddingResourceGuard(reader, start_sampler=False)
        guard.sample()
        with self.assertRaisesRegex(
            retrieval_benchmark.ResourceGuardStop, "swap-out counter moved backwards"
        ):
            guard.sample()
        self.assertEqual(
            guard.stop_reason, "swap-out counter moved backwards"
        )


if __name__ == "__main__":
    unittest.main()
