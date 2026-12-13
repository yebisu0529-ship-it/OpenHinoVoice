from __future__ import annotations

import base64
import io
import json
import math
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import haas_worker


def make_pcm_s16le(samples: list[int]) -> bytes:
    return struct.pack(f"<{len(samples)}h", *samples)


def make_sine_pcm_s16le(sample_rate: int, duration_sec: float, freq_hz: float = 440.0) -> bytes:
    count = int(sample_rate * duration_sec)
    values = [
        int(16000 * math.sin(2.0 * math.pi * freq_hz * i / sample_rate))
        for i in range(count)
    ]
    return make_pcm_s16le(values)


def encode_chunk(req_id: str, seq: int, pcm_le: bytes) -> str:
    return json.dumps(
        {
            "type": "chunk",
            "id": req_id,
            "seq": seq,
            "pcm": base64.b64encode(pcm_le).decode("ascii"),
        }
    )


def encode_transcribe(
    req_id: str,
    sample_rate: int = 16000,
    keywords: str | None = None,
) -> str:
    payload: dict[str, object] = {
        "type": "transcribe",
        "id": req_id,
        "sample_rate": sample_rate,
    }
    if keywords is not None:
        payload["keywords"] = keywords
    return json.dumps(payload)


def encode_cancel(req_id: str) -> str:
    return json.dumps({"type": "cancel", "id": req_id})


class RecordingEngine:
    def __init__(self, handler=None) -> None:
        self.calls: list[list[float]] = []
        self._handler = handler

    def transcribe(self, samples_16k, cancel_event: threading.Event) -> str:
        as_list = [float(x) for x in samples_16k]
        self.calls.append(as_list)
        if self._handler is not None:
            return self._handler(as_list, cancel_event)
        return f"len={len(as_list)}"


