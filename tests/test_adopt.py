"""Tests for adopt-by-natural-key (ADR 0004, first increment)."""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Any

import pytest

from fluvo.lib import adopt
from fluvo.lib.adopt import (
    ADOPT,
    ALREADY,
    AMBIGUOUS,
    CONFLICT,
    CREATE,
    EMPTY_KEY,
    INVALID,
)
from fluvo.lib.core import InputError


def _id_rows(*pairs: tuple[str, str]) -> list[dict[str, Any]]:
    """Build --by-id file rows, each an (external id, '.id') pair."""
    return [{"id": ext_id, ".id": dot_id} for ext_id, dot_id in pairs]


def _rows(*triples: tuple[str, str]) -> list[dict[str, Any]]:
    """Build file rows with an id and a single ``vat`` key column."""
    return [{"id": ext_id, "name": "x", "vat": vat} for ext_id, vat in triples]


def _index(**mapping: list[int]) -> dict[tuple[str, ...], list[adopt.TargetRecord]]:
    """Build a target index from vat -> list of database ids."""
    return {
        (vat,): [adopt.TargetRecord(db_id) for db_id in ids]
        for vat, ids in mapping.items()
    }


def test_write_fail_file_removes_a_stale_file_on_a_clean_run(tmp_path: Path) -> None:
    """A clean run clears a fail file an earlier run left behind.

    A flow step counts the rows of whatever ``<stem>_adopt_fail.csv`` it finds;
    adopt writes that file only when a row fails, so without clearing a stale one
    a fixed-and-rerun domain would read ``partial`` forever.
    """
    fail = tmp_path / "bind_adopt_fail.csv"
    fail.write_text("id,.id,_ADOPT_REASON\nmig.p1,7,ambiguous\n")
    clean_plan = adopt.AdoptionPlan(
        decisions=[adopt.RowDecision(0, "mig.p1", ("1",), ADOPT, db_id=7)]
    )

    written = adopt.write_fail_file(str(fail), clean_plan, [{"id": "mig.p1"}], ["id"])

    assert written == 0
    assert not fail.exists()  # the stale file is gone, so a re-run reads `ok`


class TestResolveKeyColumns:
    """Validation of the ``--adopt-by`` columns against the header."""

    def test_missing_column_is_rejected(self) -> None:
        """A key column absent from the header is rejected."""
        with pytest.raises(InputError, match="not in the file header"):
            adopt.resolve_key_columns(["ref"], ["id", "vat"])

    def test_id_column_is_rejected(self) -> None:
        """The reserved ``id`` column cannot be a key."""
        with pytest.raises(InputError, match="cannot use the 'id' column"):
            adopt.resolve_key_columns(["id"], ["id", "vat"])

    def test_relational_key_is_deferred(self) -> None:
        """A relational key column is rejected in this increment."""
        with pytest.raises(InputError, match="not supported yet"):
            adopt.resolve_key_columns(["parent_id/id"], ["id", "parent_id/id"])

    def test_duplicate_column_is_rejected(self) -> None:
        """A column listed twice is rejected."""
        with pytest.raises(InputError, match="twice"):
            adopt.resolve_key_columns(["vat", "vat"], ["id", "vat"])

    def test_empty_list_is_rejected(self) -> None:
        """An empty key list is rejected."""
        with pytest.raises(InputError, match="at least one column"):
            adopt.resolve_key_columns([], ["id", "vat"])


