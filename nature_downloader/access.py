from dataclasses import dataclass
from enum import Enum, auto
from re import Pattern

from playwright.sync_api import Locator, Page


class Access(Enum):
    OPEN = auto()
    AVAILABLE = auto()
    NEEDS_AUTH = auto()
    UNKNOWN = auto()


@dataclass(frozen=True)
class Evidence:
    access_meta: str
    open_access_badge: bool
    preview: bool
    institution_entry: bool
    pdf_url: str | None
    pdf_button: Locator | None
    save_pdf_link: bool = False


def visible_controls(page: Page, label: Pattern[str]) -> list[Locator]:
    controls = page.get_by_role("link", name=label).or_(page.get_by_role("button", name=label))
    return [control for control in controls.all() if control.is_visible() and control.is_enabled()]


def detect_access(evidence: Evidence) -> Access:
    if evidence.preview or evidence.access_meta == "no":
        return Access.NEEDS_AUTH if evidence.institution_entry else Access.UNKNOWN
    if evidence.open_access_badge:
        return Access.OPEN
    if evidence.access_meta == "yes" or evidence.pdf_button is not None:
        return Access.AVAILABLE
    if evidence.institution_entry:
        return Access.NEEDS_AUTH
    return Access.UNKNOWN
