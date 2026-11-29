"""Version-dependent partner field names probed on the target Odoo."""

from __future__ import annotations

from typing import Any

import pytest

from fluvo import __main__
from fluvo.auditfile.match import partner_bank_number_field, partner_registry_field


class _Model:
    def __init__(self, fields: set[str]) -> None:
        self._fields = fields

    def fields_get(self, names: list[str], _attrs: list[str]) -> dict[str, Any]:
        return {n: {"type": "char"} for n in names if n in self._fields}


class _Connection:
    def __init__(self, partner: set[str], bank: set[str]) -> None:
        self._models = {
            "res.partner": _Model(partner),
            "res.partner.bank": _Model(bank),
        }

    def get_model(self, name: str) -> _Model:
        return self._models[name]


_ODOO_19 = _Connection({"company_registry"}, {"acc_number"})
_ODOO_20 = _Connection(set(), {"account_number"})


def test_registry_field_present_on_16_to_19() -> None:
    """Odoo 16-19 expose res.partner.company_registry."""
    assert partner_registry_field(_ODOO_19) == "company_registry"


def test_registry_field_absent_on_20() -> None:
    """Odoo 20 has no company_registry, so nothing is staged into it."""
    assert partner_registry_field(_ODOO_20) is None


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
        "partner_registry_field": None,
        "partner_bank_number_field": "account_number",
    }


def test_cli_probe_falls_back_when_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unreachable target must not block offline staging."""

    def _boom(config_file: str) -> Any:
        raise OSError("connection refused")

    monkeypatch.setattr("fluvo.lib.conf_lib.get_connection_from_config", _boom)
    assert __main__._auditfile_target_fields("conn.conf") == {}
