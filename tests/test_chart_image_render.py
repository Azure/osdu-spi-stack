# Copyright 2026, Microsoft
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Contract test for digest-first image rendering in the shared service chart.

Guards the ``image.digest`` values contract consumed by every core and
reference service HelmRelease: a resolved digest renders `repository@digest`,
and an empty digest falls back to today's `repository:tag` behavior. Skipped
when Helm is not installed.
"""

import re
import shutil
from pathlib import Path

import pytest
import yaml
from _quantities import _millicores

from spi.shell import run_process

REPO_ROOT = Path(__file__).resolve().parent.parent
CHART_DIR = REPO_ROOT / "software" / "charts" / "osdu-spi-service"

pytestmark = pytest.mark.skipif(shutil.which("helm") is None, reason="Helm not installed")


def _rendered_deployment(
    extra_set: dict[str, str], extra_set_string: dict[str, str] | None = None
) -> dict:
    set_args = []
    for key, value in extra_set.items():
        set_args += ["--set", f"{key}={value}"]
    for key, value in (extra_set_string or {}).items():
        set_args += ["--set-string", f"{key}={value}"]

    result = run_process(
        ["helm", "template", "chart-image-test", str(CHART_DIR), *set_args],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr

    for doc in yaml.safe_load_all(result.stdout):
        if doc and doc.get("kind") == "Deployment":
            return doc
    raise AssertionError("no Deployment rendered")


def _rendered_image(extra_set: dict[str, str]) -> str:
    deployment = _rendered_deployment(extra_set)
    return deployment["spec"]["template"]["spec"]["containers"][0]["image"]


def test_renders_repository_at_digest_when_digest_set():
    image = _rendered_image(
        {
            "image.repository": "community.opengroup.org:5555/osdu/partition-master",
            "image.tag": "abc1234",
            "image.digest": "sha256:" + "a" * 64,
        }
    )
    assert image == f"community.opengroup.org:5555/osdu/partition-master@sha256:{'a' * 64}"


def test_falls_back_to_repository_colon_tag_when_digest_empty():
    image = _rendered_image(
        {
            "image.repository": "community.opengroup.org:5555/osdu/partition-master",
            "image.tag": "abc1234",
        }
    )
    assert image == "community.opengroup.org:5555/osdu/partition-master:abc1234"


def test_requests_the_cpu_admission_will_grant_every_container():
    deployment = _rendered_deployment({"redisTls": "true"})
    pod = deployment["spec"]["template"]["spec"]
    containers = pod["containers"] + pod["initContainers"]

    for container in containers:
        requested = container["resources"]["requests"]["cpu"]
        assert _millicores(requested) >= 100, container["name"]


def _reference_catalog_image() -> str:
    manifest = REPO_ROOT / "software" / "stacks" / "osdu" / "services-reference" / "unit.yaml"
    release = yaml.safe_load(manifest.read_text(encoding="utf-8"))
    return release["spec"]["values"]["initContainers"][0]["image"]


def test_truststore_is_built_from_the_pinned_mcr_jdk_image():
    """The reference catalog init containers pull the same image, so its layers are cached."""
    deployment = _rendered_deployment({"redisTls": "true"})
    pod = deployment["spec"]["template"]["spec"]
    (container,) = [c for c in pod["initContainers"] if c["name"] == "import-ca-certs"]

    assert re.fullmatch(
        r"mcr\.microsoft\.com/openjdk/jdk:25-azurelinux@sha256:[0-9a-f]{64}", container["image"]
    )
    assert container["image"] == _reference_catalog_image()
    # Headroom over 128Mi, where keytool from this image was OOM-killed under emulation.
    assert container["resources"]["requests"]["memory"] == "128Mi"
    assert container["resources"]["limits"]["memory"] == "256Mi"


def test_pod_security_context_grants_non_root_containers_shared_volume_access():
    deployment = _rendered_deployment({})
    pod = deployment["spec"]["template"]["spec"]

    assert pod["securityContext"] == {
        "runAsNonRoot": True,
        "fsGroup": 1000,
        "seccompProfile": {"type": "RuntimeDefault"},
    }


_ISTIO_PROXY = yaml.safe_load((CHART_DIR / "values.yaml").read_text())["istioProxyPin"]["image"]


# Flux substitutes the lock key into a quoted value, so the chart sees a string.
@pytest.mark.parametrize(
    ("value", "istio", "expected"),
    [
        ("true", "false", {"karpenter.sh/do-not-disrupt": "true"}),
        ("false", "false", {}),
        (None, "false", {}),
        ("false", "true", {"sidecar.istio.io/proxyImage": _ISTIO_PROXY}),
        (
            "true",
            "true",
            {"sidecar.istio.io/proxyImage": _ISTIO_PROXY, "karpenter.sh/do-not-disrupt": "true"},
        ),
    ],
)
def test_do_not_disrupt_annotation_renders_only_for_the_string_true(value, istio, expected):
    strings = {"karpenter.doNotDisrupt": value} if value is not None else {}
    deployment = _rendered_deployment({"istioProxyPin.enabled": istio}, strings)
    annotations = deployment["spec"]["template"]["metadata"].get("annotations") or {}
    assert annotations == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("sha256:" + "0" * 64, {"osdu.spi/partitions-hash": "sha256:" + "0" * 64}),
        ("", {}),
        (None, {}),
    ],
)
def test_partitions_hash_annotation_renders_only_when_set(value, expected):
    """A changed partition list changes the pod template, so the Deployment rolls."""
    strings = {"partitionsHash": value} if value is not None else {}
    deployment = _rendered_deployment({}, strings)
    annotations = deployment["spec"]["template"]["metadata"].get("annotations") or {}
    assert annotations == expected
