# -*- coding: utf-8 -*-
"""v1.3.0 WorkBuddy 规范闸回归：正常树 + 六类漂移必须被发现。"""
import json
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

import check_workbuddy as WB  # noqa: E402


def fixture_root(tmp: Path) -> Path:
    base = tmp / "skill"
    shutil.copytree(ROOT, base, ignore=shutil.ignore_patterns(
        "__pycache__", ".pytest_cache", "*.pyc", "*.pyo", "*.zip", ".git"))
    return base


def failing(report, name):
    return [c for c in report["checks"] if c["name"] == name and not c["ok"]]


class TestCleanTree(unittest.TestCase):
    def test_shipped_tree_passes(self):
        report = WB.check(ROOT)
        self.assertTrue(report["ok"], json.dumps(
            [c for c in report["checks"] if not c["ok"]],
            ensure_ascii=False, indent=2))
        self.assertEqual(report["passed"], len(report["checks"]))

    def test_frontmatter_required_fields(self):
        skill = (ROOT / "SKILL.md").read_text(encoding="utf-8")
        fm = WB._frontmatter(skill)
        for field in WB.REQUIRED_FIELDS:
            self.assertRegex(fm, rf"(?m)^{re.escape(field)}\s*:", field)


class TestDriftDetection(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = fixture_root(Path(self._tmp.name))

    def tearDown(self):
        self._tmp.cleanup()

    def test_missing_author_detected(self):
        p = self.base / "SKILL.md"
        p.write_text(re.sub(r'^author:.*\n', '', p.read_text(encoding="utf-8"),
                            count=1, flags=re.M), encoding="utf-8")
        self.assertTrue(failing(WB.check(self.base), "frontmatter 必填字段齐全"))

    def test_version_drift_detected(self):
        p = self.base / "config.json"
        cfg = json.loads(p.read_text(encoding="utf-8"))
        cfg["version"] = "9.9.9"
        p.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
        self.assertTrue(failing(WB.check(self.base), "版本链一致"))

    def test_bad_resource_ref_detected(self):
        p = self.base / "SKILL.md"
        p.write_text(p.read_text(encoding="utf-8").replace(
            "@references/troubleshooting.md", "@references/gone.md"),
            encoding="utf-8")
        self.assertTrue(failing(WB.check(self.base), "子资源引用路径存在"))

    def test_tool_count_drift_detected(self):
        p = self.base / "SKILL.md"
        text = p.read_text(encoding="utf-8")
        # 跟随文档当前的声明数字注入 +1 漂移，版本升级后此测试无需再改
        m = re.search(r"(\d+)(\s*个?\s*工具)", text)
        p.write_text(
            text[:m.start()] + str(int(m.group(1)) + 1) + m.group(2) + text[m.end():],
            encoding="utf-8")
        self.assertTrue(failing(WB.check(self.base), "MCP 工具数声明一致"))

    def test_binary_drift_detected(self):
        (self.base / "leaked.zip").write_bytes(b"binary")
        self.assertTrue(failing(WB.check(self.base), "交付卫生"))

    def test_hardcoded_secret_detected(self):
        p = self.base / "config.json"
        cfg = json.loads(p.read_text(encoding="utf-8"))
        cfg["ima"]["api_key"] = "hardcoded-secret"
        p.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
        self.assertTrue(failing(WB.check(self.base), "配置不含硬编码密钥"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
