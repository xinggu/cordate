"""Trusted identities. Model-controlled arguments must never construct these."""

from __future__ import annotations
from dataclasses import dataclass, field, asdict
from typing import Any, Mapping


@dataclass(frozen=True)
class Principal:
    project_id: str
    node_id: str
    role_id: str
    instance_id: str | None = None
    execution_id: str | None = None
    kind: str = "instance"
    subject_id: str | None = None
    permission_layers: tuple[dict, ...] = field(default_factory=tuple)
    selected_materials: list[dict] | None = None
    config_version: str | None = None
    admin: bool = False

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "Principal":
        data = dict(value)
        data["permission_layers"] = tuple(data.get("permission_layers", ()))
        return cls(**data)

    @property
    def actor_id(self) -> str:
        return self.instance_id or self.subject_id or self.node_id
