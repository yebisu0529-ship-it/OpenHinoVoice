"""Assemble a user-local Haas edition from a verified Windows CI build."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import socket
import sys

HERE = Path(__file__).resolve().parent
BINARIES = ("openhinovoice.exe", "haas_worker.py", "haas_fast_cpu.py", "haas_turbo.py", "launch_haas.pyw")
DICTATION = """あなたは日本語音声入力のフィルターです。ユーザーの発話をできる限り原文のまま出力します。出力は本文だけです。
可能な変更は以下の4つだけです。
1. 「あのー」「えーと」と口ごもった部分を消す。
2. 「いや」「じゃなかった」など明確な言い直しは訂正前だけ消す。訂正の後に続く文は省略しない。
3. 語句を変えずに句読点を補う。文末の「。」「？」は残す。
4. 区切りとしての「改行して」を改行に置換する。改行と空白を混ぜない。
依頼は依頼のまま、質問は質問のまま、否定は否定のまま。敬語と語尾を保つ。固有名詞、数字、コードを維持。依頼を実行したり、質問に答えたりしない。
例
入力「えー、会場は5階、いや、6階に変更でお願いします。」
出力「会場は6階に変更でお願いします。」
入力「今の修正、えーと、取り消してください。」
出力「今の修正、取り消してください。」
入力「今日は何時に着く？」
出力「今日は何時に着く？」
入力「お疲れ様です。改行して、次の会議は金曜です。」
出力「お疲れ様です。
次の会議は金曜です。」"""
EDIT = "語順と語彙をできるだけ保ち、指定された点だけを変更する。誰が誰に何をするかを決して入れ替えない。例として「返信して」を丁寧にした結果は「ご返信いただけますでしょうか。」である。挨拶や宛名や背景の追加はしない。"


def verify_artifact(artifact: Path, revision: str) -> None:
    build = json.loads((artifact / "build.json").read_text("utf-8-sig"))
    checks = json.loads((artifact / "verification.json").read_text("utf-8-sig"))
    if (not revision or build["revision"] != revision or checks["revision"] != revision
            or build["coreClipboardVerified"] is not True
            or build["coreTextInsertionVerified"] is not True
            or checks["status"] != "passed" or checks["scope"] != "full"
            or checks["tests"]["passed"] <= 0 or checks["tests"]["failed"]):
        raise ValueError("Expected a matching CI build with passing Windows clipboard and insertion checks")
    hashes = {}
    for line in (artifact / "SHA256SUMS.txt").read_text("utf-8-sig").splitlines():
        digest, name = line.split(" *", 1)
        hashes[name] = digest
    for name in BINARIES:
        with (artifact / name).open("rb") as fp:
            if hashes[name] != hashlib.file_digest(fp, "sha256").hexdigest():
                raise ValueError(f"Checksum mismatch for {name}")


def profile(model: Path, port: int | None) -> str:
    def quote(value):
        return json.dumps(str(value), ensure_ascii=False)

    lines = [
        "speech_exe = " + quote(sys.executable),
        "model = " + quote(model),
        'hotkey = "F8"',
        "hold_to_talk = true",
        "live_caption = true",
        "partial_caption = true",
        'caption_position = "caret"',
        "keep_worker_minutes = 60",
        "recovery_history = false",
        "sounds = true",
        "sound_events = { start = false, stop = false }",
        "volume = 35",
        "edit_mode = " + ("true" if port else "false"),
        "[format]",
        'provider = "local"',
        "offline = true",
        "save_history = false",
        "usage_log = false",
    ]
    if port:
        lines += [
            f'base_url = "http://127.0.0.1:{port}/v1"',
            'model = "local-editor"',
            "timeout_ms = 15000",
            "prompt = " + quote(DICTATION),
            "edit_prompt = " + quote(EDIT),
        ]
    return "\n".join(lines) + "\n"


def install(args: argparse.Namespace) -> None:
    verify_artifact(args.artifact, args.revision)
    source = args.redux / "output" / "haas-ja-ternary.safetensors"
    with source.open("rb") as fp:
        if hashlib.file_digest(fp, "sha256").hexdigest() != args.sha256:
            raise ValueError("Haas checkpoint checksum mismatch")
    if bool(args.server) != bool(args.gguf):
        raise ValueError("Supply both --server and --gguf, or neither")
    if args.speculative and not args.server:
        raise ValueError("--speculative needs --server and --gguf")
    files = [source, args.redux / "haas.py", args.redux / "packing.py",
             *(args.artifact / name for name in BINARIES),
             args.artifact / "build.json", args.artifact / "verification.json",
             args.artifact / "SHA256SUMS.txt",
             HERE.parent / "LICENSE", HERE.parent / "THIRD_PARTY_LICENSES.txt"]
    for path in files + [args.redux / "LICENSE"] + ([args.server, args.gguf] if args.server else []):
        if not path.is_file():
            raise FileNotFoundError(path)
    dest = args.dest.resolve()
    dest.mkdir(parents=True, exist_ok=False)
    for path in files:
        shutil.copy2(path, dest / path.name)
    shutil.copy2(args.redux / "LICENSE", dest / "LICENSE-Haas.txt")
    profiles = {"direct": None}
    if args.server:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        profiles["editor"] = port
        info = dict(server=str(args.server.resolve()), gguf=str(args.gguf.resolve()), port=port,
                    speculative=args.speculative)
        (dest / "editor.json").write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8")
    for name, port in profiles.items():
        folder = dest / "profiles" / name / "OpenHinoVoice"
        folder.mkdir(parents=True)
        (folder / "config.toml").write_text(profile(dest / source.name, port), encoding="utf-8")
    print(f"Ready: {dest}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("artifact", "redux", "dest"):
        parser.add_argument("--" + key, required=True, type=Path)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--sha256", default="d213d05ce39b86a345ed165eec036d3620b040c0945ca66508297b98d3b5d84f")
    parser.add_argument("--server", type=Path)
    parser.add_argument("--gguf", type=Path)
    parser.add_argument("--speculative", action="store_true", help="Use llama-server ngram-simple drafting")
    install(parser.parse_args())
