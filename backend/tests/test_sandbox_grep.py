"""`grep` in a workspace: the regex syntax its tool text offers is what it runs."""

import shlex
from pathlib import Path

import pytest
from pydantic_ai.workspaces import LocalWorkspaceBackend, Workspace
from pydantic_ai_backends.toolsets import _shell
from pydantic_ai_backends.toolsets._workspace import WorkspaceOps

from app.agents.capabilities.sandbox._grep import extended_grep_command


@pytest.mark.anyio
@pytest.mark.parametrize("pattern", ["alpha|beta", "(alpha|beta)", "alp+ha|be?ta"])
async def test_alternation_and_quantifiers_match(tmp_path: Path, pattern: str) -> None:
    (tmp_path / "a.txt").write_text("alpha\nbeta\ngamma\n")
    ops = WorkspaceOps(Workspace(LocalWorkspaceBackend(tmp_path)))
    found = await ops.grep_raw(pattern, "a.txt")
    assert isinstance(found, list)
    assert [match["line"] for match in found] == ["alpha", "beta"]


def test_the_library_builds_its_command_here() -> None:
    assert _shell.grep_command is extended_grep_command


def test_only_the_option_changes() -> None:
    """A pattern that names the command itself is quoted and stays as written."""
    argv = shlex.split(extended_grep_command("grep -rnH x", "/w", glob="*.py"))
    assert argv[:2] == ["grep", "-rnHE"]
    assert argv[-3:] == ["-e", "grep -rnH x", "/w"]
    assert "--include=*.py" in argv
