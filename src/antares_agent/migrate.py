from __future__ import annotations

import re
import shutil
import tempfile
from datetime import UTC, datetime
from pathlib import Path


def remove_index_pointer(root: Path) -> None:
    path = (root / "AGENTS.md").resolve()
    if not path.is_relative_to(root.resolve()) or not path.is_file():
        return
    original = path.read_bytes()
    pointer = (
        "本目录是多仓库工作区。动手前先读 `.agent/workspace-index.md` 了解仓库划分与跨仓库约束。"
    )
    updated = re.sub(
        rb"(?m)^<!-- antares-agent:workspace-pointer -->\r?\n"
        + re.escape(pointer.encode())
        + rb"(?:\r?\n(?:\r?\n)?|\Z)",
        b"",
        original,
        count=1,
    )
    if updated != original:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
            temporary = Path(file.name)
            try:
                file.write(updated)
                file.flush()
                shutil.copymode(path, temporary)
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)


def migrate(root: Path, apply=False):
    root = root.resolve()
    moves = []
    instruction = root / "CLAUDE.md"
    if instruction.exists():
        moves.append((instruction, root / "AGENTS.md"))
    skills = root / ".claude" / "skills"
    if skills.is_dir():
        moves.extend(
            (skill, root / ".agents" / "skills" / skill.name) for skill in sorted(skills.iterdir())
        )
    problems = []
    targets = set()
    for source, target in moves:
        if target.exists() or target.is_symlink() or target in targets:
            problems.append(f"目标已存在：{target}")
        targets.add(target)
        paths = [source, target]
        if source.is_dir():
            paths.extend(source.rglob("*"))
        if any(not path.resolve().is_relative_to(root) for path in paths):
            problems.append(f"路径超出工作区：{source} → {target}")
    if problems:
        raise ValueError("迁移未执行：\n" + "\n".join(problems))
    if not apply or not moves:
        return moves, None
    backup = root / ".agent" / "migrations" / datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
    if not backup.resolve().is_relative_to(root):
        raise ValueError("备份路径超出工作区")
    backup.mkdir(parents=True, exist_ok=False)
    for source, _ in moves:
        saved = backup / source.relative_to(root)
        saved.parent.mkdir(parents=True, exist_ok=True)
        if source.is_dir():
            shutil.copytree(source, saved, symlinks=True)
        else:
            shutil.copy2(source, saved, follow_symlinks=False)
    completed = []
    try:
        for source, target in moves:
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists() or target.is_symlink():
                raise ValueError(f"目标已存在：{target}")
            source.rename(target)
            completed.append((source, target))
    except Exception:
        for source, target in reversed(completed):
            target.rename(source)
        raise
    return moves, backup
