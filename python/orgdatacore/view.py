"""Read schema 1.0 publications through the registry descriptor they carry (OCPCRT-1042).

A view holds one variant of one publication in memory. Every operation is driven by the
publication's descriptor, so a reader released before an element was registered still reads it.
Readers derive exactly two kinds of relation: the union of named relations and the closure of
one relation. Everything else, such as exclusions and context inheritance, is settled by the
producer.

    view = View.open(Path("publications/shared-org-a/full"))
    [link.id for link in view.related("id:team-alpha", "effective_member")]

Needs the `view` extra.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType

from orgdata_contract.descriptor import Descriptor, EntityType, Relation
from orgdata_contract.publication import (
    MANIFEST_FILE,
    DatasetHeader,
    ElementStatus,
    FileEntry,
    Manifest,
    SourceObservation,
    sha256,
)
from pydantic import JsonValue

from ._exceptions import OrgDataError

SUPPORTED_PRIMITIVE_VERSION = 1
INDEXED = "indexed"
# The attribute find() matches, in order of preference, for types that declare one of them.
NAME_ATTRIBUTES = ("name", "display_name", "key")
ANCESTOR = "ancestor"


class Direction(StrEnum):
    OUT = "out"
    IN = "in"


class ErrorCode(StrEnum):
    REDACTED = "REDACTED"
    NOT_PRODUCED = "NOT_PRODUCED"
    UNKNOWN_ELEMENT = "UNKNOWN_ELEMENT"
    NOT_FILTERABLE = "NOT_FILTERABLE"
    INTEGRITY = "INTEGRITY"
    INCOMPATIBLE_PUBLICATION = "INCOMPATIBLE_PUBLICATION"


class ViewError(OrgDataError):
    """An operation a view cannot answer, with a stable code."""

    def __init__(self, code: ErrorCode, message: str) -> None:
        self.code = code.value
        super().__init__(f"{code.value}: {message}")


@dataclass(frozen=True)
class Record:
    """An entity: its namespaced ID, its registered type and the attributes this variant carries."""

    id: str
    type: str
    attributes: Mapping[str, JsonValue]


@dataclass(frozen=True)
class Link:
    """One assignment read from one end: the entity at the other end and the assignment's attributes."""

    relation: str
    entity: Record
    attributes: Mapping[str, JsonValue]

    @property
    def id(self) -> str:
        return self.entity.id

    @property
    def type(self) -> str:
        return self.entity.type


@dataclass(frozen=True)
class ContextItem:
    """An item of an entity's resolved context, with the entity that declares it."""

    name: str
    types: tuple[str, ...]
    inheritance: str
    source: Record
    url: str | None = None
    description: str | None = None
    owner: str | None = None


@dataclass(frozen=True)
class ExecutionContext:
    """What every answer from a view is computed under."""

    publication_id: str
    variant: str
    source: str
    evaluation_time: datetime
    registry_version: str
    observations: tuple[SourceObservation, ...]


@dataclass(frozen=True)
class _Edge:
    other: int
    attributes: Mapping[str, JsonValue]
    key: tuple[str, ...]


def _verified(directory: Path, entry: FileEntry) -> bytes:
    content = (directory / entry.path).read_bytes()
    if len(content) != entry.size or sha256(content) != entry.sha256:
        raise ViewError(
            ErrorCode.INTEGRITY, f"{entry.path} does not match its manifest entry"
        )
    return content


def _matches(
    attributes: Mapping[str, JsonValue], where: Mapping[str, JsonValue]
) -> bool:
    """Every predicate holds: equal to a scalar attribute, or contained in a list attribute."""
    for name, wanted in where.items():
        value = attributes.get(name)
        if not (value == wanted or (isinstance(value, list) and wanted in value)):
            return False
    return True


