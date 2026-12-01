import pytest

from antares_agent.migrate import migrate, remove_index_pointer


def test_workspace_migration(tmp_path):
    old = tmp_path / "CLAUDE.md"
    old.write_text("instructions")
    skill = tmp_path / ".claude/skills/example/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("skill")
    target = tmp_path / "AGENTS.md"
    moves, backup = migrate(tmp_path)
    assert len(moves) == 2 and backup is None and old.exists()
    target.write_text("existing")
    with pytest.raises(ValueError, match="目标已存在"):
        migrate(tmp_path, True)
    assert skill.exists() and old.exists()
    target.unlink()
    _, backup = migrate(tmp_path, True)
    assert target.read_text() == "instructions"
    assert (backup / "CLAUDE.md").read_text() == "instructions"
    assert (tmp_path / ".agents/skills/example/SKILL.md").read_text() == "skill"
    assert not old.exists() and not skill.exists()
    assert migrate(tmp_path, True) == ([], None)


def test_migration_escape(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "CLAUDE.md").write_text("instructions")
    (work / "AGENTS.md").symlink_to(tmp_path / "outside")
    with pytest.raises(ValueError):
        migrate(work, True)
    assert not (tmp_path / "outside").exists()


def test_pointer_cleanup(tmp_path):
    path = tmp_path / "AGENTS.md"
    marker = b"<!-- antares-agent:workspace-pointer -->\r\n"
    pointer = (
        "本目录是多仓库工作区。动手前先读 `.agent/workspace-index.md` 了解仓库划分与跨仓库约束。"
    ).encode()
    custom = b"See .agent/workspace-index.md for my own notes.\r\n"
    path.write_bytes(b"# Rules\r\n" + marker + pointer + b"\r\n\r\n" + custom)
    remove_index_pointer(tmp_path)
    assert path.read_bytes() == b"# Rules\r\n" + custom
    stamp = path.stat().st_mtime_ns
    remove_index_pointer(tmp_path)
    assert path.stat().st_mtime_ns == stamp
    path.write_bytes(marker + custom)
    remove_index_pointer(tmp_path)
    assert path.read_bytes() == marker + custom
