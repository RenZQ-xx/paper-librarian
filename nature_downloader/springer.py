import re
from urllib.parse import urljoin

from playwright.sync_api import Page

from .tabs import auxiliary_page
from .access import Evidence
from .resolver import Article, TaskError, springer_doi, springer_path
from .pdf_viewer import read_native_pdf_retrying


PDF_LABEL = re.compile(r"^(Download|View) PDF$", re.IGNORECASE)
INSTITUTION_LABEL = re.compile(r"^(Log in via an institution|Access through your institution)$", re.IGNORECASE)
SUBSCRIPTION_PREVIEW = re.compile(r"^This is a preview of subscription content", re.IGNORECASE)


def read_springer_pdf(page,link,article,verification_timeout,*,metrics=None,timeouts=None):
    expected=f'/content/pdf/{springer_doi(article.url)}.pdf'
    def matches(url):return (springer_path(url) or '').casefold()==expected

    def open_pdf():
        # A target=_blank download may arrive before Chromium exposes the popup.
        # Create the tab first so the native reader has a download listener.
        url = urljoin(page.url, link.get_attribute("href") or "")
        if not matches(url):
            raise TaskError("Springer PDF 链接与原 DOI 不符。")
        tab = auxiliary_page(page)
        tab.goto(url, referer=page.url, wait_until="domcontentloaded", timeout=30000)

    activate = open_pdf if getattr(page.context, "_paper_multi", False) is True else None
    return read_native_pdf_retrying(page,link,article.publisher,matches_pdf=matches,matches_delivery=matches,
        verification_timeout=verification_timeout,metrics=metrics,timeouts=timeouts,activate=activate)


class SpringerAdapter:
    login_instructions = "请在 Springer Nature Link 论文页点击 Log in via an institution，完成机构登录。"

    def open_login(self,page):
        entries=page.get_by_role('link',name=INSTITUTION_LABEL).or_(page.get_by_role('button',name=INSTITUTION_LABEL))
        for entry in entries.all():
            if entry.is_visible():entry.click(timeout=10000);return

    def inspect(self, page: Page, article: Article) -> Evidence:
        expected_pdf = f"/content/pdf/{springer_doi(article.url)}.pdf"
        access = page.locator('meta[name="access"]').evaluate_all("(nodes) => nodes[0]?.content || ''")
        institutions = page.get_by_role("link", name=INSTITUTION_LABEL).or_(
            page.get_by_role("button", name=INSTITUTION_LABEL)
        )
        chapter = springer_path(article.url).lower().startswith("/chapter/")
        # The prominent button can be the entire book. The chapter's own
        # inline link has a different label, and must match the full DOI below.
        pdf_links = (page.locator('a[href*="/content/pdf/" i]') if chapter
                     else page.get_by_role("link", name=PDF_LABEL)).all()
        pdf_url = None
        pdf_button = None
        for link in pdf_links:
            if not link.is_visible() or not link.is_enabled(timeout=1000):
                continue
            href = link.get_attribute("href", timeout=1000)
            if href:
                candidate = urljoin(page.url, href)
                if (springer_path(candidate) or "").lower() == expected_pdf:
                    pdf_url, pdf_button = candidate, link
                    break
        if pdf_url is None and not chapter:
            metadata = page.locator('meta[name="citation_pdf_url"]').evaluate_all(
                "(nodes) => nodes.map(node => node.content)"
            )
            for value in metadata:
                candidate = urljoin(page.url, value)
                if (springer_path(candidate) or "").lower() == expected_pdf:
                    pdf_url = candidate
                    break
        return Evidence(
            access_meta=access.strip().lower(),
            open_access_badge=page.get_by_text("You have full access to this open access article", exact=True).first.is_visible(),
            preview=any(label.is_visible() for label in page.get_by_text(SUBSCRIPTION_PREVIEW).all()),
            institution_entry=any(entry.is_visible() for entry in institutions.all()),
            pdf_url=pdf_url,
            pdf_button=pdf_button,
        )