class TestPlanAdoption:
    """The pure decision engine, one case per bucket."""

    def test_a_unique_unknown_match_is_adopted(self) -> None:
        """A single candidate for an unknown id is adopted."""
        rows = _rows(("mig.p1", "NL01"))
        plan = adopt.plan_adoption(rows, ["vat"], _index(NL01=[7]), {})
        (d,) = plan.decisions
        assert d.bucket == ADOPT and d.db_id == 7
        assert plan.to_adopt == {"mig.p1": 7}

    def test_no_match_creates(self) -> None:
        """No candidate means the row creates as today."""
        rows = _rows(("mig.p1", "NL99"))
        plan = adopt.plan_adoption(rows, ["vat"], _index(NL01=[7]), {})
        assert plan.decisions[0].bucket == CREATE

    def test_more_than_one_match_is_ambiguous(self) -> None:
        """More than one candidate sends the row to the fail file."""
        rows = _rows(("mig.p1", "NL01"))
        plan = adopt.plan_adoption(rows, ["vat"], _index(NL01=[7, 8]), {})
        d = plan.decisions[0]
        assert d.bucket == AMBIGUOUS
        assert "7" in d.reason and "8" in d.reason

    def test_known_id_matching_its_own_record_is_a_normal_update(self) -> None:
        """A row whose id already points at the matched record is a plain update."""
        rows = _rows(("mig.p1", "NL01"))
        plan = adopt.plan_adoption(rows, ["vat"], _index(NL01=[7]), {"mig.p1": 7})
        assert plan.decisions[0].bucket == ALREADY

    def test_known_id_whose_key_points_elsewhere_is_a_conflict(self) -> None:
        """A known id whose key matches a different record is a conflict."""
        rows = _rows(("mig.p1", "NL01"))
        plan = adopt.plan_adoption(rows, ["vat"], _index(NL01=[9]), {"mig.p1": 7})
        d = plan.decisions[0]
        assert d.bucket == CONFLICT
        assert "7" in d.reason and "9" in d.reason

    def test_empty_key_creates_by_default(self) -> None:
        """An empty key value creates by default."""
        rows = _rows(("mig.p1", ""))
        plan = adopt.plan_adoption(rows, ["vat"], {}, {})
        assert plan.decisions[0].bucket == CREATE

    def test_empty_key_can_be_failed(self) -> None:
        """``--adopt-empty-key fail`` sends an empty key to the fail file."""
        rows = _rows(("mig.p1", ""))
        plan = adopt.plan_adoption(rows, ["vat"], {}, {}, empty_key_policy="fail")
        assert plan.decisions[0].bucket == EMPTY_KEY

    def test_two_rows_claiming_one_record_both_fail(self) -> None:
        """A target is adopted at most once (the commercial-entity vat pitfall)."""
        rows = _rows(("mig.p1", "NL01"), ("mig.p2", "NL01"))
        plan = adopt.plan_adoption(rows, ["vat"], _index(NL01=[7]), {})
        assert [d.bucket for d in plan.decisions] == [CONFLICT, CONFLICT]
        assert plan.to_adopt == {}
        assert "mig.p1" in plan.decisions[0].reason

    def test_a_row_with_no_external_id_is_never_adopted(self) -> None:
        """An empty id can only create: there is nothing to point at the match."""
        rows = [{"id": "", "name": "x", "vat": "NL01"}]
        plan = adopt.plan_adoption(rows, ["vat"], _index(NL01=[7]), {})
        assert plan.decisions[0].bucket == CREATE
        assert plan.to_adopt == {}

    def test_two_empty_id_rows_do_not_collide(self) -> None:
        """Two blank-id rows both create and never share an empty to_adopt key."""
        rows = [
            {"id": "", "name": "a", "vat": "NL01"},
            {"id": "", "name": "b", "vat": "NL02"},
        ]
        plan = adopt.plan_adoption(rows, ["vat"], _index(NL01=[7], NL02=[8]), {})
        assert [d.bucket for d in plan.decisions] == [CREATE, CREATE]
        assert plan.to_adopt == {}

    def test_composite_key(self) -> None:
        """A composite key matches on the full tuple."""
        rows = [{"id": "mig.s1", "code": "A", "company_id": "1"}]
        index: dict[tuple[str, ...], list[adopt.TargetRecord]] = {
            ("A", "1"): [adopt.TargetRecord(5)]
        }
        plan = adopt.plan_adoption(rows, ["code", "company_id"], index, {})
        assert plan.decisions[0].bucket == ADOPT and plan.decisions[0].db_id == 5

    def test_counts(self) -> None:
        """``counts`` tallies each bucket."""
        rows = _rows(("mig.p1", "NL01"), ("mig.p2", "NL99"), ("mig.p3", ""))
        plan = adopt.plan_adoption(rows, ["vat"], _index(NL01=[7]), {})
        counts = plan.counts()
        assert counts[ADOPT] == 1 and counts[CREATE] == 2

    def test_one_id_on_two_rows_matching_two_records_both_conflict(self) -> None:
        """The same external id on two rows (different records) is not silent."""
        rows = _rows(("mig.p1", "NL01"), ("mig.p1", "NL02"))
        plan = adopt.plan_adoption(rows, ["vat"], _index(NL01=[7], NL02=[8]), {})
        assert [d.bucket for d in plan.decisions] == [CONFLICT, CONFLICT]
        assert plan.to_adopt == {}
        assert "more than one row" in plan.decisions[0].reason

    def test_an_id_naming_another_model_is_a_conflict(self) -> None:
        """An id already used by a different model cannot be adopted here."""
        rows = _rows(("mig.p1", "NL01"))
        plan = adopt.plan_adoption(
            rows,
            ["vat"],
            _index(NL01=[7]),
            {},
            foreign_model_ids={"mig.p1": "product.template"},
        )
        d = plan.decisions[0]
        assert d.bucket == CONFLICT and "product.template" in d.reason
        assert plan.to_adopt == {}


