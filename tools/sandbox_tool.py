"""
title: Sandbox
description: Run Python and build documents in a throwaway Kubernetes Job (namespace ai-sandbox). Files come back as chat attachments.
author: Jozef Waldhauser
version: 0.1.0
"""
# Paste this whole file into Open WebUI: Workspace > Tools > New.
# Needs: ServiceAccount ai/open-webui with Role sandbox-runner in ai-sandbox (k8s/ai/open-webui-rbac.yaml).
import asyncio
import base64
import re
import secrets
import ssl
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

import aiohttp
from pydantic import BaseModel, Field

MAX_INPUT_CHARS = 100_000  # Linux refuses a single env var over 128 KiB
DOC_FORMATS = ("docx", "pdf", "md")


# ---------------------------------------------------------------- helpers

def sanitize_chat_id(chat_id: Optional[str]) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "-", chat_id or "")[:40]
    return cleaned or "temp"


def sanitize_filename(name: str) -> str:
    base = re.split(r"[\\/]", name or "")[-1]
    if "." in base:
        base = base.rsplit(".", 1)[0]
    base = re.sub(r"[^A-Za-z0-9_-]", "-", base)
    base = re.sub(r"-{2,}", "-", base).strip("-")[:60].strip("-")
    return base or "document"


def make_job_name(chat_id: str) -> str:
    part = re.sub(r"[^a-z0-9-]", "-", chat_id.lower())
    part = re.sub(r"-{2,}", "-", part).strip("-")[:40].strip("-") or "temp"
    return f"sbx-{part}-{secrets.token_hex(3)}"


def truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    head = limit // 3
    tail = limit - head
    cut = len(text) - head - tail
    return f"{text[:head]}\n…[{cut} chars cut]…\n{text[-tail:]}"


@dataclass
class SandboxFile:
    name: str
    data: bytes


@dataclass
class JobOutcome:
    exit_code: Optional[int]
    log: str
    timed_out: bool


def parse_sandbox_log(log: str) -> tuple[str, list[SandboxFile]]:
    text_lines: list[str] = []
    files: list[SandboxFile] = []
    current: Optional[str] = None
    chunks: list[str] = []
    for line in log.splitlines():
        if current is not None:
            if line == "@@END@@":
                files.append(SandboxFile(current, base64.b64decode("".join(chunks))))
                current, chunks = None, []
            else:
                chunks.append(line.strip())
            continue
        if line.startswith("@@FILE@@ "):
            current = line.split(" ")[1]
            chunks = []
        elif line.startswith("@@SKIPPED@@ "):
            _, name, size = line.split(" ", 2)
            text_lines.append(f"[file {name} not returned: {size} bytes is over the limit]")
        else:
            text_lines.append(line)
    return "\n".join(text_lines).strip(), files


def jobs_to_prune(jobs: list, keep_succeeded: int, keep_failed: int) -> list:
    """Names of finished sandbox Jobs beyond the newest `keep_*` of each kind.
    A deadline-exceeded Job counts as failed; running Jobs are never pruned."""
    def newest_first(state_set):
        picked = [j for j in jobs if j["state"] in state_set]
        return sorted(picked, key=lambda j: j["created"], reverse=True)

    return [j["name"] for j in newest_first({"succeeded"})[keep_succeeded:]] + \
           [j["name"] for j in newest_first({"failed", "deadline"})[keep_failed:]]


def job_state(job: dict) -> str:
    for cond in (job.get("status") or {}).get("conditions") or []:
        if cond.get("status") != "True":
            continue
        if cond.get("type") == "Complete":
            return "succeeded"
        if cond.get("type") == "Failed":
            return "deadline" if cond.get("reason") == "DeadlineExceeded" else "failed"
    return "running"


