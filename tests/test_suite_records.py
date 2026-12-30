# Copyright 2026, Microsoft
#
# Licensed under the Apache License, Version 2.0.

"""Records per test: pairing, staging, the record shape, saved answers, and what code derives."""

import json
import stat
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from spi import suite_records, suite_review
from spi.suite_records import (
    COVERED,
    COVERED_BUT_CONTENT_TYPE,
    KEEP,
    SENDS_NOTHING,
    Contract,
    Read,
    Reader,
    Saved,
    Suite,
    callers,
    closure,
    determination,
    disputed,
    pair,
    placed,
    prepare,
    read_whole,
    review_records,
    settled,
    shape_errors,
    verdict,
)
from spi.suite_report import redactor
from spi.suite_review import add_suite, parse_closing, review_suites

CONTRACT = [
    {"id": "DELETE /records/{id} :: 204", "operation": "DELETE /records/{id}", "behavior": "204"},
    {"id": "GET /records/{id} :: 404", "operation": "GET /records/{id}", "behavior": "404"},
    {"id": "GET /records/{id} :: 200", "operation": "GET /records/{id}", "behavior": "200"},
]


def _call(
    role="under test",
    verb="DELETE",
    path="/records/{id}",
    status=(204,),
    grade="S1",
    partition="sent",
):
    call = {"role": role, "verb": verb, "path": path, "query": [], "headers": [], "body": []}
    call.update(status=list(status), caller="TOKEN", via="client", traced="source")
    return {**call, "grade": grade, "partition": partition} if role == "under test" else call


def _record(test, runs="yes", calls=None, checks=("status",), weak=None):
    calls = [_call()] if calls is None and runs == "yes" else calls or []
    return {
        "test": test,
        "runs": runs,
        "intent": f"{test} does what it says.",
        "calls": calls,
        "checks": [{"what": w, "against": "constant", "in": "test"} for w in checks]
        if runs == "yes"
        else [],
        "flags": [],
        "weak": weak,
    }


def _answer(cls, tests, repeats=(), not_compared=()):
    return {
        "class": cls,
        "suite": "s",
        "tests": list(tests),
        "repeats": list(repeats),
        "not_compared": list(not_compared),
        "twin_only": [],
    }


def _repeat(test, twin, same=True, here=(), there=()):
    return {
        "test": test,
        "twin": twin,
        "same_input": same if twin else None,
        "checks_only_here": list(here),
        "checks_only_twin": list(there),
        "differences": [],
    }


def _facts(cls, *tests, status="passed"):
    return {
        "classes": [
            {"name": f"org.example.{cls}", "tests": [{"name": t, "status": status} for t in tests]}
        ]
    }


class TestPairing:
    def test_classes_pair_by_name_without_their_affixes_then_by_shared_tests(self):
        reference = {
            "LogicalRecordDeleteTests": {"a"},
            "PurgeRecordsTest": {"p", "q"},
            "QueryAcceptance": {"z"},
        }
        other = {
            "TestLogicalRecordDelete": {"a"},
            "TestPurgeRecordsIntegration": {"p"},
            "RecordQueryAzureTest": {"z"},
            "Lonely": {"nothing"},
        }

        assert pair(reference, other) == {
            "TestLogicalRecordDelete": "LogicalRecordDeleteTests",
            "TestPurgeRecordsIntegration": "PurgeRecordsTest",
            "RecordQueryAzureTest": "QueryAcceptance",
        }

    def test_a_reference_class_takes_one_partner(self):
        assert pair({"ATest": {"x"}}, {"TestA": {"x"}, "AIntegration": {"x"}}) == {
            "AIntegration": "ATest"
        }


class TestCallers:
    def test_a_variable_is_named_by_the_caller_whose_bearer_it_held_never_the_value(self):
        bearers = {
            "RESOLVER_TOKEN": "deploy-bearer",
            "RESOLVER_MEMBER_TOKEN": "member-bearer",
            "RESOLVER_ROLE_ADMIN_TOKEN": "admin-bearer",
        }
        variables = {
            "PRIVILEGED_USER_TOKEN": "deploy-bearer",
            "NO_ACCESS_USER_TOKEN": "Bearer member-bearer",
            "ADMIN_TOKEN": "admin-bearer",
            "HOST": "https://gw",
        }

        found = callers(bearers, variables)

        assert found == {
            "PRIVILEGED_USER_TOKEN": "deploy",
            "NO_ACCESS_USER_TOKEN": "member",
            "ADMIN_TOKEN": "role ADMIN",
        }
        assert "bearer" not in json.dumps(found)


