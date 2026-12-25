#!/usr/bin/env python3
"""Build index.md and self-contained offline index.html from *.md, then sync to GitHub.

Usage:
    python build.py
    python build.py --no-push

Single source of truth: the category Markdown files (cold.md, hot.md, etc.),
plus optional split subdirectories (e.g. hot/*.md), playbook.md, and menus/*.md.
Zero third-party dependencies.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent

GITHUB_OWNER = "patpat9"
GITHUB_REPO = "recipes"
GITHUB_BRANCH = "main"
GITHUB_REPO_URL = f"https://github.com/{GITHUB_OWNER}/{GITHUB_REPO}"
GITHUB_BASE_URL = f"{GITHUB_REPO_URL}/blob/{GITHUB_BRANCH}"
PAGES_URL = f"https://{GITHUB_OWNER}.github.io/{GITHUB_REPO}/"

CATEGORIES: List[Tuple[str, str, str]] = [
    ("cold", "冷菜", "冷菜 / 凉拌 / 渍物 / 沙拉"),
    ("hot", "热菜", "热菜（不分前菜/主菜/配菜）"),
    ("soups", "汤羹", "汤羹 / 炖汤"),
    ("staples", "主食", "主食 / 面点 / 烘焙"),
    ("sauces", "酱汁", "可复用基础酱汁 / 料汁 / 高汤 / 腌料"),
    ("desserts", "甜品", "甜品 / 饮品"),
]

CATEGORY_MAP = {cid: label for cid, label, _ in CATEGORIES}

ROLE_ORDER: List[str] = ["前菜", "主菜", "配菜", "汤品", "主食", "酱汁", "甜品", "饮品"]

STATUS_LABELS: Dict[str, str] = {
    "draft": "未试做",
    "testing": "调参中",
    "locked": "已定型",
}

META_RE = re.compile(r"^>\s*(.+)$")
H2_RE = re.compile(r"^##\s+(.+?)\s*$")
KV_SPLIT_RE = re.compile(r"\s*\|\s*")
TAG_CLEAN_RE = re.compile(r"[`]")


@dataclass
class Recipe:
    id: str
    title: str
    category: str
    category_label: str
    source_file: str  # relative to recipes/, forward slashes
    source_uri: str
    status: str
    version: str
    roles: List[str]
    servings: str
    tags: List[str]
    variants: List[str]
    equipment: str
    prep_ahead: str
    last_cooked: str
    markdown: str
    search_text: str


@dataclass
class MenuEntry:
    id: str
    title: str
    markdown: str
    has_retro: bool


@dataclass
class Doc:
    id: str
    title: str
    kind: str  # "playbook" | "menu"
    source_file: str
    source_uri: str
    markdown: str
    sections: List[str]
    menus: List[MenuEntry]


def slugify(text: str, existing: set[str]) -> str:
    base = re.sub(r"[^\w\u4e00-\u9fff-]+", "-", text.strip().lower()).strip("-")
    if not base:
        base = "item"
    candidate = base
    n = 2
    while candidate in existing:
        candidate = f"{base}-{n}"
        n += 1
    existing.add(candidate)
    return candidate


def parse_meta_line(line: str) -> Dict[str, str]:
    m = META_RE.match(line.strip())
    if not m:
        return {}
    raw = m.group(1)
    if "状态" not in raw and "版本" not in raw:
        return {}
    result: Dict[str, str] = {}
    for part in KV_SPLIT_RE.split(raw):
        if ":" in part:
            k, v = part.split(":", 1)
        elif "：" in part:
            k, v = part.split("：", 1)
        else:
            continue
        key = k.strip()
        val = TAG_CLEAN_RE.sub("", v.strip())
        result[key] = val
    return result


def collect_category_files(cat_id: str) -> List[Path]:
    files: List[Path] = []
    single = ROOT / f"{cat_id}.md"
    if single.is_file():
        files.append(single)
    subdir = ROOT / cat_id
    if subdir.is_dir():
        files.extend(sorted(p for p in subdir.glob("*.md") if p.is_file()))
    return files


TOC_START = "<!-- TOC:START -->"
TOC_END = "<!-- TOC:END -->"
TOC_BLOCK_RE = re.compile(
    rf"\n?{re.escape(TOC_START)}.*?{re.escape(TOC_END)}\n?",
    re.DOTALL,
)
H3_RE = re.compile(r"^###\s+(.+?)\s*$")


def strip_toc(text: str) -> str:
    return TOC_BLOCK_RE.sub("\n", text)


def gfm_anchor(title: str, seen: Dict[str, int]) -> str:
    # GitHub / VS Code / Obsidian compatible anchor slug
    s = re.sub(r"[`*_~]", "", title).strip().lower()
    s = re.sub(r"[^\w\u4e00-\u9fff\s-]", "", s)
    s = re.sub(r"\s+", "-", s).strip("-")
    if not s:
        s = "section"
    count = seen.get(s, 0)
    seen[s] = count + 1
    return f"{s}-{count}" if count else s


def build_toc_block(text: str, include_h3: bool = False) -> str:
    clean = strip_toc(text)
    items: List[str] = []
    seen: Dict[str, int] = {}
    in_code = False
    for line in clean.splitlines():
        if line.strip().startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            continue
        m2 = H2_RE.match(line)
        if m2:
            t = m2.group(1).strip()
            if t == "目录":
                continue
            items.append(f"- [{t}](#{gfm_anchor(t, seen)})")
            continue
        if include_h3:
            m3 = H3_RE.match(line)
            if m3:
                t = m3.group(1).strip()
                items.append(f"  - [{t}](#{gfm_anchor(t, seen)})")
    if not items:
        return ""
    return f"{TOC_START}\n## 目录\n\n" + "\n".join(items) + f"\n{TOC_END}"


def sync_file_toc(path: Path, include_h3: bool = False) -> bool:
    original = path.read_text(encoding="utf-8")
    toc = build_toc_block(original, include_h3=include_h3)
    if not toc:
        return False
    without_toc = strip_toc(original)
    # Place TOC cleanly right before the first standalone "---" divider
    m_div = re.search(r"(?m)^---\s*$", without_toc)
    if m_div:
        head = without_toc[:m_div.start()].rstrip()
        tail = without_toc[m_div.start():]
        updated = f"{head}\n\n{toc}\n\n{tail}"
    else:
        m_h2 = re.search(r"(?m)^##\s+", without_toc)
        if not m_h2:
            return False
        head = without_toc[:m_h2.start()].rstrip()
        tail = without_toc[m_h2.start():]
        updated = f"{head}\n\n{toc}\n\n{tail}"
    if updated != original:
        path.write_text(updated, encoding="utf-8")
        return True
    return False


def parse_recipes(used_ids: set[str]) -> List[Recipe]:
    recipes: List[Recipe] = []
    for cat_id, cat_label, _ in CATEGORIES:
        for path in collect_category_files(cat_id):
            rel = path.relative_to(ROOT).as_posix()
            text = strip_toc(path.read_text(encoding="utf-8"))
            lines = text.splitlines()

            current_title: Optional[str] = None
            current_lines: List[str] = []

            def flush() -> None:
                nonlocal current_title, current_lines
                if not current_title:
                    return
                body_lines = list(current_lines)
                while body_lines and (not body_lines[-1].strip() or body_lines[-1].strip() == "---"):
                    body_lines.pop()

                meta: Dict[str, str] = {}
                for bl in body_lines[:5]:
                    parsed = parse_meta_line(bl)
                    if parsed:
                        meta = parsed
                        break

                roles = [
                    x.strip()
                    for x in meta.get("角色", "").split(",")
                    if x.strip() and x.strip() != "-"
                ]
                tags = [
                    t.strip()
                    for t in meta.get("标签", "").split(",")
                    if t.strip() and t.strip() != "-"
                ]
                variants = [
                    v.strip()
                    for v in re.split(r"\s*/\s*", meta.get("变体", ""))
                    if v.strip() and v.strip() != "-"
                ]
                md = f"## {current_title}\n" + "\n".join(body_lines).rstrip() + "\n"
                search_plain = re.sub(r"[#*`>|~\[\]()]", " ", md)
                search_plain = re.sub(r"\s+", " ", search_plain).strip().lower()

                recipes.append(
                    Recipe(
                        id=slugify(f"{cat_id}-{current_title}", used_ids),
                        title=current_title,
                        category=cat_id,
                        category_label=cat_label,
                        source_file=rel,
                        source_uri=github_uri(rel),
                        status=meta.get("状态", "draft") or "draft",
                        version=meta.get("版本", "v0.1") or "v0.1",
                        roles=roles,
                        servings=meta.get("基准", "-") or "-",
                        tags=tags,
                        variants=variants,
                        equipment=meta.get("设备", "-") or "-",
                        prep_ahead=meta.get("提前量", "-") or "-",
                        last_cooked=meta.get("最近试做", "-") or "-",
                        markdown=md,
                        search_text=search_plain,
                    )
                )
                current_title = None
                current_lines = []

            in_code = False
            for line in lines:
                if line.strip().startswith("```"):
                    in_code = not in_code
                if not in_code:
                    m = H2_RE.match(line)
                    if m:
                        flush()
                        current_title = m.group(1).strip()
                        current_lines = []
                        continue
                if current_title is not None:
                    current_lines.append(line)
            flush()
    return recipes


def extract_h2_sections(text: str) -> List[str]:
    sections: List[str] = []
    in_code = False
    for line in text.splitlines():
        if line.strip().startswith("```"):
            in_code = not in_code
            continue
        if not in_code:
            m = H2_RE.match(line)
            if m:
                sections.append(m.group(1).strip())
    return sections


def extract_menu_entries(text: str, doc_id: str) -> List[MenuEntry]:
    entries: List[MenuEntry] = []
    lines = text.splitlines()
    current_title: Optional[str] = None
    current_lines: List[str] = []
    in_code = False

    def flush() -> None:
        nonlocal current_title, current_lines
        if not current_title:
            return
        body = list(current_lines)
        while body and (not body[-1].strip() or body[-1].strip() == "---"):
            body.pop()
        md = f"## {current_title}\n" + "\n".join(body).rstrip() + "\n"
        has_retro = ("本场复盘" in md) and ("待试做后填写" not in md)
        idx = len(entries)
        entries.append(
            MenuEntry(
                id=f"{doc_id}-{idx}",
                title=current_title,
                markdown=md,
                has_retro=has_retro,
            )
        )
        current_title = None
        current_lines = []

    for line in lines:
        if line.strip().startswith("```"):
            in_code = not in_code
        if not in_code:
            m = H2_RE.match(line)
            if m:
                flush()
                current_title = m.group(1).strip()
                current_lines = []
                continue
        if current_title is not None:
            current_lines.append(line)
    flush()
    return entries


def parse_docs(used_ids: set[str]) -> List[Doc]:
    docs: List[Doc] = []

    menus_dir = ROOT / "menus"
    if menus_dir.is_dir():
        for path in sorted(menus_dir.glob("*.md"), reverse=True):
            rel = path.relative_to(ROOT).as_posix()
            text = strip_toc(path.read_text(encoding="utf-8"))
            title_match = re.search(r"^#\s+(.+?)\s*$", text, re.MULTILINE)
            title = title_match.group(1).strip() if title_match else path.stem
            sections = extract_h2_sections(text)
            doc_id = slugify(f"menu-{path.stem}", used_ids)
            docs.append(
                Doc(
                    id=doc_id,
                    title=title,
                    kind="menu",
                    source_file=rel,
                    source_uri=github_uri(rel),
                    markdown=text,
                    sections=sections,
                    menus=extract_menu_entries(text, doc_id),
                )
            )

    playbook = ROOT / "playbook.md"
    if playbook.is_file():
        text = strip_toc(playbook.read_text(encoding="utf-8"))
        title_match = re.search(r"^#\s+(.+?)\s*$", text, re.MULTILINE)
        title = title_match.group(1).strip() if title_match else "通用厨房手册"
        sections = extract_h2_sections(text)
        docs.append(
            Doc(
                id="playbook",
                title=title,
                kind="playbook",
                source_file="playbook.md",
                source_uri=github_uri("playbook.md"),
                markdown=text,
                sections=sections,
                menus=[],
            )
        )
    return docs


def github_uri(rel_path: str) -> str:
    rel = rel_path.replace("\\", "/").lstrip("/")
    return f"{GITHUB_BASE_URL}/{rel}"


def write_index_md(recipes: List[Recipe], docs: List[Doc]) -> None:
    lines: List[str] = [
        "# 菜谱库总索引",
        "",
        f"> 由 `build.py` 自动生成。请勿直接手改本文件；新增或修改菜谱后运行 `python build.py` 同步更新 `index.md`、[index.html](index.html) 与 [GitHub Pages]({PAGES_URL})。",
        "",
        "跨菜系、可迭代的个人菜谱库。",
        "按**菜品形态**单轴分卷（不套用西餐上菜顺序，中西日融合通用），上菜顺序与整桌编排写在 `menus/` 中；泛化经验、设备基准、湾区采购映射和卡片模板见 [playbook.md](playbook.md)。",
        "",
        "## 文件导航",
        "",
        f"- [GitHub Pages 浏览页]({PAGES_URL}) - 在线搜索 / 筛选 / 份量缩放（同本地 [index.html](index.html)）",
    ]
    for cat_id, cat_label, cat_desc in CATEGORIES:
        cat_files = collect_category_files(cat_id)
        if len(cat_files) == 1:
            rel = cat_files[0].relative_to(ROOT).as_posix()
            lines.append(f"- [{rel}]({rel}) - {cat_desc}")
        else:
            joined = ", ".join(
                f"[{p.name}]({p.relative_to(ROOT).as_posix()})" for p in cat_files
            )
            lines.append(f"- `{cat_id}/` ({joined}) - {cat_desc}")

    lines.append("- [playbook.md](playbook.md) - 通用厨房手册、设备基准、采购渠道与模板")
    for d in docs:
        if d.kind == "menu":
            lines.append(f"- [{d.source_file}]({d.source_file}) - {d.title}")

    lines.extend([
        "",
        f"## 菜谱总表（共 {len(recipes)} 道）",
        "",
        "| 菜名 | 形态 | 适用角色 | 文件 | 状态 | 版本 | 标签 | 提前量 | 最近试做 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ])

    for r in recipes:
        role_str = "、".join(r.roles) if r.roles else "-"
        tag_str = f"`{', '.join(r.tags)}`" if r.tags else "-"
        st_label = STATUS_LABELS.get(r.status, r.status)
        lines.append(
            f"| {r.title} | {r.category_label} | {role_str} | [{r.source_file}]({r.source_file}) "
            f"| {st_label} | `{r.version}` | {tag_str} | {r.prep_ahead} | {r.last_cooked} |"
        )

    lines.extend(["", "## 菜单记录", ""])
    menu_docs = [d for d in docs if d.kind == "menu"]
    if menu_docs:
        for d in menu_docs:
            sec_str = " / ".join(d.sections) if d.sections else d.title
            lines.append(f"- [{d.title}]({d.source_file}) - {sec_str}")
    else:
        lines.append("- *（暂无菜单）*")

    lines.extend([
        "",
        "## 维护与分卷规则",
        "",
        "1. **状态定义**：`draft`（未试做） / `testing`（试做调参中） / `locked`（已定型）。",
        "2. **正文唯一最佳实践**：试做反馈后直接更新菜谱正文参数与版本号，历史改动记录在该菜底部的「迭代日志」。",
        "3. **扩容阈值**：任一分类文件超过约 25-30 道菜（或 ~1,000 行）时，将该文件升格为子目录，按唯一二级维度「主料 / 核心基材」分卷（例如 `hot/beef_lamb.md`、`hot/seafood.md`、`hot/veg_mushroom.md`），不退化为「一菜一文件」。",
        "",
    ])

    idx_body = "\n".join(lines)
    idx_toc = build_toc_block(idx_body, include_h3=False)
    if idx_toc:
        idx_body = idx_body.replace("\n## 文件导航\n", f"\n{idx_toc}\n\n## 文件导航\n", 1)
    (ROOT / "index.md").write_text(idx_body, encoding="utf-8")


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>菜谱库 - 索引与渲染视图</title>
<style>
  :root {
    --bg: #f6f4ef;
    --surface: #ffffff;
    --surface-subtle: #f1eee7;
    --border: #e3ded2;
    --text: #1f1d18;
    --text-muted: #666155;
    --accent: #9b3d24;
    --accent-soft: #f5e6e1;
    --ok: #266a45;
    --ok-soft: #e3f2ea;
    --warn: #945d0c;
    --warn-soft: #fbf0dc;
    --neutral-soft: #eceae3;
    --shadow: 0 1px 3px rgba(31, 29, 24, 0.06), 0 4px 16px rgba(31, 29, 24, 0.04);
    --radius: 12px;
    --sidebar-w: 272px;
  }
  [data-theme="dark"] {
    --bg: #141310;
    --surface: #1e1c18;
    --surface-subtle: #27241e;
    --border: #332f28;
    --text: #ece7dc;
    --text-muted: #9e9788;
    --accent: #e07a5f;
    --accent-soft: #3a231c;
    --ok: #5bbd86;
    --ok-soft: #1a3124;
    --warn: #e5ad4d;
    --warn-soft: #352915;
    --neutral-soft: #2a2722;
    --shadow: 0 1px 3px rgba(0, 0, 0, 0.3), 0 6px 20px rgba(0, 0, 0, 0.25);
  }
  * { box-sizing: border-box; }
  html, body { margin: 0; padding: 0; height: 100%; }
  body {
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
    background: var(--bg);
    color: var(--text);
    line-height: 1.65;
    -webkit-font-smoothing: antialiased;
  }
  .app {
    display: flex;
    min-height: 100vh;
  }
  .sidebar {
    width: var(--sidebar-w);
    flex-shrink: 0;
    background: var(--surface);
    border-right: 1px solid var(--border);
    display: flex;
    flex-direction: column;
    position: sticky;
    top: 0;
    height: 100vh;
    overflow-y: auto;
    padding: 20px 14px;
    z-index: 30;
  }
  .brand {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 0 8px 14px;
    border-bottom: 1px solid var(--border);
    margin-bottom: 14px;
  }
  .brand-title {
    font-size: 18px;
    font-weight: 700;
    letter-spacing: -0.01em;
    margin: 0;
  }
  .brand-sub {
    font-size: 12px;
    color: var(--text-muted);
    margin-top: 2px;
  }
  .icon-btn {
    border: 1px solid var(--border);
    background: var(--surface-subtle);
    color: var(--text);
    border-radius: 8px;
    padding: 5px 9px;
    font-size: 12px;
    cursor: pointer;
    transition: border-color .15s, background .15s;
  }
  .icon-btn:hover { border-color: var(--accent); }
  .nav-group { margin-bottom: 18px; }
  .nav-label {
    font-size: 11px;
    font-weight: 600;
    text-transform: uppercase;
    letter-spacing: 0.06em;
    color: var(--text-muted);
    padding: 0 10px 6px;
  }
  .nav-item {
    display: flex;
    align-items: center;
    justify-content: space-between;
    width: 100%;
    text-align: left;
    border: none;
    background: transparent;
    color: var(--text);
    padding: 7px 10px;
    border-radius: 8px;
    font-size: 13.5px;
    cursor: pointer;
    transition: background .12s, color .12s;
  }
  .nav-item:hover { background: var(--surface-subtle); }
  .nav-item.active {
    background: var(--accent-soft);
    color: var(--accent);
    font-weight: 600;
  }
  .nav-count {
    font-size: 11.5px;
    color: var(--text-muted);
    background: var(--surface-subtle);
    padding: 1px 7px;
    border-radius: 999px;
  }
  .nav-item.active .nav-count {
    background: rgba(155, 61, 36, 0.14);
    color: var(--accent);
  }
  .sidebar-footer {
    margin-top: auto;
    padding: 12px 8px 0;
    border-top: 1px solid var(--border);
    font-size: 11.5px;
    color: var(--text-muted);
    line-height: 1.5;
  }
  .main {
    flex: 1;
    min-width: 0;
    padding: 24px 32px 64px;
    max-width: 1040px;
    margin: 0 auto;
    width: 100%;
  }
  .mobile-bar {
    display: none;
    align-items: center;
    justify-content: space-between;
    padding: 12px 16px;
    background: var(--surface);
    border-bottom: 1px solid var(--border);
    position: sticky;
    top: 0;
    z-index: 25;
  }
  .backdrop {
    display: none;
    position: fixed;
    inset: 0;
    background: rgba(0, 0, 0, 0.35);
    z-index: 28;
  }
  .toolbar {
    display: flex;
    flex-wrap: wrap;
    gap: 10px;
    align-items: center;
    margin-bottom: 16px;
  }
  .search-wrap {
    flex: 1;
    min-width: 220px;
    position: relative;
  }
  .search-input {
    width: 100%;
    padding: 10px 14px;
    border: 1px solid var(--border);
    border-radius: 10px;
    background: var(--surface);
    color: var(--text);
    font-size: 14px;
    outline: none;
    transition: border-color .15s, box-shadow .15s;
  }
  .search-input:focus {
    border-color: var(--accent);
    box-shadow: 0 0 0 3px var(--accent-soft);
  }
  .pill-row {
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
    align-items: center;
    margin-bottom: 18px;
  }
  .pill {
    border: 1px solid var(--border);
    background: var(--surface);
    color: var(--text-muted);
    padding: 4px 11px;
    border-radius: 999px;
    font-size: 12px;
    cursor: pointer;
    transition: all .12s;
  }
  .pill:hover { border-color: var(--accent); color: var(--text); }
  .pill.active {
    background: var(--accent);
    border-color: var(--accent);
    color: #fff;
  }
  .tag-pill {
    font-size: 11.5px;
    padding: 2px 9px;
    border-radius: 6px;
  }
  .filter-panel {
    display: flex;
    flex-direction: column;
    gap: 8px;
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 12px 14px;
    margin-bottom: 18px;
  }
  .filter-row {
    display: flex;
    align-items: flex-start;
    gap: 10px;
  }
  .filter-row-label {
    width: 42px;
    flex-shrink: 0;
    font-size: 11.5px;
    font-weight: 600;
    color: var(--text-muted);
    padding-top: 4px;
  }
  .filter-row-pills {
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
    min-width: 0;
  }
  .page-header {
    display: flex;
    align-items: flex-end;
    justify-content: space-between;
    gap: 12px;
    margin-bottom: 18px;
  }
  .page-title {
    margin: 0;
    font-size: 26px;
    font-weight: 700;
    letter-spacing: -0.02em;
  }
  .page-sub {
    margin: 4px 0 0;
    font-size: 13.5px;
    color: var(--text-muted);
  }
  .grid {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(290px, 1fr));
    gap: 14px;
  }
  .card {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 16px 18px;
    box-shadow: var(--shadow);
    cursor: pointer;
    display: flex;
    flex-direction: column;
    gap: 10px;
    transition: transform .12s, border-color .15s;
  }
  .card:hover {
    transform: translateY(-2px);
    border-color: var(--accent);
  }
  .card-top {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
  }
  .badge {
    display: inline-block;
    font-size: 11px;
    font-weight: 600;
    padding: 2px 8px;
    border-radius: 999px;
    white-space: nowrap;
  }
  .badge-cat { background: var(--surface-subtle); color: var(--text-muted); }
  .badge-role { background: var(--accent-soft); color: var(--accent); }
  .badge-draft { background: var(--neutral-soft); color: var(--text-muted); }
  .badge-testing { background: var(--warn-soft); color: var(--warn); }
  .badge-locked { background: var(--ok-soft); color: var(--ok); }
  .badge-ver {
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    background: var(--surface-subtle);
    color: var(--text-muted);
    font-weight: 500;
  }
  .card-title {
    margin: 0;
    font-size: 16.5px;
    font-weight: 650;
    line-height: 1.35;
  }
  .card-meta {
    font-size: 12.5px;
    color: var(--text-muted);
    display: flex;
    flex-direction: column;
    gap: 2px;
  }
  .card-foot {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    margin-top: auto;
    padding-top: 6px;
  }
  .card-tags {
    display: flex;
    flex-wrap: wrap;
    gap: 5px;
    min-width: 0;
  }
  .pick-btn {
    border: 1px solid var(--border);
    background: var(--surface-subtle);
    color: var(--text-muted);
    font-size: 11.5px;
    padding: 3px 9px;
    border-radius: 999px;
    cursor: pointer;
    white-space: nowrap;
    flex-shrink: 0;
    transition: all .12s;
  }
  .pick-btn:hover { border-color: var(--accent); color: var(--accent); }
  .pick-btn.picked {
    background: var(--accent-soft);
    border-color: var(--accent);
    color: var(--accent);
    font-weight: 600;
  }
  .draft-list {
    display: flex;
    flex-direction: column;
    gap: 8px;
    margin: 12px 0 18px;
  }
  .draft-item {
    display: flex;
    flex-direction: column;
    gap: 8px;
    padding: 10px 14px;
    background: var(--surface-subtle);
    border: 1px solid var(--border);
    border-radius: 10px;
  }
  .draft-item-top {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
  }
  .draft-variant-box {
    border-top: 1px dashed var(--border);
    padding-top: 8px;
    display: flex;
    flex-direction: column;
    gap: 6px;
  }
  .draft-item-main {
    min-width: 0;
    flex: 1;
    cursor: pointer;
  }
  .draft-item-title {
    font-weight: 600;
    font-size: 14.5px;
    color: var(--text);
  }
  .draft-item-sub {
    font-size: 12px;
    color: var(--text-muted);
    margin-top: 2px;
  }
  .draft-item-actions { display: flex; gap: 4px; flex-shrink: 0; }
  .draft-form {
    display: grid;
    grid-template-columns: 110px 1fr;
    gap: 10px;
    margin: 12px 0 14px;
  }
  .draft-form-full { grid-column: 1 / -1; }
  .field-label {
    display: block;
    font-size: 11.5px;
    color: var(--text-muted);
    margin-bottom: 4px;
  }
  .field-input {
    width: 100%;
    padding: 8px 10px;
    border: 1px solid var(--border);
    border-radius: 8px;
    background: var(--surface);
    color: var(--text);
    font-size: 13.5px;
    font-family: inherit;
    outline: none;
  }
  .field-input:focus { border-color: var(--accent); }
  .prompt-preview {
    width: 100%;
    min-height: 220px;
    padding: 12px;
    border: 1px solid var(--border);
    border-radius: 9px;
    background: var(--surface-subtle);
    color: var(--text);
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    font-size: 12.5px;
    line-height: 1.55;
    resize: vertical;
  }
  .btn-primary {
    background: var(--accent);
    border-color: var(--accent);
    color: #fff;
    font-weight: 600;
  }
  .btn-primary:hover { opacity: 0.92; border-color: var(--accent); }
  .nav-count-accent {
    background: var(--accent);
    color: #fff;
  }
  .tag-chip {
    font-size: 11px;
    color: var(--text-muted);
    background: var(--surface-subtle);
    padding: 1px 7px;
    border-radius: 5px;
  }
  .empty {
    background: var(--surface);
    border: 1px dashed var(--border);
    border-radius: var(--radius);
    padding: 36px 20px;
    text-align: center;
    color: var(--text-muted);
  }
  .doc-bar {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    margin-bottom: 16px;
  }
  .doc-actions {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    align-items: center;
  }
  .scaler {
    display: inline-flex;
    align-items: center;
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 9px;
    padding: 2px;
    gap: 2px;
  }
  .scaler-label {
    font-size: 12px;
    color: var(--text-muted);
    padding: 0 7px;
  }
  .scale-btn {
    border: none;
    background: transparent;
    color: var(--text);
    font-size: 12px;
    font-weight: 600;
    padding: 4px 8px;
    border-radius: 7px;
    cursor: pointer;
  }
  .scale-btn:hover { background: var(--surface-subtle); }
  .scale-btn.active { background: var(--accent); color: #fff; }
  .article {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 28px 34px;
    box-shadow: var(--shadow);
  }
  .md h1 {
    margin: 0 0 14px;
    font-size: 26px;
    line-height: 1.3;
    letter-spacing: -0.02em;
  }
  .md h2 {
    margin: 26px 0 12px;
    font-size: 22px;
    line-height: 1.35;
    padding-bottom: 6px;
    border-bottom: 1px solid var(--border);
  }
  .md > h2:first-child { margin-top: 0; }
  .md h3 {
    margin: 22px 0 10px;
    font-size: 16.5px;
    color: var(--accent);
  }
  .md h4 {
    margin: 16px 0 6px;
    font-size: 14.5px;
  }
  .md p { margin: 8px 0; }
  .md hr {
    border: none;
    border-top: 1px solid var(--border);
    margin: 22px 0;
  }
  .md blockquote {
    margin: 10px 0 16px;
    padding: 10px 14px;
    background: var(--surface-subtle);
    border-left: 3px solid var(--accent);
    border-radius: 0 8px 8px 0;
    font-size: 13px;
    color: var(--text-muted);
  }
  .md blockquote p { margin: 0; }
  .md code {
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    font-size: 0.9em;
    background: var(--surface-subtle);
    padding: 1px 5px;
    border-radius: 5px;
  }
  .md pre {
    background: var(--surface-subtle);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 12px 14px;
    overflow-x: auto;
    font-size: 12.5px;
    line-height: 1.5;
  }
  .md pre code { background: transparent; padding: 0; }
  .md a {
    color: var(--accent);
    text-decoration: none;
    border-bottom: 1px solid rgba(155, 61, 36, 0.3);
  }
  .md a:hover { border-bottom-color: var(--accent); }
  .md ul, .md ol {
    margin: 8px 0;
    padding-left: 22px;
  }
  .md li { margin: 4px 0; }
  .md li.task-item {
    list-style: none;
    margin-left: -18px;
    display: flex;
    align-items: flex-start;
    gap: 8px;
  }
  .md li.task-item input[type="checkbox"] {
    margin-top: 5px;
    accent-color: var(--accent);
    cursor: pointer;
    flex-shrink: 0;
  }
  .md li.task-item.done span {
    text-decoration: line-through;
    color: var(--text-muted);
  }
  .table-wrap {
    overflow-x: auto;
    margin: 10px 0 16px;
    border: 1px solid var(--border);
    border-radius: 9px;
  }
  .md table {
    width: 100%;
    border-collapse: collapse;
    font-size: 13.5px;
  }
  .md th, .md td {
    text-align: left;
    padding: 8px 12px;
    border-bottom: 1px solid var(--border);
    vertical-align: top;
  }
  .md tr:last-child td { border-bottom: none; }
  .md th {
    background: var(--surface-subtle);
    font-weight: 600;
    font-size: 12.5px;
    color: var(--text-muted);
    white-space: nowrap;
  }
  .md tr.ing-row { cursor: pointer; transition: background .1s; }
  .md tr.ing-row:hover { background: var(--surface-subtle); }
  .md tr.ing-row.checked td {
    text-decoration: line-through;
    color: var(--text-muted);
    opacity: 0.72;
  }
  .scaled-mark {
    color: var(--accent);
    font-weight: 600;
  }
  .scaled-orig {
    display: block;
    font-size: 11px;
    color: var(--text-muted);
    font-weight: 400;
  }
  .meta-strip {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    margin: 10px 0 16px;
    align-items: center;
  }
  .info-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
    gap: 10px;
    margin: 12px 0 18px;
    padding: 12px 14px;
    background: var(--surface-subtle);
    border-radius: 10px;
    font-size: 13px;
  }
  .info-label {
    font-size: 11px;
    color: var(--text-muted);
    display: block;
    margin-bottom: 1px;
  }
  .recipe-nav {
    display: flex;
    justify-content: space-between;
    gap: 12px;
    margin-top: 18px;
  }
  .source-tag {
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    font-size: 11.5px;
    color: var(--text-muted);
  }
  button.source-tag {
    background: transparent;
    border: none;
    border-bottom: 1px dashed var(--border);
    padding: 0 1px;
    cursor: pointer;
  }
  button.source-tag:hover {
    color: var(--accent);
    border-bottom-color: var(--accent);
  }
  .scale-banner {
    background: var(--accent-soft);
    color: var(--accent);
    border-radius: 8px;
    padding: 7px 12px;
    font-size: 12.5px;
    margin-bottom: 14px;
    display: flex;
    justify-content: space-between;
    align-items: center;
  }
  .toc-pills {
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
    margin-bottom: 16px;
  }
  @media (max-width: 820px) {
    .mobile-bar { display: flex; }
    .sidebar {
      position: fixed;
      left: 0;
      top: 0;
      transform: translateX(-100%);
      transition: transform .2s ease;
      box-shadow: var(--shadow);
    }
    .sidebar.open { transform: translateX(0); }
    .backdrop.open { display: block; }
    .main { padding: 16px 14px 48px; }
    .article { padding: 18px 16px; }
  }
  .print-notice {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    background: var(--warn-soft);
    color: var(--warn);
    border: 1px solid var(--border);
    border-radius: 9px;
    padding: 8px 12px;
    font-size: 12.5px;
    margin-bottom: 14px;
  }
  .print-notice-actions { display: flex; gap: 6px; }
  .fb-card {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    padding: 20px 24px;
    margin-top: 16px;
    box-shadow: var(--shadow);
  }
  .fb-head {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    margin-bottom: 12px;
  }
  .fb-title {
    margin: 0;
    font-size: 16px;
    font-weight: 650;
  }
  .fb-grid {
    display: grid;
    grid-template-columns: 150px 110px 1fr;
    gap: 10px;
    margin-bottom: 10px;
  }
  .fb-textarea {
    width: 100%;
    min-height: 92px;
    padding: 9px 11px;
    border: 1px solid var(--border);
    border-radius: 8px;
    background: var(--surface);
    color: var(--text);
    font-size: 13.5px;
    font-family: inherit;
    line-height: 1.55;
    resize: vertical;
    outline: none;
  }
  .fb-textarea:focus { border-color: var(--accent); }
  .fb-actions {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    margin-top: 10px;
  }
  .fb-details {
    margin-top: 10px;
    font-size: 12.5px;
    color: var(--text-muted);
  }
  .fb-details summary {
    cursor: pointer;
    user-select: none;
    margin-bottom: 6px;
  }
  .menu-fb-list {
    display: flex;
    flex-direction: column;
    gap: 10px;
    margin: 12px 0;
  }
  .menu-fb-item {
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 12px 14px;
    background: var(--surface-subtle);
  }
  .menu-fb-item-head {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    margin-bottom: 8px;
  }
  .menu-fb-item-title {
    font-size: 14px;
    font-weight: 600;
    cursor: pointer;
  }
  .menu-fb-item-title:hover { color: var(--accent); }
  .menu-fb-ta {
    width: 100%;
    min-height: 60px;
    padding: 7px 10px;
    border: 1px solid var(--border);
    border-radius: 7px;
    background: var(--surface);
    color: var(--text);
    font-size: 13px;
    font-family: inherit;
    line-height: 1.5;
    resize: vertical;
    outline: none;
  }
  .menu-fb-ta:focus { border-color: var(--accent); }
  @media (max-width: 820px) {
    .fb-card { padding: 16px; }
    .fb-grid { grid-template-columns: 1fr 1fr; }
    .fb-grid > :last-child { grid-column: 1 / -1; }
  }
  .anchor-link {
    display: inline-block;
    margin-left: 7px;
    font-size: 0.78em;
    font-weight: 500;
    color: var(--text-muted);
    opacity: 0.28;
    text-decoration: none;
    border: none;
    background: transparent;
    padding: 0 3px;
    cursor: pointer;
    vertical-align: baseline;
    transition: opacity .15s, color .15s;
  }
  h1:hover .anchor-link, h2:hover .anchor-link, h3:hover .anchor-link, h4:hover .anchor-link, .anchor-link:hover, .anchor-link.copied {
    opacity: 1;
    color: var(--accent);
  }
  @keyframes anchorFlash {
    0% { background: var(--accent-soft); }
    100% { background: transparent; }
  }
  .anchor-flash {
    animation: anchorFlash 1.2s ease-out;
    border-radius: 6px;
  }
  @media print {
    :root, [data-theme="dark"] {
      --bg: #ffffff;
      --surface: #ffffff;
      --surface-subtle: #f4f4f4;
      --border: #d8d8d8;
      --text: #111111;
      --text-muted: #555555;
      --accent: #111111;
      --accent-soft: #efefef;
      --ok: #1b5e36;
      --ok-soft: #eef6f0;
      --warn: #7a4b00;
      --warn-soft: #f7f1e3;
      --neutral-soft: #f0f0f0;
    }
    .sidebar, .mobile-bar, .doc-bar, .recipe-nav, .scale-banner, .print-notice, .backdrop, .toc-pills, .fb-card, .anchor-link { display: none !important; }
    html, body { background: #fff !important; color: #111 !important; height: auto !important; }
    .app { display: block !important; min-height: 0 !important; }
    .main { max-width: none !important; padding: 0 !important; margin: 0 !important; }
    .article { border: none !important; box-shadow: none !important; padding: 0 !important; }
    .table-wrap { overflow: visible !important; border-color: #d8d8d8 !important; }
    .md tr, .info-grid { break-inside: avoid; page-break-inside: avoid; }
    .md h2, .md h3 { break-after: avoid; page-break-after: avoid; }
    .md a { border-bottom: none; color: #111; }
  }
</style>
</head>
<body>
<div class="mobile-bar">
  <button class="icon-btn" id="menuToggle">目录</button>
  <strong>菜谱库</strong>
  <button class="icon-btn" id="themeToggleMobile">深浅</button>
</div>
<div class="backdrop" id="backdrop"></div>
<div class="app">
  <aside class="sidebar" id="sidebar">
    <div class="brand">
      <div>
        <h1 class="brand-title">菜谱库</h1>
        <div class="brand-sub" id="brandSub"></div>
      </div>
      <button class="icon-btn" id="themeToggle" title="切换深浅色">深色</button>
    </div>

    <div class="nav-group">
      <div class="nav-label">视图</div>
      <button class="nav-item" data-nav="all">全部菜谱 <span class="nav-count" id="countAll">0</span></button>
      <button class="nav-item" data-nav="draft">待排菜单 <span class="nav-count" id="countDraft">0</span></button>
    </div>

    <div class="nav-group">
      <div class="nav-label">分类</div>
      <div id="catNav"></div>
    </div>

    <div class="nav-group">
      <div class="nav-label">菜单与手册</div>
      <div id="docNav"></div>
    </div>

    <div class="sidebar-footer">
      数据源：同仓库 <code>.md</code> 文件<br>
      更新后运行：<code>python build.py</code><br>
      <span id="builtAt"></span>
    </div>
  </aside>

  <main class="main" id="main"></main>
</div>

<script id="recipe-data" type="application/json">__DATA_JSON__</script>
<script>
(() => {
  const DATA = JSON.parse(document.getElementById("recipe-data").textContent);
  const STATUS_LABEL = {
    draft: "未试做",
    testing: "调参中",
    locked: "已定型",
  };

  const state = {
    view: "all",       // "all" | "draft" | "cat:<id>" | "role:<name>" | "recipe:<id>" | "doc:<id>" | "menu:<docId>:<menuId>"
    anchor: "",        // optional ?s=<slug> section bookmark
    query: "",
    status: "all",
    tag: "all",
    servings: null,    // target servings count when viewing a recipe
    showAllTags: false,
    draftIds: [],      // temporary menu staging list of recipe IDs
    draftTitle: "",
    draftNote: "",
    draftVariants: {}, // recipeId -> selected variant / concrete spec text
  };

  const els = {
    main: document.getElementById("main"),
    sidebar: document.getElementById("sidebar"),
    backdrop: document.getElementById("backdrop"),
    catNav: document.getElementById("catNav"),
    docNav: document.getElementById("docNav"),
    countAll: document.getElementById("countAll"),
    countDraft: document.getElementById("countDraft"),
    brandSub: document.getElementById("brandSub"),
    builtAt: document.getElementById("builtAt"),
    themeToggle: document.getElementById("themeToggle"),
    themeToggleMobile: document.getElementById("themeToggleMobile"),
    menuToggle: document.getElementById("menuToggle"),
  };

  // --- Safe storage & browser helpers (works in sandboxed iframes & file://) ---
  const memStore = {};
  function storeGet(k) {
    try { return window.localStorage.getItem(k); }
    catch { return Object.prototype.hasOwnProperty.call(memStore, k) ? memStore[k] : null; }
  }
  function storeSet(k, v) {
    memStore[k] = String(v);
    try { window.localStorage.setItem(k, String(v)); }
    catch {}
  }

  // --- Theme ---
  function applyTheme(t) {
    document.documentElement.setAttribute("data-theme", t);
    storeSet("recipes_theme", t);
    els.themeToggle.textContent = t === "dark" ? "浅色" : "深色";
  }
  const savedTheme = storeGet("recipes_theme");
  const savedServingsRaw = parseFloat(storeGet("recipes_servings") || "");
  if (Number.isFinite(savedServingsRaw) && savedServingsRaw > 0) {
    state.servings = savedServingsRaw;
  }
  try {
    const rawDraft = JSON.parse(storeGet("recipes_draft_menu") || "[]");
    const validIds = new Set(DATA.recipes.map(r => r.id));
    if (Array.isArray(rawDraft)) state.draftIds = rawDraft.filter(id => validIds.has(id));
  } catch {}
  state.draftTitle = storeGet("recipes_draft_title") || "";
  state.draftNote = storeGet("recipes_draft_note") || "";
  try {
    const rawVars = JSON.parse(storeGet("recipes_draft_variants") || "{}");
    if (rawVars && typeof rawVars === "object") state.draftVariants = rawVars;
  } catch {}

  function saveDraft() {
    storeSet("recipes_draft_menu", JSON.stringify(state.draftIds));
    storeSet("recipes_draft_title", state.draftTitle);
    storeSet("recipes_draft_note", state.draftNote);
    storeSet("recipes_draft_variants", JSON.stringify(state.draftVariants));
    if (els.countDraft) {
      els.countDraft.textContent = state.draftIds.length;
      els.countDraft.classList.toggle("nav-count-accent", state.draftIds.length > 0);
    }
  }

  function isInDraft(id) {
    return state.draftIds.includes(id);
  }

  function toggleDraft(id) {
    if (isInDraft(id)) state.draftIds = state.draftIds.filter(x => x !== id);
    else state.draftIds.push(id);
    saveDraft();
  }
  let prefersDark = false;
  try {
    prefersDark = !!(window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches);
  } catch {}
  applyTheme(savedTheme || (prefersDark ? "dark" : "light"));
  const toggleTheme = () => applyTheme(document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark");
  els.themeToggle.onclick = toggleTheme;
  els.themeToggleMobile.onclick = toggleTheme;

  // --- Mobile drawer ---
  function closeDrawer() {
    els.sidebar.classList.remove("open");
    els.backdrop.classList.remove("open");
  }
  els.menuToggle.onclick = () => {
    els.sidebar.classList.toggle("open");
    els.backdrop.classList.toggle("open");
  };
  els.backdrop.onclick = closeDrawer;

  // --- Local check persistence ---
  function getChecked(scope) {
    try { return JSON.parse(storeGet("recipes_chk_" + scope) || "{}"); }
    catch { return {}; }
  }
  function setChecked(scope, map) {
    storeSet("recipes_chk_" + scope, JSON.stringify(map));
  }

  // --- Utilities ---
  function esc(s) {
    return String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  }

  function getBaseServings(servingsText) {
    const s = String(servingsText || "");
    const mServings = s.match(/(\d+(?:\.\d+)?)\s*(?:人份|份|人|块|杯)/);
    if (mServings) {
      const n = parseFloat(mServings[1]);
      if (n > 0 && n <= 100) return n;
    }
    const m = s.match(/(\d+(?:\.\d+)?)/);
    const n = m ? parseFloat(m[1]) : 2;
    return (n > 0 && n <= 100) ? n : 2;
  }

  function formatNum(n) {
    if (Math.abs(n) < 1) return String(Math.round(n * 100) / 100);
    return String(Math.round(n * 10) / 10);
  }

  function scaleAmount(text, factor) {
    if (factor === 1) return { html: esc(text), scaled: false };
    if (!/\d/.test(text)) return { html: esc(text), scaled: false };
    if (/[°℃℉%:]/.test(text)) return { html: esc(text), scaled: false };

    let changed = false;
    const out = text.replace(/(\d+(?:\.\d+)?)\s*([-–~至])\s*(\d+(?:\.\d+)?)|(\d+(?:\.\d+)?)/g, (m, a, sep, b, single) => {
      changed = true;
      if (a !== undefined) {
        return `${formatNum(parseFloat(a) * factor)}${sep}${formatNum(parseFloat(b) * factor)}`;
      }
      return formatNum(parseFloat(single) * factor);
    });
    if (!changed) return { html: esc(text), scaled: false };
    return {
      html: `<span class="scaled-mark">${esc(out)}</span><span class="scaled-orig">原: ${esc(text)}</span>`,
      scaled: true,
    };
  }

  // --- Internal link resolver ---
  function resolveLink(href, label) {
    const clean = href.replace(/\\/g, "/");
    let rel = null;
    if (clean.startsWith("file://")) {
      const idx = clean.indexOf("/recipes/");
      if (idx !== -1) rel = clean.slice(idx + "/recipes/".length);
    } else if (clean.startsWith(DATA.repo_url + "/blob/main/")) {
      rel = clean.slice((DATA.repo_url + "/blob/main/").length);
    } else if (!/^(https?:|mailto:|tel:|#)/i.test(clean)) {
      rel = clean.replace(/^(\.\.?\/)+/, "").split("#")[0];
    }
    if (!rel) return null;
    if (rel === "playbook.md") return { type: "doc", id: "playbook" };
    if (rel.startsWith("menus/")) {
      const doc = DATA.docs.find(d => d.source_file === rel);
      if (doc) return { type: "doc", id: doc.id };
    }
    // Try matching a specific recipe title mentioned in label
    const matchedByLabel = DATA.recipes.find(r => label && (r.title === label || r.title.startsWith(label) || label.startsWith(r.title)));
    if (matchedByLabel) return { type: "recipe", id: matchedByLabel.id };
    const matchedByFile = DATA.recipes.filter(r => r.source_file === rel);
    if (matchedByFile.length === 1) return { type: "recipe", id: matchedByFile[0].id };
    if (matchedByFile.length > 1) return { type: "cat", id: matchedByFile[0].category };
    return null;
  }

  function renderInline(raw) {
    let s = esc(raw);
    const codeSlots = [];
    s = s.replace(/`([^`]+)`/g, (_, c) => {
      codeSlots.push(`<code>${c}</code>`);
      return `\u0000C${codeSlots.length - 1}\u0000`;
    });
    // Links
    s = s.replace(/\[([^\]]+)\]\(([^)]+)\)/g, (_, text, href) => {
      const unescHref = href.replace(/&amp;/g, "&");
      const target = resolveLink(unescHref, text.replace(/<[^>]+>/g, ""));
      if (target) {
        return `<a href="#/${target.type}/${target.id}" data-internal="${target.type}:${target.id}">${text}</a>`;
      }
      if (/^(https?:|file:)/i.test(unescHref)) {
        return `<a href="${esc(unescHref)}" target="_blank" rel="noopener">${text}</a>`;
      }
      return text;
    });
    s = s.replace(/~~([^~]+)~~/g, "<del>$1</del>");
    s = s.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    s = s.replace(/\*([^*]+)\*/g, "<em>$1</em>");
    s = s.replace(/\u0000C(\d+)\u0000/g, (_, i) => codeSlots[Number(i)]);
    return s;
  }

  function parseTableRow(line) {
    let row = line.trim();
    if (row.startsWith("|")) row = row.slice(1);
    if (row.endsWith("|")) row = row.slice(0, -1);
    return row.split("|").map(c => c.trim());
  }

  function isSeparatorRow(line) {
    const cells = parseTableRow(line);
    return cells.length > 0 && cells.every(c => /^:?-{2,}:?$/.test(c));
  }

  function renderMarkdown(md, opts = {}) {
    const { scope = "", isRecipe = false, scale = 1, hideFirstHeadingAndMeta = false } = opts;
    const checked = scope ? getChecked(scope) : {};
    const lines = md.replace(/\r\n/g, "\n").split("\n");
    const out = [];
    let i = 0;
    let tableIdx = 0;
    let taskIdx = 0;
    let currentSection = "";
    let skippedMeta = false;
    let skippedH2 = false;

    while (i < lines.length) {
      const line = lines[i];
      const trimmed = line.trim();

      if (!trimmed) { i++; continue; }

      if (hideFirstHeadingAndMeta && !skippedH2 && /^##\s+/.test(trimmed)) {
        skippedH2 = true;
        i++;
        continue;
      }
      if (hideFirstHeadingAndMeta && !skippedMeta && /^>\s*(.+)/.test(trimmed) && (trimmed.includes("状态") || trimmed.includes("版本"))) {
        skippedMeta = true;
        i++;
        continue;
      }

      // Code block
      if (trimmed.startsWith("```")) {
        const buf = [];
        i++;
        while (i < lines.length && !lines[i].trim().startsWith("```")) {
          buf.push(esc(lines[i]));
          i++;
        }
        i++;
        out.push(`<pre><code>${buf.join("\n")}</code></pre>`);
        continue;
      }

      // HR
      if (/^---+$/.test(trimmed)) {
        out.push("<hr>");
        i++;
        continue;
      }

      // Headings (with bookmarkable anchor link)
      const hm = trimmed.match(/^(#{1,4})\s+(.+)$/);
      if (hm) {
        const lvl = hm[1].length;
        const txt = hm[2].trim();
        if (lvl === 3) currentSection = txt;
        const slug = txt.replace(/\s+/g, "-").toLowerCase();
        const anchorBtn = lvl >= 2
          ? `<button class="anchor-link" data-anchor="${esc(slug)}" title="复制本节链接" aria-label="复制本节链接">#</button>`
          : "";
        out.push(`<h${lvl} id="sec-${esc(slug)}">${renderInline(txt)}${anchorBtn}</h${lvl}>`);
        i++;
        continue;
      }

      // Blockquote
      if (trimmed.startsWith(">")) {
        const buf = [];
        while (i < lines.length && lines[i].trim().startsWith(">")) {
          buf.push(lines[i].trim().replace(/^>\s?/, ""));
          i++;
        }
        out.push(`<blockquote><p>${buf.map(renderInline).join("<br>")}</p></blockquote>`);
        continue;
      }

      // Table
      if (trimmed.includes("|") && i + 1 < lines.length && isSeparatorRow(lines[i + 1])) {
        const headers = parseTableRow(line);
        i += 2;
        const rows = [];
        while (i < lines.length && lines[i].trim().includes("|") && lines[i].trim() !== "") {
          rows.push(parseTableRow(lines[i]));
          i++;
        }
        const qtyCol = headers.findIndex(h => h.includes("用量"));
        const isIngredientTable = isRecipe && qtyCol !== -1 && (
          currentSection.includes("食材") ||
          currentSection.includes("组件") ||
          currentSection.includes("装饰") ||
          headers[0].includes("食材") ||
          headers[0].includes("材料")
        );
        const curTable = tableIdx++;
        const thead = `<tr>${headers.map(h => `<th>${renderInline(h)}</th>`).join("")}</tr>`;
        const tbody = rows.map((r, rIdx) => {
          const rowKey = `t${curTable}r${rIdx}`;
          const isChk = isIngredientTable && !!checked[rowKey];
          const tds = headers.map((_, cIdx) => {
            const val = r[cIdx] ?? "";
            if (isIngredientTable && cIdx === qtyCol && scale !== 1) {
              return `<td>${scaleAmount(val, scale).html}</td>`;
            }
            return `<td>${renderInline(val)}</td>`;
          }).join("");
          const cls = isIngredientTable ? ` class="ing-row${isChk ? " checked" : ""}" data-chk="${rowKey}" title="点击勾选已备"` : "";
          return `<tr${cls}>${tds}</tr>`;
        }).join("");
        out.push(`<div class="table-wrap"><table><thead>${thead}</thead><tbody>${tbody}</tbody></table></div>`);
        continue;
      }

      // Lists (ul / ol / task)
      if (/^([-*+]|\d+\.)\s+/.test(trimmed)) {
        const isOrdered = /^\d+\.\s+/.test(trimmed);
        const tag = isOrdered ? "ol" : "ul";
        const items = [];
        while (i < lines.length) {
          const cur = lines[i].trim();
          const m = cur.match(/^([-*+]|\d+\.)\s+(.*)$/);
          if (!m) break;
          const itemIsOrdered = /^\d+\./.test(m[1]);
          if (itemIsOrdered !== isOrdered && items.length > 0) break;
          const content = m[2];
          const tm = content.match(/^\[([ xX])\]\s+(.*)$/);
          if (tm) {
            const key = `task${taskIdx++}`;
            const defaultDone = tm[1].toLowerCase() === "x";
            const done = Object.prototype.hasOwnProperty.call(checked, key) ? !!checked[key] : defaultDone;
            items.push(`<li class="task-item${done ? " done" : ""}"><input type="checkbox" data-task="${key}" ${done ? "checked" : ""}><span>${renderInline(tm[2])}</span></li>`);
          } else {
            items.push(`<li>${renderInline(content)}</li>`);
          }
          i++;
        }
        out.push(`<${tag}>${items.join("")}</${tag}>`);
        continue;
      }

      // Paragraph
      const pbuf = [];
      while (i < lines.length) {
        const cur = lines[i].trim();
        if (!cur || /^---+$/.test(cur) || /^(#{1,4})\s+/.test(cur) || cur.startsWith(">") || cur.startsWith("```") || /^([-*+]|\d+\.)\s+/.test(cur)) break;
        if (cur.includes("|") && i + 1 < lines.length && isSeparatorRow(lines[i + 1])) break;
        pbuf.push(cur);
        i++;
      }
      out.push(`<p>${pbuf.map(renderInline).join("<br>")}</p>`);
    }
    return out.join("\n");
  }

  // --- Navigation ---
  function renderSidebar() {
    els.countAll.textContent = DATA.recipes.length;
    els.countDraft.textContent = state.draftIds.length;
    els.countDraft.classList.toggle("nav-count-accent", state.draftIds.length > 0);
    const totalMenus = DATA.docs
      .filter(d => d.kind === "menu")
      .reduce((sum, d) => sum + (Array.isArray(d.menus) ? d.menus.length : 0), 0);
    els.brandSub.textContent = `${DATA.recipes.length} 道菜 · ${totalMenus} 份菜单`;
    els.builtAt.textContent = `生成于 ${DATA.built_at}`;

    document.querySelector('[data-nav="all"]').classList.toggle("active", state.view === "all");
    document.querySelector('[data-nav="draft"]').classList.toggle("active", state.view === "draft");

    const catCounts = {};
    DATA.recipes.forEach(r => catCounts[r.category] = (catCounts[r.category] || 0) + 1);
    const roleCounts = {};
    DATA.recipes.forEach(r => (r.roles || []).forEach(role => roleCounts[role] = (roleCounts[role] || 0) + 1));

    // Unified single list (zero duplicate labels between dish form and role)
    const unified = [
      { key: "cat:cold", label: "冷菜", count: catCounts.cold || 0 },
      { key: "cat:hot", label: "热菜", count: catCounts.hot || 0 },
      { key: "cat:soups", label: "汤羹", count: catCounts.soups || 0 },
    ];
    const seenLabels = new Set(unified.map(x => x.label));
    (DATA.role_order || []).forEach(role => {
      if (roleCounts[role] && !seenLabels.has(role)) {
        seenLabels.add(role);
        unified.push({ key: `role:${role}`, label: role, count: roleCounts[role] });
      }
    });
    Object.keys(roleCounts).forEach(role => {
      if (!seenLabels.has(role)) {
        seenLabels.add(role);
        unified.push({ key: `role:${role}`, label: role, count: roleCounts[role] });
      }
    });

    els.catNav.innerHTML = unified.map(item => {
      const active = state.view === item.key ? " active" : "";
      return `<button class="nav-item${active}" data-nav="${esc(item.key)}">${esc(item.label)} <span class="nav-count">${item.count}</span></button>`;
    }).join("");

    els.docNav.innerHTML = DATA.docs.map(d => {
      const isMenuActive = state.view === `doc:${d.id}` || (d.kind === "menu" && state.view.startsWith(`menu:${d.id}:`));
      const active = isMenuActive ? " active" : "";
      const label = d.kind === "menu" ? d.title.replace(/记录$/, "") : "厨房手册";
      const cnt = d.kind === "menu" && Array.isArray(d.menus) ? ` <span class="nav-count">${d.menus.length}</span>` : "";
      return `<button class="nav-item${active}" data-nav="doc:${d.id}">${esc(label)}${cnt}</button>`;
    }).join("");

    els.sidebar.querySelectorAll("[data-nav]").forEach(btn => {
      btn.onclick = () => {
        navigate(btn.dataset.nav);
        closeDrawer();
      };
    });
  }

  function buildHash(target, anchor = "") {
    let base = "#/all";
    if (target === "all") base = "#/all";
    else if (target === "draft") base = "#/draft";
    else if (target.startsWith("cat:")) base = `#/cat/${encodeURIComponent(target.slice(4))}`;
    else if (target.startsWith("role:")) base = `#/role/${encodeURIComponent(target.slice(5))}`;
    else if (target.startsWith("recipe:")) base = `#/recipe/${encodeURIComponent(target.slice(7))}`;
    else if (target.startsWith("doc:")) base = `#/doc/${encodeURIComponent(target.slice(4))}`;
    else if (target.startsWith("menu:")) {
      const rest = target.slice(5);
      const sep = rest.indexOf(":");
      base = `#/menu/${encodeURIComponent(rest.slice(0, sep))}/${encodeURIComponent(rest.slice(sep + 1))}`;
    }
    return anchor ? `${base}?s=${encodeURIComponent(anchor)}` : base;
  }

  function fullBookmarkUrl(target, anchor = "") {
    const hash = buildHash(target, anchor);
    try {
      const baseHref = (location.href || "").split("#")[0];
      if (baseHref) return baseHref + hash;
    } catch {}
    return hash;
  }

  function scrollToAnchor(slug, flash = true) {
    if (!slug) return;
    const el = document.getElementById(`sec-${slug}`);
    if (!el) return;
    try { el.scrollIntoView({ behavior: "smooth", block: "start" }); }
    catch { try { el.scrollIntoView(); } catch {} }
    if (flash) {
      el.classList.remove("anchor-flash");
      void el.offsetWidth;
      el.classList.add("anchor-flash");
    }
  }

  function navigate(target, pushHash = true, anchor = "") {
    state.view = target;
    state.anchor = anchor;
    if (pushHash) {
      try {
        location.hash = buildHash(target, anchor);
      } catch {}
    }
    render();
    if (anchor) {
      setTimeout(() => scrollToAnchor(anchor, true), 40);
    } else {
      try { window.scrollTo(0, 0); } catch {}
    }
  }

  function parseHash() {
    try {
      const raw = (location.hash || "").replace(/^#\/?/, "");
      const qIdx = raw.indexOf("?");
      const pathPart = qIdx === -1 ? raw : raw.slice(0, qIdx);
      const queryPart = qIdx === -1 ? "" : raw.slice(qIdx + 1);
      let anchor = "";
      if (queryPart) {
        const m = queryPart.match(/(?:^|&)s=([^&]+)/);
        if (m) anchor = decodeURIComponent(m[1]);
      }
      let view = "all";
      if (!pathPart || pathPart === "all") view = "all";
      else if (pathPart === "draft") view = "draft";
      else if (pathPart.startsWith("cat/")) view = `cat:${decodeURIComponent(pathPart.slice(4))}`;
      else if (pathPart.startsWith("role/")) view = `role:${decodeURIComponent(pathPart.slice(5))}`;
      else if (pathPart.startsWith("recipe/")) view = `recipe:${decodeURIComponent(pathPart.slice(7))}`;
      else if (pathPart.startsWith("doc/")) view = `doc:${decodeURIComponent(pathPart.slice(4))}`;
      else if (pathPart.startsWith("menu/")) {
        const parts = pathPart.slice(5).split("/");
        if (parts.length >= 2) view = `menu:${decodeURIComponent(parts[0])}:${decodeURIComponent(parts[1])}`;
      }
      return { view, anchor };
    } catch {}
    return { view: "all", anchor: "" };
  }

  window.addEventListener("hashchange", () => {
    const next = parseHash();
    if (next.view === state.view) {
      if (next.anchor !== state.anchor) {
        state.anchor = next.anchor;
        scrollToAnchor(next.anchor, true);
      }
      return;
    }
    state.view = next.view;
    state.anchor = next.anchor;
    render();
    if (next.anchor) setTimeout(() => scrollToAnchor(next.anchor, true), 40);
  });

  // --- List View (keeps <input> DOM node alive for Chinese IME composition) ---
  function renderList(filter = {}) {
    const catFilter = filter.cat || null;
    const roleFilter = filter.role || null;
    const catInfo = catFilter ? DATA.categories.find(c => c.id === catFilter) : null;
    const baseList = DATA.recipes.filter(r => {
      if (catFilter && r.category !== catFilter) return false;
      if (roleFilter && !(r.roles || []).includes(roleFilter)) return false;
      return true;
    });

    const pageTitle = catInfo ? catInfo.label : (roleFilter ? `${roleFilter}` : "全部菜谱");
    const pageSub = catInfo
      ? catInfo.desc
      : (roleFilter ? `适用角色为「${roleFilter}」的菜谱（跨菜品形态汇总）` : "按菜品形态或适用角色浏览，支持中文搜索、状态与标签筛选");

    // Mount static shell once so #searchBox is never rebuilt during typing/IME
    els.main.innerHTML = `
      <div class="page-header">
        <div>
          <h2 class="page-title">${esc(pageTitle)}<button class="anchor-link" data-page-anchor="" title="复制本页链接" aria-label="复制本页链接">#</button></h2>
          <p class="page-sub">${esc(pageSub)}</p>
        </div>
        <span class="source-tag" id="listCount"></span>
      </div>

      <div class="toolbar">
        <div class="search-wrap">
          <input id="searchBox" class="search-input" type="search" placeholder="搜索菜名、食材、设备、标签..." autocomplete="off">
        </div>
        <button class="icon-btn" id="resetFilters" style="display:none;">清空筛选</button>
      </div>

      <div id="filterArea"></div>
      <div id="resultsArea"></div>
    `;

    const pageAnchorBtn = els.main.querySelector("[data-page-anchor]");
    if (pageAnchorBtn) pageAnchorBtn.onclick = () => {
      const url = fullBookmarkUrl(state.view);
      copyText(url, pageAnchorBtn, "#", "✓");
      pageAnchorBtn.classList.add("copied");
      setTimeout(() => pageAnchorBtn.classList.remove("copied"), 1600);
    };

    const searchBox = document.getElementById("searchBox");
    const resetBtn = document.getElementById("resetFilters");
    const filterArea = document.getElementById("filterArea");
    const resultsArea = document.getElementById("resultsArea");
    const listCount = document.getElementById("listCount");
    searchBox.value = state.query;

    const allTagsMap = {};
    baseList.forEach(r => r.tags.forEach(t => allTagsMap[t] = (allTagsMap[t] || 0) + 1));
    const allTags = Object.entries(allTagsMap).sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0], "zh-CN")).map(x => x[0]);
    if (state.tag !== "all" && !allTags.includes(state.tag)) state.tag = "all";

    const TAG_GROUPS = [
      { label: "偏好", tags: ["老婆爱吃"] },
      { label: "菜系", tags: ["日式", "法式", "日式法餐", "粤菜", "港式", "东南亚", "西式", "家常"] },
      { label: "主料", tags: ["海鲜", "牛肉", "猪肉", "禽肉", "蛋豆", "蔬菌"] },
      { label: "节奏", tags: ["可提前", "现做"] },
      { label: "技法", tags: ["煎制", "慢烤", "红外炙烤", "腌渍", "泥状", "乳化", "凝固甜品", "烘焙", "蒸制", "油炸", "卤煮", "饮品"] },
    ];
    const knownTagSet = new Set(TAG_GROUPS.flatMap(g => g.tags));
    const activeGroups = TAG_GROUPS
      .map(g => ({ label: g.label, tags: g.tags.filter(t => allTagsMap[t]) }))
      .filter(g => g.tags.length > 0);
    const otherTags = allTags.filter(t => !knownTagSet.has(t));
    if (otherTags.length) activeGroups.push({ label: "其他", tags: otherTags });

    const statuses = [
      ["all", "全部"],
      ["testing", "调参中"],
      ["draft", "未试做"],
      ["locked", "已定型"],
    ];

    function updateFiltersAndResults() {
      const hasFilters = !!(state.query.trim() || state.status !== "all" || state.tag !== "all");
      resetBtn.style.display = hasFilters ? "" : "none";

      filterArea.innerHTML = `
        <div class="filter-panel">
          <div class="filter-row">
            <span class="filter-row-label">状态</span>
            <div class="filter-row-pills">
              ${statuses.map(([val, label]) => `<button class="pill${state.status === val ? " active" : ""}" data-status="${val}">${label}</button>`).join("")}
            </div>
          </div>
          ${activeGroups.map(g => `
          <div class="filter-row">
            <span class="filter-row-label">${esc(g.label)}</span>
            <div class="filter-row-pills">
              ${g.tags.map(t => `<button class="pill tag-pill${state.tag === t ? " active" : ""}" data-tag="${esc(t)}">${esc(t)}</button>`).join("")}
            </div>
          </div>`).join("")}
        </div>
      `;

      filterArea.querySelectorAll("[data-status]").forEach(b => b.onclick = () => {
        state.status = b.dataset.status;
        updateFiltersAndResults();
      });
      filterArea.querySelectorAll("[data-tag]").forEach(b => b.onclick = () => {
        state.tag = (state.tag === b.dataset.tag) ? "all" : b.dataset.tag;
        updateFiltersAndResults();
      });

      const q = state.query.trim().toLowerCase();
      const filtered = baseList.filter(r => {
        if (state.status !== "all" && r.status !== state.status) return false;
        if (state.tag !== "all" && !r.tags.includes(state.tag)) return false;
        if (q) {
          const hit = r.search_text.includes(q)
            || r.title.toLowerCase().includes(q)
            || (r.roles || []).some(role => role.toLowerCase().includes(q))
            || r.tags.some(t => t.toLowerCase().includes(q));
          if (!hit) return false;
        }
        return true;
      });

      listCount.textContent = `${filtered.length} / ${baseList.length}`;
      resultsArea.innerHTML = filtered.length ? `
        <div class="grid">
          ${filtered.map(r => `
            <article class="card" data-open="${r.id}">
              <div class="card-top">
                <div style="display:flex;gap:5px;flex-wrap:wrap;">
                  <span class="badge badge-cat">${esc(r.category_label)}</span>
                  ${(r.roles || []).filter(role => role !== r.category_label).map(role => `<span class="badge badge-role">${esc(role)}</span>`).join("")}
                </div>
                <div style="display:flex;gap:4px;align-items:center;flex-shrink:0;">
                  <span class="badge badge-ver">${esc(r.version)}</span>
                  <span class="badge badge-${esc(r.status)}">${esc(STATUS_LABEL[r.status] || r.status)}</span>
                </div>
              </div>
              <h3 class="card-title">${esc(r.title)}</h3>
              <div class="card-meta">
                <span>基准：${esc(r.servings)}</span>
                <span>提前量：${esc(r.prep_ahead)}</span>
              </div>
              <div class="card-foot">
                <div class="card-tags">${r.tags.map(t => `<span class="tag-chip">${esc(t)}</span>`).join("")}</div>
                <button class="pick-btn${isInDraft(r.id) ? " picked" : ""}" data-pick="${r.id}">${isInDraft(r.id) ? "已加入" : "+ 选菜"}</button>
              </div>
            </article>
          `).join("")}
        </div>` : `
        <div class="empty">
          ${baseList.length ? "没有符合当前筛选条件的菜谱。" : "这个分类还没有录入菜谱。"}
        </div>`;

      resultsArea.querySelectorAll("[data-open]").forEach(c => c.onclick = () => navigate(`recipe:${c.dataset.open}`));
      resultsArea.querySelectorAll("[data-pick]").forEach(b => b.onclick = e => {
        e.stopPropagation();
        toggleDraft(b.dataset.pick);
        const picked = isInDraft(b.dataset.pick);
        b.classList.toggle("picked", picked);
        b.textContent = picked ? "已加入" : "+ 选菜";
      });
    }

    let isComposing = false;
    searchBox.addEventListener("compositionstart", () => { isComposing = true; });
    searchBox.addEventListener("compositionend", e => {
      isComposing = false;
      state.query = e.target.value;
      updateFiltersAndResults();
    });
    searchBox.addEventListener("input", e => {
      if (isComposing || e.isComposing) return;
      state.query = e.target.value;
      updateFiltersAndResults();
    });
    resetBtn.onclick = () => {
      state.query = "";
      state.status = "all";
      state.tag = "all";
      searchBox.value = "";
      updateFiltersAndResults();
      searchBox.focus();
    };

    updateFiltersAndResults();
  }

  // --- Clipboard helper with sandbox fallback ---
  function showManualCopyBox(text, hint) {
    const existing = document.getElementById("copyBoxNotice");
    if (existing) existing.remove();
    const article = els.main.querySelector(".article");
    if (!article) return;
    const div = document.createElement("div");
    div.id = "copyBoxNotice";
    div.className = "print-notice";
    div.style.flexDirection = "column";
    div.style.alignItems = "stretch";
    div.innerHTML = `<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;"><span>${esc(hint)}</span><button class="icon-btn" id="dismissCopyBox">关闭</button></div><textarea id="manualCopyTa" readonly style="width:100%;height:180px;margin-top:6px;padding:8px;border:1px solid var(--border);border-radius:6px;background:var(--surface);color:var(--text);font-family:ui-monospace,Consolas,monospace;font-size:12px;"></textarea>`;
    article.parentNode.insertBefore(div, article);
    const ta = document.getElementById("manualCopyTa");
    ta.value = text;
    ta.focus();
    ta.select();
    document.getElementById("dismissCopyBox").onclick = () => div.remove();
  }

  function copyText(text, btn, defaultLabel, okLabel = "已复制") {
    const markOk = () => {
      btn.textContent = okLabel;
      setTimeout(() => { btn.textContent = defaultLabel; }, 1600);
    };
    const fallback = () => {
      let ok = false;
      try {
        const ta = document.createElement("textarea");
        ta.value = text;
        ta.style.position = "fixed";
        ta.style.opacity = "0";
        document.body.appendChild(ta);
        ta.select();
        ok = document.execCommand("copy");
        ta.remove();
      } catch {}
      if (ok) markOk();
      else showManualCopyBox(text, "当前预览框限制了自动复制，已为你选中内容，请按 Ctrl+C 复制：");
    };
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).then(markOk).catch(fallback);
        return;
      }
    } catch {}
    fallback();
  }

  // --- Print & embedded preview guidance ---
  function inEmbeddedFrame() {
    try { return window.self !== window.top; }
    catch { return true; }
  }

  function showPrintNotice(reason) {
    const existing = document.getElementById("printNotice");
    if (existing) existing.remove();
    const article = els.main.querySelector(".article");
    if (!article) return;
    const htmlPath = String(DATA.pages_url || DATA.index_path || "index.html");
    const div = document.createElement("div");
    div.id = "printNotice";
    div.className = "print-notice";
    div.innerHTML = `<span id="printNoticeText">${esc(reason)}<br><code style="user-select:all;word-break:break-all;">${esc(htmlPath)}</code></span><div class="print-notice-actions"><button class="icon-btn" id="copyPathBtn">复制链接</button><button class="icon-btn" id="dismissPrintNotice">关闭</button></div>`;
    article.parentNode.insertBefore(div, article);
    document.getElementById("dismissPrintNotice").onclick = () => div.remove();
    const copyBtn = document.getElementById("copyPathBtn");
    copyBtn.onclick = () => copyText(htmlPath, copyBtn, "复制链接");
  }

  function scaleAmountPlain(text, factor) {
    if (factor === 1 || !/\d/.test(text) || /[°℃℉%:]/.test(text)) return text;
    return text.replace(/(\d+(?:\.\d+)?)\s*([-–~至])\s*(\d+(?:\.\d+)?)|(\d+(?:\.\d+)?)/g, (m, a, sep, b, single) => {
      if (a !== undefined) return `${formatNum(parseFloat(a) * factor)}${sep}${formatNum(parseFloat(b) * factor)}`;
      return formatNum(parseFloat(single) * factor);
    });
  }

  function buildCopyMarkdown(r, baseServings, targetServings) {
    const factor = targetServings / baseServings;
    if (factor === 1) return r.markdown.trim() + "\n";
    const lines = r.markdown.replace(/\r\n/g, "\n").split("\n");
    const out = [];
    let currentSection = "";
    let inIngTable = false;
    let qtyCol = -1;
    for (let i = 0; i < lines.length; i++) {
      const line = lines[i];
      const trimmed = line.trim();
      const hm = trimmed.match(/^###\s+(.+)$/);
      if (hm) currentSection = hm[1].trim();
      if (trimmed.includes("|") && i + 1 < lines.length && isSeparatorRow(lines[i + 1])) {
        const headers = parseTableRow(line);
        qtyCol = headers.findIndex(h => h.includes("用量"));
        inIngTable = qtyCol !== -1 && (
          currentSection.includes("食材") || currentSection.includes("组件") ||
          currentSection.includes("装饰") || headers[0].includes("食材") || headers[0].includes("材料")
        );
        out.push(line);
        out.push(lines[++i]);
        continue;
      }
      if (!trimmed || !trimmed.includes("|")) {
        inIngTable = false;
        qtyCol = -1;
      }
      if (inIngTable && qtyCol !== -1) {
        const cells = parseTableRow(line);
        if (qtyCol < cells.length) {
          cells[qtyCol] = scaleAmountPlain(cells[qtyCol], factor);
          out.push(`| ${cells.join(" | ")} |`);
          continue;
        }
      }
      out.push(line);
    }
    return `> 已按 ${targetServings}人份 换算用量（原基准：${baseServings}人份）\n\n` + out.join("\n").trim() + "\n";
  }

  function triggerPrint() {
    const embedded = inEmbeddedFrame();
    let threw = false;
    try {
      window.print();
    } catch {
      threw = true;
    }
    if (threw || embedded) {
      showPrintNotice("右侧预览框限制了打印和文件下载，请在浏览器中打开以下路径后再点「打印」或按 Ctrl+P：");
    }
  }

  // --- Trial Feedback Prompt Builder ---
  function todayIso() {
    const d = new Date();
    const y = d.getFullYear();
    const m = String(d.getMonth() + 1).padStart(2, "0");
    const day = String(d.getDate()).padStart(2, "0");
    return `${y}-${m}-${day}`;
  }

  function getFbDraft(id, defaultServings) {
    try {
      const saved = JSON.parse(storeGet("recipes_fb_" + id) || "null");
      if (saved && typeof saved === "object") {
        return {
          date: saved.date || todayIso(),
          servings: saved.servings || String(defaultServings),
          status: saved.status || "testing",
          text: saved.text || "",
        };
      }
    } catch {}
    return { date: todayIso(), servings: String(defaultServings), status: "testing", text: "" };
  }

  function setFbDraft(id, draft) {
    storeSet("recipes_fb_" + id, JSON.stringify(draft));
  }

  function buildFeedbackPrompt(r, draft) {
    const stText = STATUS_LABEL[draft.status] || draft.status;
    const rawFb = draft.text.trim() || "（请补充具体风味、口感、火候或时间观察）";
    return [
      `以下是菜谱试做反馈，请帮我分析原因并提出迭代修改方案（如果有取舍或参数不明确，先在回复里展示修改建议供我确认，再写入文件；改动明确的可直接更新）：`,
      ``,
      `菜谱：${r.title}（当前版本：\`${r.version}\`）`,
      `文件：\`recipes/${r.source_file}\`（id: \`${r.id}\`）`,
      `试做日期：${draft.date}`,
      `实际份量：${draft.servings}人份`,
      `试做结论：${stText}（\`${draft.status}\`）`,
      ``,
      `试做反馈：`,
      rawFb,
      ``,
      `确认更新后请按以下规范同步：`,
      `1. 将当前最佳实践直接更新进正文，版本号递增，更新 \`最近试做\` 日期与 \`状态\``,
      `2. 在该菜底部的「迭代日志」追加本次反馈、改动内容和结论`,
      `3. 如有可跨菜复用的规律（如设备槽位、控温、乳化/胶体经验），同步沉淀进 \`recipes/playbook.md\``,
      `4. 若用量或步骤有变化且被现有菜单引用，提示是否需要同步对应 \`recipes/menus/\` 文件`,
      `5. 运行 \`python recipes/build.py\` 刷新 \`index.md\` 和 \`index.html\``,
    ].join("\n");
  }

  // --- Recipe Detail View ---
  function renderRecipe(id) {
    const idx = DATA.recipes.findIndex(r => r.id === id);
    if (idx === -1) return navigate("all");
    const r = DATA.recipes[idx];
    const baseServings = getBaseServings(r.servings);
    const targetServings = state.servings || baseServings;
    const scale = targetServings / baseServings;
    const servingOptions = Array.from(new Set([1, 2, 3, 4, 6, baseServings])).sort((a, b) => a - b);

    const bodyHtml = renderMarkdown(r.markdown, {
      scope: `recipe_${r.id}`,
      isRecipe: true,
      scale,
      hideFirstHeadingAndMeta: true,
    });

    els.main.innerHTML = `
      <div class="doc-bar">
        <button class="icon-btn" id="backBtn">← 返回 ${esc(r.category_label)}</button>
        <div class="doc-actions">
          <div class="scaler">
            ${servingOptions.map(s => `<button class="scale-btn${targetServings === s ? " active" : ""}" data-servings="${s}">${s}人份</button>`).join("")}
          </div>
          <button class="icon-btn${isInDraft(r.id) ? " btn-primary" : ""}" id="toggleDraftBtn">${isInDraft(r.id) ? "已加入" : "+ 选菜"}</button>
          <button class="icon-btn" id="copyMdBtn">复制 Markdown</button>
          <button class="icon-btn" id="resetChk" style="display:none;">重置勾选</button>
          <button class="icon-btn" id="printBtn">打印</button>
        </div>
      </div>

      ${targetServings !== baseServings ? `
      <div class="scale-banner">
        <span>已按 <strong>${targetServings}人份</strong> 自动换算食材表「用量」列（原基准：${baseServings}人份；烹饪时长、温度与备注请自行微调）</span>
        <button class="icon-btn" id="resetScale">恢复 ${baseServings}人份</button>
      </div>` : ""}

      <article class="article">
        <div class="meta-strip">
          <span class="badge badge-cat">${esc(r.category_label)}</span>
          ${(r.roles || []).filter(role => role !== r.category_label).map(role => `<button class="badge badge-role" style="border:none;cursor:pointer;" data-jump-role="${esc(role)}">${esc(role)}</button>`).join("")}
          <span class="badge badge-${esc(r.status)}">${esc(STATUS_LABEL[r.status] || r.status)}</span>
          <span class="badge badge-ver">${esc(r.version)}</span>
          <button class="source-tag" id="recipeSourceBtn" title="点击复制 GitHub 源文件链接">${esc(r.source_file)}</button>
        </div>
        <h1 style="margin:0 0 8px;font-size:26px;line-height:1.3;letter-spacing:-0.02em;">${esc(r.title)}<button class="anchor-link" data-page-anchor="" title="复制本页链接" aria-label="复制本页链接">#</button></h1>

        <div class="info-grid">
          <div><span class="info-label">基准份量</span>${esc(r.servings)}</div>
          <div><span class="info-label">提前量</span>${esc(r.prep_ahead)}</div>
          <div><span class="info-label">设备</span>${esc(r.equipment)}</div>
          <div><span class="info-label">最近试做</span>${esc(r.last_cooked)}</div>
        </div>

        ${r.tags.length ? `<div class="pill-row" style="margin-top:-6px;">${r.tags.map(t => `<button class="pill tag-pill" data-jump-tag="${esc(t)}">${esc(t)}</button>`).join("")}</div>` : ""}

        <div class="md">${bodyHtml}</div>
      </article>

      <section class="fb-card" id="fbCard">
        <div class="fb-head">
          <h3 class="fb-title">试做反馈</h3>
          <div class="pill-row" style="margin:0;" id="fbStatusRow">
            <button class="pill" data-fb-status="testing">调参中</button>
            <button class="pill" data-fb-status="locked">已定型</button>
            <button class="pill" data-fb-status="draft">未试做</button>
          </div>
        </div>
        <div class="fb-grid">
          <div>
            <label class="field-label" for="fbDate">试做日期</label>
            <input class="field-input" id="fbDate" type="date">
          </div>
          <div>
            <label class="field-label" for="fbServings">实际份量</label>
            <input class="field-input" id="fbServings" type="number" min="1" max="50" step="1">
          </div>
          <div style="display:flex;align-items:flex-end;font-size:12px;color:var(--text-muted);padding-bottom:8px;">
            草稿会自动保存在本地，随时可复制成迭代 Prompt 发给 Agent
          </div>
        </div>
        <label class="field-label" for="fbText">本次观察（风味/咸淡、质地、火候/时间、实际槽位、想调的地方）</label>
        <textarea class="fb-textarea" id="fbText" placeholder="例如：用了从上往下第 2 格，每面 40 秒焦壳刚好，但内部偏熟了 3-4°F；下次想慢烤提前到 104°F 取出。"></textarea>
        <div class="fb-actions">
          <button class="icon-btn btn-primary" id="copyFbPromptBtn">一键复制反馈 Prompt</button>
          <button class="icon-btn" id="clearFbBtn">清空草稿</button>
        </div>
        <details class="fb-details">
          <summary>预览 Prompt</summary>
          <textarea class="prompt-preview" id="fbPromptPreview" readonly></textarea>
        </details>
      </section>
    `;

    document.getElementById("backBtn").onclick = () => navigate(`cat:${r.category}`);
    const recipeSourceBtn = document.getElementById("recipeSourceBtn");
    recipeSourceBtn.onclick = () => copyText(r.source_uri, recipeSourceBtn, r.source_file, "已复制链接");
    const toggleDraftBtn = document.getElementById("toggleDraftBtn");
    toggleDraftBtn.onclick = () => {
      toggleDraft(r.id);
      const picked = isInDraft(r.id);
      toggleDraftBtn.classList.toggle("btn-primary", picked);
      toggleDraftBtn.textContent = picked ? "已加入" : "+ 选菜";
    };
    const copyMdBtn = document.getElementById("copyMdBtn");
    copyMdBtn.onclick = () => copyText(buildCopyMarkdown(r, baseServings, targetServings), copyMdBtn, "复制 Markdown");
    document.getElementById("printBtn").onclick = () => triggerPrint();
    const resetChkBtn = document.getElementById("resetChk");
    const syncResetChk = () => {
      const m = getChecked(`recipe_${r.id}`);
      resetChkBtn.style.display = Object.values(m).some(Boolean) ? "" : "none";
    };
    resetChkBtn.onclick = () => {
      setChecked(`recipe_${r.id}`, {});
      renderRecipe(id);
    };
    syncResetChk();
    const rs = document.getElementById("resetScale");
    if (rs) rs.onclick = () => {
      state.servings = baseServings;
      storeSet("recipes_servings", baseServings);
      renderRecipe(id);
    };
    els.main.querySelectorAll("[data-servings]").forEach(b => b.onclick = () => {
      state.servings = parseFloat(b.dataset.servings);
      storeSet("recipes_servings", state.servings);
      renderRecipe(id);
    });
    els.main.querySelectorAll("[data-jump-tag]").forEach(b => b.onclick = () => {
      state.tag = b.dataset.jumpTag; state.status = "all"; state.query = "";
      navigate("all");
    });
    els.main.querySelectorAll("[data-jump-role]").forEach(b => b.onclick = () => {
      state.tag = "all"; state.status = "all"; state.query = "";
      navigate(`role:${b.dataset.jumpRole}`);
    });

    bindInteractiveMd(`recipe_${r.id}`, syncResetChk);

    // Wire trial feedback card (keeps inputs alive for Chinese IME)
    const fbDraft = getFbDraft(r.id, targetServings);
    const fbDateEl = document.getElementById("fbDate");
    const fbServingsEl = document.getElementById("fbServings");
    const fbTextEl = document.getElementById("fbText");
    const fbPreviewEl = document.getElementById("fbPromptPreview");
    const fbCopyBtn = document.getElementById("copyFbPromptBtn");
    const fbClearBtn = document.getElementById("clearFbBtn");
    const fbStatusBtns = els.main.querySelectorAll("[data-fb-status]");

    fbDateEl.value = fbDraft.date;
    fbServingsEl.value = fbDraft.servings;
    fbTextEl.value = fbDraft.text;

    const syncFb = () => {
      fbStatusBtns.forEach(b => b.classList.toggle("active", b.dataset.fbStatus === fbDraft.status));
      fbPreviewEl.value = buildFeedbackPrompt(r, fbDraft);
      setFbDraft(r.id, fbDraft);
    };
    syncFb();

    fbStatusBtns.forEach(b => b.onclick = () => {
      fbDraft.status = b.dataset.fbStatus;
      syncFb();
    });
    fbDateEl.addEventListener("input", () => { fbDraft.date = fbDateEl.value || todayIso(); syncFb(); });
    fbServingsEl.addEventListener("input", () => { fbDraft.servings = fbServingsEl.value || String(targetServings); syncFb(); });
    fbTextEl.addEventListener("input", () => { fbDraft.text = fbTextEl.value; syncFb(); });
    fbCopyBtn.onclick = () => copyText(fbPreviewEl.value, fbCopyBtn, "一键复制反馈 Prompt", "已复制反馈 Prompt");
    fbClearBtn.onclick = () => {
      fbDraft.date = todayIso();
      fbDraft.servings = String(targetServings);
      fbDraft.status = "testing";
      fbDraft.text = "";
      fbDateEl.value = fbDraft.date;
      fbServingsEl.value = fbDraft.servings;
      fbTextEl.value = "";
      syncFb();
    };
  }

  // --- Extract referenced recipes from markdown (deduped, in order) ---
  function extractMenuRecipes(markdown) {
    const seen = new Set();
    const out = [];
    const re = /\[([^\]]+)\]\(([^)]+)\)/g;
    let m;
    while ((m = re.exec(markdown)) !== null) {
      const target = resolveLink(m[2], m[1]);
      if (target && target.type === "recipe" && !seen.has(target.id)) {
        const r = DATA.recipes.find(x => x.id === target.id);
        if (r) {
          seen.add(target.id);
          out.push(r);
        }
      }
    }
    return out;
  }

  function getMenuFbDraft(key, defaultServings) {
    try {
      const saved = JSON.parse(storeGet("recipes_menu_fb_" + key) || "null");
      if (saved && typeof saved === "object") {
        const svNum = parseFloat(saved.servings || "");
        const validSv = (Number.isFinite(svNum) && svNum > 0 && svNum <= 100) ? String(svNum) : String(defaultServings);
        return {
          date: saved.date || todayIso(),
          servings: validSv,
          retro: saved.retro || "",
        };
      }
    } catch {}
    return { date: todayIso(), servings: String(defaultServings), retro: "" };
  }

  function setMenuFbDraft(key, draft) {
    storeSet("recipes_menu_fb_" + key, JSON.stringify(draft));
  }

  function buildMenuFeedbackPrompt(doc, menuTitle, recipes, menuDraft, dishDrafts) {
    const filled = recipes.filter(r => (dishDrafts[r.id]?.text || "").trim() || dishDrafts[r.id]?.status === "locked");
    const dishLines = filled.length
      ? filled.map((r, i) => {
          const d = dishDrafts[r.id];
          const stText = STATUS_LABEL[d.status] || d.status;
          const note = (d.text || "").trim() || "（无额外文字备注）";
          return `${i + 1}. **${r.title}**（\`${r.version}\`，\`recipes/${r.source_file}\`，结论：${stText} / \`${d.status}\`）\n   - 反馈：${note.replace(/\n+/g, "\n   - ")}`;
        }).join("\n")
      : "（尚未填写单菜反馈）";
    const retroText = (menuDraft.retro || "").trim() || "（暂无整桌复盘备注）";
    return [
      `以下是整桌菜单的试做反馈，请帮我分析原因并提出迭代方案（有取舍的参数先在回复里展示供我确认，再写入文件；明确改动可直接更新）：`,
      ``,
      `菜单：${menuTitle}（\`recipes/${doc.source_file}\`）`,
      `试做日期：${menuDraft.date}`,
      `实际人数：${menuDraft.servings}人份`,
      ``,
      `### 单菜反馈`,
      dishLines,
      ``,
      `### 整桌复盘（出菜节奏 / 分量 / 设备衔接 / 风味平衡）`,
      retroText,
      ``,
      `确认更新后请按以下规范同步：`,
      `1. **单菜**：有反馈的菜直接更新正文最佳实践、版本号递增、更新 \`最近试做\` 与 \`状态\`，并追加「迭代日志」行`,
      `2. **菜单**：把整桌复盘写回 \`recipes/${doc.source_file}\` 中「${menuTitle}」的「本场复盘」小节`,
      `3. **通用手册**：如有可跨菜单复用的经验（设备槽位、控温、乳化/胶体、时间编排），抽离进 \`recipes/playbook.md\``,
      `4. 运行 \`python recipes/build.py\` 刷新 \`index.md\` 和 \`index.html\``,
    ].join("\n");
  }

  // --- Menu Year Card Grid ---
  function renderMenuList(doc) {
    const menus = Array.isArray(doc.menus) ? doc.menus : [];
    const label = doc.title.replace(/记录$/, "");
    els.main.innerHTML = `
      <div class="page-header">
        <div>
          <h2 class="page-title">${esc(label)}<button class="anchor-link" data-page-anchor="" title="复制本页链接" aria-label="复制本页链接">#</button></h2>
          <p class="page-sub">点击菜单卡片查看汇总用量、采购清单、执行时间线与本场反馈</p>
        </div>
        <div class="doc-actions">
          <button class="source-tag" id="docSourceBtn" title="点击复制 GitHub 源文件链接">${esc(doc.source_file)}</button>
          <span class="source-tag">${menus.length} 份</span>
        </div>
      </div>

      ${menus.length ? `
      <div class="grid">
        ${menus.map(entry => {
          const dishes = extractMenuRecipes(entry.markdown);
          return `
          <article class="card" data-open-menu="${esc(doc.id)}:${esc(entry.id)}">
            <div class="card-top">
              <span class="badge badge-cat">${dishes.length} 道菜</span>
              <span class="badge ${entry.has_retro ? "badge-locked" : "badge-draft"}">${entry.has_retro ? "已复盘" : "待复盘"}</span>
            </div>
            <h3 class="card-title">${esc(entry.title)}</h3>
            ${dishes.length ? `<div class="card-tags">${dishes.map(r => `<span class="tag-chip">${esc(r.title.replace(/（[^）]*）/g, ""))}</span>`).join("")}</div>` : ""}
          </article>`;
        }).join("")}
      </div>` : `<div class="empty">这一年还没有记录菜单。</div>`}
    `;

    const docSourceBtn = document.getElementById("docSourceBtn");
    docSourceBtn.onclick = () => copyText(doc.source_uri, docSourceBtn, doc.source_file, "已复制链接");
    bindAnchorButtons();
    els.main.querySelectorAll("[data-open-menu]").forEach(c => {
      c.onclick = () => navigate(`menu:${c.dataset.openMenu}`);
    });
  }

  // --- Single Menu Detail View ---
  function renderMenuDetail(docId, menuId) {
    const doc = DATA.docs.find(d => d.id === docId && d.kind === "menu");
    if (!doc) return navigate("all");
    const entry = (doc.menus || []).find(m => m.id === menuId);
    if (!entry) return navigate(`doc:${doc.id}`);

    const scope = `menu_${entry.id}`;
    const bodyHtml = renderMarkdown(entry.markdown, { scope, isRecipe: false, scale: 1 });
    const menuRecipes = extractMenuRecipes(entry.markdown);
    const backLabel = doc.title.replace(/记录$/, "");

    const menuFbHtml = menuRecipes.length ? `
      <section class="fb-card" id="menuFbCard">
        <div class="fb-head">
          <h3 class="fb-title">本场试做反馈（一菜一栏，与单菜页互通）</h3>
        </div>
        <div class="fb-grid">
          <div>
            <label class="field-label" for="mfbDate">试做日期</label>
            <input class="field-input" id="mfbDate" type="date">
          </div>
          <div>
            <label class="field-label" for="mfbServings">实际人数</label>
            <input class="field-input" id="mfbServings" type="number" min="1" max="50" step="1">
          </div>
          <div style="display:flex;align-items:flex-end;font-size:12px;color:var(--text-muted);padding-bottom:8px;">
            留空的菜会自动跳过，不会塞进 Prompt；草稿自动保存本地
          </div>
        </div>
        <div class="menu-fb-list">
          ${menuRecipes.map((r, i) => `
            <div class="menu-fb-item">
              <div class="menu-fb-item-head">
                <span class="menu-fb-item-title" data-open-recipe="${r.id}">${i + 1}. ${esc(r.title)} <span class="badge badge-ver">${esc(r.version)}</span></span>
                <div class="pill-row" style="margin:0;">
                  <button class="pill tag-pill" data-mfb-st="${r.id}:testing">调参中</button>
                  <button class="pill tag-pill" data-mfb-st="${r.id}:locked">已定型</button>
                </div>
              </div>
              <textarea class="menu-fb-ta" data-mfb-ta="${r.id}" placeholder="记录味道/咸淡、口感、火候或想调的参数（可留空）..."></textarea>
            </div>
          `).join("")}
        </div>
        <label class="field-label" for="mfbRetro">整桌复盘（出菜节奏、时间线卡点、分量剩/缺、设备衔接、风味平衡）</label>
        <textarea class="fb-textarea" id="mfbRetro" placeholder="例如：前菜上晚了 10 分钟，牛排待命复测降到 105°F；两人份花椰菜泥剩了约三分之一。"></textarea>
        <div class="fb-actions">
          <button class="icon-btn btn-primary" id="copyMenuFbBtn">一键复制整桌反馈 Prompt</button>
          <button class="icon-btn" id="clearMenuFbBtn">清空本场草稿</button>
        </div>
        <details class="fb-details">
          <summary>预览 Prompt</summary>
          <textarea class="prompt-preview" id="mfbPromptPreview" readonly></textarea>
        </details>
      </section>
    ` : "";

    els.main.innerHTML = `
      <div class="doc-bar">
        <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;">
          <button class="icon-btn" id="backMenuListBtn">← 返回 ${esc(backLabel)}</button>
          <button class="source-tag" id="docSourceBtn" title="点击复制 GitHub 源文件链接">${esc(doc.source_file)}</button>
        </div>
        <div class="doc-actions">
          <button class="icon-btn" id="copyDocMdBtn">复制 Markdown</button>
          <button class="icon-btn" id="resetDocChk" style="display:none;">重置勾选</button>
          <button class="icon-btn" id="printDocBtn">打印</button>
        </div>
      </div>
      <article class="article md">${bodyHtml}</article>
      ${menuFbHtml}
    `;

    document.getElementById("backMenuListBtn").onclick = () => navigate(`doc:${doc.id}`);
    const docSourceBtn = document.getElementById("docSourceBtn");
    docSourceBtn.onclick = () => copyText(doc.source_uri, docSourceBtn, doc.source_file, "已复制链接");
    bindAnchorButtons();
    const copyDocMdBtn = document.getElementById("copyDocMdBtn");
    copyDocMdBtn.onclick = () => copyText(entry.markdown, copyDocMdBtn, "复制 Markdown");
    document.getElementById("printDocBtn").onclick = () => triggerPrint();
    const resetDocChkBtn = document.getElementById("resetDocChk");
    const syncResetDocChk = () => {
      const m = getChecked(scope);
      resetDocChkBtn.style.display = Object.keys(m).length > 0 ? "" : "none";
    };
    resetDocChkBtn.onclick = () => {
      setChecked(scope, {});
      renderMenuDetail(docId, menuId);
    };
    syncResetDocChk();
    bindInteractiveMd(scope, syncResetDocChk);

    if (menuRecipes.length) {
      const defaultSv = state.servings || getBaseServings(entry.title);
      const menuDraft = getMenuFbDraft(entry.id, defaultSv);
      const dishDrafts = {};
      menuRecipes.forEach(r => { dishDrafts[r.id] = getFbDraft(r.id, menuDraft.servings); });

      const mfbDate = document.getElementById("mfbDate");
      const mfbServings = document.getElementById("mfbServings");
      const mfbRetro = document.getElementById("mfbRetro");
      const mfbPreview = document.getElementById("mfbPromptPreview");
      const mfbCopyBtn = document.getElementById("copyMenuFbBtn");
      const mfbClearBtn = document.getElementById("clearMenuFbBtn");
      const stBtns = els.main.querySelectorAll("[data-mfb-st]");
      const tas = els.main.querySelectorAll("[data-mfb-ta]");

      mfbDate.value = menuDraft.date;
      mfbServings.value = menuDraft.servings;
      mfbRetro.value = menuDraft.retro;
      tas.forEach(ta => { ta.value = dishDrafts[ta.dataset.mfbTa]?.text || ""; });

      const syncMenuFb = () => {
        stBtns.forEach(b => {
          const [rid, st] = b.dataset.mfbSt.split(":");
          b.classList.toggle("active", (dishDrafts[rid]?.status || "testing") === st);
        });
        mfbPreview.value = buildMenuFeedbackPrompt(doc, entry.title, menuRecipes, menuDraft, dishDrafts);
        setMenuFbDraft(entry.id, menuDraft);
      };
      syncMenuFb();

      els.main.querySelectorAll("[data-open-recipe]").forEach(el => {
        el.onclick = () => navigate(`recipe:${el.dataset.openRecipe}`);
      });
      stBtns.forEach(b => b.onclick = () => {
        const [rid, st] = b.dataset.mfbSt.split(":");
        dishDrafts[rid].status = st;
        dishDrafts[rid].date = menuDraft.date;
        dishDrafts[rid].servings = menuDraft.servings;
        setFbDraft(rid, dishDrafts[rid]);
        syncMenuFb();
      });
      tas.forEach(ta => ta.addEventListener("input", () => {
        const rid = ta.dataset.mfbTa;
        dishDrafts[rid].text = ta.value;
        dishDrafts[rid].date = menuDraft.date;
        dishDrafts[rid].servings = menuDraft.servings;
        setFbDraft(rid, dishDrafts[rid]);
        syncMenuFb();
      }));
      mfbDate.addEventListener("input", () => { menuDraft.date = mfbDate.value || todayIso(); syncMenuFb(); });
      mfbServings.addEventListener("input", () => { menuDraft.servings = mfbServings.value || String(defaultSv); syncMenuFb(); });
      mfbRetro.addEventListener("input", () => { menuDraft.retro = mfbRetro.value; syncMenuFb(); });
      mfbCopyBtn.onclick = () => copyText(mfbPreview.value, mfbCopyBtn, "一键复制整桌反馈 Prompt", "已复制整桌反馈 Prompt");
      mfbClearBtn.onclick = () => {
        menuDraft.date = todayIso();
        menuDraft.servings = String(defaultSv);
        menuDraft.retro = "";
        mfbDate.value = menuDraft.date;
        mfbServings.value = menuDraft.servings;
        mfbRetro.value = "";
        menuRecipes.forEach(r => {
          dishDrafts[r.id] = { date: menuDraft.date, servings: menuDraft.servings, status: "testing", text: "" };
          setFbDraft(r.id, dishDrafts[r.id]);
        });
        tas.forEach(ta => { ta.value = ""; });
        syncMenuFb();
      };
    }
  }

  // --- Doc View (Playbook or Menu Year Card List) ---
  function renderDoc(id) {
    const doc = DATA.docs.find(d => d.id === id);
    if (!doc) return navigate("all");
    if (doc.kind === "menu") return renderMenuList(doc);
    const scope = `doc_${doc.id}`;
    const bodyHtml = renderMarkdown(doc.markdown, { scope, isRecipe: false, scale: 1 });

    els.main.innerHTML = `
      <div class="doc-bar">
        <button class="source-tag" id="docSourceBtn" title="点击复制 GitHub 源文件链接">${esc(doc.source_file)}</button>
        <div class="doc-actions">
          <button class="icon-btn" id="copyDocMdBtn">复制 Markdown</button>
          <button class="icon-btn" id="resetDocChk" style="display:none;">重置勾选</button>
          <button class="icon-btn" id="printDocBtn">打印</button>
        </div>
      </div>
      ${doc.sections.length > 1 ? `
      <div class="toc-pills">
        ${doc.sections.map(s => `<button class="pill" data-scroll="${esc(s.replace(/\s+/g, "-").toLowerCase())}">${esc(s)}</button>`).join("")}
      </div>` : ""}
      <article class="article md">${bodyHtml}</article>
    `;

    const docSourceBtn = document.getElementById("docSourceBtn");
    docSourceBtn.onclick = () => copyText(doc.source_uri, docSourceBtn, doc.source_file, "已复制链接");
    bindAnchorButtons();
    const copyDocMdBtn = document.getElementById("copyDocMdBtn");
    copyDocMdBtn.onclick = () => copyText(doc.markdown, copyDocMdBtn, "复制 Markdown");
    document.getElementById("printDocBtn").onclick = () => triggerPrint();
    const resetDocChkBtn = document.getElementById("resetDocChk");
    const syncResetDocChk = () => {
      const m = getChecked(scope);
      resetDocChkBtn.style.display = Object.keys(m).length > 0 ? "" : "none";
    };
    resetDocChkBtn.onclick = () => {
      setChecked(scope, {});
      renderDoc(id);
    };
    syncResetDocChk();
    els.main.querySelectorAll("[data-scroll]").forEach(b => b.onclick = () => {
      const slug = b.dataset.scroll;
      state.anchor = slug;
      try { location.hash = buildHash(state.view, slug); } catch {}
      scrollToAnchor(slug, true);
    });

    bindInteractiveMd(scope, syncResetDocChk);
  }

  function bindAnchorButtons() {
    els.main.querySelectorAll("[data-page-anchor]").forEach(btn => {
      btn.onclick = e => {
        e.stopPropagation();
        const url = fullBookmarkUrl(state.view, "");
        try { location.hash = buildHash(state.view, ""); } catch {}
        copyText(url, btn, "#", "✓");
        btn.classList.add("copied");
        setTimeout(() => btn.classList.remove("copied"), 1600);
      };
    });
    els.main.querySelectorAll("[data-anchor]").forEach(btn => {
      btn.onclick = e => {
        e.stopPropagation();
        const slug = btn.dataset.anchor;
        state.anchor = slug;
        try { location.hash = buildHash(state.view, slug); } catch {}
        const url = fullBookmarkUrl(state.view, slug);
        copyText(url, btn, "#", "✓");
        btn.classList.add("copied");
        setTimeout(() => btn.classList.remove("copied"), 1600);
        scrollToAnchor(slug, true);
      };
    });
  }

  function bindInteractiveMd(scope, onChange) {
    bindAnchorButtons();
    // Ingredient row toggle
    els.main.querySelectorAll("tr.ing-row[data-chk]").forEach(tr => {
      tr.onclick = () => {
        const map = getChecked(scope);
        const k = tr.dataset.chk;
        map[k] = !map[k];
        if (!map[k]) delete map[k];
        setChecked(scope, map);
        tr.classList.toggle("checked", !!map[k]);
        if (onChange) onChange();
      };
    });
    // Task checkboxes (shopping list etc.)
    els.main.querySelectorAll("input[data-task]").forEach(cb => {
      cb.onchange = () => {
        const map = getChecked(scope);
        const k = cb.dataset.task;
        map[k] = cb.checked;
        setChecked(scope, map);
        cb.closest("li")?.classList.toggle("done", cb.checked);
        if (onChange) onChange();
      };
    });
    // Internal links
    els.main.querySelectorAll("a[data-internal]").forEach(a => {
      a.onclick = e => {
        e.preventDefault();
        navigate(a.dataset.internal);
      };
    });
  }

  // --- Temporary Menu Staging View (#/draft) ---
  function buildDraftPrompt(items, servings, title, note, variantMap) {
    const listLines = items.map((r, idx) => {
      const roleStr = (r.roles && r.roles.length) ? `（角色：${r.roles.join("、")}）` : "";
      const hasVar = Array.isArray(r.variants) && r.variants.length > 0;
      const chosen = (variantMap[r.id] || "").trim();
      const varSuffix = hasVar
        ? (chosen ? `\n   - 本场具体化/变体：${chosen}` : `\n   - 本场具体化/变体：（未选定，请先推荐或与我确认：${r.variants.join(" / ")}）`)
        : "";
      return `${idx + 1}. ${r.title}${roleStr} - \`recipes/${r.source_file}\`（id: \`${r.id}\`，基准：${r.servings}，提前量：${r.prep_ahead}）${varSuffix}`;
    }).join("\n");
    const menuTitle = title.trim() || "待定主题菜单";
    const lines = [
      `请根据我选好的以下菜谱，参考 \`recipes/menus/\` 中已有菜单的结构，生成一份完整的菜单（先在回复里展示供我确认，暂时不要写入文件；确认后再写入对应年份文件并运行 \`python recipes/build.py\` 更新索引）：`,
      ``,
      `菜单名称：${menuTitle}`,
      `目标人数：${servings}人份`,
    ];
    if (note.trim()) lines.push(`补充要求：${note.trim()}`);
    lines.push(
      ``,
      `已选菜谱（共 ${items.length} 道）：`,
      listLines,
      ``,
      `内容要求（不要重复抄写各菜谱的具体步骤，保持单一数据源引用）：`,
      `1. **餐位编排与引用**：合理排序并链接回对应菜谱文件`,
      `2. **汇总用量参考**：按 ${servings}人份 汇总所有食材总量（显式核对共用食材与复热/损耗余量，例如高汤、黄油、奶油、油、柑橘汁）`,
      `3. **分商店采购清单**：结合 \`recipes/playbook.md\` 中的湾区商店映射（Mitsuwa / Whole Foods / Trader Joe's 等）分组，用 \`- [ ]\` 勾选格式，并单独列出「家里已有」`,
      `4. **执行时间线**：前置备料 + 倒排时间表（合理错开烤箱、平底锅、红外炙烤炉等设备与待命窗口）`,
      `5. **摆盘与执行原则**：简要摆盘顺序和 3-5 条关键控火/防翻车原则`,
      `6. **本场复盘**：留空占位`,
    );
    return lines.join("\n");
  }

  function renderDraft() {
    const items = state.draftIds.map(id => DATA.recipes.find(r => r.id === id)).filter(Boolean);
    const defaultServings = state.servings || 2;

    if (!items.length) {
      els.main.innerHTML = `
        <div class="page-header">
          <div>
            <h2 class="page-title">待排菜单</h2>
            <p class="page-sub">临时挑菜清单，一键生成发给 Agent 的编排 Prompt</p>
          </div>
        </div>
        <div class="empty">
          还没有选菜。在「全部菜谱」卡片右下角或菜谱详情页顶部点 <strong>+ 选菜</strong>。
          <div style="margin-top:14px;"><button class="icon-btn" id="goPickBtn">去挑菜</button></div>
        </div>
      `;
      document.getElementById("goPickBtn").onclick = () => navigate("all");
      return;
    }

    els.main.innerHTML = `
      <div class="doc-bar">
        <h2 class="page-title" style="font-size:22px;margin:0;">待排菜单（${items.length} 道）</h2>
        <div class="doc-actions">
          <button class="icon-btn btn-primary" id="copyPromptBtn">一键复制 Prompt</button>
          <button class="icon-btn" id="clearDraftBtn">清空清单</button>
        </div>
      </div>

      <article class="article">
        <div class="draft-list" id="draftList">
          ${items.map((r, i) => {
            const hasVar = Array.isArray(r.variants) && r.variants.length > 0;
            const varHtml = hasVar ? `
              <div class="draft-variant-box">
                <div class="pill-row" style="margin:0;">
                  ${r.variants.map(v => `<button class="pill tag-pill" data-var-pick="${esc(r.id)}::${esc(v)}">${esc(v)}</button>`).join("")}
                </div>
                <input class="field-input" style="padding:6px 9px;font-size:12.5px;" data-var-input="${esc(r.id)}" type="text" placeholder="本场具体化/变体（可点上方选项或直接手填主料重量等）">
              </div>` : "";
            return `
            <div class="draft-item">
              <div class="draft-item-top">
                <div class="draft-item-main" data-open="${r.id}">
                  <div class="draft-item-title">${i + 1}. ${esc(r.title)}${hasVar ? ` <span class="badge badge-testing" style="margin-left:4px;">需指定</span>` : ""}</div>
                  <div class="draft-item-sub">${esc(r.category_label)}${(r.roles && r.roles.filter(x => x !== r.category_label).length) ? ` · ${esc(r.roles.filter(x => x !== r.category_label).join(" / "))}` : ""} · <code>recipes/${esc(r.source_file)}</code></div>
                </div>
                <div class="draft-item-actions">
                  <button class="icon-btn" data-move="${i}:-1" ${i === 0 ? "disabled style='opacity:.4;cursor:default;'" : ""}>↑</button>
                  <button class="icon-btn" data-move="${i}:1" ${i === items.length - 1 ? "disabled style='opacity:.4;cursor:default;'" : ""}>↓</button>
                  <button class="icon-btn" data-remove="${r.id}">移除</button>
                </div>
              </div>
              ${varHtml}
            </div>`;
          }).join("")}
        </div>

        <div class="draft-form">
          <div>
            <label class="field-label" for="draftServings">目标人数</label>
            <input class="field-input" id="draftServings" type="number" min="1" max="50" step="1" value="${defaultServings}">
          </div>
          <div>
            <label class="field-label" for="draftTitle">菜单名称（可选）</label>
            <input class="field-input" id="draftTitle" type="text" placeholder="例如：2026-12 周末家宴" value="${esc(state.draftTitle)}">
          </div>
          <div class="draft-form-full">
            <label class="field-label" for="draftNote">补充要求（可选）</label>
            <input class="field-input" id="draftNote" type="text" placeholder="例如：7 点开吃、不要太晚做复杂工序、家里已有高汤..." value="${esc(state.draftNote)}">
          </div>
        </div>

        <label class="field-label" for="promptPreview">Prompt 预览（自动同步，复制后直接发给 Agent）</label>
        <textarea class="prompt-preview" id="promptPreview" readonly></textarea>
      </article>
    `;

    const servingsEl = document.getElementById("draftServings");
    const titleEl = document.getElementById("draftTitle");
    const noteEl = document.getElementById("draftNote");
    const previewEl = document.getElementById("promptPreview");
    servingsEl.value = String(defaultServings);
    titleEl.value = state.draftTitle;
    noteEl.value = state.draftNote;

    const varInputs = els.main.querySelectorAll("[data-var-input]");
    const varPicks = els.main.querySelectorAll("[data-var-pick]");
    varInputs.forEach(inp => { inp.value = state.draftVariants[inp.dataset.varInput] || ""; });

    const syncPrompt = () => {
      const sv = parseFloat(servingsEl.value) || defaultServings;
      varPicks.forEach(b => {
        const sep = b.dataset.varPick.indexOf("::");
        const rid = b.dataset.varPick.slice(0, sep);
        const val = b.dataset.varPick.slice(sep + 2);
        b.classList.toggle("active", (state.draftVariants[rid] || "").trim() === val);
      });
      previewEl.value = buildDraftPrompt(items, sv, titleEl.value, noteEl.value, state.draftVariants);
    };
    syncPrompt();

    varPicks.forEach(b => b.onclick = () => {
      const sep = b.dataset.varPick.indexOf("::");
      const rid = b.dataset.varPick.slice(0, sep);
      const val = b.dataset.varPick.slice(sep + 2);
      state.draftVariants[rid] = val;
      varInputs.forEach(inp => { if (inp.dataset.varInput === rid) inp.value = val; });
      saveDraft();
      syncPrompt();
    });
    varInputs.forEach(inp => inp.addEventListener("input", () => {
      state.draftVariants[inp.dataset.varInput] = inp.value;
      saveDraft();
      syncPrompt();
    }));

    servingsEl.addEventListener("input", () => {
      const sv = parseFloat(servingsEl.value);
      if (Number.isFinite(sv) && sv > 0) {
        state.servings = sv;
        storeSet("recipes_servings", sv);
      }
      syncPrompt();
    });
    titleEl.addEventListener("input", () => {
      state.draftTitle = titleEl.value;
      saveDraft();
      syncPrompt();
    });
    noteEl.addEventListener("input", () => {
      state.draftNote = noteEl.value;
      saveDraft();
      syncPrompt();
    });

    const copyBtn = document.getElementById("copyPromptBtn");
    copyBtn.onclick = () => copyText(previewEl.value, copyBtn, "一键复制 Prompt", "已复制 Prompt");

    document.getElementById("clearDraftBtn").onclick = () => {
      state.draftIds = [];
      state.draftVariants = {};
      saveDraft();
      renderDraft();
    };

    els.main.querySelectorAll("[data-open]").forEach(el => el.onclick = () => navigate(`recipe:${el.dataset.open}`));
    els.main.querySelectorAll("[data-remove]").forEach(b => b.onclick = () => {
      state.draftIds = state.draftIds.filter(x => x !== b.dataset.remove);
      saveDraft();
      renderDraft();
    });
    els.main.querySelectorAll("[data-move]").forEach(b => b.onclick = () => {
      const [idxStr, deltaStr] = b.dataset.move.split(":");
      const idx = parseInt(idxStr, 10);
      const next = idx + parseInt(deltaStr, 10);
      if (next < 0 || next >= state.draftIds.length) return;
      const arr = state.draftIds.slice();
      [arr[idx], arr[next]] = [arr[next], arr[idx]];
      state.draftIds = arr;
      saveDraft();
      renderDraft();
    });
  }

  function render() {
    try {
      renderSidebar();
      if (state.view === "all") renderList({});
      else if (state.view === "draft") renderDraft();
      else if (state.view.startsWith("cat:")) renderList({ cat: state.view.slice(4) });
      else if (state.view.startsWith("role:")) renderList({ role: state.view.slice(5) });
      else if (state.view.startsWith("recipe:")) renderRecipe(state.view.slice(7));
      else if (state.view.startsWith("doc:")) renderDoc(state.view.slice(4));
      else if (state.view.startsWith("menu:")) {
        const rest = state.view.slice(5);
        const sep = rest.indexOf(":");
        renderMenuDetail(rest.slice(0, sep), rest.slice(sep + 1));
      }
      else renderList({});
    } catch (err) {
      els.main.innerHTML = `<div class="empty"><strong>渲染出错</strong><pre style="text-align:left;margin-top:12px;">${esc(err && err.stack ? err.stack : String(err))}</pre></div>`;
    }
  }

  const initial = parseHash();
  state.view = initial.view;
  state.anchor = initial.anchor;
  render();
  if (state.anchor) setTimeout(() => scrollToAnchor(state.anchor, true), 40);
})();
</script>
</body>
</html>
"""


