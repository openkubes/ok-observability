#!/usr/bin/env python3
"""Verify that the default kube-state-metrics manifests exclude Secrets."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

import yaml

from check_vendored_profile import LOCK, PROFILE, ROOT, helm_command

KSM = "kube-state-metrics"
WRAPPER = "ok-observability-prometheus"
SOURCE = ROOT / "implementations" / "prometheus"
EXPECTED_COLLECTORS = set("""
certificatesigningrequests configmaps cronjobs daemonsets deployments endpoints
horizontalpodautoscalers ingresses jobs leases limitranges mutatingwebhookconfigurations
namespaces networkpolicies nodes persistentvolumeclaims persistentvolumes poddisruptionbudgets
pods replicasets replicationcontrollers resourcequotas services statefulsets storageclasses
validatingwebhookconfigurations volumeattachments
""".split())


def one(matches: list, description: str):
    if len(matches) != 1:
        raise ValueError(f"expected one {description}, found {len(matches)}")
    return matches[0]


def strings(value, description: str) -> list[str]:
    if not isinstance(value, list) or not value or not all(isinstance(item, str) for item in value):
        raise ValueError(f"expected a non-empty string list for {description}")
    return value


def check_manifest(output: bytes) -> None:
    # Only string scalars are relevant here. BaseLoader also reads literal `=`
    # entries in upstream CRDs without applying PyYAML's legacy scalar tags.
    objects = [doc for doc in yaml.load_all(output, Loader=yaml.BaseLoader) if doc]
    ksm = [
        doc for doc in objects
        if doc.get("metadata", {}).get("labels", {}).get("app.kubernetes.io/name") == KSM
    ]
    role = one([doc for doc in ksm if doc.get("kind") == "ClusterRole"], f"{KSM} ClusterRole")
    deployment = one([doc for doc in ksm if doc.get("kind") == "Deployment"], f"{KSM} Deployment")

    rules = role["rules"]
    if not isinstance(rules, list) or not rules:
        raise ValueError("expected a non-empty ClusterRole rules list")
    for rule in rules:
        groups = strings(rule["apiGroups"], "ClusterRole apiGroups")
        resources = strings(rule["resources"], "ClusterRole resources")
        if "*" in groups or any("*" in resource for resource in resources):
            raise ValueError("ClusterRole contains a wildcard apiGroup or resource")
        if "" in groups and any(resource.split("/", 1)[0] == "secrets" for resource in resources):
            raise ValueError("ClusterRole grants access to core secrets")

    containers = deployment["spec"]["template"]["spec"]["containers"]
    container = one([item for item in containers if item.get("name") == KSM], f"{KSM} container")
    args = strings(container["args"], "Deployment container args")
    flag = one([arg for arg in args if arg == "--resources" or arg.startswith("--resources=")],
               "Deployment --resources flag")
    collectors = flag.partition("=")[2].split(",")
    actual = set(collectors)
    if actual != EXPECTED_COLLECTORS or len(collectors) != len(EXPECTED_COLLECTORS):
        raise ValueError(
            "Deployment --resources differs from the pinned collector list without secrets: "
            f"missing={sorted(EXPECTED_COLLECTORS - actual)}, extra={sorted(actual - EXPECTED_COLLECTORS)}, "
            f"duplicates={len(collectors) - len(actual)}"
        )


def stage_source(package: Path, scratch: Path) -> Path:
    # Helm flattens the dependency into the vendored archive. Stage only that
    # dependency alongside the source Chart.yaml and values.yaml, without a pull.
    prefix = f"{WRAPPER}/charts/kube-prometheus-stack/"
    with tarfile.open(package, "r:gz") as archive:
        members = [member for member in archive.getmembers() if member.name.startswith(prefix)]
        archive.extractall(scratch, members=members, filter="data")
    source = scratch / WRAPPER
    for name in ("Chart.yaml", "values.yaml"):
        shutil.copyfile(SOURCE / name, source / name)
    return source


def check_chart(helm: list[str], chart: Path, render: dict) -> None:
    command = [*helm, "template", render["release"], str(chart),
               "--namespace", render["namespace"], "--kube-version", render["kubernetesVersion"]]
    if render.get("includeCRDs") is True:
        command.append("--include-crds")
    result = subprocess.run(command, capture_output=True, timeout=120)
    if result.returncode:
        raise ValueError(f"Helm render failed: {result.stderr.decode(errors='replace').strip()}")
    check_manifest(result.stdout)


def main() -> None:
    subject = "Prometheus source"
    try:
        lock = json.loads(LOCK.read_text())
        package = PROFILE / one([item for item in lock["packages"] if item["name"] == WRAPPER],
                                "locked Prometheus package")["path"]
        render = lock["offlineRender"]
        helm = helm_command(render)
        with tempfile.TemporaryDirectory(prefix="verify-ksm-") as directory:
            source = stage_source(package, Path(directory))
            source_helm = helm
            if helm[1:2] == ["run"]:  # helm_command selected Docker or Podman
                source_helm = [*helm[:2], "-v", f"{directory}:{directory}:ro", *helm[2:]]
            check_chart(source_helm, source, render)
        print(f"KUBE-STATE-METRICS: PASS — {subject} does not collect or have RBAC for Secrets")

        subject = "standard profile"
        check_chart(helm, PROFILE, render)
        print(f"KUBE-STATE-METRICS: PASS — {subject} does not collect or have RBAC for Secrets")
    except (OSError, subprocess.SubprocessError, tarfile.TarError, yaml.YAMLError,
            AttributeError, KeyError, TypeError, ValueError) as exc:
        sys.exit(f"KUBE-STATE-METRICS: FAIL — {subject}: {exc}")


if __name__ == "__main__":
    main()