def build_job_manifest(job_name: str, chat_id: str, env: dict[str, str], v: "Tools.Valves") -> dict:
    base_env = {"PYTHONPATH": "/pylibs", "HOME": "/tmp", "MPLCONFIGDIR": "/tmp", "PYTHONUNBUFFERED": "1",
                "WORKSPACE_SUBDIR": f"chats/{chat_id}"}
    all_env = {**base_env, **env}
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {
            "name": job_name,
            "namespace": v.namespace,
            "labels": {"app.kubernetes.io/name": "sandbox", "app.kubernetes.io/part-of": "ai-agent"},
        },
        "spec": {
            "backoffLimit": 0,
            "activeDeadlineSeconds": v.deadline_seconds,
            "template": {
                "metadata": {"labels": {"app.kubernetes.io/name": "sandbox"}},
                "spec": {
                    "restartPolicy": "Never",
                    "automountServiceAccountToken": False,
                    "enableServiceLinks": False,
                    "nodeSelector": {"power": "medium"},
                    "securityContext": {
                        "runAsNonRoot": True,
                        "runAsUser": 1000,
                        "runAsGroup": 1000,
                        "fsGroup": 1000,
                        "seccompProfile": {"type": "RuntimeDefault"},
                    },
                    "containers": [{
                        "name": "sandbox",
                        "image": v.image,
                        "command": ["python", "/helpers/sandbox_runner.py"],
                        "env": [{"name": k, "value": val} for k, val in all_env.items()],
                        "resources": {
                            "requests": {"cpu": "250m", "memory": "256Mi"},
                            "limits": {"cpu": "2", "memory": "1Gi"},
                        },
                        "securityContext": {
                            "allowPrivilegeEscalation": False,
                            "capabilities": {"drop": ["ALL"]},
                            "readOnlyRootFilesystem": True,
                        },
                        "volumeMounts": [
                            {"name": "workspace", "mountPath": "/workspace"},
                            {"name": "pylibs", "mountPath": "/pylibs", "readOnly": True},
                            {"name": "helpers", "mountPath": "/helpers", "readOnly": True},
                            {"name": "tmp", "mountPath": "/tmp"},
                        ],
                    }],
                    "volumes": [
                        {"name": "workspace", "persistentVolumeClaim": {"claimName": "sandbox-workspace"}},
                        {"name": "pylibs", "persistentVolumeClaim": {"claimName": "sandbox-pylibs", "readOnly": True}},
                        {"name": "helpers", "configMap": {"name": "sandbox-helpers"}},
                        {"name": "tmp", "emptyDir": {"sizeLimit": "512Mi"}},
                    ],
                },
            },
        },
    }


# ---------------------------------------------------------------- Kubernetes API

class K8sClient:
    """Minimal in-cluster client: the pod's ServiceAccount token, no extra packages."""

    SA_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")

    def __init__(self, base_url: str = "https://kubernetes.default.svc"):
        self.base_url = base_url

    async def _request(self, method: str, path: str, *, json: Any = None, params: Any = None,
                       as_text: bool = False, ok_404: bool = False) -> Any:
        token = (self.SA_DIR / "token").read_text().strip()  # re-read: projected tokens rotate
        ssl_ctx = ssl.create_default_context(cafile=str(self.SA_DIR / "ca.crt"))
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
            async with session.request(method, self.base_url + path, json=json, params=params, ssl=ssl_ctx,
                                       headers={"Authorization": f"Bearer {token}"}) as resp:
                if resp.status == 404 and ok_404:
                    return None
                if resp.status >= 400:
                    body = (await resp.text())[:300]
                    raise RuntimeError(f"Kubernetes {method} {path} -> {resp.status}: {body}")
                return await (resp.text() if as_text else resp.json())

    async def create_job(self, ns: str, manifest: dict) -> None:
        await self._request("POST", f"/apis/batch/v1/namespaces/{ns}/jobs", json=manifest)

    async def job_state(self, ns: str, name: str) -> str:
        return job_state(await self._request("GET", f"/apis/batch/v1/namespaces/{ns}/jobs/{name}"))

    async def list_jobs(self, ns: str) -> list:
        data = await self._request("GET", f"/apis/batch/v1/namespaces/{ns}/jobs",
                                   params={"labelSelector": "app.kubernetes.io/name=sandbox"})
        return [{"name": j["metadata"]["name"], "state": job_state(j),
                 "created": j["metadata"].get("creationTimestamp", "")}
                for j in (data or {}).get("items") or []]

    async def job_logs(self, ns: str, name: str) -> str:
        pods = await self._request("GET", f"/api/v1/namespaces/{ns}/pods", params={"labelSelector": f"job-name={name}"})
        items = (pods or {}).get("items") or []
        if not items:
            return ""
        pod = items[0]["metadata"]["name"]
        try:
            return await self._request("GET", f"/api/v1/namespaces/{ns}/pods/{pod}/log", as_text=True) or ""
        except RuntimeError:
            return ""  # container never started (image pull, deadline before start)

    async def delete_job(self, ns: str, name: str) -> None:
        await self._request("DELETE", f"/apis/batch/v1/namespaces/{ns}/jobs/{name}",
                            json={"propagationPolicy": "Background"}, ok_404=True)


