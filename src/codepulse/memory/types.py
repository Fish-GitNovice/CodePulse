from dataclasses import dataclass
from enum import StrEnum


class NoteType(StrEnum):
    USER_PREFERENCE = "user_preference"
    CORRECTION_FEEDBACK = "correction_feedback"
    PROJECT_KNOWLEDGE = "project_knowledge"
    REFERENCE_MATERIAL = "reference_material"


@dataclass(frozen=True)
class Note:
    type: NoteType
    title: str
    slug: str
    content: str
    filename: str = ""
    created: object = None
    updated: object = None


@dataclass(frozen=True)
class UpdateAction:
    action: str
    level: str = ""
    type: str = ""
    title: str = ""
    slug: str = ""
    content: str = ""
    filename: str = ""