def _java(root: Path, relative: str, body: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)


@pytest.fixture
def sources(tmp_path):
    root = tmp_path / "src"
    _java(root, "a/p/TestDelete.java", "package p;\nclass TestDelete extends Base { Helper h; }")
    _java(root, "a/p/Base.java", "package p;\nimport q.Util;\nclass Base {}")
    _java(root, "a/p/Helper.java", "package p;\nclass Helper {}")
    _java(root, "a/q/Util.java", "package q;\nclass Util {}")
    _java(root, "a/q/Unused.java", "package q;\nclass Unused {}")
    _java(
        root,
        "a/p/TestInfo.java",
        "package p;\nclass TestInfo extends BaseGetInfoAcceptanceTests {}",
    )
    (root / "a/test.properties").write_text("flag=true")
    (root / "pom.xml").write_text(
        "<properties><os-core-test.version>1.2.1</os-core-test.version></properties>"
    )
    return Suite("acceptance", root, _facts("TestDelete", "x"), ["-Dtest=!Other"], {"T": "deploy"})


class TestStaging:
    def test_a_class_brings_its_parents_and_the_helpers_it_uses(self, sources):
        names = {path.stem for path in closure(sources, "TestDelete")}
        assert names == {"TestDelete", "Base", "Helper", "Util"}

    def test_a_read_stages_sources_settings_callers_the_client_map_and_the_contract(
        self, sources, tmp_path
    ):
        bundle = tmp_path / "bundle"
        suites = {"acceptance": sources}

        prepare(Read("acceptance", "TestInfo"), suites, CONTRACT, bundle)

        files = {p.relative_to(bundle).as_posix() for p in bundle.rglob("*") if p.is_file()}
        assert "target/a/p/TestInfo.java" in files
        assert "target/from-client-jar/BaseGetInfoAcceptanceTests.javap.txt" in files
        assert "target-properties/a/test.properties" in files
        assert {"client-map.json", "client-facts.md", "contract.json", "REVIEW.md"} <= files
        assert json.loads((bundle / "target-callers.json").read_text()) == {"T": "deploy"}
        assert json.loads((bundle / "target-run.json").read_text()) == {
            "mavenArguments": ["-Dtest=!Other"]
        }
        assert not any(name.startswith("twin") for name in files)
        assert "No class of another suite" in (bundle / "REVIEW.md").read_text()

    def test_a_suite_of_features_or_without_java_is_read_whole(self, sources, tmp_path):
        assert not read_whole([sources])
        (sources.root / "list.feature").write_text("Feature: x")
        assert read_whole([sources])
        assert read_whole([Suite("x", tmp_path / "absent", {})])

    def test_a_version_with_no_shipped_map_is_named(self, sources):
        assert sources.missing_client_map() == ""
        (sources.root / "pom.xml").write_text(
            "<artifactId>os-core-test</artifactId><version>9.9.9</version>"
        )
        assert sources.missing_client_map() == "9.9.9"

    def test_a_class_reported_under_its_display_name_is_found(self, sources):
        _java(
            sources.root,
            "a/p/PatchTest.java",
            'package p;\n@DisplayName("Patch API Tests")\n@Tag("x")\npublic class PatchTest {}',
        )
        assert sources.find("Patch API Tests") == sources.root / "a/p/PatchTest.java"


