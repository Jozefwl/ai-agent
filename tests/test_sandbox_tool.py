import base64
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import sandbox_tool as st  # noqa: E402


# ---------- pure helpers ----------

def test_sanitize_chat_id():
    assert st.sanitize_chat_id(None) == "temp"
    assert st.sanitize_chat_id("") == "temp"
    assert st.sanitize_chat_id("abc-123_X") == "abc-123_X"
    assert st.sanitize_chat_id("local:x/../y") == "local-x----y"
    assert len(st.sanitize_chat_id("a" * 100)) == 40


def test_sanitize_filename():
    assert st.sanitize_filename("../My Report!.docx") == "My-Report"
    assert st.sanitize_filename("") == "document"
    assert st.sanitize_filename("!!!") == "document"
    assert len(st.sanitize_filename("x" * 100)) == 60
    assert st.sanitize_filename("C:\\Users\\me\\notes.pdf") == "notes"


def test_job_name_is_dns_safe():
    name = st.make_job_name("ABC_def")
    assert re.fullmatch(r"sbx-[a-z0-9-]{1,40}-[0-9a-f]{6}", name), name
    assert name.startswith("sbx-abc-def-")
    assert len(st.make_job_name("Z" * 40)) <= 63


def _manifest():
    return st.build_job_manifest("sbx-ab-1a2b3c", "AB", {"MODE": "python", "CODE": "print(1)"}, st.Tools.Valves())


def test_manifest_job_limits():
    spec = _manifest()["spec"]
    assert spec["backoffLimit"] == 0
    assert spec["activeDeadlineSeconds"] == 300
    # finished Jobs are kept (newest 3 ok + 3 failed) and pruned by the tool, not by a TTL
    assert "ttlSecondsAfterFinished" not in spec


def test_manifest_pod_locked_down():
    pod = _manifest()["spec"]["template"]["spec"]
    assert pod["restartPolicy"] == "Never"
    assert pod["automountServiceAccountToken"] is False
    assert pod["enableServiceLinks"] is False
    assert pod["nodeSelector"] == {"power": "medium"}
    sc = pod["securityContext"]
    assert sc["runAsNonRoot"] is True
    assert sc["runAsUser"] == 1000
    assert sc["seccompProfile"]["type"] == "RuntimeDefault"


def test_manifest_container_locked_down():
    c = _manifest()["spec"]["template"]["spec"]["containers"][0]
    csc = c["securityContext"]
    assert csc["allowPrivilegeEscalation"] is False
    assert csc["capabilities"]["drop"] == ["ALL"]
    assert csc["readOnlyRootFilesystem"] is True
    assert c["resources"]["limits"] == {"cpu": "2", "memory": "1Gi"}
    assert c["command"] == ["python", "/helpers/sandbox_runner.py"]
    env = {e["name"]: e["value"] for e in c["env"]}
    assert env["PYTHONPATH"] == "/pylibs"
    assert env["HOME"] == "/tmp"
    assert env["MPLCONFIGDIR"] == "/tmp"
    assert env["MODE"] == "python"
    assert env["CODE"] == "print(1)"


def test_manifest_mounts():
    pod = _manifest()["spec"]["template"]["spec"]
    mounts = {m["mountPath"]: m for m in pod["containers"][0]["volumeMounts"]}
    # no subPath: kubelet would create the subPath dir as root, unwritable for uid 1000
    assert "subPath" not in mounts["/workspace"]
    env = {e["name"]: e["value"] for e in pod["containers"][0]["env"]}
    assert env["WORKSPACE_SUBDIR"] == "chats/AB"
    assert mounts["/pylibs"]["readOnly"] is True
    assert mounts["/helpers"]["readOnly"] is True
    vols = {v["name"]: v for v in pod["volumes"]}
    assert vols[mounts["/tmp"]["name"]]["emptyDir"] == {"sizeLimit": "512Mi"}
    assert vols[mounts["/workspace"]["name"]]["persistentVolumeClaim"]["claimName"] == "sandbox-workspace"
    assert vols[mounts["/pylibs"]["name"]]["persistentVolumeClaim"]["claimName"] == "sandbox-pylibs"
    assert vols[mounts["/helpers"]["name"]]["configMap"]["name"] == "sandbox-helpers"


def _block(name, data):
    enc = base64.b64encode(data).decode()
    lines = [enc[i:i + 76] for i in range(0, len(enc), 76)]
    return f"@@FILE@@ {name} {len(data)}\n" + "\n".join(lines) + "\n@@END@@\n"


def test_parse_no_files():
    text, files = st.parse_sandbox_log("hello\nworld\n")
    assert text == "hello\nworld"
    assert files == []


