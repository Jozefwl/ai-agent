"""Offline checks of the Kubernetes manifests against the plan's Global Constraints.

`kubectl kustomize .` is still the real build check; this catches rule violations without a cluster.
"""
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
K8S = ROOT / "k8s"


def load_dir(d: Path):
    docs = []
    for f in sorted(d.glob("*.yaml")):
        if f.name == "kustomization.yaml":
            continue
        for doc in yaml.safe_load_all(f.read_text()):
            if doc:
                docs.append((f, doc))
    return docs


ALL = [x for d in ("llm", "ai-sandbox", "ai") for x in load_dir(K8S / d)]


def find(kind, name):
    for _, d in ALL:
        if d["kind"] == kind and d["metadata"]["name"] == name:
            return d
    raise AssertionError(f"{kind}/{name} not found")


def pod_spec(obj):
    return obj["spec"]["template"]["spec"]


def env_of(container):
    return {e["name"]: e.get("value", e.get("valueFrom")) for e in container.get("env", [])}


# ---------- structure ----------

def test_root_kustomization_lists_dirs_and_runner():
    k = yaml.safe_load((ROOT / "kustomization.yaml").read_text())
    assert k["resources"] == ["k8s/llm", "k8s/ai-sandbox", "k8s/ai"]
    gen = {g["name"]: g for g in k["configMapGenerator"]}
    assert gen["sandbox-helpers"]["namespace"] == "ai-sandbox"
    assert gen["sandbox-helpers"]["files"] == ["tools/sandbox_runner.py"]
    assert k["generatorOptions"]["disableNameSuffixHash"] is True


@pytest.mark.parametrize("sub", ["llm", "ai-sandbox", "ai"])
def test_each_dir_lists_every_file(sub):
    k = yaml.safe_load((K8S / sub / "kustomization.yaml").read_text())
    files = {f.name for f in (K8S / sub).glob("*.yaml")} - {"kustomization.yaml"}
    assert set(k["resources"]) == files
    # namespace transformer would move the cross-namespace RBAC objects; every file sets its own namespace
    assert "namespace" not in k


def test_every_namespaced_object_sets_namespace():
    for f, d in ALL:
        if d["kind"] != "Namespace":
            assert d["metadata"].get("namespace") in {"llm", "ai", "ai-sandbox"}, f"{f.name}: {d['kind']}"


def test_no_old_namespace_or_litellm():
    for f, d in ALL:
        assert d["metadata"].get("namespace") != "agent"
        assert "litellm" not in d["metadata"]["name"], f.name


# ---------- global constraints ----------

def test_images_pinned():
    for f, d in ALL:
        if d["kind"] not in ("Deployment", "Job"):
            continue
        for c in pod_spec(d)["containers"]:
            image = c["image"]
            tag = image.rsplit(":", 1)[-1] if ":" in image.split("/")[-1] else ""
            assert tag and tag != "latest", f"{f.name}: {image}"


def test_node_placement():
    placement = {}
    for _, d in ALL:
        if d["kind"] in ("Deployment", "Job"):
            placement[d["metadata"]["name"]] = pod_spec(d).get("nodeSelector")
    assert placement.pop("ollama") == {"power": "high"}
    # client-only Job; runs next to Ollama to reuse the already-pulled image
    assert placement.pop("ollama-model-setup") == {"power": "high"}
    assert placement, "expected more workloads"
    for name, sel in placement.items():
        assert sel == {"power": "medium"}, name


def test_services_cluster_ip_only_and_no_ingress():
    for f, d in ALL:
        assert d["kind"] not in ("Ingress", "IngressRoute"), f.name
        if d["kind"] == "Service":
            assert d["spec"].get("type", "ClusterIP") == "ClusterIP", f.name


def test_ollama_env_and_gpu():
    dep = find("Deployment", "ollama")
    c = pod_spec(dep)["containers"][0]
    env = env_of(c)
    assert env["OLLAMA_FLASH_ATTENTION"] == "1"
    assert env["OLLAMA_KV_CACHE_TYPE"] == "q8_0"
    assert env["OLLAMA_KEEP_ALIVE"] == "5m"
    assert env["OLLAMA_NUM_PARALLEL"] == "1"
    assert env["OLLAMA_MAX_LOADED_MODELS"] == "1"
    assert env["OLLAMA_HOST"] == "0.0.0.0:11434"
    assert c["resources"]["limits"]["nvidia.com/gpu"] == "1"
    assert c["resources"]["limits"]["memory"] == "8Gi"
    assert c["resources"]["requests"]["memory"] == "3Gi"