class TestShape:
    def test_a_record_in_shape_passes(self):
        answer = _answer("C", [_record("t")], [_repeat("t", None)])
        assert shape_errors(answer) == []

    @pytest.mark.parametrize(
        ("broken", "error"),
        [
            ({"runs": "maybe"}, "runs is"),
            ({"flags": ["looks odd"]}, "flags outside"),
            ({"checks": [{"what": "count", "against": "constant", "in": "test"}]}, "check"),
            ({"calls": [{**_call(), "path": "records"}]}, "path is"),
            ({"calls": [_call(role="setup")]}, "no call under test"),
            ({"calls": [{**_call(), "status": "204"}]}, "status is not a list"),
            ({"calls": [_call(partition=None)]}, "partition is None"),
        ],
    )
    def test_a_record_out_of_shape_is_refused(self, broken, error):
        answer = _answer("C", [{**_record("t"), **broken}], [_repeat("t", None)])
        assert any(error in found for found in shape_errors(answer))

    @pytest.mark.parametrize("path", ["<search> /query", "<blob storage> {signedUrl}"])
    def test_a_call_outside_the_service_needs_only_its_name(self, path):
        setup = {**_call(role="setup"), "path": path}
        answer = _answer("C", [{**_record("t"), "calls": [setup, _call()]}], [_repeat("t", None)])
        assert shape_errors(answer) == []

    def test_a_repeat_with_no_twin_may_leave_its_lists_out(self):
        bare = {"test": "t", "twin": None, "same_input": None}
        answer = json.dumps(_answer("C", [_record("t")], [bare]))
        assert suite_records.parse_answer(answer)["tests"][0]["test"] == "t"

    def test_every_test_is_placed_once(self):
        answer = _answer("C", [_record("t"), _record("u")], [_repeat("t", None)])
        assert "repeats and not_compared do not hold each test once" in shape_errors(answer)


class TestDerived:
    def test_a_test_lands_on_the_row_of_its_call_and_a_read_back_status_at_grade_1(self):
        record = _record(
            "t",
            calls=[_call(), _call("read back", "GET", "/api/storage/v2/records/{id}/", (404,))],
            checks=("status",),
        )
        assert placed(record, Contract(CONTRACT)) == {
            "DELETE /records/{id} :: 204": (1, True),
            "GET /records/{id} :: 404": (1, True),
        }

    def test_a_call_that_accepts_several_statuses_lands_nowhere(self):
        record = _record("t", calls=[_call(status=(200, 204))])
        assert placed(record, Contract(CONTRACT)) == {}

    def test_a_body_check_grades_2_and_an_unlisted_response_is_a_row_beyond_the_contract(self):
        record = _record("t", calls=[_call(status=(409,))], checks=("status", "field id"))
        assert placed(record, Contract(CONTRACT)) == {"DELETE /records/{id} :: 409": (2, False)}

    @pytest.mark.parametrize(
        ("here", "there", "expected"),
        [
            ((), (), COVERED),
            (("content type",), (), COVERED_BUT_CONTENT_TYPE),
            (("count acl.owners",), (), KEEP),
            ((), ("count acl.owners",), KEEP),
        ],
    )
    def test_a_check_any_read_finds_only_here_keeps_the_test(self, here, there, expected):
        own = _answer("I", [_record("t")], [_repeat("t", "t", here=here)])
        clean = _answer("A", [_record("t")], [_repeat("t", "t")])
        theirs = _answer("A", [_record("t")], [_repeat("t", "t", there=there)])

        assert verdict("t", [own, own], [clean, theirs]) == expected

    @pytest.mark.parametrize("odd", range(4))
    def test_a_partition_header_any_read_finds_different_keeps_the_test(self, odd):
        reads = [
            _answer(
                "C",
                [_record("t", calls=[_call(partition="none" if i == odd else "sent")])],
                [_repeat("t", "t")],
            )
            for i in range(4)
        ]
        assert verdict("t", reads[:2], reads[2:]) == KEEP

    @pytest.mark.parametrize(
        ("own", "twin", "expected"),
        [
            (("none", "sent"), ("sent", "none"), KEEP),
            (("none", "sent"), ("none", "sent"), COVERED),
            (("sent", "sent"), ("sent",), COVERED),
        ],
    )
    def test_the_partition_header_is_compared_call_by_call(self, own, twin, expected):
        first, second = (
            _answer(
                "C", [_record("t", calls=[_call(partition=p) for p in sent])], [_repeat("t", "t")]
            )
            for sent in (own, twin)
        )
        assert verdict("t", [first], [second]) == expected

    @pytest.mark.parametrize(("shown", "other"), [("sent", "none"), ("none", "sent")])
    def test_every_counterpart_the_reads_name_is_compared(self, shown, other):
        bare = _record("t", calls=[_call(partition="none")])
        theirs = [
            _record("a", calls=[_call(partition=shown)]),
            _record("b", calls=[_call(partition=other)]),
        ]
        own = _answer("I", [bare], [_repeat("t", "a")])
        twin = _answer("A", theirs, [_repeat("a", None), _repeat("b", "t")])
        assert verdict("t", [own], [twin]) == KEEP

    def test_two_tests_that_both_leave_the_partition_header_out_still_repeat(self):
        read = _answer("C", [_record("t", calls=[_call(partition="none")])], [_repeat("t", "t")])
        assert verdict("t", [read, read], [read, read]) == COVERED

    def test_different_input_an_unread_class_or_a_silent_test_is_never_covered(self):
        theirs = _answer("A", [_record("t")], [_repeat("t", "t")])
        other = _answer("I", [_record("t")], [_repeat("t", "t", same=False)])
        silent = _answer("I", [_record("t", runs="disabled")], [], [{"test": "t"}])

        assert verdict("t", [other], [theirs]) == KEEP
        assert verdict("t", [None], [theirs]) == KEEP
        assert verdict("t", [_answer("I", [_record("t")], [_repeat("t", "t")])], [None]) == KEEP
        assert verdict("t", [silent], [theirs]) == SENDS_NOTHING
        assert verdict("t", [silent, other], [theirs, theirs]) == KEEP