class TestSplitModulePrefix:
    """Splitting an external id into module and name."""

    def test_with_prefix(self) -> None:
        """An id with a dot splits into module and name."""
        assert adopt.split_module_prefix("__import__.p1") == ("__import__", "p1")

    def test_without_prefix(self) -> None:
        """An id without a dot has an empty module."""
        assert adopt.split_module_prefix("p1") == ("", "p1")


class FakeModel:
    """A minimal Odoo model proxy for the RPC helpers."""

    def __init__(self, store: FakeConnection, name: str) -> None:
        self.store = store
        self.name = name

    def fields_get(self, fields: list[str], attrs: list[str]) -> dict[str, Any]:
        """Return metadata for the fields the model is configured to have."""
        return {
            f: {"type": "char"} for f in fields if f in self.store.fields[self.name]
        }

    def search_read(self, domain: list[Any], fields: list[str]) -> list[dict[str, Any]]:
        """Read the records matching a domain."""
        return self.store.search_read(self.name, domain, fields)

    def search(self, domain: list[Any]) -> list[int]:
        """Return the ids of the records matching a domain."""
        return [r["id"] for r in self.store.search_read(self.name, domain, ["id"])]

    def search_count(self, domain: list[Any]) -> int:
        """Count the records matching a domain."""
        return len(self.search(domain))

    def read(self, ids: Any, fields: list[str]) -> Any:
        """Read fields of one id or a list of ids."""
        return self.store.read(self.name, ids, fields)

    def create(self, vals: dict[str, Any]) -> int:
        """Create a record and return its id."""
        return self.store.create(self.name, vals)


