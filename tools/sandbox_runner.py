"""Runs inside each sandbox Job (python:3.12-slim, libraries from /pylibs).

Env contract (set by tools/sandbox_tool.py):
  MODE=python    CODE=<script>
  MODE=document  MARKDOWN=<text> DOC_NAME=<name without extension> DOC_FORMAT=md|docx|pdf
  WORKSPACE_SUBDIR        this chat's folder under /workspace, e.g. chats/<chat id>
  SANDBOX_MAX_EMIT_BYTES  optional, default 8 MiB

Output: normal stdout/stderr text, then one block per new file in <workspace>/out:
  @@FILE@@ <name> <size>
  <base64, lines of at most 76 chars>
  @@END@@
or, for a file over the byte budget:
  @@SKIPPED@@ <name> <size>
"""
from __future__ import annotations

import base64
import os
import sys
import time
import traceback
from pathlib import Path
from typing import Callable, Mapping

DEFAULT_MAX_EMIT_BYTES = 8 * 1024 * 1024
FORMATS = ("md", "docx", "pdf")


def run_user_code(code: str, workspace: Path) -> int:
    os.chdir(workspace)
    Path("out").mkdir(exist_ok=True)
    try:
        exec(compile(code, "<agent>", "exec"), {"__name__": "__main__"})
    except SystemExit as e:
        return e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
    except BaseException:
        traceback.print_exc(file=sys.stdout)
        return 1
    return 0


def make_document(markdown: str, name: str, fmt: str, out_dir: Path) -> Path:
    if fmt not in FORMATS:
        raise ValueError(f"unsupported format {fmt!r}; use one of: {', '.join(FORMATS)}")
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"{name}.{fmt}"
    if fmt == "md":
        target.write_text(markdown, encoding="utf-8")
        return target
    import pypandoc  # from /pylibs; lazy so python mode works without it

    if fmt == "docx":
        pypandoc.convert_text(markdown, "docx", format="md", outputfile=str(target))
    else:
        import typst

        source = pypandoc.convert_text(markdown, "typst", format="md")
        target.write_bytes(typst.compile(source.encode("utf-8")))
    return target


def emit_files(out_dir: Path, since: float, max_bytes: int, write: Callable[[str], None]) -> None:
    if not out_dir.is_dir():
        return
    budget = max_bytes
    for path in sorted(p for p in out_dir.iterdir() if p.is_file()):
        if path.stat().st_mtime < since:
            continue
        data = path.read_bytes()
        if len(data) > budget:
            write(f"@@SKIPPED@@ {path.name} {len(data)}\n")
            continue
        budget -= len(data)
        encoded = base64.b64encode(data).decode("ascii")
        lines = [encoded[i:i + 76] for i in range(0, len(encoded), 76)] or [""]
        write(f"@@FILE@@ {path.name} {len(data)}\n" + "\n".join(lines) + "\n@@END@@\n")


def workspace_from_env(env: Mapping[str, str], root: Path) -> Path:
    """The tool mounts the whole workspace volume and names this chat's folder in WORKSPACE_SUBDIR."""
    sub = env.get("WORKSPACE_SUBDIR", "")
    target = (root / sub).resolve()
    if target != root.resolve() and root.resolve() not in target.parents:
        raise ValueError(f"WORKSPACE_SUBDIR escapes the workspace: {sub!r}")
    return root / sub if sub else root


def main(env: Mapping[str, str], workspace: Path) -> int:
    # Filesystem mtimes can be coarser than time.time(); step back a little so
    # files written in the same instant still count as new.
    started = time.time() - 1.0
    workspace.mkdir(parents=True, exist_ok=True)
    out_dir = workspace / "out"
    out_dir.mkdir(exist_ok=True)
    max_bytes = int(env.get("SANDBOX_MAX_EMIT_BYTES", DEFAULT_MAX_EMIT_BYTES))
    mode = env.get("MODE", "python")

    if mode == "python":
        code = run_user_code(env.get("CODE", ""), workspace)
    elif mode == "document":
        try:
            path = make_document(env.get("MARKDOWN", ""), env.get("DOC_NAME", "document"),
                                 env.get("DOC_FORMAT", "docx"), out_dir)
            print(f"created {path.name}")
            code = 0
        except Exception as e:  # report, don't crash: the tool shows this text to the model
            print(f"document error: {e}")
            code = 1
    else:
        print(f"unknown MODE {mode!r}")
        return 1

    sys.stdout.flush()
    sys.stderr.flush()
    emit_files(out_dir, started, max_bytes, sys.stdout.write)
    sys.stdout.flush()
    return code


if __name__ == "__main__":
    sys.exit(main(os.environ, workspace_from_env(os.environ, Path("/workspace"))))