class TestSettled:
    READ = Read("integration", "TestInfo", "acceptance", "InfoTests")

    def _reads(self, *checks):
        return {
            replace(self.READ, round=number): None
            if held is None
            else _answer("TestInfo", [_record("t", checks=held)], [_repeat("t", "t")])
            for number, held in enumerate(checks, start=1)
        }

    def _chosen(self, *checks):
        answer = settled(self._reads(*checks), self.READ)
        assert answer is not None
        [record] = answer["tests"]
        return tuple(check["what"] for check in record["checks"])

    @pytest.mark.parametrize(
        ("reads", "expected"),
        [
            ((("status",), ("status", "field a"), ("status", "field a")), ("status", "field a")),
            ((("status",), ("status", "field a"), ("status",)), ("status",)),
            # No two agree: the one nearest what two of the three check.
            (
                (("field a",), ("status", "field a", "field b"), ("status", "field b", "field c")),
                ("status", "field a", "field b"),
            ),
            ((("status",), ("field a",), ("field b",)), ("status",)),
            ((("status", "field a"), ("status",), None), ("status", "field a")),
            ((("status",), ("status", "field a")), ("status",)),
            ((("field a.id",), ("field b.id",), ("field b.id",)), ("field b.id",)),
            ((("status",), ("field id",), ("field b.id",)), ("field id",)),
            # `field id` could be either path, so it supports neither.
            ((("field a.id",), ("field id",), ("field b.id",)), ("field a.id",)),
        ],
    )
    def test_a_test_keeps_the_record_two_of_three_reads_support(self, reads, expected):
        assert self._chosen(*reads) == expected

    def test_an_unread_class_stays_unread(self):
        assert settled(self._reads(None, ("status",), ("status",)), self.READ) is None

    @pytest.mark.parametrize(
        ("first", "second", "expected"),
        [
            (("field records.id",), ("field id",), False),
            (("header Content-Type",), ("content type",), False),
            (("field id", "status"), ("status", "field id"), False),
            (("field id",), ("absence id",), True),
            (("field user.id",), ("field project.id",), True),
            (("field id",), ("field data.user.id",), False),
            (("field id", "field user.id"), ("field user.id",), True),
            (("status",), ("status", "field id"), True),
        ],
    )
    def test_reads_dispute_a_test_only_on_what_it_checks(self, first, second, expected):
        one, two = self._reads(first, second).values()
        assert disputed(one, two) is expected

    def test_a_test_one_read_leaves_out_is_disputed_even_when_it_checks_nothing(self):
        one = _answer("TestInfo", [_record("t"), _record("u", runs="empty")])
        two = _answer("TestInfo", [_record("t")])

        assert disputed(one, two) and disputed(two, one)


class FakeReader(Reader):
    """Answers from a table instead of the reviewer."""

    def __init__(self, table, saved):
        super().__init__(["copilot"], "COPILOT_HOME", saved, "m", "e")
        self.table = table
        self.asked: list[Read] = []

    def _read(self, read, suites, contract):
        self.asked.append(read)
        answer = self.table.get((read.suite, read.cls, read.round)) or self.table.get(
            (read.suite, read.cls)
        )
        return answer, "read"


