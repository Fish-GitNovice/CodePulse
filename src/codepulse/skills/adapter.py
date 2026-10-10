"""Small prompt-facing adapters that keep the prompt package decoupled."""
from dataclasses import dataclass

from .active import ActiveSkills
from .catalog import Catalog


@dataclass(frozen=True, slots=True)
class PromptItem:
    name: str
    description: str


@dataclass(frozen=True, slots=True)
class PromptEntry:
    name: str
    body: str


def catalog_to_prompt_items(catalog: Catalog) -> list[PromptItem]:
    return [PromptItem(name, description) for name, description in catalog.to_prompt_items()]


def active_to_prompt_entries(active: ActiveSkills) -> list[PromptEntry]:
    return [PromptEntry(entry.name, entry.body) for entry in active.snapshot()]
