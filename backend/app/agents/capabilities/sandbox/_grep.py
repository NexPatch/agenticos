"""The workspace's `grep` reads its pattern as an extended regular expression.

`pydantic-ai-backend` up to 0.4.0 runs `grep -rnH`, which is grep's basic syntax:
`|`, `+`, `?` and `(` are ordinary characters there. The tool's text offers regex
syntax, so a model searches for `Reflector|Texture` and is told `No matches`
although both words are in the file - and believes it.

This adds the missing option to the library's own command. Delete the module and
its import with the first `pydantic-ai-backend` release that passes `-E`.
"""

from pydantic_ai_backends.toolsets import _shell

_library_command = _shell.grep_command


def extended_grep_command(
    pattern: str,
    path: str | None = None,
    glob: str | None = None,
    ignore_hidden: bool = True,
) -> str:
    """The library's `grep` command, with `-E`."""
    command = _library_command(pattern, path, glob, ignore_hidden)
    # Only the library's known command is changed, so a release that already asks
    # for extended syntax, or searches another way, is left as it is.
    return command.replace("grep -rnH ", "grep -rnHE ", 1)


_shell.grep_command = extended_grep_command
