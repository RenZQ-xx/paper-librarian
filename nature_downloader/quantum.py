import re
from urllib.parse import urljoin

from playwright.sync_api import Page

from .access import Evidence, visible_controls
from .resolver import Article, quantum_path

FULL_TEXT_PDF = re.compile(r"^Get full text pdf$", re.IGNORECASE)


class QuantumAdapter:
    def inspect(self, page: Page, article: Article) -> Evidence:
        expected_path = f"/papers/{article.id}/pdf"
        pdf_url = None
        for link in visible_controls(page, FULL_TEXT_PDF):
            href = link.get_attribute("href", timeout=1000)
            if not href:
                continue
            url = urljoin(page.url, href)
            if (quantum_path(url) or "").rstrip("/").lower() == expected_path:
                pdf_url = url
                break
        return Evidence(
            access_meta="",
            open_access_badge=pdf_url is not None,
            preview=False,
            institution_entry=False,
            pdf_url=pdf_url,
            pdf_button=None,
        )
