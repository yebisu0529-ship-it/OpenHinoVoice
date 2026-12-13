"""Start the isolated Haas profile, optionally with a private loopback editor."""
import ctypes
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
import urllib.request

ROOT = Path(__file__).resolve().parent


def wait_for_editor(server, address):
    client = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + 90
    while server.poll() is None and time.monotonic() < deadline:
        try:
            with client.open(address + "/health", timeout=1) as response:
                if json.load(response).get("status") == "ok" and server.poll() is None:
                    return
        except OSError:
            pass
        time.sleep(0.15)
    raise RuntimeError("ローカル整形モデルを起動できません。通常の音声入力は --editor を外すと使えます。")


def editor_command(cfg, address):
    args = [cfg["server"], "-m", cfg["gguf"], "--alias", "local-editor", "--offline",
            "--host", "127.0.0.1", "--port", str(cfg["port"]), "--cors-origins", address,
            "--no-webui", "--no-slots", "--log-disable", "--ctx-size", "8192",
            "--parallel", "1", "--threads", "6", "--n-gpu-layers", "auto"]
    if cfg.get("speculative"):
        args += ["--spec-type", "ngram-simple", "--spec-ngram-simple-size-n", "2",
                 "--spec-ngram-simple-size-m", "16", "--spec-draft-n-max", "16"]
    return args


def start_editor():
    cfg = json.loads((ROOT / "editor.json").read_text(encoding="utf-8"))
    port = cfg["port"]
    address = f"http://127.0.0.1:{port}"
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", port))
    args = editor_command(cfg, address)
    env = os.environ.copy()
    env.setdefault("CUDA_VISIBLE_DEVICES", "0")
    server = subprocess.Popen(args, cwd=ROOT, env=env, creationflags=subprocess.CREATE_NO_WINDOW,
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        wait_for_editor(server, address)
    except BaseException:
        stop_editor(server)
        raise
    return server


def stop_editor(server):
    if server is not None and server.poll() is None:
        server.terminate()
        server.wait(timeout=10)


def main(editor=False, turbo=False):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenMutexW.restype = ctypes.c_void_p
    existing = kernel.OpenMutexW(0x100000, False, r"Local\OpenHinoVoice.Singleton")
    if existing:
        kernel.CloseHandle(ctypes.c_void_p(existing))
        raise RuntimeError("OpenHinoVoice は起動中です。モードを変えるときはトレイから終了して、もう一度開いてください。")
    profile = ROOT / "profiles" / ("editor" if editor else "direct")
    if not (profile / "OpenHinoVoice" / "config.toml").is_file():
        raise RuntimeError("このモードの設定が見つかりません。")
    app_env = dict(os.environ, APPDATA=str(profile), OHV_PORTABLE="1",
                   OHV_HAAS_ENGINE="turbo" if turbo else "fast")
    if turbo:
        app_env.setdefault("CUDA_VISIBLE_DEVICES", "0")
    server = start_editor() if editor else None
    try:
        subprocess.run([ROOT / "openhinovoice.exe"], cwd=ROOT, env=app_env, check=True,
                       creationflags=subprocess.CREATE_NO_WINDOW)
    finally:
        stop_editor(server)


if __name__ == "__main__":
    try:
        main("--editor" in sys.argv, "--turbo" in sys.argv)
    except Exception as error:
        ctypes.windll.user32.MessageBoxW(None, str(error), "OpenHinoVoice · Haas", 0x30)