class FakeConnection:
    """An in-memory stand-in for an Odoo connection."""

    def __init__(self) -> None:
        self.records: dict[str, list[dict[str, Any]]] = {}
        self.fields: dict[str, set[str]] = {}
        self.created: list[tuple[str, dict[str, Any]]] = []
        self._next_id = 1000

    def add(self, model_name: str, **vals: Any) -> int:
        """Insert a record directly (test setup) and return its id.

        ``active`` defaults to ``True`` as Odoo does, unless given explicitly.
        """
        rec = {"id": self._next_id, "active": True, **vals}
        self.records.setdefault(model_name, []).append(rec)
        self._next_id += 1
        return int(rec["id"])

    def get_model(self, name: str) -> FakeModel:
        """Return a model proxy."""
        return FakeModel(self, name)

    @staticmethod
    def _leaf(rec: dict[str, Any], clause: tuple[Any, Any, Any]) -> bool:
        """Evaluate one domain leaf against a record."""
        fld, op, val = clause
        got = rec.get(fld, False)
        if op == "=":
            return bool(got == val)
        if op == "in":
            return got in val
        raise ValueError(f"unsupported op {op}")

    def _match(self, rec: dict[str, Any], domain: list[Any]) -> bool:
        """Evaluate an Odoo prefix-notation domain against one record."""
        tokens = list(domain)
        pos = 0

        def parse() -> bool:
            nonlocal pos
            tok = tokens[pos]
            pos += 1
            if tok == "|":
                return parse() | parse()
            if tok == "&":
                return parse() & parse()
            if tok == "!":
                return not parse()
            return self._leaf(rec, tok)

        results = []
        while pos < len(tokens):
            results.append(parse())
        return all(results)

    def search_read(
        self, model: str, domain: list[Any], fields: list[str]
    ) -> list[dict[str, Any]]:
        """Read the records of a model matching a domain."""
        out = [r for r in self.records.get(model, []) if self._match(r, domain)]
        return [{f: r.get(f, False) for f in fields} for r in out]

    def read(self, model: str, ids: Any, fields: list[str]) -> Any:
        """Read fields of one id or a list of ids."""
        want = ids if isinstance(ids, list) else [ids]
        rows = [
            {f: r.get(f, False) for f in fields}
            for r in self.records.get(model, [])
            if r["id"] in want
        ]
        return rows if isinstance(ids, list) else rows[0]

    def create(self, model: str, vals: dict[str, Any]) -> int:
        """Record a create and insert the record."""
        self.created.append((model, vals))
        rec = {"id": self._next_id, **vals}
        self.records.setdefault(model, []).append(rec)
        self._next_id += 1
        return int(rec["id"])


@pytest.fixture
def conn() -> FakeConnection:
    """A fake connection with the models adoption touches."""
    c = FakeConnection()
    c.fields["res.partner"] = {"id", "vat", "parent_id", "company_id", "active"}
    c.fields["ir.model.data"] = {"module", "name", "model", "res_id"}
    c.fields["ir.module.module"] = {"name", "state"}
    c.fields["res.company"] = {"id"}
    return c


