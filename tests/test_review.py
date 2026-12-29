"""Tests for the review-directory generator (#299).

Builds the grouped-summary-plus-detail ``review/`` artifacts from a finished
fail file, and the ``fluvo review`` command over them.
"""

import csv
import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from fluvo import __main__
from fluvo.lib import buckets, review
from fluvo.lib.core import InputError


def _write_fail_file(path: Path, rows: list[str], header: str | None = None) -> None:
    """Write a minimal ``_FLUVO_BUCKET``-annotated fail file."""
    head = header or "id;name;_ERROR_REASON;_FLUVO_BUCKET"
    path.write_text(head + "\n" + "".join(r + "\n" for r in rows), encoding="utf-8")


class TestNormaliseReason:
    """The grouping key that collapses record-specific detail."""

    def test_quoted_literals_and_numbers_are_blanked(self) -> None:
        """Two failures differing only in the record collapse to one key."""
        a = review._normalise_reason("No matching record found for 'res.partner_42'")
        b = review._normalise_reason("No matching record found for 'res.partner_99'")
        assert a == b

    def test_distinct_problems_stay_distinct(self) -> None:
        """Different error phrasings keep different keys."""
        a = review._normalise_reason("No matching record found for 'x'")
        b = review._normalise_reason("Missing required value for 'y'")
        assert a != b

    def test_empty_reason_has_a_stable_key(self) -> None:
        """An empty reason groups under a named key, never a crash."""
        assert review._normalise_reason("") == "(no reason)"
        assert review._normalise_reason(None) == "(no reason)"


class TestWriteReview:
    """The read-only, post-hoc review-directory writer."""

    def test_writes_detail_summary_and_manifest_per_bucket(
        self, tmp_path: Path
    ) -> None:
        """Each bucket that occurs gets a detail file, summary file and entry."""
        ff = tmp_path / "x_fail.csv"
        _write_fail_file(
            ff,
            [
                "1;a;No matching record found for 'p_1';blocked_missing_data",
                "2;b;No matching record found for 'p_2';blocked_missing_data",
                "3;c;Entry is already posted;client_decision",
            ],
        )
        out = tmp_path / "review"
        reports = review.write_review(str(ff), str(out))

        ids = [r.id for r in reports]
        assert ids == [buckets.CLIENT_DECISION, buckets.BLOCKED_MISSING_DATA]
        for r in reports:
            assert (out / r.detail).exists()
            assert (out / r.summary).exists()
        assert (out / "buckets.json").exists()

    def test_detail_keeps_every_row_and_all_columns(self, tmp_path: Path) -> None:
        """The detail file is the bucket's rows verbatim, with the fail header."""
        ff = tmp_path / "x_fail.csv"
        _write_fail_file(
            ff,
            [
                "1;a;No matching record found for 'p_1';blocked_missing_data",
                "2;b;No matching record found for 'p_2';blocked_missing_data",
            ],
        )
        out = tmp_path / "review"
        review.write_review(str(ff), str(out))
        with open(out / "blocked_missing_data.detail.csv", newline="") as fh:
            rows = list(csv.reader(fh, delimiter=";"))
        assert rows[0] == ["id", "name", "_ERROR_REASON", "_FLUVO_BUCKET"]
        assert len(rows) == 3  # header + 2 rows

    def test_same_problem_groups_into_one_summary_row(self, tmp_path: Path) -> None:
        """Many rows of the same problem collapse to one human-sized group."""
        ff = tmp_path / "x_fail.csv"
        _write_fail_file(
            ff,
            [
                f"{i};r{i};No matching record found for 'p_{i}';blocked_missing_data"
                for i in range(50)
            ],
        )
        out = tmp_path / "review"
        reports = review.write_review(str(ff), str(out))
        (blocked,) = [r for r in reports if r.id == buckets.BLOCKED_MISSING_DATA]
        assert blocked.row_count == 50
        assert blocked.group_count == 1
        with open(out / "blocked_missing_data.summary.csv", newline="") as fh:
            rows = list(csv.reader(fh, delimiter=";"))
        assert rows[0] == ["group_id", "count", "example_key", "reason"]
        assert len(rows) == 2  # header + 1 group
        assert rows[1][1] == "50"

    def test_summary_counts_sum_to_row_count(self, tmp_path: Path) -> None:
        """Every detail row belongs to exactly one group."""
        ff = tmp_path / "x_fail.csv"
        _write_fail_file(
            ff,
            [
                "1;a;No matching record found for 'p_1';blocked_missing_data",
                "2;b;Missing required value for 'name';blocked_missing_data",
                "3;c;No matching record found for 'p_3';blocked_missing_data",
            ],
        )
        out = tmp_path / "review"
        reports = review.write_review(str(ff), str(out))
        (blocked,) = reports
        with open(out / "blocked_missing_data.summary.csv", newline="") as fh:
            rows = list(csv.reader(fh, delimiter=";"))[1:]
        assert sum(int(r[1]) for r in rows) == blocked.row_count == 3
        assert blocked.group_count == 2  # two distinct problems

    def test_is_deterministic_across_runs(self, tmp_path: Path) -> None:
        """The same fail file yields the same manifest and group ids."""
        ff = tmp_path / "x_fail.csv"
        _write_fail_file(
            ff,
            [
                "1;a;No matching record found for 'p_1';blocked_missing_data",
                "2;b;Entry is already posted;client_decision",
            ],
        )
        first = tmp_path / "r1"
        second = tmp_path / "r2"
        review.write_review(str(ff), str(first))
        review.write_review(str(ff), str(second))
        assert (first / "buckets.json").read_text() == (
            second / "buckets.json"
        ).read_text()
        assert (first / "blocked_missing_data.summary.csv").read_text() == (
            second / "blocked_missing_data.summary.csv"
        ).read_text()

    def test_manifest_shape(self, tmp_path: Path) -> None:
        """The manifest names each bucket, its owner, counts and files."""
        ff = tmp_path / "x_fail.csv"
        _write_fail_file(ff, ["1;a;Entry is already posted;client_decision"])
        out = tmp_path / "review"
        review.write_review(str(ff), str(out))
        manifest = json.loads((out / "buckets.json").read_text())
        assert manifest["fail_file"] == "x_fail.csv"
        (entry,) = manifest["buckets"]
        assert entry["id"] == buckets.CLIENT_DECISION
        assert entry["owner"] == "client"
        assert entry["row_count"] == 1
        assert entry["group_count"] == 1
        assert entry["detail"] == "client_decision.detail.csv"
        assert entry["summary"] == "client_decision.summary.csv"

    def test_classifies_when_no_bucket_column(self, tmp_path: Path) -> None:
        """Without _FLUVO_BUCKET, each row's reason is classified on the fly."""
        ff = tmp_path / "x_fail.csv"
        _write_fail_file(
            ff,
            [
                "1;a;No matching record found for 'p_1'",
                "2;b;a brand new constraint",
            ],
            header="id;name;_ERROR_REASON",
        )
        out = tmp_path / "review"
        reports = review.write_review(str(ff), str(out))
        ids = {r.id for r in reports}
        assert ids == {buckets.BLOCKED_MISSING_DATA, buckets.UNCLASSIFIED}

    def test_missing_file_is_an_error(self, tmp_path: Path) -> None:
        """A missing fail file is an error, not a silent empty result."""
        out = tmp_path / "review"
        with pytest.raises(InputError):
            review.write_review(str(tmp_path / "nope.csv"), str(out))
        assert not out.exists()

    def test_empty_fail_file_writes_nothing(self, tmp_path: Path) -> None:
        """A header-only fail file (no failures) yields no reports."""
        ff = tmp_path / "x_fail.csv"
        ff.write_text("id;name;_ERROR_REASON;_FLUVO_BUCKET\n", encoding="utf-8")
        out = tmp_path / "review"
        assert review.write_review(str(ff), str(out)) == []
        assert not out.exists()

    def test_a_malicious_bucket_name_cannot_escape_the_out_dir(
        self, tmp_path: Path
    ) -> None:
        """A '/'- or '..'-bearing _FLUVO_BUCKET cell writes inside out_dir only."""
        ff = tmp_path / "x_fail.csv"
        _write_fail_file(ff, ["1;a;boom;../../escape"])
        out = tmp_path / "review"
        reports = review.write_review(str(ff), str(out))
        # The manifest keeps the raw bucket id, but every artifact file it names
        # is a plain name inside out_dir — no separators, no parent references.
        assert len(reports) == 1
        for name in (reports[0].detail, reports[0].summary):
            assert "/" not in name and "\\" not in name and ".." not in name
            assert (out / name).resolve().parent == out.resolve()
        # Nothing was written outside out_dir.
        assert not (tmp_path / "escape.detail.csv").exists()