@pytest.fixture
def staged(tmp_path):
    def suite(name, cls, *tests):
        root = tmp_path / name
        _java(root, f"p/{cls}.java", f"package p;\nclass {cls} {{}}")
        return Suite(name, root, _facts(cls, *tests))

    return {
        "acceptance": suite("acceptance", "DeleteTests", "deletes", "reads"),
        "integration": suite("integration", "TestDelete", "deletes", "silent", "own"),
    }


def _table():
    integration = _answer(
        "TestDelete",
        [_record("deletes"), _record("silent", runs="disabled"), _record("own")],
        [_repeat("deletes", "deletes"), _repeat("own", None)],
        [{"test": "silent", "twin": None, "reason": "disabled"}],
    )
    acceptance = _answer(
        "DeleteTests",
        [
            _record("deletes", weak="Deletes one version only."),
            _record("reads", calls=[_call(verb="GET", status=(200,))], checks=("field id",)),
        ],
        [_repeat("deletes", "deletes"), _repeat("reads", None)],
    )
    return {("integration", "TestDelete"): integration, ("acceptance", "DeleteTests"): acceptance}


class TestReview:
    def test_pairs_with_a_repeat_are_read_twice_and_code_derives_the_verdicts(
        self, staged, tmp_path
    ):
        reader = FakeReader(_table(), Saved(tmp_path / "saved.json"))

        review = review_records(staged, CONTRACT, reader)

        assert sorted((r.suite, r.round) for r in reader.asked) == [
            ("acceptance", 1),
            ("acceptance", 2),
            ("integration", 1),
            ("integration", 2),
        ]
        [entry] = review["repeats"]["integration"]
        verdicts = {test["test"]: test["verdict"] for test in entry["tests"]}
        assert verdicts == {"deletes": COVERED, "own": KEEP, "silent": SENDS_NOTHING}
        assert entry["group"] == KEEP
        assert review["silent"] == {"integration": ["TestDelete.silent"]}
        rows = {row["id"]: row["suites"] for row in review["rows"]}
        assert rows["DELETE /records/{id} :: 204"]["integration"]["tests"] == [
            "TestDelete.deletes",
            "TestDelete.own",
        ]
        assert rows["GET /records/{id} :: 200"]["acceptance"]["grade"] == 2
        assert review["records"]["acceptance"]["DeleteTests.deletes"]["weak"]
        judged = determination(review, ["acceptance", "integration"])
        assert judged["suites"] == ["acceptance", "integration"]
        assert "integration has 1 test no acceptance test repeats" in judged["reason"]

    def test_a_pair_the_second_read_disputes_is_kept(self, staged, tmp_path):
        table = _table()
        table[("acceptance", "DeleteTests", 2)] = _answer(
            "DeleteTests",
            table[("acceptance", "DeleteTests")]["tests"],
            [_repeat("deletes", "deletes", there=("count acl.owners",)), _repeat("reads", None)],
        )
        reader = FakeReader(table, Saved(tmp_path / "saved.json"))

        review = review_records(staged, CONTRACT, reader)

        [entry] = review["repeats"]["integration"]
        assert {t["test"]: t["verdict"] for t in entry["tests"]}["deletes"] == KEEP

    def test_a_test_that_leaves_the_partition_header_out_is_kept_and_says_why(
        self, staged, tmp_path
    ):
        table = _table()
        first = table[("integration", "TestDelete")]
        bare = _record("deletes", calls=[_call(partition="none")])
        table[("integration", "TestDelete")] = {**first, "tests": [bare, *first["tests"][1:]]}
        reader = FakeReader(table, Saved(tmp_path / "saved.json"))

        review = review_records(staged, CONTRACT, reader)

        [entry] = review["repeats"]["integration"]
        found = {t["test"]: (t["verdict"], t["lost"]) for t in entry["tests"]}
        assert found["deletes"] == (
            KEEP,
            "The reference test differs on the data-partition-id header.",
        )
        assert found["own"] == (KEEP, "Everything: no reference test sends this request.")

    def test_a_read_that_drops_checks_is_outvoted_by_a_third(self, staged, tmp_path):
        full = ("status", "field version", "field branch")
        table = _table()
        short = table[("integration", "TestDelete")]
        whole = {**short, "tests": [_record("deletes", checks=full), *short["tests"][1:]]}
        table[("integration", "TestDelete", 2)] = whole
        table[("integration", "TestDelete", 3)] = whole
        reader = FakeReader(table, Saved(tmp_path / "saved.json"))

        review = review_records(staged, CONTRACT, reader)

        assert [(r.suite, r.cls) for r in reader.asked if r.round == 3] == [
            ("integration", "TestDelete")
        ]
        assert review["records"]["integration"]["TestDelete.deletes"]["checks"] == list(full)
        rows = {row["id"]: row["suites"] for row in review["rows"]}
        assert rows["DELETE /records/{id} :: 204"]["integration"] == {
            "grade": 2,
            "tests": ["TestDelete.deletes"],
        }

    def test_a_test_only_the_first_read_calls_silent_is_not(self, staged, tmp_path):
        table = _table()
        first = table[("integration", "TestDelete")]
        runs = {**first, "tests": [*first["tests"][:2], _record("own")]}
        silent = {**first, "tests": [*first["tests"][:2], _record("own", runs="empty")]}
        table[("integration", "TestDelete", 1)] = silent
        table[("integration", "TestDelete", 2)] = runs
        table[("integration", "TestDelete", 3)] = runs
        reader = FakeReader(table, Saved(tmp_path / "saved.json"))

        review = review_records(staged, CONTRACT, reader)

        [entry] = review["repeats"]["integration"]
        assert {t["test"]: t["verdict"] for t in entry["tests"]}["own"] == KEEP
        assert review["silent"] == {"integration": ["TestDelete.silent"]}

    def test_a_test_the_first_read_sees_running_is_never_outvoted_into_silence(
        self, staged, tmp_path
    ):
        table = _table()
        first = table[("integration", "TestDelete")]
        silent = {**first, "tests": [*first["tests"][:2], _record("own", runs="empty")]}
        table[("integration", "TestDelete", 2)] = silent
        table[("integration", "TestDelete", 3)] = silent
        reader = FakeReader(table, Saved(tmp_path / "saved.json"))

        review = review_records(staged, CONTRACT, reader)

        [entry] = review["repeats"]["integration"]
        assert {t["test"]: t["verdict"] for t in entry["tests"]}["own"] == KEEP
        assert entry["group"] == KEEP
        assert review["records"]["integration"]["TestDelete.own"]["runs"] == "empty"

    def test_a_test_only_the_third_read_sees_running_is_kept(self, staged, tmp_path):
        table = _table()
        first = table[("integration", "TestDelete")]
        silent = [*first["tests"][:2], _record("own", runs="empty")]
        table[("integration", "TestDelete", 1)] = {**first, "tests": silent}
        table[("integration", "TestDelete", 2)] = {
            **first,
            "tests": [_record("deletes", checks=("status", "field id")), *silent[1:]],
        }
        table[("integration", "TestDelete", 3)] = first
        reader = FakeReader(table, Saved(tmp_path / "saved.json"))

        review = review_records(staged, CONTRACT, reader)

        [entry] = review["repeats"]["integration"]
        assert {t["test"]: t["verdict"] for t in entry["tests"]}["own"] == KEEP

    @pytest.mark.parametrize("later", ["both", "second", "neither"])
    def test_a_test_the_first_read_leaves_out_is_kept(self, staged, tmp_path, later):
        table = _table()
        whole = table[("integration", "TestDelete")]
        short = {**whole, "tests": whole["tests"][:2], "repeats": whole["repeats"][:1]}
        assert shape_errors(short) == []
        table[("integration", "TestDelete", 1)] = short
        table[("integration", "TestDelete", 2)] = short if later == "neither" else whole
        table[("integration", "TestDelete", 3)] = whole if later == "both" else short
        reader = FakeReader(table, Saved(tmp_path / "saved.json"))

        review = review_records(staged, CONTRACT, reader)

        [entry] = review["repeats"]["integration"]
        assert {t["test"]: t["verdict"] for t in entry["tests"]}["own"] == KEEP
        assert entry["group"] == KEEP
        assert ("TestDelete.own" in review["records"]["integration"]) == (later == "both")
        rows = {row["id"]: row["suites"] for row in review["rows"]}
        found = rows["DELETE /records/{id} :: 204"]["integration"]["tests"]
        assert ("TestDelete.own" in found) == (later == "both")

    def test_reads_that_only_name_a_field_differently_are_not_read_a_third_time(
        self, staged, tmp_path
    ):
        table = _table()
        first = table[("acceptance", "DeleteTests")]
        reads = _record(
            "reads", calls=[_call(verb="GET", status=(200,))], checks=("field records.id",)
        )
        table[("acceptance", "DeleteTests", 2)] = {**first, "tests": [first["tests"][0], reads]}
        reader = FakeReader(table, Saved(tmp_path / "saved.json"))

        review_records(staged, CONTRACT, reader)

        assert {r.round for r in reader.asked} == {1, 2}

    def test_without_a_client_map_no_test_is_called_covered(self, staged, tmp_path):
        (staged["acceptance"].root / "pom.xml").write_text(
            "<os-core-test.version>0.0.1</os-core-test.version>"
        )
        reader = FakeReader(_table(), Saved(tmp_path / "saved.json"))

        review = review_records(staged, CONTRACT, reader)

        [entry] = review["repeats"]["integration"]
        assert COVERED not in {t["verdict"] for t in entry["tests"]}
        assert review["unmapped"] == {"acceptance": "0.0.1"}

    def test_an_unread_class_keeps_its_tests_and_the_rest_stands(self, staged, tmp_path):
        table = _table()
        table[("acceptance", "DeleteTests")] = None
        reader = FakeReader(table, Saved(tmp_path / "saved.json"))

        review = review_records(staged, CONTRACT, reader)

        [entry] = review["repeats"]["integration"]
        assert {t["verdict"] for t in entry["tests"]} <= {KEEP, SENDS_NOTHING}
        assert review["unread"] == {"acceptance": ["DeleteTests"]}
        assert "integration" in review["records"]

    def test_without_the_reference_suite_there_are_records_and_no_repeats(self, staged, tmp_path):
        alone = {"integration": staged["integration"]}
        reader = FakeReader(_table(), Saved(tmp_path / "saved.json"))

        review = review_records(alone, CONTRACT, reader)

        assert review["repeats"] == {} and review["records"]["integration"]
        assert reader.asked == [Read("integration", "TestDelete")]