class TestBuildTargetIndex:
    """Reading the target index over the fake connection."""

    def test_reads_only_parentless_partners(self, conn: FakeConnection) -> None:
        """A contact that inherits its company's vat is not a candidate."""
        a = conn.add("res.partner", vat="NL01", parent_id=False, company_id=False)
        conn.add("res.partner", vat="NL01", parent_id=a, company_id=False)
        rows = [{"id": "mig.p1", "vat": "NL01"}]
        index, _ = adopt.build_target_index(conn, "res.partner", ["vat"], rows, None)
        assert index[("NL01",)] == [adopt.TargetRecord(a, frozenset())]

    def test_scopes_to_company_plus_shared(self, conn: FakeConnection) -> None:
        """Matching stays inside the chosen company plus shared records."""
        conn.add("res.partner", vat="NL01", parent_id=False, company_id=False)
        conn.add("res.partner", vat="NL02", parent_id=False, company_id=2)
        conn.add("res.partner", vat="NL03", parent_id=False, company_id=1)
        rows = [{"id": f"mig.{v}", "vat": v} for v in ("NL01", "NL02", "NL03")]
        index, _ = adopt.build_target_index(conn, "res.partner", ["vat"], rows, [1])
        assert ("NL01",) in index  # shared
        assert ("NL03",) in index  # own company
        assert ("NL02",) not in index  # other company

    def test_archived_records_are_excluded_by_default(
        self, conn: FakeConnection
    ) -> None:
        """An archived record is not a candidate by default (§3)."""
        conn.add(
            "res.partner", vat="NL01", parent_id=False, company_id=False, active=False
        )
        rows = [{"id": "mig.p1", "vat": "NL01"}]
        index, _ = adopt.build_target_index(conn, "res.partner", ["vat"], rows, None)
        assert ("NL01",) not in index

    def test_include_archived_matches_an_archived_record(
        self, conn: FakeConnection
    ) -> None:
        """--include-archived keeps an archived record as a candidate (§3)."""
        archived = conn.add(
            "res.partner", vat="NL01", parent_id=False, company_id=False, active=False
        )
        rows = [{"id": "mig.p1", "vat": "NL01"}]
        index, _ = adopt.build_target_index(
            conn, "res.partner", ["vat"], rows, None, include_archived=True
        )
        assert index[("NL01",)] == [adopt.TargetRecord(archived, frozenset())]

    def test_excluded_archived_matches_are_warned(
        self, conn: FakeConnection, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An archived record sharing a row's key is counted in a warning."""
        conn.add(
            "res.partner", vat="NL01", parent_id=False, company_id=False, active=False
        )
        rows = [{"id": "mig.p1", "vat": "NL01"}]
        warnings: list[str] = []
        monkeypatch.setattr(
            "fluvo.lib.adopt.log.warning", lambda msg, *a: warnings.append(msg % a)
        )
        adopt.build_target_index(conn, "res.partner", ["vat"], rows, None)
        assert len(warnings) == 1
        assert "1 archived record" in warnings[0]
        assert "--include-archived" in warnings[0]

    def test_an_archived_key_not_in_the_file_is_not_warned(
        self, conn: FakeConnection, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Archived records whose key no row carries raise no warning."""
        conn.add(
            "res.partner", vat="NL99", parent_id=False, company_id=False, active=False
        )
        conn.add("res.partner", vat="NL01", parent_id=False, company_id=False)
        rows = [{"id": "mig.p1", "vat": "NL01"}]
        warnings: list[str] = []
        monkeypatch.setattr(
            "fluvo.lib.adopt.log.warning", lambda msg, *a: warnings.append(msg % a)
        )
        adopt.build_target_index(conn, "res.partner", ["vat"], rows, None)
        assert warnings == []

    def test_known_ids_are_read(self, conn: FakeConnection) -> None:
        """A file id the target already holds is returned with its db id."""
        p = conn.add("res.partner", vat="NL01", parent_id=False, company_id=False)
        conn.add(
            "ir.model.data", module="mig", name="p1", model="res.partner", res_id=p
        )
        rows = [{"id": "mig.p1", "vat": "NL01"}]
        _, known = adopt.build_target_index(conn, "res.partner", ["vat"], rows, None)
        assert known == {"mig.p1": p}


class TestInstalledModulePrefixes:
    """Refusing an external id under an installed module's name."""

    def test_detects_an_installed_module_prefix(self, conn: FakeConnection) -> None:
        """A prefix that names an installed module is reported."""
        conn.add("ir.module.module", name="sale", state="installed")
        offenders = adopt.installed_module_prefixes(conn, ["sale.p1", "__import__.p2"])
        assert offenders == ["sale"]

    def test_clean_prefixes_pass(self, conn: FakeConnection) -> None:
        """A migration prefix that is not an installed module passes."""
        assert adopt.installed_module_prefixes(conn, ["__import__.p1"]) == []


class TestWriteAdoptions:
    """Writing the ir.model.data rows."""

    def test_creates_ir_model_data(self, conn: FakeConnection) -> None:
        """One ir.model.data row is created per adopted id."""
        written = adopt.write_adoptions(conn, "res.partner", {"mig.p1": 7, "o.p2": 8})
        assert written == 2
        created = {(v["module"], v["name"], v["res_id"]) for _, v in conn.created}
        assert created == {("mig", "p1", 7), ("o", "p2", 8)}


class TestRunAdopt:
    """The orchestration end to end over the fake connection."""

    def test_dry_run_writes_nothing(self, conn: FakeConnection, tmp_path: Any) -> None:
        """A dry run reports the plan and writes nothing."""
        conn.add("res.partner", vat="NL01", parent_id=False, company_id=False)
        rows = [{"id": "mig.p1", "name": "Alfa", "vat": "NL01"}]
        result = adopt.run_adopt(
            conn,
            "res.partner",
            rows,
            ["id", "name", "vat"],
            ["vat"],
            dry_run=True,
            fail_file=str(tmp_path / "f.csv"),
            log_file=str(tmp_path / "log.csv"),
        )
        assert result and conn.created == []

    def test_real_run_adopts_and_logs(
        self, conn: FakeConnection, tmp_path: Any
    ) -> None:
        """A real run writes the ir.model.data row and the adoption log."""
        p = conn.add("res.partner", vat="NL01", parent_id=False, company_id=False)
        rows = [{"id": "mig.p1", "name": "Alfa", "vat": "NL01"}]
        log_file = tmp_path / "log.csv"
        result = adopt.run_adopt(
            conn,
            "res.partner",
            rows,
            ["id", "name", "vat"],
            ["vat"],
            fail_file=str(tmp_path / "f.csv"),
            log_file=str(log_file),
        )
        assert result == {"mig.p1": p}
        assert conn.created == [
            (
                "ir.model.data",
                {"module": "mig", "name": "p1", "model": "res.partner", "res_id": p},
            )
        ]
        logged = list(csv.DictReader(log_file.open()))
        assert logged[0]["db_id"] == str(p)
        assert logged[0]["external_id_added"] == "mig.p1"

    def test_installed_module_prefix_refuses_before_writing(
        self, conn: FakeConnection, tmp_path: Any
    ) -> None:
        """An id under an installed module's name stops the run before any write."""
        conn.add("res.partner", vat="NL01", parent_id=False, company_id=False)
        conn.add("ir.module.module", name="sale", state="installed")
        rows = [{"id": "sale.p1", "name": "Alfa", "vat": "NL01"}]
        with pytest.raises(InputError, match="installed modules"):
            adopt.run_adopt(
                conn,
                "res.partner",
                rows,
                ["id", "name", "vat"],
                ["vat"],
                fail_file=str(tmp_path / "f.csv"),
                log_file=str(tmp_path / "log.csv"),
            )
        assert conn.created == []

    def test_ambiguous_rows_go_to_the_fail_file(
        self, conn: FakeConnection, tmp_path: Any
    ) -> None:
        """An ambiguous key is written to the fail file with a reason."""
        conn.add("res.partner", vat="NL01", parent_id=False, company_id=False)
        conn.add("res.partner", vat="NL01", parent_id=False, company_id=False)
        rows = [{"id": "mig.p1", "name": "Alfa", "vat": "NL01"}]
        fail_file = tmp_path / "f.csv"
        adopt.run_adopt(
            conn,
            "res.partner",
            rows,
            ["id", "name", "vat"],
            ["vat"],
            fail_file=str(fail_file),
            log_file=str(tmp_path / "log.csv"),
        )
        failed = list(csv.DictReader(fail_file.open()))
        assert failed[0]["id"] == "mig.p1"
        assert "_ADOPT_REASON" in failed[0]


class TestPlanAdoptionById:
    """The pure --by-id decision engine, one case per bucket."""

    def test_an_unknown_id_with_an_existing_dbid_is_adopted(self) -> None:
        """A valid, unknown id pointing at an existing record is adopted."""
        plan = adopt.plan_adoption_by_id(_id_rows(("mig.p1", "7")), {}, {7})
        (d,) = plan.decisions
        assert d.bucket == ADOPT and d.db_id == 7
        assert plan.to_adopt == {"mig.p1": 7}

    def test_an_id_already_pointing_at_the_same_record_is_already(self) -> None:
        """A row whose id already points at the named record is a no-op."""
        plan = adopt.plan_adoption_by_id(_id_rows(("mig.p1", "7")), {"mig.p1": 7}, {7})
        assert plan.decisions[0].bucket == ALREADY
        assert plan.to_adopt == {}

    def test_an_id_pointing_elsewhere_conflicts(self) -> None:
        """A row whose id already points at a different record is a conflict."""
        plan = adopt.plan_adoption_by_id(_id_rows(("mig.p1", "7")), {"mig.p1": 9}, {7})
        d = plan.decisions[0]
        assert d.bucket == CONFLICT and "9" in d.reason and "7" in d.reason

    def test_a_missing_dbid_is_invalid(self) -> None:
        """A row with an empty '.id' is invalid."""
        plan = adopt.plan_adoption_by_id(_id_rows(("mig.p1", "")), {}, set())
        assert plan.decisions[0].bucket == INVALID
        assert "'.id'" in plan.decisions[0].reason

    def test_a_non_integer_dbid_is_invalid(self) -> None:
        """A '.id' that is not an integer is invalid."""
        plan = adopt.plan_adoption_by_id(_id_rows(("mig.p1", "__imp__.x")), {}, set())
        d = plan.decisions[0]
        assert d.bucket == INVALID and "integer" in d.reason

    def test_a_dbid_that_does_not_exist_is_invalid(self) -> None:
        """A '.id' naming no existing record is invalid."""
        plan = adopt.plan_adoption_by_id(_id_rows(("mig.p1", "7")), {}, {8})
        d = plan.decisions[0]
        assert d.bucket == INVALID and "7" in d.reason

    def test_a_row_without_an_external_id_is_invalid(self) -> None:
        """A row with no 'id' to add is invalid (nothing to adopt with)."""
        plan = adopt.plan_adoption_by_id(_id_rows(("", "7")), {}, {7})
        assert plan.decisions[0].bucket == INVALID

    def test_two_rows_claiming_the_same_record_both_conflict(self) -> None:
        """A target is adopted at most once, even named explicitly."""
        plan = adopt.plan_adoption_by_id(
            _id_rows(("mig.p1", "7"), ("mig.p2", "7")), {}, {7}
        )
        assert [d.bucket for d in plan.decisions] == [CONFLICT, CONFLICT]
        assert plan.to_adopt == {}

    def test_one_id_on_two_rows_with_different_dbids_both_conflict(self) -> None:
        """The same id on two rows naming different records is not silent."""
        plan = adopt.plan_adoption_by_id(
            _id_rows(("mig.p1", "7"), ("mig.p1", "8")), {}, {7, 8}
        )
        assert [d.bucket for d in plan.decisions] == [CONFLICT, CONFLICT]
        assert plan.to_adopt == {}
        assert "more than one row" in plan.decisions[0].reason

    def test_an_id_naming_another_model_is_a_conflict(self) -> None:
        """An id already used by a different model cannot be adopted here."""
        plan = adopt.plan_adoption_by_id(
            _id_rows(("mig.p1", "7")),
            {},
            {7},
            foreign_model_ids={"mig.p1": "product.template"},
        )
        d = plan.decisions[0]
        assert d.bucket == CONFLICT and "product.template" in d.reason
        assert plan.to_adopt == {}


class TestReadExistingDbIds:
    """Reading which named database ids exist, archived included."""

    def test_reads_existing_and_omits_missing(self, conn: FakeConnection) -> None:
        """Only ids that exist in the model come back."""
        a = conn.add("res.partner", vat="NL01", parent_id=False, company_id=False)
        found = adopt._read_existing_db_ids(conn, "res.partner", [a, a + 999])
        assert found == {a}

    def test_includes_an_archived_record(self, conn: FakeConnection) -> None:
        """An archived record still counts as existing (named directly)."""
        a = conn.add(
            "res.partner", vat="NL01", parent_id=False, company_id=False, active=False
        )
        assert adopt._read_existing_db_ids(conn, "res.partner", [a]) == {a}


class TestReadForeignModelIds:
    """Finding ids that already name a record on a different model."""

    def test_reports_an_id_on_another_model(self, conn: FakeConnection) -> None:
        """An id used by a different model is returned with that model."""
        conn.add(
            "ir.model.data",
            module="mig",
            name="p1",
            model="product.template",
            res_id=5,
        )
        found = adopt._read_foreign_model_ids(conn, "res.partner", ["mig.p1"])
        assert found == {"mig.p1": "product.template"}

    def test_an_id_on_the_target_model_is_not_foreign(
        self, conn: FakeConnection
    ) -> None:
        """An id under the target model itself is not reported as foreign."""
        conn.add(
            "ir.model.data", module="mig", name="p1", model="res.partner", res_id=5
        )
        assert adopt._read_foreign_model_ids(conn, "res.partner", ["mig.p1"]) == {}


class TestRunAdoptById:
    """The --by-id orchestration end to end over the fake connection."""

    def test_missing_columns_are_refused(
        self, conn: FakeConnection, tmp_path: Any
    ) -> None:
        """A file without both 'id' and '.id' is refused before any read."""
        with pytest.raises(InputError, match="'id'.*'.id'|needs a file"):
            adopt.run_adopt_by_id(
                conn,
                "res.partner",
                [{"id": "mig.p1"}],
                ["id"],
                fail_file=str(tmp_path / "f.csv"),
                log_file=str(tmp_path / "log.csv"),
            )

    def test_real_run_adopts_and_logs(
        self, conn: FakeConnection, tmp_path: Any
    ) -> None:
        """A real run writes the ir.model.data row and the adoption log."""
        p = conn.add("res.partner", vat="NL01", parent_id=False, company_id=False)
        rows = _id_rows(("mig.p1", str(p)))
        log_file = tmp_path / "log.csv"
        result = adopt.run_adopt_by_id(
            conn,
            "res.partner",
            rows,
            ["id", ".id"],
            fail_file=str(tmp_path / "f.csv"),
            log_file=str(log_file),
        )
        assert result == {"mig.p1": p}
        assert conn.created == [
            (
                "ir.model.data",
                {"module": "mig", "name": "p1", "model": "res.partner", "res_id": p},
            )
        ]
        logged = list(csv.DictReader(log_file.open()))
        assert logged[0]["external_id_added"] == "mig.p1"

    def test_dry_run_writes_nothing(self, conn: FakeConnection, tmp_path: Any) -> None:
        """A dry run reports the plan and writes nothing."""
        p = conn.add("res.partner", vat="NL01", parent_id=False, company_id=False)
        result = adopt.run_adopt_by_id(
            conn,
            "res.partner",
            _id_rows(("mig.p1", str(p))),
            ["id", ".id"],
            dry_run=True,
            fail_file=str(tmp_path / "f.csv"),
            log_file=str(tmp_path / "log.csv"),
        )
        assert result == {"mig.p1": p} and conn.created == []

    def test_an_invalid_dbid_goes_to_the_fail_file(
        self, conn: FakeConnection, tmp_path: Any
    ) -> None:
        """A '.id' naming no record is written to the fail file with a reason."""
        fail_file = tmp_path / "f.csv"
        adopt.run_adopt_by_id(
            conn,
            "res.partner",
            _id_rows(("mig.p1", "123456")),
            ["id", ".id"],
            fail_file=str(fail_file),
            log_file=str(tmp_path / "log.csv"),
        )
        failed = list(csv.DictReader(fail_file.open()))
        assert failed[0]["id"] == "mig.p1"
        assert "123456" in failed[0]["_ADOPT_REASON"]
        assert conn.created == []

    def test_installed_module_prefix_refuses_before_writing(
        self, conn: FakeConnection, tmp_path: Any
    ) -> None:
        """An id under an installed module's name stops the run before any write."""
        p = conn.add("res.partner", vat="NL01", parent_id=False, company_id=False)
        conn.add("ir.module.module", name="sale", state="installed")
        with pytest.raises(InputError, match="installed modules"):
            adopt.run_adopt_by_id(
                conn,
                "res.partner",
                _id_rows(("sale.p1", str(p))),
                ["id", ".id"],
                fail_file=str(tmp_path / "f.csv"),
                log_file=str(tmp_path / "log.csv"),
            )
        assert conn.created == []

    def test_an_id_on_another_model_goes_to_the_fail_file(
        self, conn: FakeConnection, tmp_path: Any
    ) -> None:
        """An id already naming another model is a conflict, nothing written."""
        p = conn.add("res.partner", vat="NL01", parent_id=False, company_id=False)
        conn.add(
            "ir.model.data",
            module="mig",
            name="p1",
            model="product.template",
            res_id=99,
        )
        fail_file = tmp_path / "f.csv"
        adopt.run_adopt_by_id(
            conn,
            "res.partner",
            _id_rows(("mig.p1", str(p))),
            ["id", ".id"],
            fail_file=str(fail_file),
            log_file=str(tmp_path / "log.csv"),
        )
        failed = list(csv.DictReader(fail_file.open()))
        assert failed[0]["id"] == "mig.p1"
        assert "product.template" in failed[0]["_ADOPT_REASON"]
        assert conn.created == []