def test_parse_two_files():
    log = "result 42\n" + _block("a.txt", b"hi") + _block("b.bin", b"\x00\x01")
    text, files = st.parse_sandbox_log(log)
    assert text == "result 42"
    assert [(f.name, f.data) for f in files] == [("a.txt", b"hi"), ("b.bin", b"\x00\x01")]


def test_parse_base64_across_lines():
    data = bytes(range(256)) * 1  # 344 base64 chars -> 5 lines
    text, files = st.parse_sandbox_log(_block("x.bin", data))
    assert files[0].data == data
    assert text == ""


def test_parse_skipped_marker():
    text, files = st.parse_sandbox_log("ok\n@@SKIPPED@@ big.pdf 9999999\n")
    assert files == []
    assert "[file big.pdf not returned: 9999999 bytes is over the limit]" in text


def test_truncate_short_unchanged():
    assert st.truncate("abc", 3000) == "abc"


def test_truncate_long():
    text = "".join(str(i % 10) for i in range(10_000))
    out = st.truncate(text, 3000)
    assert len(out) <= 3040
    assert "chars cut" in out
    assert out.startswith(text[:1000])
    assert out.endswith(text[-2000:])


# ---------- job lifecycle with a fake Kubernetes ----------

class FakeK8s:
    def __init__(self, states, log=""):
        self.states = list(states)
        self.log = log
        self.created = []
        self.deleted = []

    async def create_job(self, ns, manifest):
        self.created.append((ns, manifest))

    async def job_state(self, ns, name):
        return self.states.pop(0) if len(self.states) > 1 else self.states[0]

    async def job_logs(self, ns, name):
        return self.log

    async def delete_job(self, ns, name):
        self.deleted.append((ns, name))

    async def list_jobs(self, ns):
        return list(getattr(self, "existing", []))


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    async def sleep(self, s):
        self.t += s


def make_tools(states, log=""):
    t = st.Tools()
    t._k8s = FakeK8s(states, log)
    clock = FakeClock()
    t._clock = clock
    t._sleep = clock.sleep
    t.uploads = []

    async def fake_upload(request, f):
        t.uploads.append(f.name)
        return f"id-{f.name}"

    t._upload = fake_upload
    return t


async def test_run_job_success_keeps_job():
    t = make_tools(["running", "succeeded"], log="hello\n")
    outcome = await t._run_job("chat1", {"MODE": "python", "CODE": "x"}, None)
    assert outcome == st.JobOutcome(0, "hello\n", False)
    assert len(t._k8s.created) == 1
    assert t._k8s.deleted == []
    assert t._k8s.created[0][0] == "ai-sandbox"


async def test_run_job_failed_exit_1():
    t = make_tools(["failed"], log="Traceback\n")
    outcome = await t._run_job("chat1", {"MODE": "python", "CODE": "x"}, None)
    assert outcome.exit_code == 1
    assert outcome.timed_out is False


async def test_run_job_timeout_deletes_stuck_job():
    t = make_tools(["running"], log="partial\n")
    outcome = await t._run_job("chat1", {"MODE": "python", "CODE": "x"}, None)
    assert outcome.timed_out is True
    assert outcome.exit_code is None
    assert len(t._k8s.deleted) == 1


async def test_run_job_deadline_state_is_timeout_and_kept():
    # Kubernetes already stopped it; it stays as one of the kept failed Jobs
    t = make_tools(["running", "deadline"], log="")
    outcome = await t._run_job("chat1", {"MODE": "python", "CODE": "x"}, None)
    assert outcome.timed_out is True
    assert t._k8s.deleted == []


async def test_run_python_rejects_huge_code():
    t = make_tools(["succeeded"])
    out = await t.run_python("x" * 100_001, __chat_id__="c")
    assert "too long" in out
    assert t._k8s.created == []


async def test_create_document_rejects_format():
    t = make_tools(["succeeded"])
    out = await t.create_document("r", "# hi", file_format="odt", __chat_id__="c")
    assert "docx, pdf or md" in out
    assert t._k8s.created == []


