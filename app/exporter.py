"""Markdown 归档。

每次发现新论文就写两类文件到 EXPORT_DIR（Railway Volume 上，重启不丢）：
  digests/YYYY-MM-DD-HHMM.md   —— 该期完整简报
  papers/workNNNN.md           —— 单篇论文的常驻档案
另外维护一个 README.md 作为归档索引。
可从 /admin/export.zip 一次性打包下载，再 commit 进 GitHub 仓库。
"""
from __future__ import annotations

import io
import logging
import zipfile
from pathlib import Path
from typing import Any, Iterable, Sequence

from . import config, render
from .i18n import _

log = logging.getLogger(__name__)


def _root() -> Path:
    root = Path(config.EXPORT_DIR)
    (root / "digests").mkdir(parents=True, exist_ok=True)
    (root / "papers").mkdir(parents=True, exist_ok=True)
    return root


def write_digest(papers: Sequence[dict[str, Any]], replaces: str = "") -> Path:
    """replaces：上一份没送出去的简报的文件名，写好这份之后删掉它。"""
    root = _root()
    stem = render.now_local().strftime("%Y-%m-%d-%H%M")
    target = root / "digests" / f"{stem}.md"
    extra = 2
    while target.exists():               # 同一分钟跑了两次，别把前一份盖掉
        target = root / "digests" / f"{stem}-{extra}.md"
        extra += 1
    target.write_text(render.to_markdown(papers), encoding="utf-8")

    for paper in papers:
        write_paper(paper)
    if replaces:
        (root / "digests" / replaces).unlink(missing_ok=True)

    write_index()
    log.info(_("Archived %d papers in %s"), len(papers), target)
    return target


def remove_papers(paths: Iterable[str]) -> None:
    """刊号给了别的论文，或者改掉了。paths 形如 /publ/work1324。"""
    for path in paths:
        (_root() / "papers" / f"{path.rsplit('/', 1)[-1]}.md").unlink(missing_ok=True)


def write_paper(paper: dict[str, Any]) -> Path:
    root = _root()
    target = root / "papers" / f"work{paper['series']}.md"
    target.write_text(render.to_markdown([paper]), encoding="utf-8")
    return target


def write_index() -> None:
    root = _root()
    digests = sorted((root / "digests").glob("*.md"), reverse=True)
    # 按刊号的数值排：按文件名排的话 work999 会排在 work1404 前面
    papers = sorted((root / "papers").glob("*.md"),
                    key=lambda p: int("0" + "".join(filter(str.isdigit, p.stem))), reverse=True)
    lines = [
        "# " + _("BIS Working Papers archive"),
        "",
        _("Last updated: {time}").format(time=render.stamp()),
        "",
        "## " + _("Digests ({count})").format(count=len(digests)),
        "",
    ]
    lines += [f"- [{p.stem}](digests/{p.name})" for p in digests[:200]]
    lines += ["", "## " + _("Papers ({count})").format(count=len(papers)), ""]
    lines += [f"- [{p.stem}](papers/{p.name})" for p in papers[:500]]
    (root / "README.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def archive_zip() -> bytes:
    """把整个归档目录打包成 zip，供浏览器下载。"""
    root = _root()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(root.rglob("*.md")):
            zf.write(path, arcname=str(path.relative_to(root)))
    return buffer.getvalue()