class TestSaved:
    def test_an_answer_is_saved_owner_only_and_found_again_by_its_digest(self, tmp_path):
        path = tmp_path / "cache" / "storage.json"
        answer = _answer("C", [_record("t")], [_repeat("t", None)])

        Saved(path).put("k", Read("acceptance", "C"), answer)

        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert Saved(path).get("k") == answer
        assert Saved(path).get("other") is None

    def test_prune_keeps_what_this_review_used(self, tmp_path):
        path = tmp_path / "storage.json"
        answer = _answer("C", [_record("t")], [_repeat("t", None)])
        first = Saved(path)
        first.put("old", Read("acceptance", "Old"), answer)
        second = Saved(path)
        second.put("new", Read("acceptance", "C"), answer)

        second.prune()

        assert set(json.loads(path.read_text())["entries"]) == {"new"}

    def test_a_saved_read_is_not_read_again(self, staged, tmp_path, monkeypatch):
        answer = json.dumps(_table()[("acceptance", "DeleteTests")])
        ran = []

        def run_process(cmd, **kwargs):
            ran.append(kwargs["cwd"])
            return subprocess.CompletedProcess(cmd, 0, answer, "")

        monkeypatch.setattr(suite_records, "run_process", run_process)
        read = Read("acceptance", "DeleteTests")
        for _ in range(2):
            reader = Reader(["copilot"], "COPILOT_HOME", Saved(tmp_path / "s.json"), "m", "e")
            reader.run([read], staged, CONTRACT)
            assert (reader.answers[read] or {}).get("class") == "DeleteTests"

        assert len(ran) == 1

    def test_an_answer_out_of_shape_is_read_again_then_left_unread(
        self, staged, tmp_path, monkeypatch
    ):
        ran = []

        def run_process(cmd, **kwargs):
            ran.append(kwargs["env"]["COPILOT_HOME"])
            return subprocess.CompletedProcess(cmd, 0, '{"tests": "one"}', "")

        monkeypatch.setattr(suite_records, "run_process", run_process)
        lines = []
        reader = Reader(
            ["copilot"], "COPILOT_HOME", Saved(tmp_path / "s.json"), "m", "e", lines.append
        )
        read = Read("acceptance", "DeleteTests")

        reader.run([read], staged, CONTRACT)

        assert len(ran) == suite_records.ATTEMPTS and reader.answers[read] is None
        assert "not a list" in reader.failures[read]
        assert "unread, " in lines[0] and reader.failures[read] in lines[0]

    def test_a_token_in_a_refused_answer_never_reaches_the_reason(
        self, staged, tmp_path, monkeypatch
    ):
        token = "Bearer abcdefgh12345678"
        test = {"test": "t", "runs": "yes", "intent": "x", "flags": [], "weak": "", "calls": []}
        test["checks"] = [{"what": "x", "in": f"Authorization: {token}"}]
        answer = {"tests": [test], "repeats": [], "not_compared": [], "twin_only": []}

        def run_process(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 0, json.dumps(answer), "")

        monkeypatch.setattr(suite_records, "run_process", run_process)
        lines = []
        saved = Saved(tmp_path / "s.json")
        reader = Reader(["copilot"], "COPILOT_HOME", saved, "m", "e", lines.append, redactor())
        read = Read("acceptance", "DeleteTests")

        reader.run([read], staged, CONTRACT)

        assert "check" in reader.failures[read]
        assert "abcdefgh12345678" not in reader.failures[read] + lines[0]