def test_modelfile_alias():
    mf = find("ConfigMap", "ollama-modelfile")["data"]["Modelfile"]
    assert "FROM hf.co/unsloth/Qwen3.5-4B-GGUF:Q4_K_M" in mf
    for line in ("num_ctx 16384", "temperature 0.7", "top_p 0.8", "top_k 20", "presence_penalty 1.5"):
        assert f"PARAMETER {line}" in mf


def test_ollama_pvc_kept_from_llm_api():
    pvc = find("PersistentVolumeClaim", "ollama-models")
    assert pvc["spec"]["resources"]["requests"]["storage"] == "20Gi"


# ---------- sandbox namespace ----------

def test_sandbox_namespace_restricted():
    ns = find("Namespace", "ai-sandbox")
    assert ns["metadata"]["labels"]["pod-security.kubernetes.io/enforce"] == "restricted"


def test_sandbox_network_policy():
    np = find("NetworkPolicy", "sandbox-internet-only")
    spec = np["spec"]
    assert spec["podSelector"] == {}
    assert sorted(spec["policyTypes"]) == ["Egress", "Ingress"]
    assert not spec.get("ingress")
    blocks = [r for rule in spec["egress"] for r in rule.get("to", []) if "ipBlock" in r]
    assert len(blocks) == 1
    assert blocks[0]["ipBlock"]["cidr"] == "0.0.0.0/0"
    assert set(blocks[0]["ipBlock"]["except"]) == {
        "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "100.64.0.0/10"}
    dns = [rule for rule in spec["egress"] if any("namespaceSelector" in t for t in rule.get("to", []))]
    assert len(dns) == 1
    assert {(p["protocol"], p["port"]) for p in dns[0]["ports"]} == {("UDP", 53), ("TCP", 53)}


def test_sandbox_pvcs():
    assert find("PersistentVolumeClaim", "sandbox-pylibs")["spec"]["resources"]["requests"]["storage"] == "3Gi"
    assert find("PersistentVolumeClaim", "sandbox-workspace")["spec"]["resources"]["requests"]["storage"] == "10Gi"


def test_pylibs_job_restricted_and_same_image_as_tool():
    import sys
    sys.path.insert(0, str(ROOT / "tools"))
    import sandbox_tool

    job = find("Job", "pylibs-install")
    pod = pod_spec(job)
    c = pod["containers"][0]
    assert c["image"] == sandbox_tool.Tools.Valves().image
    assert pod["securityContext"]["runAsNonRoot"] is True
    assert pod["securityContext"]["seccompProfile"]["type"] == "RuntimeDefault"
    assert c["securityContext"]["allowPrivilegeEscalation"] is False
    assert c["securityContext"]["capabilities"]["drop"] == ["ALL"]
    cmd = " ".join(c.get("command", []) + c.get("args", []))
    for pkg in ("pypandoc_binary", "typst", "python-docx", "requests", "beautifulsoup4", "pandas", "matplotlib"):
        assert pkg in cmd
    assert "--target /pylibs" in cmd


# ---------- Open WebUI ----------

def test_open_webui_env():
    dep = find("Deployment", "open-webui")
    pod = pod_spec(dep)
    assert pod["serviceAccountName"] == "open-webui"
    env = env_of(pod["containers"][0])
    expected = {
        "OLLAMA_BASE_URL": "http://ollama.llm.svc.cluster.local:11434",
        "ENABLE_OPENAI_API": "false",
        "ENABLE_PERSISTENT_CONFIG": "false",
        "DEFAULT_USER_ROLE": "pending",
        "ENABLE_WEB_SEARCH": "true",
        "WEB_SEARCH_ENGINE": "searxng",
        "SEARXNG_QUERY_URL": "http://searxng.llm.svc.cluster.local:8080/search?q=<query>",
        "WEB_SEARCH_RESULT_COUNT": "5",
        "WEB_FETCH_MAX_CONTENT_LENGTH": "8000",
        "BYPASS_WEB_SEARCH_EMBEDDING_AND_RETRIEVAL": "true",
        "ENABLE_CODE_INTERPRETER": "false",
        "ENABLE_TAGS_GENERATION": "false",
        "ENABLE_FOLLOW_UP_GENERATION": "false",
        "ENABLE_AUTOCOMPLETE_GENERATION": "false",
        "AIOHTTP_CLIENT_TIMEOUT": "1800",
    }
    for k, v in expected.items():
        assert env.get(k) == v, k
    assert env["ENABLE_SIGNUP"] in ("true", "false")
    assert env["WEBUI_SECRET_KEY"] == {"secretKeyRef": {"name": "open-webui-secret", "key": "WEBUI_SECRET_KEY"}}


def test_open_webui_rbac_is_narrow():
    role = find("Role", "sandbox-runner")
    assert role["metadata"]["namespace"] == "ai-sandbox"
    rules = {(tuple(r["apiGroups"]), tuple(r["resources"])): sorted(r["verbs"]) for r in role["rules"]}
    assert rules == {
        (("batch",), ("jobs",)): ["create", "delete", "get", "list"],
        (("",), ("pods",)): ["get", "list"],
        (("",), ("pods/log",)): ["get"],
    }
    rb = find("RoleBinding", "sandbox-runner")
    assert rb["metadata"]["namespace"] == "ai-sandbox"
    assert rb["subjects"] == [{"kind": "ServiceAccount", "name": "open-webui", "namespace": "ai"}]
    sa = find("ServiceAccount", "open-webui")
    assert sa["metadata"]["namespace"] == "ai"


def test_searxng_uses_secret_and_json():
    dep = find("Deployment", "searxng")
    env = env_of(pod_spec(dep)["containers"][0])
    assert env["SEARXNG_SECRET"]["secretKeyRef"]["name"] == "searxng-secret"
    settings = yaml.safe_load(find("ConfigMap", "searxng-settings")["data"]["settings.yml"])
    assert "json" in settings["search"]["formats"]


# ---------- hardening ----------

def test_llm_only_reachable_from_ai_namespace():
    np = find("NetworkPolicy", "only-from-ai")
    assert np["metadata"]["namespace"] == "llm"
    spec = np["spec"]
    assert spec["podSelector"] == {}
    assert spec["policyTypes"] == ["Ingress"]  # Ollama must still reach the internet to pull models
    assert spec["ingress"] == [{"from": [
        {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "ai"}}},
        # the model-setup Job in llm itself
        {"podSelector": {"matchLabels": {"app.kubernetes.io/name": "ollama-model-setup"}}},
    ]}]


