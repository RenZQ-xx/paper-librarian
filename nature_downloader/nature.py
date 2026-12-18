import re
from urllib.parse import urljoin

from playwright.sync_api import Page

from .access import Evidence
from .resolver import Article, nature_path
from .pdf_viewer import read_native_pdf_retrying


PDF_LABEL = re.compile(r"^(Download|View) PDF(?: full text)?$", re.IGNORECASE)
INSTITUTION_LABEL = "Access through your institution"
PREVIEW_LABEL = re.compile(r"This is a preview of subscription content", re.IGNORECASE)


def read_nature_pdf(page,link,article,verification_timeout,*,metrics=None,timeouts=None):
    expected=f'/articles/{article.id}.pdf'
    def matches(url):return nature_path(url)==expected
    return read_native_pdf_retrying(page,link,article.publisher,matches_pdf=matches,matches_delivery=matches,
        verification_timeout=verification_timeout,metrics=metrics,timeouts=timeouts)


class NatureAdapter:
    login_instructions = "请在论文页点击 Access through your institution，手动完成认证。"

    def open_login(self,page):
        entries=page.get_by_role('link',name=INSTITUTION_LABEL,exact=True).or_(page.get_by_role('button',name=INSTITUTION_LABEL,exact=True))
        for entry in entries.all():
            if entry.is_visible():entry.click(timeout=10000);return

    def inspect(self, page: Page, article: Article) -> Evidence:
        access_meta = page.locator('meta[name="access"]').evaluate_all(
            "(nodes) => nodes[0]?.content || ''"
        )
        main = page.locator("main")
        institution = page.get_by_role("link", name=INSTITUTION_LABEL, exact=True).or_(
            page.get_by_role("button", name=INSTITUTION_LABEL, exact=True)
        )
        pdf_controls = page.get_by_role("link", name=PDF_LABEL).or_(
            page.get_by_role("button", name=PDF_LABEL)
        ).all()
        pdf_button = next((button for button in pdf_controls if button.is_visible()), None)
        candidates = page.locator('meta[name="citation_pdf_url"]').evaluate_all(
            "(nodes) => nodes.map(node => node.content)"
        )
        for control in pdf_controls:
            href = control.get_attribute("href", timeout=1000)
            if href:
                candidates.append(href)

        for candidate in candidates:
            url = urljoin(page.url, candidate)
            if nature_path(url) == f"/articles/{article.id}.pdf":
                break
        else:
            url = None

        if pdf_button is not None:
            href = pdf_button.get_attribute("href", timeout=1000)
            if href:
                href = urljoin(page.url, href)
                if nature_path(href) != f"/articles/{article.id}.pdf":
                    pdf_button = None

        return Evidence(
            access_meta=access_meta.strip().lower(),
            open_access_badge=any(badge.is_visible() for badge in main.get_by_text("Open access", exact=True).all()),
            preview=any(label.is_visible() for label in main.get_by_text(PREVIEW_LABEL).all()),
            institution_entry=any(link.is_visible() for link in institution.all()),
            pdf_url=url,
            pdf_button=pdf_button,
        )