class TestReviewCommand:
    """The ``fluvo review`` CLI over a fail file."""

    def test_review_command_writes_the_directory(self, tmp_path: Path) -> None:
        """The command builds the review dir and reports the buckets."""
        ff = tmp_path / "x_fail.csv"
        _write_fail_file(
            ff,
            [
                "1;a;No matching record found for 'p_1';blocked_missing_data",
                "2;b;Entry is already posted;client_decision",
            ],
        )
        out = tmp_path / "rev"
        result = CliRunner().invoke(
            __main__.cli, ["review", str(ff), "--out", str(out)]
        )
        assert result.exit_code == 0, result.output
        assert (out / "buckets.json").exists()

    def test_review_command_defaults_dir_next_to_fail_file(
        self, tmp_path: Path
    ) -> None:
        """Without --out the review dir sits beside the fail file."""
        ff = tmp_path / "x_fail.csv"
        _write_fail_file(ff, ["1;a;Entry is already posted;client_decision"])
        result = CliRunner().invoke(__main__.cli, ["review", str(ff)])
        assert result.exit_code == 0, result.output
        assert (tmp_path / "review" / "buckets.json").exists()

    def test_review_command_on_empty_fail_file_is_graceful(
        self, tmp_path: Path
    ) -> None:
        """No failures: the command says so and exits zero."""
        ff = tmp_path / "x_fail.csv"
        ff.write_text("id;name;_ERROR_REASON;_FLUVO_BUCKET\n", encoding="utf-8")
        result = CliRunner().invoke(__main__.cli, ["review", str(ff)])
        assert result.exit_code == 0, result.output
        assert "nothing to review" in result.output

    def test_review_command_on_a_missing_path_fails(self, tmp_path: Path) -> None:
        """A mistyped fail-file path fails, rather than reading as empty."""
        result = CliRunner().invoke(
            __main__.cli, ["review", str(tmp_path / "typo_fail.csv")]
        )
        assert result.exit_code != 0