# ---------------------------------------------------------------- the tool

Emitter = Optional[Callable[[dict], Awaitable[None]]]


class Tools:
    class Valves(BaseModel):
        namespace: str = Field("ai-sandbox", description="Namespace where sandbox Jobs run")
        image: str = Field("docker.io/library/python:3.12.16-slim-bookworm", description="Sandbox image")
        deadline_seconds: int = Field(300, description="Hard time limit per sandbox run")
        max_output_chars: int = Field(3000, description="Max output text returned to the model")
        max_runs_per_chat: int = Field(20, description="Sandbox runs allowed per chat")
        owui_base_url: str = Field("http://localhost:8080", description="Open WebUI URL as seen from its own pod")
        keep_succeeded_jobs: int = Field(3, description="Finished sandbox Jobs kept for inspection (succeeded)")
        keep_failed_jobs: int = Field(3, description="Finished sandbox Jobs kept for inspection (failed or timed out)")

    def __init__(self):
        self.valves = self.Valves()
        self._k8s: Any = None
        self._sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
        self._clock: Callable[[], float] = time.monotonic
        self._runs: dict[str, int] = {}
        self._message_files: dict[str, list[dict]] = {}
        self._upload: Callable[[Any, SandboxFile], Awaitable[str]] = self._upload_to_owui

    # ---- model-visible tools -------------------------------------------

    async def run_python(self, code: str, __chat_id__: Optional[str] = None, __message_id__: Optional[str] = None,
                         __request__: Any = None, __event_emitter__: Emitter = None) -> str:
        """
        Run Python 3 code in a sandbox with internet access. Use for calculations, parsing data or making charts. print() what you need back. Files saved to the out/ folder are sent to the user.
        :param code: complete Python script
        """
        if len(code) > MAX_INPUT_CHARS:
            return f"Error: code too long ({len(code)} chars, max {MAX_INPUT_CHARS}). Split the work into smaller steps."
        return await self._sandbox(__chat_id__, {"MODE": "python", "CODE": code},
                                   __message_id__, __request__, __event_emitter__)

    async def create_document(self, filename: str, markdown: str, file_format: str = "docx",
                              __chat_id__: Optional[str] = None, __message_id__: Optional[str] = None,
                              __request__: Any = None, __event_emitter__: Emitter = None) -> str:
        """
        Create a document for the user to download from Markdown text. Call once with the complete content.
        :param filename: short name without extension
        :param markdown: full document in Markdown
        :param file_format: docx, pdf or md
        """
        fmt = (file_format or "").lower().strip(". ")
        if fmt not in DOC_FORMATS:
            return f"Error: file_format {file_format!r} is not supported; use docx, pdf or md."
        if len(markdown) > MAX_INPUT_CHARS:
            return f"Error: document too long ({len(markdown)} chars, max {MAX_INPUT_CHARS})."
        env = {"MODE": "document", "MARKDOWN": markdown, "DOC_NAME": sanitize_filename(filename), "DOC_FORMAT": fmt}
        return await self._sandbox(__chat_id__, env, __message_id__, __request__, __event_emitter__)

    # ---- internals -------------------------------------------------------

    async def _sandbox(self, raw_chat_id: Optional[str], env: dict, message_id: Optional[str],
                       request: Any, emitter: Emitter) -> str:
        chat = sanitize_chat_id(raw_chat_id)
        limit = self.valves.max_runs_per_chat
        if self._runs.get(chat, 0) >= limit:
            return f"Error: limit of {limit} sandbox runs reached for this chat. Finish with what you have."
        self._runs[chat] = self._runs.get(chat, 0) + 1
        try:
            outcome = await self._run_job(chat, env, emitter)
        except Exception as e:
            await self._status(emitter, "Sandbox failed", done=True)
            return f"Sandbox error: {e}"
        await self._prune_history()
        text, files = parse_sandbox_log(outcome.log)
        file_lines = await self._deliver(files, request, message_id, emitter)
        return self._format(outcome, text, file_lines)

    async def _run_job(self, chat_id: str, env: dict, emitter: Emitter) -> JobOutcome:
        if self._k8s is None:
            self._k8s = K8sClient()
        v = self.valves
        name = make_job_name(chat_id)
        await self._status(emitter, "Starting sandbox…")
        # Finished Jobs stay for `kubectl logs` (pruned to the newest few in _prune_history).
        # A Job is deleted here only when it is stuck or something went wrong mid-run.
        keep = False
        try:
            await self._k8s.create_job(v.namespace, build_job_manifest(name, chat_id, env, v))
            give_up_at = self._clock() + v.deadline_seconds + 30
            state = "running"
            while True:
                state = await self._k8s.job_state(v.namespace, name)
                if state != "running" or self._clock() >= give_up_at:
                    break
                await self._sleep(2)
            log = await self._k8s.job_logs(v.namespace, name)
            keep = state != "running"
        finally:
            if not keep:
                try:
                    await self._k8s.delete_job(v.namespace, name)
                except Exception:
                    pass
        await self._status(emitter, "Sandbox finished", done=True)
        if state == "succeeded":
            return JobOutcome(0, log, False)
        if state == "failed":
            return JobOutcome(1, log, False)
        return JobOutcome(None, log, True)

    async def _prune_history(self) -> None:
        v = self.valves
        try:
            jobs = await self._k8s.list_jobs(v.namespace)
            for name in jobs_to_prune(jobs, v.keep_succeeded_jobs, v.keep_failed_jobs):
                await self._k8s.delete_job(v.namespace, name)
        except Exception:
            pass  # history cleanup must never break a tool call

    async def _deliver(self, files: list[SandboxFile], request: Any, message_id: Optional[str],
                       emitter: Emitter) -> list[str]:
        lines: list[str] = []
        # The "files" event replaces the message's file list, so keep every file
        # attached to this message so far and send the whole list each time.
        attached = self._message_files.setdefault(message_id or "", [])
        uploaded_now = False
        for f in files:
            try:
                file_id = await self._upload(request, f)
            except Exception as e:
                lines.append(f"{f.name} ({len(f.data) // 1024 + 1} KB) not uploaded: {e}")
                continue
            url = f"/api/v1/files/{file_id}/content"
            lines.append(f"[{f.name}]({url}) ({len(f.data) // 1024 + 1} KB)")
            attached.append({"type": "file", "id": file_id, "name": f.name, "url": url, "size": len(f.data)})
            uploaded_now = True
        if emitter and uploaded_now:
            await emitter({"type": "files", "data": {"files": list(attached)}})
        return lines

    def _format(self, outcome: JobOutcome, text: str, file_lines: list[str]) -> str:
        if outcome.timed_out:
            head = f"Sandbox timed out after {self.valves.deadline_seconds} s and was stopped."
        else:
            head = f"exit code: {outcome.exit_code}"
        parts = [head, "--- output ---", truncate(text or "(no output)", self.valves.max_output_chars)]
        if file_lines:
            parts += ["--- files ---", *file_lines]
        return "\n".join(parts)

    async def _upload_to_owui(self, request: Any, f: SandboxFile) -> str:
        headers = {}
        auth = request.headers.get("authorization") if request is not None else None
        if auth:
            headers["Authorization"] = auth
        elif request is not None and request.cookies.get("token"):
            headers["Cookie"] = f"token={request.cookies['token']}"
        else:
            raise RuntimeError("no user credentials on the request")
        form = aiohttp.FormData()
        form.add_field("file", f.data, filename=f.name, content_type="application/octet-stream")
        url = f"{self.valves.owui_base_url}/api/v1/files/"
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as session:
            async with session.post(url, data=form, headers=headers, params={"process": "false"}) as resp:
                if resp.status >= 400:
                    raise RuntimeError(f"upload -> {resp.status}: {(await resp.text())[:200]}")
                return (await resp.json())["id"]

    @staticmethod
    async def _status(emitter: Emitter, description: str, done: bool = False) -> None:
        if emitter:
            await emitter({"type": "status", "data": {"description": description, "done": done}})
