# -*- coding: utf-8 -*-
"""WorkBuddy 技能包合规自检（v1.5.0，零依赖）。

对照 https://open.workbuddy.cn/docs/skill 的要求检查：
- SKILL.md 根目录与 frontmatter 8 个必填字段
- version 链（SKILL/_meta/config/mcp_server/README）
- @references/@templates 引用与目录内容真实存在
- MCP 工具数声明与 TOOLS schema 一致
- 测试数量声明与实际收集数一致
- 交付卫生（无 pyc/二进制/无扩展名残留）与凭证不落包

用法：python scripts/check_workbuddy.py [--json] [--strict]
"""
from __future__ import annotations

import ast
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent.parent

REQUIRED_FIELDS = ("name", "display_name", "display_name_en", "description",
                   "description_zh", "description_en", "version", "author")
RECOMMENDED_FIELDS = ("allowed-tools", "examples_zh", "examples_en")
BINARY_SUFFIXES = {".pyc", ".pyo", ".zip", ".db", ".sqlite", ".sqlite3",
                   ".log", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp",
                   ".ico", ".tif", ".tiff", ".pdf", ".docx", ".xlsx", ".pptx",
                   ".mp3", ".mp4", ".wav", ".avi", ".woff", ".woff2",
                   ".ttf", ".otf", ".exe", ".dll", ".so", ".dylib",
                   ".bin", ".dat", ".jar", ".whl"}
DISALLOWED_NAMES = {".gitignore", ".gitattributes", ".gitmodules", ".env",
                    ".DS_Store", ".editorconfig", ".npmignore", ".dockerignore",
                    "LICENSE", "LICENCE", "NOTICE", "AUTHORS", "CHANGELOG",
                    "CONTRIBUTING", "Makefile"}
REPO_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif"}


def _is_git_checkout(root: Path) -> bool:
    git = root / ".git"
    return git.is_dir() and (git / "HEAD").is_file()


def _read(rel: str, base: Path = ROOT) -> str:
    p = base / rel
    return p.read_text(encoding="utf-8") if p.is_file() else ""


def _json(rel: str, base: Path = ROOT) -> Dict[str, Any]:
    try:
        value = json.loads(_read(rel, base))
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _frontmatter(text: str) -> str:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return ""
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            return "\n".join(lines[1:i])
    return ""


def _tool_count(base: Path) -> int:
    src = _read("mcp_server.py", base)
    try:
        tree = ast.parse(src)
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(
                    isinstance(t, ast.Name) and t.id == "TOOLS" for t in node.targets):
                value = ast.literal_eval(node.value)
                if isinstance(value, list):
                    return len(value)
    except (ValueError, SyntaxError, TypeError):
        pass
    return len(re.findall(r'\{\s*["\']name["\']\s*:', src))


