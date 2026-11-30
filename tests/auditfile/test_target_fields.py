"""Version-dependent partner field names probed on the target Odoo."""

from __future__ import annotations

from typing import Any

import pytest

from fluvo import __main__
from fluvo.auditfile.match import (
    existing_partner_identifiers,
    partner_bank_number_field,
    partner_registry_field,
)


class _Model:
    def __init__(
        self, fields: set[str], rows: list[dict[str, Any]] | None = None
    ) -> None:
        self._fields = fields
        self._rows = rows or []

    def search_read(self, _domain: list[Any], _fields: list[str]) -> list[Any]:
        return self._rows

    def fields_get(self, names: list[str], _attrs: list[str]) -> dict[str, Any]:
        return {n: {"type": "char"} for n in names if n in self._fields}


class _Connection:
    def __init__(
        self,
        partner: set[str],
        bank: set[str],
        partners: list[dict[str, Any]] | None = None,
        xmlids: list[dict[str, Any]] | None = None,
    ) -> None:
        self._models = {
            "res.partner": _Model(partner, partners),
            "res.partner.bank": _Model(bank),
            "ir.model.data": _Model(set(), xmlids),
        }

    def get_model(self, name: str) -> _Model:
        return self._models[name]


_ODOO_19 = _Connection({"company_registry"}, {"acc_number"})
_ODOO_20 = _Connection({"additional_identifiers"}, {"account_number"})
_NO_REGISTRY = _Connection(set(), {"acc_number"})


def test_registry_field_present_on_16_to_19() -> None:
    """Odoo 16-19 expose res.partner.company_registry."""
    assert partner_registry_field(_ODOO_19) == "company_registry"


def test_registry_field_is_identifiers_json_on_20() -> None:
    """Odoo 20 keeps the number in the additional_identifiers JSON."""
    assert partner_registry_field(_ODOO_20) == "additional_identifiers"


def test_registry_field_absent() -> None:
    """A target with neither field gets nothing staged."""
    assert partner_registry_field(_NO_REGISTRY) is None


def test_bank_number_field_per_version() -> None:
    """The bank number field is acc_number, or account_number on Odoo 20."""
    assert partner_bank_number_field(_ODOO_19) == "acc_number"
    assert partner_bank_number_field(_ODOO_20) == "account_number"


def test_cli_probe_without_connection_keeps_defaults() -> None:
    """No connection file: stage keeps the 16-19 names."""
    assert __main__._auditfile_target_fields(None) == {}


def test_cli_probe_reads_the_target(monkeypatch: pytest.MonkeyPatch) -> None:
    """With a connection the CLI passes the target's names to stage."""
    monkeypatch.setattr(
        "fluvo.lib.conf_lib.get_connection_from_config",
        lambda config_file: _ODOO_20,
    )
    assert __main__._auditfile_target_fields("conn.conf") == {
        "partner_registry_field": "additional_identifiers",
        "partner_bank_number_field": "account_number",
    }


def test_existing_identifiers_are_keyed_by_external_id() -> None:
    """Partners that carry identifiers come back under their external id."""
    connection = _Connection(
        {"additional_identifiers"},
        {"account_number"},
        partners=[{"id": 7, "additional_identifiers": {"NL_OIN": "1" * 20}}],
        xmlids=[{"name": "p1", "res_id": 7}, {"name": "p2", "res_id": 8}],
    )
    assert existing_partner_identifiers(connection, "xaf") == {
        "xaf.p1": {"NL_OIN": "1" * 20}
    }
    assert existing_partner_identifiers(_ODOO_20, "xaf") == {}


def test_cli_probe_reads_existing_identifiers(monkeypatch: pytest.MonkeyPatch) -> None:
    """On Odoo 20 a prefix makes the CLI fetch the identifiers to merge."""
    monkeypatch.setattr(
        "fluvo.lib.conf_lib.get_connection_from_config",
        lambda config_file: _ODOO_20,
    )
    fields = __main__._auditfile_target_fields("conn.conf", "xaf")
    assert fields["partner_identifiers"] == {}


def test_cli_probe_falls_back_when_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unreachable target must not block offline staging."""

    def _boom(config_file: str) -> Any:
        raise OSError("connection refused")

    monkeypatch.setattr("fluvo.lib.conf_lib.get_connection_from_config", _boom)
    assert __main__._auditfile_target_fields("conn.conf") == {}
