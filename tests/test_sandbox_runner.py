import base64
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import sandbox_runner  # noqa: E402


def run(env, workspace, capsys):
    code = sandbox_runner.main(env, workspace)
    return code, capsys.readouterr().out


@pytest.fixture(autouse=True)
def keep_cwd():
    cwd = os.getcwd()
    yield
    os.chdir(cwd)


def test_python_prints_output(tmp_path, capsys):
    code, out = run({"MODE": "python", "CODE": "print(2+2)"}, tmp_path, capsys)
    assert code == 0
    assert "4" in out


def test_python_error_exit_1(tmp_path, capsys):
    code, out = run({"MODE": "python", "CODE": "1/0"}, tmp_path, capsys)
    assert code == 1
    assert "ZeroDivisionError" in out


def test_cwd_is_workspace_and_out_exists(tmp_path, capsys):
    src = "import os;print(os.getcwd());print(os.path.isdir('out'))"
    code, out = run({"MODE": "python", "CODE": src}, tmp_path, capsys)
    assert code == 0
    assert str(tmp_path) in out
    assert "True" in out


def test_new_file_emitted(tmp_path, capsys):
    src = "open('out/a.txt','w').write('hi')"
    code, out = run({"MODE": "python", "CODE": src}, tmp_path, capsys)
    assert code == 0
    assert "@@FILE@@ a.txt 2\naGk=\n@@END@@" in out


def test_old_file_not_emitted(tmp_path, capsys):
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    old = out_dir / "old.txt"
    old.write_text("old")
    hour_ago = time.time() - 3600
    os.utime(old, (hour_ago, hour_ago))
    code, out = run({"MODE": "python", "CODE": "print('x')"}, tmp_path, capsys)
    assert code == 0
    assert "old.txt" not in out


def _doc_env(fmt):
    return {
        "MODE": "document",
        "MARKDOWN": "# Title\n\nBody text",
        "DOC_NAME": "report",
        "DOC_FORMAT": fmt,
    }


def test_document_md(tmp_path, capsys):
    code, out = run(_doc_env("md"), tmp_path, capsys)
    assert code == 0
    assert (tmp_path / "out" / "report.md").read_text() == "# Title\n\nBody text"
    assert "@@FILE@@ report.md" in out


def test_document_docx(tmp_path, capsys):
    code, out = run(_doc_env("docx"), tmp_path, capsys)
    assert code == 0
    assert (tmp_path / "out" / "report.docx").read_bytes()[:2] == b"PK"
    assert "@@FILE@@ report.docx" in out


def test_document_pdf(tmp_path, capsys):
    code, out = run(_doc_env("pdf"), tmp_path, capsys)
    assert code == 0, out
    assert (tmp_path / "out" / "report.pdf").read_bytes()[:4] == b"%PDF"
    assert "@@FILE@@ report.pdf" in out


def test_document_bad_format_exit_1(tmp_path, capsys):
    code, out = run(_doc_env("odt"), tmp_path, capsys)
    assert code == 1
    assert "unsupported format" in out


def test_oversize_file_is_skipped(tmp_path, capsys):
    env = {
        "MODE": "python",
        "CODE": "open('out/big.bin','wb').write(b'x'*20)",
        "SANDBOX_MAX_EMIT_BYTES": "10",
    }
    code, out = run(env, tmp_path, capsys)
    assert code == 0
    assert "@@SKIPPED@@ big.bin 20" in out
    assert "@@FILE@@" not in out


def test_long_base64_is_wrapped_at_76(tmp_path, capsys):
    src = "open('out/blob.bin','wb').write(bytes(range(256))*4)"
    code, out = run({"MODE": "python", "CODE": src}, tmp_path, capsys)
    assert code == 0
    block = out.split("@@FILE@@ blob.bin 1024\n", 1)[1].split("\n@@END@@", 1)[0]
    lines = block.split("\n")
    assert len(lines) > 1
    assert all(len(line) <= 76 for line in lines)
    assert base64.b64decode("".join(lines)) == bytes(range(256)) * 4


def test_workspace_from_env_uses_subdir(tmp_path):
    assert sandbox_runner.workspace_from_env({"WORKSPACE_SUBDIR": "chats/AB"}, tmp_path) == tmp_path / "chats" / "AB"


def test_workspace_from_env_default_is_root(tmp_path):
    assert sandbox_runner.workspace_from_env({}, tmp_path) == tmp_path


def test_workspace_from_env_rejects_escape(tmp_path):
    with pytest.raises(ValueError):
        sandbox_runner.workspace_from_env({"WORKSPACE_SUBDIR": "../etc"}, tmp_path)
