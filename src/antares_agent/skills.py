from itertools import takewhile
from pathlib import Path


class SkillError(ValueError):
    pass


def skill_root(workspace: Path) -> Path:
    directory = workspace / ".agents" / "skills"
    if not directory.resolve().is_relative_to(workspace.resolve()):
        raise SkillError(f"技能路径超出工作区：{directory}")
    return directory


def _skill_name(path: Path) -> str:
    with path.open(encoding="utf-8") as stream:
        if stream.readline().rstrip() == "---":
            for line in stream:
                if line.rstrip() == "---":
                    break
                key, sep, value = line.partition(":")
                if sep and key.rstrip() == "name":
                    name = value.strip()
                    if name in {"|", ">", "|-", ">-"}:
                        block = takewhile(lambda item: item[:1].isspace(), stream)
                        name = " ".join(item.strip() for item in block).strip()
                    if len(name) >= 2 and name[0] == name[-1] and name[0] in "\"'":
                        name = name[1:-1]
                    return name or path.parent.name
    return path.parent.name


def check_skills(workspace: Path) -> None:
    owners = {}
    for path in skill_root(workspace).glob("*/SKILL.md"):
        if not path.resolve().is_relative_to(workspace.resolve()):
            raise SkillError(f"技能路径超出工作区：{path}")
        name = _skill_name(path)
        if name in owners:
            raise SkillError(f"技能名称重复：{name}（{owners[name]}、{path}）")
        owners[name] = path
