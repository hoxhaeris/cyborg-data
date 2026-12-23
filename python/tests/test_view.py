"""The schema 1.0 view over the fixture publications in orgdata-contract (OCPCRT-1042)."""

import json
import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest
from orgdata_contract.cookbook import publication_dir
from orgdata_contract.publication import MANIFEST_FILE, ElementStatus

from orgdatacore.view import Direction, ErrorCode, View, ViewError

SHARED_ORG = "shared-org"
EVALUATION_TIME = datetime(2026, 10, 1, tzinfo=UTC)


def open_view(revision: str = "a", variant: str = "full") -> View:
    return View.open(
        publication_dir(SHARED_ORG, revision, variant), evaluation_time=EVALUATION_TIME
    )


def ids(items: list) -> list[str]:
    return [item.id for item in items]


def code(error: pytest.ExceptionInfo[ViewError]) -> str:
    return error.value.code


class TestFullVariant:
    view = open_view()

    def test_meta_reports_the_execution_context(self) -> None:
        meta = self.view.meta
        assert (meta.publication_id, meta.variant, meta.source) == (
            "shared-org-a",
            "full",
            "indexed",
        )
        assert meta.evaluation_time == EVALUATION_TIME
        assert meta.registry_version == self.view.schema().registry_version
        assert [o.source.value for o in meta.observations] == ["git", "ldap"]

    def test_entities_by_id_and_by_name(self) -> None:
        alpha = self.view.get("id:team-alpha")
        assert alpha is not None and (alpha.type, alpha.attributes["name"]) == (
            "team",
            "Alpha",
        )
        assert self.view.get("id:team-nobody") is None
        assert ids(self.view.find("team", "Beta")) == ["id:team-beta"]
        assert ids(self.view.entities("component", where={"kind": "system"})) == [
            "id:component-legacy-batch",
            "id:component-widget-api",
            "id:component-widget-ui",
        ]

    def test_two_roles_are_two_assignments_and_one_effective_member(self) -> None:
        links = self.view.related("id:team-beta", "role_holder")
        assert [(link.id, link.attributes["role"]) for link in links] == [
            ("ldap:bob", "manager"),
            ("ldap:bob", "team_lead"),
        ]
        assert ids(self.view.related("id:team-beta", "effective_member")) == [
            "ldap:bob"
        ]

    def test_a_filter_on_a_role_and_a_list_attribute(self) -> None:
        assert ids(
            self.view.related(
                "id:team-gamma", "role_holder", where={"role": "team_lead"}
            )
        ) == ["ldap:erin"]
        inputs = self.view.related(
            "id:component-widget-ui", "related_component", where={"types": "input"}
        )
        assert ids(inputs) == ["id:component-widget-api"]

    def test_relations_read_from_either_end(self) -> None:
        owners = self.view.related(
            "id:component-widget-api", "owns", direction=Direction.IN
        )
        assert ids(owners) == ["id:team-alpha", "id:team-beta"]
        assert ids(
            self.view.related("ldap:bob", "effective_member", direction="in")
        ) == [
            "id:team-beta",
            "id:team-eng-everyone",
        ]

    def test_closure_over_parent(self) -> None:
        assert ids(self.view.descendants("id:org-engineering")) == [
            "id:team-alpha",
            "id:team-beta",
            "id:team-gamma",
        ]
        assert ids(self.view.ancestors("id:team-gamma")) == ["id:org-engineering"]

    def test_context_keeps_the_declaring_entity(self) -> None:
        rows = [
            (item.name, item.types, item.source.id)
            for item in self.view.context("id:team-gamma")
        ]
        assert rows == [
            ("Engineering handbook", ("operating_model",), "id:org-engineering"),
            ("Gamma tracker", ("work_tracking_process",), "id:team-gamma"),
        ]

    def test_check_agrees_with_related_for_every_pair(self) -> None:
        entities = ids(self.view.entities("team")) + ids(self.view.entities("org"))
        principals = [
            p
            for t in ("employee", "bot", "external")
            for p in ids(self.view.entities(t))
        ]
        for relation in ("people_member", "role_holder", "effective_member"):
            for source in entities:
                related = set(ids(self.view.related(source, relation)))
                assert {
                    p for p in principals if self.view.check(source, relation, p)
                } == related

    def test_unknown_elements_and_unfilterable_attributes_are_errors(self) -> None:
        with pytest.raises(ViewError) as unknown:
            self.view.related("id:team-alpha", "reports_to")
        assert code(unknown) == ErrorCode.UNKNOWN_ELEMENT
        with pytest.raises(ViewError) as unfilterable:
            self.view.related(
                "id:team-beta", "role_holder", where={"descriptions": "x"}
            )
        assert code(unfilterable) == ErrorCode.NOT_FILTERABLE


class TestPiiFreeVariant:
    view = open_view(variant="pii_free")

    def test_organizational_data_is_served(self) -> None:
        assert ids(self.view.related("id:team-gamma", "owns")) == [
            "id:component-widget-ui"
        ]
        assert self.view.get("gh:9001") is not None

    @pytest.mark.parametrize(
        "relation", ["people_member", "role_holder", "effective_member"]
    )
    def test_person_valued_relations_are_withheld_not_empty(
        self, relation: str
    ) -> None:
        assert self.view.status(relation) is ElementStatus.REDACTED
        with pytest.raises(ViewError) as withheld:
            self.view.related("id:team-alpha", relation)
        assert code(withheld) == ErrorCode.REDACTED

    def test_a_person_is_out_of_scope_rather_than_absent(self) -> None:
        with pytest.raises(ViewError) as withheld:
            self.view.get("ldap:alice")
        assert code(withheld) == ErrorCode.REDACTED


def copy_publication(tmp_path: Path) -> Path:
    target = tmp_path / "full"
    shutil.copytree(publication_dir(SHARED_ORG, "a", "full"), target)
    return target


def test_a_changed_byte_fails_verification(tmp_path: Path) -> None:
    directory = copy_publication(tmp_path)
    core = directory / "core.jsonl"
    core.write_text(core.read_text().replace("Alpha", "Alfa"))
    with pytest.raises(ViewError) as tampered:
        View.open(directory)
    assert code(tampered) == ErrorCode.INTEGRITY


def test_a_newer_primitive_version_is_refused(tmp_path: Path) -> None:
    directory = copy_publication(tmp_path)
    manifest = json.loads((directory / MANIFEST_FILE).read_text())
    manifest["primitive_version"] = 2
    (directory / MANIFEST_FILE).write_text(json.dumps(manifest))
    with pytest.raises(ViewError) as refused:
        View.open(directory)
    assert code(refused) == ErrorCode.INCOMPATIBLE_PUBLICATION


def test_a_current_read_captures_its_evaluation_time_once() -> None:
    view = View.open(publication_dir(SHARED_ORG, "a", "full"))
    assert view.meta.evaluation_time == view.meta.evaluation_time
    assert view.meta.evaluation_time.tzinfo is UTC