class View:
    """One variant of one publication, answering generic and named operations."""

    def __init__(
        self,
        manifest: Manifest,
        descriptor: Descriptor,
        statuses: Mapping[str, ElementStatus],
        records: list[Record],
        edges: Mapping[str, Mapping[Direction, Mapping[int, list[_Edge]]]],
        evaluation_time: datetime,
    ) -> None:
        self._manifest = manifest
        self._descriptor = descriptor
        self._statuses = statuses
        self._records = records
        self._ordinals = {record.id: ordinal for ordinal, record in enumerate(records)}
        self._edges = edges
        self._evaluation_time = evaluation_time

    @classmethod
    def open(cls, directory: Path, *, evaluation_time: datetime | None = None) -> View:
        """Load a variant directory, verifying every file against its manifest.

        A current read captures its evaluation time once, so a page sequence stays stable.
        """
        manifest = Manifest.model_validate_json(
            (directory / MANIFEST_FILE).read_bytes()
        )
        descriptor = Descriptor.model_validate_json(
            _verified(directory, manifest.descriptor)
        )
        if manifest.primitive_version > SUPPORTED_PRIMITIVE_VERSION:
            raise ViewError(
                ErrorCode.INCOMPATIBLE_PUBLICATION,
                f"primitive version {manifest.primitive_version} is newer than {SUPPORTED_PRIMITIVE_VERSION}",
            )
        if needs_validity := sorted(
            name for name, r in descriptor.relations.items() if r.validity
        ):
            raise ViewError(
                ErrorCode.INCOMPATIBLE_PUBLICATION,
                f"validity filtering is not supported yet, needed by {', '.join(needs_validity)}",
            )

        statuses: dict[str, ElementStatus] = {}
        records: list[Record] = []
        rows: list[list[JsonValue]] = []
        for artifact in manifest.artifacts:
            header_line, *lines = _verified(directory, artifact).decode().splitlines()
            header = DatasetHeader.model_validate_json(header_line)
            if (header.dataset, header.variant) != (artifact.dataset, manifest.variant):
                raise ViewError(
                    ErrorCode.INTEGRITY,
                    f"{artifact.path} holds {header.dataset} for {header.variant}",
                )
            statuses.update(header.status)
            for line in lines:
                value = json.loads(line)
                if isinstance(value, dict):
                    records.append(
                        Record(
                            value["id"], value["type"], MappingProxyType(value["attrs"])
                        )
                    )
                else:
                    rows.append(value)
        records.sort(key=lambda record: record.id)
        edges = cls._index(descriptor, records, rows)
        return cls(
            manifest,
            descriptor,
            statuses,
            records,
            edges,
            evaluation_time or datetime.now(UTC),
        )

    @staticmethod
    def _index(
        descriptor: Descriptor, records: list[Record], rows: Iterable[list[JsonValue]]
    ) -> dict[str, dict[Direction, dict[int, list[_Edge]]]]:
        """Both directions of every stored relation, ordered by related entity ID, then assignment key."""
        ordinals = {record.id: ordinal for ordinal, record in enumerate(records)}
        edges: dict[str, dict[Direction, dict[int, list[_Edge]]]] = {}
        for row in rows:
            relation, source, target, *rest = row
            attributes = rest[0] if rest else {}
            if not isinstance(relation, str) or not isinstance(attributes, dict):
                raise ViewError(ErrorCode.INTEGRITY, f"malformed assignment {row!r}")
            ends = (ordinals.get(str(source)), ordinals.get(str(target)))
            if ends[0] is None or ends[1] is None:
                raise ViewError(
                    ErrorCode.INTEGRITY,
                    f"{relation} {source} -> {target} references a missing entity",
                )
            definition = descriptor.relations.get(relation)
            if definition is None:
                raise ViewError(
                    ErrorCode.INTEGRITY,
                    f"{relation} is not in the publication's descriptor",
                )
            key = tuple(str(attributes.get(name)) for name in definition.instance_key)
            frozen = MappingProxyType(attributes)
            by_direction = edges.setdefault(
                relation, {Direction.OUT: {}, Direction.IN: {}}
            )
            by_direction[Direction.OUT].setdefault(ends[0], []).append(
                _Edge(ends[1], frozen, key)
            )
            by_direction[Direction.IN].setdefault(ends[1], []).append(
                _Edge(ends[0], frozen, key)
            )
        for by_direction in edges.values():
            for adjacency in by_direction.values():
                for edge_list in adjacency.values():
                    edge_list.sort(key=lambda edge: (records[edge.other].id, edge.key))
        return edges

    @property
    def meta(self) -> ExecutionContext:
        return ExecutionContext(
            publication_id=self._manifest.publication_id,
            variant=self._manifest.variant,
            source=INDEXED,
            evaluation_time=self._evaluation_time,
            registry_version=self._manifest.registry_version,
            observations=self._manifest.sources,
        )

    def schema(self) -> Descriptor:
        """The descriptor this publication was produced under, which describes the data."""
        return self._descriptor

    def status(self, element: str) -> ElementStatus:
        """Whether this variant carries an element. A derived relation needs every relation it derives from."""
        if element in self._statuses:
            return self._statuses[element]
        relation = self._descriptor.relations.get(element)
        if relation is not None and relation.derivation is not None:
            derivation = relation.derivation
            inputs = derivation.union or (
                (derivation.closure,) if derivation.closure else ()
            )
            statuses = {self.status(name) for name in inputs}
            for blocking in (ElementStatus.REDACTED, ElementStatus.NOT_PRODUCED):
                if blocking in statuses:
                    return blocking
            return ElementStatus.PRESENT
        if not self._registered(element):
            raise ViewError(ErrorCode.UNKNOWN_ELEMENT, f"{element} is not registered")
        return ElementStatus.NOT_PRODUCED

    def get(self, entity_id: str) -> Record | None:
        """The entity with this ID, or None when this variant holds the whole collection and it is absent."""
        ordinal = self._ordinals.get(entity_id)
        if ordinal is not None:
            return self._records[ordinal]
        namespace = entity_id.partition(":")[0]
        for name, entity_type in sorted(self._descriptor.entity_types.items()):
            if entity_type.namespace == namespace:
                self._require(name)
        return None

    def find(self, entity_type: str, name: str) -> list[Record]:
        """Entities of a type by name. Names repeat for some types, so this returns a list."""
        definition = self._entity_type(entity_type)
        attribute = next(
            (a for a in NAME_ATTRIBUTES if a in definition.attributes), None
        )
        if attribute is None:
            raise ViewError(
                ErrorCode.UNKNOWN_ELEMENT, f"{entity_type} declares no name attribute"
            )
        return self.entities(entity_type, where={attribute: name})

    def entities(
        self, entity_type: str, where: Mapping[str, JsonValue] | None = None
    ) -> list[Record]:
        """Entities of a type, by ID, that meet every predicate on filterable attributes."""
        definition = self._entity_type(entity_type)
        for name in where or {}:
            attribute = definition.attributes.get(name)
            if attribute is None:
                raise ViewError(
                    ErrorCode.UNKNOWN_ELEMENT, f"{entity_type}.{name} is not registered"
                )
            if not attribute.filterable:
                raise ViewError(
                    ErrorCode.NOT_FILTERABLE, f"{entity_type}.{name} is not filterable"
                )
            self._require(f"{entity_type}.{name}")
        return [
            r
            for r in self._records
            if r.type == entity_type and _matches(r.attributes, where or {})
        ]

    def related(
        self,
        entity_id: str,
        relation: str,
        direction: Direction | str = Direction.OUT,
        where: Mapping[str, JsonValue] | None = None,
    ) -> list[Link]:
        """Assignments of a relation from one end, ordered by related entity ID, then assignment key.

        A union yields each related entity once, and a closure every entity it reaches.
        """
        definition = self._relation(relation)
        self._require(relation)
        for name in where or {}:
            attribute = definition.attributes.get(name)
            if attribute is None:
                raise ViewError(
                    ErrorCode.UNKNOWN_ELEMENT, f"{relation}.{name} is not registered"
                )
            if not attribute.filterable:
                raise ViewError(
                    ErrorCode.NOT_FILTERABLE, f"{relation}.{name} is not filterable"
                )
            self._require(f"{relation}.{name}")
        ordinal = self._ordinals.get(entity_id)
        if ordinal is None:
            self.get(entity_id)
            return []
        links = self._links(relation, definition, ordinal, Direction(direction))
        return [link for link in links if _matches(link.attributes, where or {})]

    def check(self, source: str, relation: str, target: str) -> bool:
        """True exactly when target appears in related(source, relation)."""
        return any(link.id == target for link in self.related(source, relation))

    def descendants(self, entity_id: str) -> list[Record]:
        """Every entity below one, through any number of parent links."""
        return [link.entity for link in self.related(entity_id, ANCESTOR, Direction.IN)]

    def ancestors(self, entity_id: str) -> list[Record]:
        return [
            link.entity for link in self.related(entity_id, ANCESTOR, Direction.OUT)
        ]

    def context(self, entity_id: str) -> list[ContextItem]:
        """An entity's resolved context from the root down, each item with the entity that declares it."""
        record = self.get(entity_id)
        if record is None:
            return []
        self._require(f"{record.type}.resolved_context")
        declared = record.attributes.get("resolved_context")
        if not isinstance(declared, list):
            raise ViewError(
                ErrorCode.INTEGRITY, f"{entity_id} has a malformed resolved context"
            )
        items: list[ContextItem] = []
        for item in declared:
            if not isinstance(item, dict):
                raise ViewError(
                    ErrorCode.INTEGRITY, f"{entity_id} has a malformed context item"
                )
            source = self.get(str(item["source"]))
            if source is None:
                raise ViewError(
                    ErrorCode.INTEGRITY, f"{entity_id} names a missing context source"
                )
            codes = item["types"]
            items.append(
                ContextItem(
                    name=str(item["name"]),
                    types=tuple(str(code) for code in codes)
                    if isinstance(codes, list)
                    else (),
                    inheritance=str(item["inheritance"]),
                    source=source,
                    url=_optional_text(item.get("url")),
                    description=_optional_text(item.get("description")),
                    owner=_optional_text(item.get("owner")),
                )
            )
        return items

    def _registered(self, element: str) -> bool:
        owner, _, attribute = element.partition(".")
        definition: EntityType | Relation | None = self._descriptor.entity_types.get(
            owner
        )
        if definition is None:
            definition = self._descriptor.relations.get(owner)
        return definition is not None and (
            not attribute or attribute in definition.attributes
        )

    def _entity_type(self, name: str) -> EntityType:
        definition = self._descriptor.entity_types.get(name)
        if definition is None:
            raise ViewError(ErrorCode.UNKNOWN_ELEMENT, f"{name} is not registered")
        self._require(name)
        return definition

    def _relation(self, name: str) -> Relation:
        definition = self._descriptor.relations.get(name)
        if definition is None:
            raise ViewError(ErrorCode.UNKNOWN_ELEMENT, f"{name} is not registered")
        return definition

    def _require(self, element: str) -> None:
        status = self.status(element)
        if status is ElementStatus.REDACTED:
            raise ViewError(
                ErrorCode.REDACTED,
                f"{element} is withheld from the {self._manifest.variant} variant",
            )
        if status is ElementStatus.NOT_PRODUCED:
            raise ViewError(
                ErrorCode.NOT_PRODUCED, f"{element} is not produced in this publication"
            )

    def _links(
        self, relation: str, definition: Relation, ordinal: int, direction: Direction
    ) -> list[Link]:
        derivation = definition.derivation
        if derivation is None:
            edges = self._edges.get(relation, {}).get(direction, {}).get(ordinal, [])
            return [
                Link(relation, self._records[edge.other], edge.attributes)
                for edge in edges
            ]
        if derivation.union:
            reached = {
                link.id: link.entity
                for name in derivation.union
                for link in self._links(name, self._relation(name), ordinal, direction)
            }
        else:
            reached = self._closure(derivation.closure or "", ordinal, direction)
        empty: Mapping[str, JsonValue] = MappingProxyType({})
        return [
            Link(relation, reached[entity_id], empty) for entity_id in sorted(reached)
        ]

    def _closure(
        self, relation: str, ordinal: int, direction: Direction
    ) -> dict[str, Record]:
        reached: dict[str, Record] = {}
        pending = [ordinal]
        while pending:
            for edge in (
                self._edges.get(relation, {}).get(direction, {}).get(pending.pop(), [])
            ):
                record = self._records[edge.other]
                if record.id not in reached:
                    reached[record.id] = record
                    pending.append(edge.other)
        return reached


def _optional_text(value: JsonValue) -> str | None:
    return str(value) if value is not None else None
