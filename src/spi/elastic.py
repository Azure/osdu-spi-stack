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

"""The Elasticsearch version this release deploys, checked against the running cluster."""

from __future__ import annotations

import json

from spi.shell import retry_transient_kubectl, run_process

# Must match software/components/elasticsearch/cluster.yaml, which the wheel does not carry.
ELASTICSEARCH_VERSION = "8.19.26"

# The rule software/components/operators/eck/upgrade-path.yaml enforces in the cluster.
_NINE_ONE = (9, 1)
_REQUIRED_BEFORE_NINE_ONE = (8, 19)


class ElasticsearchVersionError(RuntimeError):
    """The running Elasticsearch cannot move to the version this release deploys."""


def _parse(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("-")[0].split("."))


def check_version_change(running: str, declared: str, target: str, *, settled: bool) -> None:
    """Refuse a change Elasticsearch cannot make to its data.

    ``running`` is the oldest version on any pod, ``declared`` the version the
    resource already asks for. A pod carries its version before it starts, so only
    ``settled`` says that every node has opened its data at ``declared``.
    """

    if _parse(target) < _parse(declared):
        raise ElasticsearchVersionError(
            f"this release deploys Elasticsearch {target}, but the environment is on {declared} "
            "and Elasticsearch cannot be downgraded; deploy a release with Elasticsearch "
            f"{declared} or later, or rebuild the environment with 'spi down' and 'spi up'"
        )
    if _parse(target) >= _NINE_ONE and _parse(running) < _REQUIRED_BEFORE_NINE_ONE:
        raise ElasticsearchVersionError(
            f"Elasticsearch {running} cannot upgrade directly to {target}; first deploy a "
            "release with Elasticsearch 8.19 and wait for the upgrade to finish, or rebuild "
            "the environment with 'spi down' and 'spi up'"
        )
    if _parse(declared) < _NINE_ONE <= _parse(target) and not settled:
        raise ElasticsearchVersionError(
            f"Elasticsearch has not finished moving to {declared}; wait until 'spi status' "
            f"shows it Ready before deploying a release with {target}"
        )


def check_elasticsearch_upgrade() -> None:
    """Check the running cluster, if there is one; run before any cluster write."""

    result = retry_transient_kubectl(
        lambda: run_process(
            [
                "kubectl",
                "get",
                "elasticsearches.elasticsearch.k8s.elastic.co",
                "-n",
                "platform",
                "--ignore-not-found",
                "-o",
                "json",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        ),
        description="Reading the Elasticsearch version",
    )
    if result.returncode != 0:
        detail = (result.stderr or "").strip()
        # A new cluster has no ECK custom resource definitions yet.
        if "the server doesn't have a resource type" in detail:
            return
        raise ElasticsearchVersionError(
            f"could not read the running Elasticsearch version: {detail or 'kubectl failed'}"
        )
    for item in json.loads(result.stdout or "{}").get("items", []):
        declared = item["spec"]["version"]
        status = item.get("status") or {}
        check_version_change(
            status.get("version") or declared,
            declared,
            ELASTICSEARCH_VERSION,
            settled=status.get("phase") == "Ready"
            and status.get("observedGeneration") == item["metadata"]["generation"],
        )
