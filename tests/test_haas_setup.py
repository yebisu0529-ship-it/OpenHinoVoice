import hashlib
import json
from pathlib import Path
import runpy
import sys
import tempfile
import tomllib
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import setup_haas


class HaasSetup(unittest.TestCase):
    def test_editor_drafting_is_local_and_opt_in(self):
        runner = runpy.run_path(str(setup_haas.HERE / "launch_haas.pyw"))
        address = "http://127.0.0.1:45001"
        cfg = dict(server="server.exe", gguf="model.gguf", port=45001)
        plain = runner["editor_command"](cfg, address)
        self.assertNotIn("--spec-type", plain)
        fast = runner["editor_command"](dict(cfg, speculative=True), address)
        self.assertEqual(fast[:len(plain)], plain)
        self.assertEqual(fast[fast.index("--spec-type") + 1], "ngram-simple")
        self.assertEqual(fast[fast.index("--host") + 1], "127.0.0.1")
        self.assertIn("--offline", fast)
        self.assertIn("--log-disable", fast)

    def test_separate_offline_profiles(self):
        model = Path("日本語 入力") / "model.safetensors"
        for port in (None, 42786):
            cfg = tomllib.loads(setup_haas.profile(model, port))
            self.assertEqual(cfg["model"], str(model))
            self.assertTrue(cfg["hold_to_talk"])
            self.assertFalse(cfg["sound_events"]["start"])
            self.assertEqual(cfg["keep_worker_minutes"], 60)
            self.assertTrue(cfg["format"]["offline"])
            self.assertFalse(cfg["recovery_history"])
            self.assertFalse(cfg["format"]["save_history"])
            self.assertEqual(cfg["edit_mode"], bool(port))
            if port:
                self.assertEqual(cfg["format"]["base_url"], f"http://127.0.0.1:{port}/v1")
            else:
                self.assertFalse(cfg["format"].get("model"))

    def test_artifact_requires_matching_revision_core_checks_and_hashes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            meta = dict(revision="abc", coreClipboardVerified=True, coreTextInsertionVerified=True)
            checks = dict(revision="abc", scope="full", status="passed", tests=dict(passed=1, failed=0))
            (root / "verification.json").write_text(json.dumps(checks))
            (root / "build.json").write_text(json.dumps(meta))
            files = ("openhinovoice.exe", "haas_worker.py", "haas_fast_cpu.py", "haas_turbo.py", "launch_haas.pyw")
            for name in files:
                (root / name).write_bytes(b"fixture")
            digest = hashlib.sha256(b"fixture").hexdigest()
            (root / "SHA256SUMS.txt").write_text("".join(f"{digest} *{name}\n" for name in files))
            setup_haas.verify_artifact(root, "abc")
            with self.assertRaises(ValueError):
                setup_haas.verify_artifact(root, "other")
            for flag in ("coreClipboardVerified", "coreTextInsertionVerified"):
                (root / "build.json").write_text(json.dumps({**meta, flag: False}))
                with self.assertRaises(ValueError):
                    setup_haas.verify_artifact(root, "abc")
            (root / "build.json").write_text(json.dumps(meta))
            for name in files:
                (root / name).write_bytes(b"unexpected")
                with self.assertRaises(ValueError):
                    setup_haas.verify_artifact(root, "abc")
                (root / name).write_bytes(b"fixture")


if __name__ == "__main__":
    unittest.main()
