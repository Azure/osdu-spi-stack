"""Register's subscriber secret is seeded per environment and handed to register as a Secret."""

import subprocess
from pathlib import Path
from unittest.mock import patch

import yaml

from spi import deploy, secrets
from spi.config import Config

SERVICES = Path(__file__).resolve().parent.parent / "software" / "stacks" / "osdu" / "services"
UPSTREAM_DEFAULT = "395f1b05e95171d7c0dde0b19fd6cf"


def _applied(seed):
    applied = {}
    with patch.object(
        secrets, "_kubectl_apply_secret", lambda ns, name, lit: applied.update({(ns, name): lit})
    ):
        secrets._create_osdu_secrets(seed)
    return applied


def test_a_new_seed_generates_a_subscriber_secret():
    with (
        patch.object(secrets, "_get_seed", return_value=None),
        patch.object(secrets, "_create_seed"),
    ):
        seed = secrets.get_or_create_seed()
    value = seed["register_subscriber_secret"]
    assert len(value) == 30
    bytes.fromhex(value)
    assert value != UPSTREAM_DEFAULT


def test_an_existing_seed_without_the_key_gains_one_and_keeps_the_rest():
    existing = {k: f"kept-{k}" for k in secrets.SEED_KEYS if k != "register_subscriber_secret"}
    with (
        patch.object(secrets, "_get_seed", return_value=existing),
        patch.object(secrets, "_create_seed") as create,
    ):
        seed = secrets.get_or_create_seed()
    assert seed["register_subscriber_secret"]
    assert all(seed[k] == v for k, v in existing.items())
    create.assert_called_once()


def test_register_reads_the_seeded_value():
    seed = {k: f"seed-{k}" for k in secrets.SEED_KEYS}
    applied = _applied(seed)
    assert applied[("osdu", "register-subscriber-secret")] == {
        "SUBSCRIBER_SECRET": "seed-register_subscriber_secret"
    }

    release = yaml.safe_load((SERVICES / "register.yaml").read_text())
    env = {e["name"]: e for e in release["spec"]["values"]["env"]}
    ref = env["SUBSCRIBER_SECRET"]["valueFrom"]["secretKeyRef"]
    assert ref == {"name": "register-subscriber-secret", "key": "SUBSCRIBER_SECRET"}


def test_the_acceptance_suite_can_read_the_seeded_value_from_key_vault():
    written = {}

    def fake_run(cmd, **_):
        written[cmd[cmd.index("--name") + 1]] = cmd[cmd.index("--value") + 1]
        return subprocess.CompletedProcess(cmd, 0, "", "")

    with patch.object(deploy, "run_process", fake_run):
        deploy._write_keyvault_bootstrap_secrets(
            config=Config(env="dev1", data_partitions=["opendes"]),
            keyvault_name="kv",
            storage_account_name="sa",
            elastic_password="e",
            redis_password="r",
            register_subscriber_secret="0a1b2c",
        )
    assert written["register-subscriber-secret"] == "0a1b2c"


def test_register_serves_the_test_state_listener():
    release = yaml.safe_load((SERVICES / "register.yaml").read_text())
    env = {e["name"]: e for e in release["spec"]["values"]["env"]}
    assert env["TEST_STATE_ENDPOINT_ACTIVE"]["value"] == "true"
