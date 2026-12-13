"""Measure single-utterance worker round trips, excluding microphone, UI and editing."""
import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import time

import numpy as np
import soundfile as sf
from scipy.signal import resample_poly


def load_pcm(path, rate):
    data, source_rate = sf.read(path, dtype="float32", always_2d=True)
    wave = data.mean(axis=1)
    if source_rate != rate:
        wave = resample_poly(wave, rate, source_rate)
    if len(wave) < 480:
        raise ValueError("Expected at least 480 samples")
    return (np.clip(wave, -1, 1) * 32767).astype("<i2").tobytes()


def run(args, mode, pcm):
    env = dict(os.environ, HAAS_REDUX_DIR=str(args.redux.resolve()), OHV_HAAS_ENGINE=mode)
    if mode == "turbo":
        env.setdefault("CUDA_VISIBLE_DEVICES", "0")
    else:
        env["CUDA_VISIBLE_DEVICES"] = "-1"
    cmd = [sys.executable, "-I", "-X", "utf8", str(args.worker.resolve()), "worker", str(args.model.resolve())]
    started = time.perf_counter()
    with ThreadPoolExecutor(1) as pool:
        child = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

        def receive():
            line = pool.submit(child.stdout.readline).result(timeout=120)
            if not line:
                raise RuntimeError("Worker exited unexpectedly")
            return json.loads(line)

        def send(**message):
            child.stdin.write(json.dumps(message, separators=(",", ":")).encode() + b"\n")

        try:
            ready = receive()
            if ready.get("type") != "ready" or ready.get("protocol") != 4:
                raise RuntimeError(ready)
            startup = time.perf_counter() - started
            backend = ready["engine"]
            elapsed = []
            text = None
            for _ in range(1 + args.runs):
                start = time.perf_counter()
                for seq, offset in enumerate(range(0, len(pcm), 65536)):
                    chunk = base64.b64encode(pcm[offset:offset + 65536]).decode("ascii")
                    send(type="chunk", id="s0", seq=seq, pcm=chunk)
                send(type="transcribe", id="s0", sample_rate=args.rate)
                child.stdin.flush()
                event = receive()
                elapsed.append(1000 * (time.perf_counter() - start))
                if event.get("id") != "s0" or event.get("type") != "end" or event.get("stop") != "complete":
                    raise RuntimeError(event)
                if not event["text"] or (text is not None and event["text"] != text):
                    raise RuntimeError("Empty or inconsistent recognition result")
                text = event["text"]
            child.stdin.close()
            if child.wait(timeout=15):
                raise RuntimeError("Worker shutdown failed")
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()
            child.stdin.close()
            child.stdout.close()
    return dict(requested=mode, backend=backend, startup_s=round(startup, 3),
                first_ms=round(elapsed[0], 2), median_ms=round(statistics.median(elapsed[1:]), 2),
                runs_ms=[round(t, 2) for t in elapsed[1:]]), text


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wav", type=Path)
    parser.add_argument("--redux", required=True, type=Path)
    parser.add_argument("--model", type=Path)
    parser.add_argument("--worker", type=Path, default=Path(__file__).with_name("haas_worker.py"))
    parser.add_argument("--rate", type=int, choices=(16000, 48000), default=48000)
    parser.add_argument("--runs", type=int, default=9)
    parser.add_argument("--modes", choices=("reference", "fast", "turbo"), nargs="+",
                        default=["reference", "fast", "turbo"])
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("--runs must be positive")
    if args.model is None:
        args.model = args.redux / "output" / "haas-ja-ternary.safetensors"
    pcm = load_pcm(args.wav, args.rate)
    baseline = None
    for mode in args.modes:
        row, text = run(args, mode, pcm)
        if baseline is None:
            baseline = text
        row.update(audio_s=len(pcm) / (2 * args.rate), rate=args.rate, matches_first_mode=text == baseline)
        print(json.dumps(row), flush=True)


if __name__ == "__main__":
    main()
