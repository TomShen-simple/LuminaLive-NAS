import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class DeployFilesTest(unittest.TestCase):
    def test_zspace_doc_matches_compat_compose(self):
        compose = (ROOT / "compose.zspace.yaml").read_text(encoding="utf-8")
        compose_body = compose[compose.index("version:"):]
        doc = (ROOT / "docs" / "zspace.md").read_text(encoding="utf-8")
        blocks = re.findall(r"```yaml\n(.*?)```", doc, flags=re.S)
        self.assertIn(compose_body, blocks, "docs/zspace.md 第三节需与 compose.zspace.yaml 保持一致")

    def test_compat_compose_avoids_options_unsupported_by_old_docker(self):
        compose = (ROOT / "compose.zspace.yaml").read_text(encoding="utf-8")
        for key in ("cpus:", "mem_limit:", "pids_limit:", "read_only:", "cap_drop:", "security_opt:", "${"):
            self.assertNotIn(key, compose)

    def test_healthchecks_probe_liveness_not_playlist(self):
        for name in ("Dockerfile", "compose.yaml"):
            text = (ROOT / name).read_text(encoding="utf-8")
            self.assertIn("/api/info", text, name)
            self.assertNotIn("127.0.0.1:8780/healthz", text, name)

    def test_entrypoint_forwards_signals_to_process_group(self):
        dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn('"/usr/bin/tini", "-g"', dockerfile)
        entrypoint = (ROOT / "docker-entrypoint.sh").read_text(encoding="utf-8")
        self.assertIn("python -m app.server &", entrypoint)


if __name__ == "__main__":
    unittest.main()