def test_sandbox_quota():
    q = find("ResourceQuota", "sandbox-limits")
    assert q["metadata"]["namespace"] == "ai-sandbox"
    assert q["spec"]["hard"] == {
        "pods": "3",
        # 3 kept ok + 3 kept failed + running + pylibs-install + headroom
        "count/jobs.batch": "10",
        "requests.cpu": "1",
        "requests.memory": "1Gi",
        "limits.cpu": "4",
        "limits.memory": "2Gi",
        "persistentvolumeclaims": "2",
    }


def test_sandbox_workloads_fit_quota():
    # A quota on cpu/memory rejects any pod without requests and limits.
    import sys
    sys.path.insert(0, str(ROOT / "tools"))
    import sandbox_tool

    pods = [pod_spec(find("Job", "pylibs-install"))]
    pods.append(pod_spec(sandbox_tool.build_job_manifest("sbx-x-000000", "x", {}, sandbox_tool.Tools.Valves())))
    for pod in pods:
        for c in pod["containers"]:
            assert {"cpu", "memory"} <= set(c["resources"]["requests"])
            assert {"cpu", "memory"} <= set(c["resources"]["limits"])


# ---------- Open WebUI egress (page-driven fetches can't reach the LAN) ----------

PRIVATE = {"10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "100.64.0.0/10"}


def test_open_webui_egress_policy():
    np = find("NetworkPolicy", "open-webui-egress")
    assert np["metadata"]["namespace"] == "ai"
    spec = np["spec"]
    assert spec["podSelector"] == {}
    assert spec["policyTypes"] == ["Egress"]
    rules = spec["egress"]

    dns = [r for r in rules if any(t.get("namespaceSelector", {}).get("matchLabels", {}).get(
        "kubernetes.io/metadata.name") == "kube-system" for t in r.get("to", []))]
    assert len(dns) == 1
    assert {(p["protocol"], p["port"]) for p in dns[0]["ports"]} == {("UDP", 53), ("TCP", 53)}

    llm = [r for r in rules if any(t.get("namespaceSelector", {}).get("matchLabels", {}).get(
        "kubernetes.io/metadata.name") == "llm" for t in r.get("to", []))]
    assert len(llm) == 1
    assert {(p["protocol"], p["port"]) for p in llm[0]["ports"]} == {("TCP", 11434), ("TCP", 8080)}

    blocks = [t["ipBlock"] for r in rules for t in r.get("to", []) if "ipBlock" in t]
    assert blocks == [{"cidr": "0.0.0.0/0", "except": sorted(PRIVATE)}] or (
        len(blocks) == 1 and blocks[0]["cidr"] == "0.0.0.0/0" and set(blocks[0]["except"]) == PRIVATE)


def test_open_webui_local_fetch_disabled():
    env = env_of(pod_spec(find("Deployment", "open-webui"))["containers"][0])
    assert env["ENABLE_RAG_LOCAL_WEB_FETCH"] == "false"
    assert env["ENABLE_LOCAL_WEB_FETCH"] == "false"


def test_no_cluster_ip_addresses_in_repo_manifests():
    # The API-server rule is generated by scripts/allow-apiserver.* from the live cluster.
    import re
    for f in (K8S).rglob("*.yaml"):
        for ip in re.findall(r"\b\d{1,3}(?:\.\d{1,3}){3}/32\b", f.read_text()):
            raise AssertionError(f"{f.name} hard-codes {ip}")


def test_allow_apiserver_script(tmp_path):
    import os
    import subprocess

    stub = tmp_path / "kubectl"
    applied = tmp_path / "applied.yaml"
    stub.write_text(f"""#!/usr/bin/env bash
case "$*" in
  *"get endpoints kubernetes"*ip*) echo "192.0.2.10 192.0.2.11";;
  *"get endpoints kubernetes"*port*) echo "6443";;
  *"get service kubernetes"*clusterIP*) echo "10.43.0.1";;
  *"apply -f -"*) cat > {applied}; echo "networkpolicy/open-webui-apiserver configured";;
  *) exit 1;;
esac
""")
    stub.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"}
    out = subprocess.run(["bash", str(ROOT / "scripts" / "allow-apiserver.sh")],
                         env=env, capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    np = yaml.safe_load(applied.read_text())
    assert np["kind"] == "NetworkPolicy"
    assert np["metadata"] == {"name": "open-webui-apiserver", "namespace": "ai"}
    assert np["spec"]["podSelector"] == {"matchLabels": {"app.kubernetes.io/name": "open-webui"}}
    assert np["spec"]["policyTypes"] == ["Egress"]
    to = np["spec"]["egress"][0]["to"]
    assert {t["ipBlock"]["cidr"] for t in to} == {"192.0.2.10/32", "192.0.2.11/32"}
    assert np["spec"]["egress"][0]["ports"] == [{"protocol": "TCP", "port": 6443}]
    # some network plugins check policy before the Service address is translated
    assert np["spec"]["egress"][1] == {"to": [{"ipBlock": {"cidr": "10.43.0.1/32"}}],
                                       "ports": [{"protocol": "TCP", "port": 443}]}


# ---------- optional LAN access (scripts/expose.sh) ----------

def _run_expose(tmp_path, *args):
    import os
    import subprocess

    stub = tmp_path / "kubectl"
    applied = tmp_path / "applied.yaml"
    stub.write_text(f"""#!/usr/bin/env bash
case "$*" in
  *"get ingressclass traefik"*) exit 0;;
  *"apply -f -"*) cat > {applied}; echo "ingress.networking.k8s.io/open-webui configured";;
  *"get service traefik"*) echo "192.0.2.20";;
  *) exit 1;;
esac
""")
    stub.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"}
    out = subprocess.run(["bash", str(ROOT / "scripts" / "expose.sh"), *args],
                         env=env, capture_output=True, text=True)
    return out, applied


def test_expose_creates_https_only_ingress(tmp_path):
    out, applied = _run_expose(tmp_path, "ai.example.local")
    assert out.returncode == 0, out.stderr
    ing = yaml.safe_load(applied.read_text())
    assert ing["kind"] == "Ingress"
    assert ing["metadata"]["name"] == "open-webui"
    assert ing["metadata"]["namespace"] == "ai"
    ann = ing["metadata"]["annotations"]
    assert ann["traefik.ingress.kubernetes.io/router.entrypoints"] == "websecure"
    assert ann["traefik.ingress.kubernetes.io/router.tls"] == "true"
    assert ing["spec"]["ingressClassName"] == "traefik"
    rule = ing["spec"]["rules"][0]
    assert rule["host"] == "ai.example.local"
    backend = rule["http"]["paths"][0]["backend"]["service"]
    assert backend == {"name": "open-webui", "port": {"number": 8080}}
    assert "192.0.2.20" in out.stdout  # tells you which IP to point the name at


def test_expose_rejects_bad_hostname(tmp_path):
    for bad in ("", "ai example", "ai.example.local; rm -rf /", "-ai.local"):
        out, applied = _run_expose(tmp_path, bad)
        assert out.returncode != 0, bad
        assert not applied.exists()


def test_repo_itself_has_no_ingress():
    # LAN exposure is opt-in via the script; `kubectl apply -k .` alone never exposes anything.
    for f, d in ALL:
        assert d["kind"] != "Ingress", f.name


# ---------- model setup Job ----------

def test_model_setup_job():
    job = find("Job", "ollama-model-setup")
    assert job["metadata"]["namespace"] == "llm"
    pod = pod_spec(job)
    assert job["spec"]["template"]["metadata"]["labels"]["app.kubernetes.io/name"] == "ollama-model-setup"
    c = pod["containers"][0]
    # same image as the server: already on the node, and the CLI matches the server version
    assert c["image"] == pod_spec(find("Deployment", "ollama"))["containers"][0]["image"]
    assert env_of(c)["OLLAMA_HOST"] == "http://ollama.llm.svc.cluster.local:11434"
    assert "resources" in c and "nvidia.com/gpu" not in c["resources"].get("limits", {})
    script = " ".join(c.get("command", []) + c.get("args", []))
    # pulls whatever FROM the Modelfile names (single source of truth), then builds the alias
    assert "/modelfile/Modelfile" in script
    assert "ollama pull" in script
    assert "ollama create qwen-research -f /modelfile/Modelfile" in script
    mounts = {m["mountPath"]: m for m in c["volumeMounts"]}
    assert mounts["/modelfile"]["readOnly"] is True
    vols = {v["name"]: v for v in pod["volumes"]}
    assert vols[mounts["/modelfile"]["name"]]["configMap"]["name"] == "ollama-modelfile"
    assert pod["restartPolicy"] in ("Never", "OnFailure")


def test_model_setup_script_reads_from_line(tmp_path):
    """Run the Job's shell script with a fake `ollama` CLI."""
    import os
    import subprocess

    job = find("Job", "ollama-model-setup")
    c = pod_spec(job)["containers"][0]
    assert c["command"][:2] == ["sh", "-c"]
    script = c["args"][0] if c.get("args") else c["command"][2]
    modelfile = tmp_path / "Modelfile"
    modelfile.write_text(find("ConfigMap", "ollama-modelfile")["data"]["Modelfile"])
    script = script.replace("/modelfile/Modelfile", str(modelfile))
    calls = tmp_path / "calls"
    fake = tmp_path / "ollama"
    fake.write_text(f"#!/bin/sh\necho \"$*\" >> {calls}\n")
    fake.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"}
    out = subprocess.run(["sh", "-c", script], env=env, capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    lines = calls.read_text().splitlines()
    assert "pull hf.co/unsloth/Qwen3.5-4B-GGUF:Q4_K_M" in lines
    assert f"create qwen-research -f {modelfile}" in lines
    assert lines.index("pull hf.co/unsloth/Qwen3.5-4B-GGUF:Q4_K_M") < lines.index(f"create qwen-research -f {modelfile}")


def test_model_alias_does_not_look_like_an_open_webui_agent():
    # Open WebUI rejects model ids starting with "agent" ("Invalid agent model").
    import re
    job = find("Job", "ollama-model-setup")
    script = pod_spec(job)["containers"][0]["args"][0]
    alias = re.search(r"ollama create (\S+) -f", script).group(1)
    assert not alias.startswith("agent")
    smoke = (ROOT / "scripts" / "smoke-tool-call.sh").read_text()
    assert f"MODEL=${{1:-{alias}}}" in smoke
