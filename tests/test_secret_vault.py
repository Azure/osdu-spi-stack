"""The secret service's vault: named apart from the configuration vault, granted, recoverable, purgeable."""

import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from spi.azure_infra import _build_bicep_params, _clear_soft_deleted_keyvaults
from spi.config import Config

INFRA = Path(__file__).resolve().parent.parent / "infra"


def test_the_secret_vault_is_named_apart_from_the_configuration_vault():
    config = Config.from_env("dev1", name_suffix="a1b2c")
    assert config.keyvault_name == "osdudev1a1b2c"
    assert config.secret_vault_name == "osdusvdev1a1b2c"


def test_the_longest_environment_keeps_the_whole_secret_vault_name():
    # The partition storage name already caps env at eight characters.
    config = Config.from_env("abcdefgh", name_suffix="a1b2c")
    assert config.secret_vault_name == "osdusvabcdefgha1b2c"


def test_a_long_environment_keeps_the_suffix_that_makes_the_secret_vault_unique():
    names = {
        Config.from_env("abcdefghijklmn", name_suffix=s, data_partitions=["a"]).secret_vault_name
        for s in ("a1b2c", "a1b2d")
    }
    assert names == {"osdusvabcdefghijklma1b2c", "osdusvabcdefghijklma1b2d"}


def test_bicep_receives_the_secret_vault_name():
    config = Config.from_env("dev1", name_suffix="a1b2c")
    params = _build_bicep_params(config, "https://issuer", "oid", "User")
    assert params["secretVaultName"] == "osdusvdev1a1b2c"


def test_no_vault_enables_purge_protection():
    module = (INFRA / "modules" / "keyvault.bicep").read_text()
    assert not re.search(r"^\s*enablePurgeProtection\s*:", module, re.MULTILINE)


def test_the_workload_identity_is_secrets_officer_on_the_secret_vault_only():
    rbac = (INFRA / "modules" / "rbac.bicep").read_text()
    match = re.search(r"resource secretVaultSecretsOfficerAssignment .*?\n}\n", rbac, re.DOTALL)
    assert match is not None
    grant = match.group(0)
    assert "scope: secretVault\n" in grant
    assert "roleIds.keyVaultSecretsOfficer" in grant
    assert "principalId: principalId\n" in grant


def test_the_secret_service_finds_its_vault_in_the_configuration_vault():
    main = (INFRA / "main.bicep").read_text()
    match = re.search(
        r"resource \w+ 'Microsoft.KeyVault/vaults/secrets@[^']+' = \{\n  name: 'secret-service-keyvault-uri'.*?\n}\n",
        main,
        re.DOTALL,
    )
    assert match is not None
    secret = match.group(0)
    assert "parent: keyVault\n" in secret
    assert "secretVaultModule.outputs.uri" in secret


def test_a_reset_recovers_the_configuration_vault_and_purges_the_secret_vault():
    config = Config.from_env("dev1", name_suffix="a1b2c")
    deleted = {config.keyvault_name, config.secret_vault_name}
    calls = []

    def fake_run(cmd, **_):
        calls.append(cmd)
        if cmd[:3] == ["az", "keyvault", "list-deleted"]:
            hits = [{"name": n} for n in deleted if f"'{n}'" in cmd[4]]
            return SimpleNamespace(stdout=json.dumps(hits))
        return SimpleNamespace(stdout="[]")

    with patch("spi.azure_infra.run_command", side_effect=fake_run):
        _clear_soft_deleted_keyvaults(config)

    def acted(verb):
        return [c[c.index("--name") + 1] for c in calls if c[:3] == ["az", "keyvault", verb]]

    assert acted("recover") == [config.keyvault_name]
    assert acted("purge") == [config.secret_vault_name]