def check(base: Optional[Path] = None) -> Dict[str, Any]:
    root = Path(base) if base else ROOT
    checks: List[Dict[str, Any]] = []

    def add(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    skill = _read("SKILL.md", root)
    add("SKILL.md 存在", bool(skill), "技能包根目录缺少 SKILL.md")
    fm = _frontmatter(skill)
    missing = [f for f in REQUIRED_FIELDS if not re.search(
        rf"^{re.escape(f)}\s*:", fm, re.M)]
    add("frontmatter 必填字段齐全", not missing, f"缺少：{missing}")
    recommended = [f for f in RECOMMENDED_FIELDS if not re.search(
        rf"^{re.escape(f)}\s*:", fm, re.M)]
    add("frontmatter 推荐字段齐全", not recommended, f"缺少：{recommended}")

    # 版本链
    versions: Dict[str, str] = {}
    m = re.search(r"^version:\s*([\d.]+)", fm, re.M)
    if m:
        versions["SKILL.md"] = m.group(1)
    for rel in ("_meta.json", "config.json"):
        if _json(rel, root).get("version"):
            versions[rel] = str(_json(rel, root)["version"])
    m = re.search(r'SERVER_VERSION\s*=\s*["\']([\d.]+)["\']',
                  _read("mcp_server.py", root))
    if m:
        versions["mcp_server.py"] = m.group(1)
    m = re.search(r"^#\s*[\w-]+\s+v([\d.]+)", _read("README.md", root), re.M)
    if m:
        versions["README.md"] = m.group(1)
    uniq = sorted(set(versions.values()))
    add("版本链一致", len(uniq) == 1 and len(versions) == 5,
        f"{versions}" if len(uniq) != 1 else f"v{uniq[0]}（{len(versions)} 处）")

    # 目录与引用
    for rel in ("references", "scripts", "templates"):
        p = root / rel
        non_empty = p.is_dir() and any(f.is_file() for f in p.rglob("*"))
        add(f"{rel}/ 含有效内容", non_empty, f"{rel}/ 缺失或为空")
    refs = sorted(set(re.findall(
        r"@((?:references|templates)/[A-Za-z0-9_./-]+\.(?:md|py|sh))", skill)))
    bad_refs = sorted(r for r in refs if not (root / r).is_file())
    add("子资源引用路径存在", bool(refs) and not bad_refs,
        f"引用 {len(refs)} 处；失效 {bad_refs}")

    # 工具数
    n_tools = _tool_count(root)
    docs = skill + _read("README.md", root)
    tool_nums = {int(n) for n in re.findall(r"(\d+)\s*个?\s*工具", docs)}
    rows = re.findall(r"^\|\s*\d+\s*\|\s*`([a-z_]+)`", skill, re.M)
    add("MCP 工具数声明一致", tool_nums == {n_tools} and len(rows) == n_tools,
        f"声明 {sorted(tool_nums)} / 表格 {len(rows)} / TOOLS {n_tools}")

    # 测试数
    test_files = sorted((root / "tests").glob("test_*.py"))
    n_tests = sum(len(re.findall(r"^\s*def test_",
                                 f.read_text(encoding="utf-8"), re.M))
                  for f in test_files)
    quoted = {int(n) for n in re.findall(r"(\d+)\s*项[，\n]", docs)}
    latest = re.search(r"测试\s*\d+\s*(?:→|->)\s*(\d+)", skill)
    if latest:
        quoted.add(int(latest.group(1)))
    # pytest 收集数含参数化展开，可能大于源文件里的 def test_ 数；
    # 以 _meta.testCount 作为文档口径的单一事实源，并要求它不低于静态函数数。
    declared_count = _json("_meta.json", root).get("testCount")
    add("测试数量声明一致",
        bool(quoted) and quoted == {declared_count} and declared_count >= n_tests,
        f"文档 {sorted(quoted)} / _meta {declared_count} / 静态函数 {n_tests}")

    # 凭证不落包
    config = _json("config.json", root)
    secrets = [k for k in ("ima", "dify")
               if config.get(k, {}).get("api_key") not in (None, "", "your-ima-key")]
    add("配置不含硬编码密钥", not secrets, f"疑似密钥字段：{secrets}")

    # 交付卫生（pytest 会话内强制写入的字节码豁免）
    in_pytest = bool(os.environ.get("PYTEST_CURRENT_TEST"))
    bad: List[str] = []
    for p in root.rglob("*"):
        if not p.is_file():
            continue
        rel_parts = p.relative_to(root).parts
        rel = p.relative_to(root).as_posix()
        if ".git" in rel_parts:
            continue
        if _is_git_checkout(root):
            if len(rel_parts) == 1 and p.name in DISALLOWED_NAMES:
                continue  # GitHub 仓库根级元数据，不进技能包
            if (len(rel_parts) == 2 and rel_parts[0] == "assets"
                    and p.suffix.lower() in REPO_IMAGE_SUFFIXES):
                continue  # README 配图，不进技能包
        if p.name in DISALLOWED_NAMES:
            bad.append(str(p.relative_to(root)) + "（禁止上传的元数据文件）")
        elif p.suffix.lower() in BINARY_SUFFIXES and not (
                p.suffix.lower() in {".pyc", ".pyo"} and in_pytest):
            bad.append(str(p.relative_to(root)))
        elif not p.suffix and not p.name.startswith("."):
            bad.append(str(p.relative_to(root)) + "（无扩展名）")
    if not in_pytest:
        for p in root.rglob("__pycache__"):
            if p.is_dir():
                bad.append(str(p.relative_to(root)))
    add("交付卫生", not bad, f"违规 {sorted(set(bad))[:8]}")

    passed = sum(1 for c in checks if c["ok"])
    return {"schema": "wechat-article-scraper/workbuddy-check@1",
            "ok": passed == len(checks), "passed": passed,
            "failed": len(checks) - passed, "checks": checks}


def format_summary(report: Dict[str, Any]) -> str:
    lines = [f"WorkBuddy 合规校验: {'通过' if report['ok'] else '失败'} "
             f"({report['passed']}/{report['passed'] + report['failed']})"]
    for item in report["checks"]:
        mark = "OK" if item["ok"] else "FAIL"
        detail = f" — {item['detail']}" if item["detail"] and not item["ok"] else ""
        lines.append(f"  [{mark}] {item['name']}{detail}")
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    args = list(argv if argv is not None else sys.argv[1:])
    report = check()
    if "--json" in args:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_summary(report))
    return 1 if (not report["ok"] and "--strict" in args) else 0


if __name__ == "__main__":
    raise SystemExit(main())
