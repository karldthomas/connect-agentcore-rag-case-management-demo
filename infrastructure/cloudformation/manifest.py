"""Deployment manifest parsing and dependency selection."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml


@dataclass(frozen=True)
class StackDefinition:
    id: str
    template: Path
    depends_on: tuple[str, ...]


class Manifest:
    def __init__(self, root: Path, payload: dict[str, Any]) -> None:
        self.root = root
        self.name = str(payload.get("name") or "horizon-residential")
        self.stack_name_pattern = str(payload.get("stack_name_pattern") or "{name}-{environment}-{id}")
        self.stacks = tuple(
            StackDefinition(
                id=str(item["id"]),
                template=(root / str(item["template"])).resolve(),
                depends_on=tuple(str(dep) for dep in item.get("depends_on", [])),
            )
            for item in payload.get("stacks", [])
        )
        self._by_id = {stack.id: stack for stack in self.stacks}
        if len(self._by_id) != len(self.stacks):
            raise ValueError("deployment manifest contains duplicate stack IDs")
        self._validate_dependencies()

    def _validate_dependencies(self) -> None:
        for stack in self.stacks:
            missing = [dependency for dependency in stack.depends_on if dependency not in self._by_id]
            if missing:
                raise ValueError(f"stack {stack.id} depends on unknown stacks: {missing}")
        self.ordered()

    def stack(self, stack_id: str) -> StackDefinition:
        try:
            return self._by_id[stack_id]
        except KeyError as exc:
            raise ValueError(f"unknown stack: {stack_id}") from exc

    def ordered(self) -> tuple[str, ...]:
        remaining = {stack.id: set(stack.depends_on) for stack in self.stacks}
        ordered: list[str] = []
        while remaining:
            ready = sorted(stack_id for stack_id, deps in remaining.items() if not deps)
            if not ready:
                raise ValueError("deployment manifest contains a dependency cycle")
            for stack_id in ready:
                ordered.append(stack_id)
                remaining.pop(stack_id)
                for deps in remaining.values():
                    deps.discard(stack_id)
        return tuple(ordered)

    def selected(self, stack_id: str | None = None, start_stack: str | None = None) -> tuple[str, ...]:
        ordered = self.ordered()
        if stack_id and start_stack:
            raise ValueError("--stack and --from are mutually exclusive")
        if stack_id:
            self.stack(stack_id)
            return (stack_id,)
        if start_stack:
            self.stack(start_stack)
            return tuple(value for value in ordered if ordered.index(value) >= ordered.index(start_stack))
        return ordered

    def dependencies(self, stack_id: str) -> tuple[str, ...]:
        return self.stack(stack_id).depends_on

    def stack_name(self, environment: str, stack_id: str, release_id: str | None = None) -> str:
        return self.stack_name_pattern.format(
            name=self.name,
            environment=environment,
            id=stack_id,
            release_id=release_id or "local",
        )


def load_manifest(path: Path) -> Manifest:
    payload = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(payload, dict):
        raise ValueError("deployment manifest must contain a mapping")
    return Manifest(path.parent, payload)