class TestClosing:
    def test_a_gap_that_lists_a_row_some_test_reaches_is_dropped(self):
        ran = {"acceptance": {"DeleteTests.deletes": "passed"}}
        answer = json.dumps(
            {
                "summary": "Deletes are checked.",
                "findings": [
                    {
                        "title": "One version",
                        "severity": "medium",
                        "suite": "acceptance",
                        "detail": "Deletes one version.",
                        "tests": ["DeleteTests.deletes", "Ghost.test"],
                    }
                ],
                "gaps": [
                    {"text": "No test checks a 401.", "rows": ["DELETE /records/{id} :: 204"]},
                    {"text": "No test reads a 404.", "rows": ["GET /records/{id} :: 404"]},
                    "Nothing checks paging.",
                ],
            }
        )

        closing = parse_closing(answer, ran, {"DELETE /records/{id} :: 204"}, ())

        assert closing["gaps"] == [
            {"text": "No test reads a 404.", "rows": ["GET /records/{id} :: 404"]},
            {"text": "Nothing checks paging.", "rows": []},
        ]
        assert closing["dropped_gaps"] == 1
        assert closing["findings"][0]["tests"] == ["DeleteTests.deletes"]
        assert closing["unrecognized"] == 1


class TestReviewSuites:
    def test_junit_suites_are_read_by_class_and_written_up_from_the_records(
        self, tmp_path, monkeypatch
    ):
        source = tmp_path / "checkout"
        _java(source, "p/DeleteTests.java", "package p;\nclass DeleteTests {}")
        facts = _facts("DeleteTests", "deletes", "reads")
        bundle = tmp_path / "bundle"
        add_suite(bundle, "acceptance", source, facts, {"arguments": ["test"], "callers": {}})
        monkeypatch.setattr(suite_review.shutil, "which", lambda name: "/bin/" + name)
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
        records = json.dumps(_table()[("acceptance", "DeleteTests")])
        closing = json.dumps({"summary": "Deletes are checked.", "findings": [], "gaps": []})

        def run_process(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 0, records, "")

        def run_command(cmd, **kwargs):
            assert (Path(kwargs["cwd"]) / "records" / "acceptance.json").is_file()
            return subprocess.CompletedProcess(cmd, 0, closing, "")

        monkeypatch.setattr(suite_records, "run_process", run_process)
        monkeypatch.setattr(suite_review, "run_command", run_command)

        review = review_suites(
            bundle, {"acceptance": facts}, {"rows": CONTRACT}, (), service="storage"
        )

        assert review["kind"] == "records" and review["summary"] == "Deletes are checked."
        assert review["reads"] == 1 and review["repeats"] == {}
        assert review["determination"]["suites"] == ["acceptance"]
        assert Path(review["saved"]) == tmp_path / "cache" / "spi" / "test-records" / "storage.json"
        assert "full_records" not in review
