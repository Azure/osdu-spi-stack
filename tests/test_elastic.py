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

"""A release must not send a running Elasticsearch to a version it cannot reach."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
import yaml

from spi import elastic
from spi.elastic import ElasticsearchVersionError, check_version_change
from spi.paths import REPO_ROOT

COMPONENTS = REPO_ROOT / "software" / "components"


@pytest.mark.parametrize(
    ("running", "declared", "target"),
    [
        ("8.18.2", "8.18.2", "8.19.26"),
        ("8.19.26", "8.19.26", "8.19.26"),
        ("8.18.2", "8.19.26", "8.19.26"),
        ("8.19.26", "8.19.26", "9.6.0"),
        ("9.6.0", "9.6.0", "9.10.0"),
    ],
)
def test_a_reachable_version_is_accepted(running, declared, target):
    check_version_change(running, declared, target, settled=True)


@pytest.mark.parametrize(
    ("running", "declared", "target", "refusal"),
    [
        ("8.18.2", "8.18.2", "9.6.0", "cannot upgrade directly to 9.6.0"),
        # The 8.19 rollout has started, but one node still runs 8.18.
        ("8.18.2", "8.19.26", "9.6.0", "cannot upgrade directly to 9.6.0"),
        ("9.6.0", "9.6.0", "8.19.26", "cannot be downgraded"),
        ("9.10.0", "9.10.0", "9.9.0", "cannot be downgraded"),
        # ECK compares against the declared version, not the one the nodes still run.
        ("8.19.26", "9.6.0", "8.19.26", "cannot be downgraded"),
    ],
)
def test_an_unreachable_version_is_refused(running, declared, target, refusal):
    with pytest.raises(ElasticsearchVersionError, match=refusal):
        check_version_change(running, declared, target, settled=True)


@pytest.mark.parametrize(
    ("declared", "target"),
    [("8.18.2", "8.19.26"), ("8.19.26", "8.19.26"), ("9.6.0", "9.7.0")],
)
def test_an_unfinished_roll_only_holds_back_the_move_to_9_1(declared, target):
    check_version_change(declared, declared, target, settled=False)


def _kubectl(monkeypatch, *, returncode=0, stdout="", stderr=""):
    monkeypatch.setattr(
        elastic,
        "run_process",
        lambda *_, **__: SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr),
    )


def test_the_running_cluster_is_compared_with_this_release(monkeypatch):
    monkeypatch.setattr(elastic, "ELASTICSEARCH_VERSION", "9.6.0")
    item = {
        "metadata": {"generation": 1},
        "spec": {"version": "8.19.26"},
        "status": {"version": "8.18.2"},
    }
    _kubectl(monkeypatch, stdout=json.dumps({"items": [item]}))

    with pytest.raises(ElasticsearchVersionError, match="8.18.2 cannot upgrade directly"):
        elastic.check_elasticsearch_upgrade()


# The last pod carries the 8.19 label while it is still Pending on 8.18 data.
@pytest.mark.parametrize(
    "status",
    [
        {"version": "8.19.26", "phase": "ApplyingChanges", "observedGeneration": 2},
        {"version": "8.19.26", "phase": "Ready", "observedGeneration": 1},
        {"version": "8.19.26"},
    ],
    ids=["rolling", "stale-status", "no-phase"],
)
def test_9_1_waits_for_the_8_19_roll_to_finish(monkeypatch, status):
    monkeypatch.setattr(elastic, "ELASTICSEARCH_VERSION", "9.6.0")
    item = {"metadata": {"generation": 2}, "spec": {"version": "8.19.26"}, "status": status}
    _kubectl(monkeypatch, stdout=json.dumps({"items": [item]}))

    with pytest.raises(ElasticsearchVersionError, match="has not finished moving to 8.19.26"):
        elastic.check_elasticsearch_upgrade()

    item["status"] = {"version": "8.19.26", "phase": "Ready", "observedGeneration": 2}
    _kubectl(monkeypatch, stdout=json.dumps({"items": [item]}))
    elastic.check_elasticsearch_upgrade()


def test_a_transient_api_error_is_retried(monkeypatch):
    replies = [
        SimpleNamespace(returncode=1, stdout="", stderr="context deadline exceeded"),
        SimpleNamespace(returncode=0, stdout='{"items": []}', stderr=""),
    ]
    monkeypatch.setattr(elastic, "run_process", lambda *_, **__: replies.pop(0))
    monkeypatch.setattr("spi.shell.time.sleep", lambda _: None)

    elastic.check_elasticsearch_upgrade()

    assert replies == []


@pytest.mark.parametrize(
    "kubectl",
    [
        {"returncode": 1, "stderr": 'error: the server doesn\'t have a resource type "x"'},
        {"stdout": ""},
        {"stdout": '{"items": []}'},
    ],
    ids=["no-eck", "empty", "no-cluster"],
)
def test_an_environment_without_elasticsearch_takes_any_version(monkeypatch, kubectl):
    _kubectl(monkeypatch, **kubectl)

    elastic.check_elasticsearch_upgrade()


def test_an_unreadable_cluster_is_not_read_as_new(monkeypatch):
    _kubectl(monkeypatch, returncode=1, stderr="forbidden")

    with pytest.raises(ElasticsearchVersionError, match="forbidden"):
        elastic.check_elasticsearch_upgrade()


@pytest.mark.parametrize("manifest", ["elasticsearch/cluster.yaml", "kibana/kibana.yaml"])
def test_the_manifests_deploy_the_version_the_check_uses(manifest):
    resource = yaml.safe_load((COMPONENTS / manifest).read_text(encoding="utf-8"))

    assert resource["spec"]["version"] == elastic.ELASTICSEARCH_VERSION