async def test_create_document_normalizes_name_and_format():
    t = make_tools(["succeeded"], log="created Heat-Pumps.pdf\n" + _block("Heat-Pumps.pdf", b"%PDF-1"))
    out = await t.create_document("../Heat Pumps!", "# hi", file_format=" .PDF", __chat_id__="c")
    env = {e["name"]: e["value"] for e in t._k8s.created[0][1]["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert env["MODE"] == "document"
    assert env["DOC_NAME"] == "Heat-Pumps"
    assert env["DOC_FORMAT"] == "pdf"
    assert "[Heat-Pumps.pdf](/api/v1/files/id-Heat-Pumps.pdf/content)" in out


async def test_run_cap_per_chat():
    t = make_tools(["succeeded"], log="ok\n")
    for _ in range(20):
        assert "limit of" not in await t.run_python("print(1)", __chat_id__="c")
    out = await t.run_python("print(1)", __chat_id__="c")
    assert "limit of 20 sandbox runs" in out
    assert len(t._k8s.created) == 20
    # another chat is unaffected
    assert "limit of" not in await t.run_python("print(1)", __chat_id__="other")


async def test_result_mentions_timeout():
    t = make_tools(["running"], log="partial output\n")
    out = await t.run_python("while True: pass", __chat_id__="c")
    assert "timed out after 300 s" in out
    assert "partial output" in out


async def test_result_lists_uploaded_files_and_output():
    log = "sum is 3\n" + _block("chart.png", b"\x89PNG")
    t = make_tools(["succeeded"], log=log)
    out = await t.run_python("...", __chat_id__="c")
    assert out.startswith("exit code: 0")
    assert "sum is 3" in out
    assert "--- files ---" in out
    assert "[chart.png](/api/v1/files/id-chart.png/content)" in out
    assert t.uploads == ["chart.png"]


async def test_result_without_files_has_no_files_section():
    t = make_tools(["succeeded"], log="just text\n")
    out = await t.run_python("print('just text')", __chat_id__="c")
    assert "--- files ---" not in out


async def test_upload_failure_is_reported_not_raised():
    t = make_tools(["succeeded"], log=_block("a.txt", b"hi"))

    async def broken_upload(request, f):
        raise RuntimeError("401 unauthorized")

    t._upload = broken_upload
    out = await t.run_python("...", __chat_id__="c")
    assert "a.txt" in out
    assert "not uploaded" in out


async def test_long_output_is_truncated_for_model():
    t = make_tools(["succeeded"], log="y" * 10_000 + "\n")
    out = await t.run_python("...", __chat_id__="c")
    assert "chars cut" in out
    assert len(out) < 3300


async def test_k8s_error_is_reported_and_job_deleted():
    t = make_tools(["succeeded"])

    async def boom(ns, name):
        raise RuntimeError("connection refused")

    t._k8s.job_state = boom
    out = await t.run_python("print(1)", __chat_id__="c")
    assert "sandbox error" in out.lower()
    assert "connection refused" in out
    assert len(t._k8s.deleted) == 1


# ---------- job history: keep the newest 3 succeeded + 3 failed ----------

def _job(name, state, minute):
    return {"name": name, "state": state, "created": f"2026-12-13T10:{minute:02d}:00Z"}


def test_jobs_to_prune_keeps_newest_three_of_each():
    jobs = [_job(f"ok{i}", "succeeded", i) for i in range(5)] + \
           [_job(f"bad{i}", "failed", 10 + i) for i in range(4)] + \
           [_job("slow", "deadline", 30)]
    pruned = st.jobs_to_prune(jobs, keep_succeeded=3, keep_failed=3)
    # deadline counts as failed: the newest failed are slow, bad3, bad2
    assert sorted(pruned) == ["bad0", "bad1", "ok0", "ok1"]


def test_jobs_to_prune_never_touches_running():
    jobs = [_job(f"run{i}", "running", i) for i in range(10)]
    assert st.jobs_to_prune(jobs, keep_succeeded=3, keep_failed=3) == []


def test_jobs_to_prune_under_limit():
    jobs = [_job("ok", "succeeded", 1), _job("bad", "failed", 2)]
    assert st.jobs_to_prune(jobs, keep_succeeded=3, keep_failed=3) == []


async def test_run_prunes_old_jobs_after_finishing():
    t = make_tools(["succeeded"], log="ok\n")
    t._k8s.existing = [_job(f"ok{i}", "succeeded", i) for i in range(4)]
    await t.run_python("print(1)", __chat_id__="c")
    assert [n for _, n in t._k8s.deleted] == ["ok0"]


async def test_prune_failure_does_not_break_the_result():
    t = make_tools(["succeeded"], log="fine\n")

    async def broken(ns):
        raise RuntimeError("forbidden")

    t._k8s.list_jobs = broken
    out = await t.run_python("print(1)", __chat_id__="c")
    assert out.startswith("exit code: 0")


def test_history_valves_default_to_three():
    v = st.Tools.Valves()
    assert v.keep_succeeded_jobs == 3
    assert v.keep_failed_jobs == 3