class HaasWorkerUnitTests(unittest.TestCase):
    def test_parse_cli_args_and_haas_dir_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            model = root / "haas-redux" / "output" / "model.safetensors"
            parsed = haas_worker.parse_cli_args(["worker", str(model)])
            self.assertEqual(parsed, model.resolve())

            default_dir = haas_worker.resolve_haas_redux_dir(parsed, env={})
            self.assertEqual(default_dir, (root / "haas-redux").resolve())

            override_dir = root / "custom-haas"
            resolved = haas_worker.resolve_haas_redux_dir(
                parsed, env={"HAAS_REDUX_DIR": str(override_dir)}
            )
            self.assertEqual(resolved, override_dir.resolve())

        for bad_args in ([], ["worker"], ["other", "x"], ["worker", "a", "b"], ["worker", "   "]):
            with self.assertRaises(haas_worker.ProtocolError) as ctx:
                haas_worker.parse_cli_args(bad_args)
            self.assertEqual(ctx.exception.code, "invalid_args")

    def test_pcm_s16le_conversion_and_resampling(self) -> None:
        pcm_16k = make_pcm_s16le([-32768, 0, 16384, 32767])
        out_16k = [float(x) for x in haas_worker.pcm_s16le_to_16k(pcm_16k, 16000)]
        self.assertEqual(len(out_16k), 4)
        self.assertAlmostEqual(out_16k[0], -1.0, places=5)
        self.assertAlmostEqual(out_16k[1], 0.0, places=5)
        self.assertAlmostEqual(out_16k[2], 0.5, places=5)
        self.assertAlmostEqual(out_16k[3], 32767 / 32768.0, places=5)

        pcm_48k = make_sine_pcm_s16le(48000, 0.1)
        out_48k = haas_worker.pcm_s16le_to_16k(pcm_48k, 48000)
        self.assertEqual(len(out_48k), 1600)

        pcm_44k = make_sine_pcm_s16le(44100, 0.1)
        out_44k = haas_worker.pcm_s16le_to_16k(pcm_44k, 44100)
        self.assertAlmostEqual(len(out_44k), 1600, delta=2)

        pcm_8k = make_sine_pcm_s16le(8000, 0.1)
        out_8k = haas_worker.pcm_s16le_to_16k(pcm_8k, 8000)
        self.assertEqual(len(out_8k), 1600)

        self.assertEqual(len(haas_worker.pcm_s16le_to_16k(b"", 16000)), 0)
        with self.assertRaises(ValueError):
            haas_worker.pcm_s16le_to_16k(b"\x00\x01\x02", 16000)
        for bad_rate in (0, -16000, True, "16000"):
            with self.assertRaises(ValueError):
                haas_worker.pcm_s16le_to_16k(pcm_16k, bad_rate)  # type: ignore[arg-type]

    def test_48k_decimation_matches_polyphase_filter_at_the_edges(self) -> None:
        try:
            import numpy as np
            from scipy.signal import resample_poly
        except ImportError:
            self.skipTest("Requires the Haas audio dependencies")
        rng = np.random.default_rng(4816)
        for n in [1, 2, 3, 60, 61, 62, 16003, 48000]:
            samples = rng.integers(-32768, 32768, size=n, dtype="<i2")
            expected = resample_poly(samples.astype(np.float32) / 32768, 1, 3)
            actual = haas_worker.pcm_s16le_to_16k(samples.tobytes(), 48000)
            self.assertEqual(actual.dtype, np.float32)
            self.assertEqual(len(actual), (n + 2) // 3)
            np.testing.assert_allclose(actual, expected, atol=1e-6, rtol=0)

    def test_pcm_s16le_pure_python_fallback_without_numpy(self) -> None:
        pcm_16k = make_pcm_s16le([-32768, 0, 16384, 32767])
        pcm_48k = make_sine_pcm_s16le(48000, 0.05)
        with mock.patch.dict(sys.modules, {"numpy": None}):
            out_16k = haas_worker.pcm_s16le_to_16k(pcm_16k, 16000)
            self.assertIsInstance(out_16k, list)
            self.assertEqual(len(out_16k), 4)
            self.assertAlmostEqual(out_16k[0], -1.0, places=5)
            self.assertAlmostEqual(out_16k[2], 0.5, places=5)

            out_48k = haas_worker.pcm_s16le_to_16k(pcm_48k, 48000)
            self.assertEqual(len(out_48k), 800)
            self.assertEqual(haas_worker.pcm_s16le_to_16k(b"", 16000), [])

    def test_protocol4_chunks_keywords_partial_final_and_id_reuse(self) -> None:
        engine = RecordingEngine()
        pcm_a = make_pcm_s16le([100, 200, 300, 400])
        pcm_b = make_pcm_s16le([500, 600])
        pcm_48k = make_sine_pcm_s16le(48000, 0.05)

        lines = [
            encode_chunk("p0", 0, pcm_a),
            encode_chunk("s0", 0, pcm_48k[: len(pcm_48k) // 2]),
            encode_chunk("p0", 1, pcm_b),
            encode_chunk("s0", 1, pcm_48k[len(pcm_48k) // 2 :]),
            encode_transcribe("p0", sample_rate=16000),
            encode_transcribe("s0", sample_rate=48000, keywords="OpenHinoVoice"),
            # Reuse s0 starting from seq 0 after the previous request.
            encode_chunk("s0", 0, b""),
            encode_transcribe("s0", sample_rate=16000),
        ]
        stdout = io.StringIO()
        code = haas_worker.serve_streams(engine, io.StringIO("\n".join(lines) + "\n"), stdout)
        self.assertEqual(code, 0)

        events = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
        self.assertEqual(events[0]["type"], "ready")
        self.assertEqual(events[0]["protocol"], 4)
        self.assertEqual(
            events[1:],
            [
                {"type": "end", "id": "p0", "text": "len=6", "stop": "complete"},
                {"type": "end", "id": "s0", "text": "len=800", "stop": "complete"},
                {"type": "end", "id": "s0", "text": "len=0", "stop": "complete"},
            ],
        )
        self.assertEqual(len(engine.calls), 3)

    def test_cancel_running_queued_buffering_and_unknown(self) -> None:
        started = threading.Event()
        release = threading.Event()

        def slow_handler(samples: list[float], cancel_event: threading.Event) -> str:
            if len(samples) == 4:
                started.set()
                cancel_event.wait(timeout=2.0)
                return "should-not-emit"
            return f"ok:{len(samples)}"

        engine = RecordingEngine(handler=slow_handler)
        stdout = io.StringIO()
        writer = haas_worker.NdjsonWriter(stdout)
        session = haas_worker.WorkerSession(engine, writer)
        session.start()
        writer.ready()

        try:
            # Start p0 (will block on slow_handler), queue p1, and buffer p2.
            self.assertTrue(session.handle_line(encode_chunk("p0", 0, make_pcm_s16le([1, 2, 3, 4]))))
            self.assertTrue(session.handle_line(encode_transcribe("p0", 16000)))
            self.assertTrue(started.wait(timeout=2.0), "p0 inference must start")

            self.assertTrue(session.handle_line(encode_chunk("p1", 0, make_pcm_s16le([5, 6]))))
            self.assertTrue(session.handle_line(encode_transcribe("p1", 16000)))

            self.assertTrue(session.handle_line(encode_chunk("p2", 0, make_pcm_s16le([7, 8]))))

            # Cancel queued p1, running p0, buffering p2, and unknown p9.
            self.assertTrue(session.handle_line(encode_cancel("p1")))
            self.assertTrue(session.handle_line(encode_cancel("p0")))
            self.assertTrue(session.handle_line(encode_cancel("p2")))
            self.assertTrue(session.handle_line(encode_cancel("p9")))

            # Follow with confirmed final s0.
            self.assertTrue(session.handle_line(encode_chunk("s0", 0, make_pcm_s16le([9, 10]))))
            self.assertTrue(session.handle_line(encode_transcribe("s0", 16000)))
        finally:
            release.set()
            session.close_and_join()

        events = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
        by_id = [(e.get("type"), e.get("id"), e.get("text")) for e in events[1:]]
        self.assertIn(("cancelled", "p1", None), by_id)
        self.assertIn(("cancelled", "p0", None), by_id)
        self.assertIn(("end", "s0", "ok:2"), by_id)
        self.assertFalse(any(e.get("id") in ("p2", "p9") for e in events[1:]))
        # p1 was cancelled while queued, so inference ran only for p0 and s0.
        self.assertEqual(len(engine.calls), 2)

    def test_protocol_errors_and_recovery(self) -> None:
        def flaky_handler(samples: list[float], _cancel_event: threading.Event) -> str:
            if len(samples) == 3:
                raise RuntimeError("boom")
            return f"ok:{len(samples)}"

        engine = RecordingEngine(handler=flaky_handler)
        lines = [
            # Out-of-order seq on s0; following transcribe should not emit a second error.
            encode_chunk("s0", 0, make_pcm_s16le([1, 2])),
            encode_chunk("s0", 2, make_pcm_s16le([3, 4])),
            encode_transcribe("s0", 16000),
            # Recover s0 with seq 0.
            encode_chunk("s0", 0, make_pcm_s16le([1, 2])),
            encode_transcribe("s0", 16000),
            # Missing audio chunks.
            encode_transcribe("missing", 16000),
            # Odd PCM length.
            encode_chunk("odd", 0, b"\x01\x02\x03"),
            encode_transcribe("odd", 16000),
            # Inference exception must not kill the worker.
            encode_chunk("err", 0, make_pcm_s16le([1, 2, 3])),
            encode_transcribe("err", 16000),
            encode_chunk("after", 0, make_pcm_s16le([7, 8])),
            encode_transcribe("after", 16000),
        ]
        stdout = io.StringIO()
        code = haas_worker.serve_streams(engine, io.StringIO("\n".join(lines) + "\n"), stdout)
        self.assertEqual(code, 0)

        events = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()][1:]
        summary = [
            (e["type"], e.get("id"), e.get("error", {}).get("code") if e["type"] == "error" else e.get("text"))
            for e in events
        ]
        self.assertCountEqual(
            summary,
            [
                ("error", "s0", "out_of_order_seq"),
                ("end", "s0", "ok:2"),
                ("error", "missing", "missing_audio"),
                ("error", "odd", "invalid_pcm"),
                ("error", "err", "inference_failed"),
                ("end", "after", "ok:2"),
            ],
        )
        self.assertLess(
            summary.index(("error", "s0", "out_of_order_seq")),
            summary.index(("end", "s0", "ok:2")),
        )
        self.assertLess(
            summary.index(("error", "err", "inference_failed")),
            summary.index(("end", "after", "ok:2")),
        )

    def test_malformed_json_emits_fatal_and_nonzero_exit(self) -> None:
        engine = RecordingEngine()
        stdout = io.StringIO()
        code = haas_worker.serve_streams(engine, io.StringIO("{not json\n"), stdout)
        self.assertEqual(code, 1)
        events = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
        self.assertEqual(events[0]["type"], "ready")
        self.assertEqual(events[1]["type"], "fatal")
        self.assertEqual(events[1]["error"]["code"], "invalid_json")

    def test_turbo_prefers_bf16_and_falls_back_to_fast_cpu(self) -> None:
        haas = mock.Mock()
        torch = mock.Mock()
        fast_cpu = mock.Mock()
        graph = mock.Mock()
        modules = {"haas_fast_cpu": fast_cpu, "haas_turbo": graph}
        torch.cuda.get_device_capability.return_value = (8, 9)
        with mock.patch.dict(sys.modules, modules):
            model, mode = haas_worker.load_backend(haas, torch, "model", "turbo")
            self.assertEqual(mode, "turbo")
            self.assertIs(model, graph.Turbo.return_value)
            haas.Haas.load.assert_called_once_with("model", device="cuda:0", dtype=torch.bfloat16)
            fast_cpu.optimize_cpu.assert_not_called()
            graph.Turbo.side_effect = RuntimeError("out of memory")
            with mock.patch.object(sys, "stderr", io.StringIO()):
                fallback, mode = haas_worker.load_backend(haas, torch, "model", "turbo")
            self.assertEqual(mode, "fast")
            self.assertIs(fallback, fast_cpu.optimize_cpu.return_value)
            torch.cuda.empty_cache.assert_called_once()
            haas.Haas.load.assert_called_with("model", device="cpu", dtype=haas.inference_dtype.return_value)
            torch.cuda.get_device_capability.return_value = (7, 5)
            self.assertEqual(haas_worker.load_backend(haas, torch, "model", "turbo")[1], "fast")
            torch.cuda.is_available.return_value = False
            self.assertEqual(haas_worker.load_backend(haas, torch, "model", "turbo")[1], "fast")
            self.assertEqual(haas_worker.load_backend(haas, torch, "model", "fast")[1], "fast")
            self.assertEqual(graph.Turbo.call_count, 2)

    def test_incompatible_cpu_kernels_reload_fresh_reference_weights(self) -> None:
        haas = mock.Mock()
        original, fresh = object(), object()
        haas.Haas.load.side_effect = [original, fresh]
        fast = mock.Mock()
        fast.optimize_cpu.side_effect = RuntimeError("unsupported operation")
        with mock.patch.dict(sys.modules, {"haas_fast_cpu": fast}), mock.patch.object(sys, "stderr", io.StringIO()):
            backend, name = haas_worker.load_backend(haas, mock.Mock(), "model", "fast")
        fast.optimize_cpu.assert_called_once_with(original)
        self.assertIs(backend, fresh)
        self.assertEqual(name, "reference")

    def test_turbo_cancellation_suppresses_final_and_does_not_start_another_segment(self) -> None:
        cancelled = threading.Event()
        model = mock.Mock()

        def recognize(waves, **kwargs):
            self.assertFalse(kwargs["cancelled"]())
            cancelled.set()
            self.assertTrue(kwargs["cancelled"]())
            return ["must not escape"]

        model.transcribe.side_effect = recognize
        engine = haas_worker.HaasEngine(model, lambda wave: [wave, wave], mock.Mock(), "turbo")
        self.assertEqual(engine.transcribe([0.5], cancelled), "")
        model.transcribe.assert_called_once()

    @mock.patch.dict(os.environ, {"OHV_HAAS_ENGINE": "reference"})
    def test_haas_engine_loads_once_on_cpu_with_8_threads(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            haas_dir = root / "haas-redux"
            model_dir = haas_dir / "output"
            model_dir.mkdir(parents=True)
            model_path = model_dir / "dummy.safetensors"
            model_path.write_bytes(b"placeholder")

            (haas_dir / "haas.py").write_text(
                "\n".join(
                    [
                        "LOAD_CALLS = []",
                        "def inference_dtype(device):",
                        "    return 'fake-fp32' if device == 'cpu' else 'bad'",
                        "def segments(wave):",
                        "    yield wave",
                        "class Haas:",
                        "    @classmethod",
                        "    def load(cls, path, device='cpu', dtype=None):",
                        "        LOAD_CALLS.append((path, device, dtype))",
                        "        return cls()",
                        "    def transcribe(self, waves):",
                        "        return [f'count={len(waves[0])}']",
                    ]
                ),
                encoding="utf-8",
            )

            thread_calls: list[int] = []

            class FakeTensor(list):
                def numel(self) -> int:
                    return len(self)

            fake_torch = types.ModuleType("torch")
            fake_torch.Tensor = FakeTensor
            fake_torch.float32 = "fake-fp32"
            fake_torch.set_num_threads = lambda n: thread_calls.append(n)
            fake_torch.as_tensor = lambda data, dtype=None: FakeTensor(list(data))

            saved_path = list(sys.path)
            saved_cuda = os.environ.get("CUDA_VISIBLE_DEVICES")
            try:
                with mock.patch.dict(sys.modules, {"torch": fake_torch}):
                    sys.modules.pop("haas", None)
                    engine = haas_worker.HaasEngine.load(model_path, haas_dir)
                    loaded_haas = sys.modules["haas"]
                    self.assertEqual(thread_calls, [8])
                    self.assertEqual(os.environ.get("CUDA_VISIBLE_DEVICES"), "")
                    self.assertEqual(
                        loaded_haas.LOAD_CALLS,
                        [(str(model_path), "cpu", "fake-fp32")],
                    )
                    self.assertEqual(engine.transcribe([0.0, 0.5], threading.Event()), "count=2")
                    self.assertEqual(engine.transcribe([0.1, 0.2, 0.3], threading.Event()), "count=3")
                    self.assertEqual(len(loaded_haas.LOAD_CALLS), 1)
            finally:
                sys.modules.pop("haas", None)
                sys.path[:] = saved_path
                if saved_cuda is None:
                    os.environ.pop("CUDA_VISIBLE_DEVICES", None)
                else:
                    os.environ["CUDA_VISIBLE_DEVICES"] = saved_cuda

    def test_cli_subprocess_startup_errors_emit_fatal_ndjson(self) -> None:
        script = REPO_ROOT / "scripts" / "haas_worker.py"
        with tempfile.TemporaryDirectory() as tmp:
            missing_model = Path(tmp) / "missing.safetensors"
            proc = subprocess.run(
                [sys.executable, "-X", "utf8", str(script), "worker", str(missing_model)],
                input="",
                text=True,
                capture_output=True,
                timeout=15,
                check=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            lines = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
            self.assertEqual(len(lines), 1)
            self.assertEqual(lines[0]["type"], "fatal")
            self.assertEqual(lines[0]["error"]["code"], "model_not_found")

            # Existing dummy model but no haas.py in parent.parent.
            isolated_model = Path(tmp) / "sub" / "dummy.safetensors"
            isolated_model.parent.mkdir(parents=True)
            isolated_model.write_bytes(b"x")
            proc2 = subprocess.run(
                [sys.executable, "-X", "utf8", str(script), "worker", str(isolated_model)],
                input="",
                text=True,
                capture_output=True,
                timeout=15,
                check=False,
            )
            self.assertNotEqual(proc2.returncode, 0)
            lines2 = [json.loads(line) for line in proc2.stdout.splitlines() if line.strip()]
            self.assertEqual(len(lines2), 1)
            self.assertEqual(lines2[0]["type"], "fatal")
            self.assertEqual(lines2[0]["error"]["code"], "module_not_found")


if __name__ == "__main__":
    unittest.main()