def sync_to_github() -> None:
    if not (ROOT / ".git").exists():
        print("Git: repository not initialized; skipping auto-push.")
        return
    try:
        subprocess.run(["git", "-C", str(ROOT), "add", "-A"], check=True)
        status = subprocess.run(
            ["git", "-C", str(ROOT), "status", "--porcelain"],
            check=True,
            capture_output=True,
            text=True,
        )
        if not status.stdout.strip():
            print("Git: no changes to commit.")
            return
        msg = f"chore: rebuild recipes ({datetime.now().strftime('%Y-%m-%d %H:%M')})"
        subprocess.run(["git", "-C", str(ROOT), "commit", "-m", msg], check=True)
        remotes = subprocess.run(
            ["git", "-C", str(ROOT), "remote"],
            check=True,
            capture_output=True,
            text=True,
        )
        if "origin" not in remotes.stdout.split():
            print("Git: committed locally (no 'origin' remote configured; skipping push).")
            return
        subprocess.run(["git", "-C", str(ROOT), "push"], check=True)
        print(f"Git: pushed updates to {GITHUB_REPO_URL} (Pages: {PAGES_URL}).")
    except subprocess.CalledProcessError as exc:
        print(f"Git sync failed (exit {exc.returncode}). Local build succeeded.")


def main() -> None:
    no_push = "--no-push" in sys.argv[1:]

    toc_updated = 0
    for cat_id, _, _ in CATEGORIES:
        for path in collect_category_files(cat_id):
            if sync_file_toc(path, include_h3=False):
                toc_updated += 1
    menus_dir = ROOT / "menus"
    if menus_dir.is_dir():
        for path in sorted(menus_dir.glob("*.md")):
            if sync_file_toc(path, include_h3=False):
                toc_updated += 1
    playbook = ROOT / "playbook.md"
    if playbook.is_file() and sync_file_toc(playbook, include_h3=True):
        toc_updated += 1

    jekyll_flag = ROOT / ".nojekyll"
    if not jekyll_flag.exists():
        jekyll_flag.write_text("", encoding="utf-8")

    used_ids: set[str] = set()
    recipes = parse_recipes(used_ids)
    docs = parse_docs(used_ids)

    write_index_md(recipes, docs)

    payload = {
        "built_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "index_path": PAGES_URL,
        "pages_url": PAGES_URL,
        "repo_url": GITHUB_REPO_URL,
        "categories": [
            {"id": cid, "label": label, "desc": desc}
            for cid, label, desc in CATEGORIES
        ],
        "role_order": ROLE_ORDER,
        "recipes": [asdict(r) for r in recipes],
        "docs": [asdict(d) for d in docs],
    }
    # Prevent </script> injection inside JSON data island
    data_json = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    html = HTML_TEMPLATE.replace("__DATA_JSON__", data_json)
    (ROOT / "index.html").write_text(html, encoding="utf-8")

    print(f"Built index.md and index.html: {len(recipes)} recipes, {len(docs)} docs (TOCs synced: {toc_updated}).")

    if not no_push:
        sync_to_github()


if __name__ == "__main__":
    main()
