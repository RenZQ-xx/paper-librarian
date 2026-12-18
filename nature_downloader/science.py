import re
from time import monotonic
from urllib.parse import urljoin

from playwright.sync_api import Page

from .access import Access, Evidence, detect_access, visible_controls
from .resolver import Article, science_path


PDF_LABEL = re.compile(r"^(?:(?:Download|View) )?PDF$", re.IGNORECASE)
LOGIN_LABEL = re.compile(
    r"^((?:Get|Check) access|Institutional (?:log in|login)|(?:Log in|Sign in) via your institution|via (?:Shibboleth|OpenAthens))$",
    re.IGNORECASE,
)
RESTRICTED = re.compile(r"^(?:Log in|Sign in) to view the full text\.?$", re.IGNORECASE)
OPEN_ACCESS = re.compile(r"^Open access$", re.IGNORECASE)


class ScienceAdapter:
    login_instructions = (
        "请在论文页点击 Check Access 或 Get Access，再选择学校提供的机构登录方式。"
        "若登录后回到 Science 首页，请在当前标签页重新打开原论文，或在终端按回车。"
    )

    def inspect(self, page: Page, article: Article) -> Evidence:
        deadline = monotonic() + 12
        while True:
            evidence = self._inspect_current(page, article)
            if detect_access(evidence) is not Access.UNKNOWN or monotonic() >= deadline:
                return evidence
            page.wait_for_timeout(100)

    def _inspect_current(self, page: Page, article: Article) -> Evidence:
        expected_pdf = f"/doi/pdf/10.1126/{article.id}"
        # DOMContentLoaded can precede Science's entitlement/PDF controls.
        official = page.locator(f'a[href*="{expected_pdf}"]')
        citation_urls = page.locator('meta[name="citation_pdf_url"]').evaluate_all(
            "(nodes) => nodes.map(node => node.content)"
        )
        pdf_button = None
        for control in visible_controls(page, PDF_LABEL):
            href = control.get_attribute("href", timeout=1000)
            if href:
                url = urljoin(page.url, href)
                if (science_path(url) or "").lower() != expected_pdf:
                    continue
                citation_urls.append(url)
            if pdf_button is None:
                pdf_button = control

        # The PDF anchor can be visible before its accessible label hydrates.
        # Its verified official article-specific href is sufficient evidence.
        if pdf_button is None:
            for control in official.all():
                href = control.get_attribute("href", timeout=1000)
                if (
                    control.is_visible() and control.is_enabled() and href
                    and (science_path(urljoin(page.url, href)) or "").lower() == expected_pdf
                ):
                    pdf_button = control
                    citation_urls.append(urljoin(page.url, href))
                    break

        pdf_url = None
        for candidate in citation_urls:
            url = urljoin(page.url, candidate)
            if (science_path(url) or "").lower() == expected_pdf:
                pdf_url = url
                break

        login_entry = bool(visible_controls(page, LOGIN_LABEL))
        restricted = any(label.is_visible() for label in page.get_by_text(RESTRICTED).all())
        return Evidence(
            access_meta="",
            open_access_badge=any(
                label.is_visible()
                for label in page.locator("main, article").get_by_text(OPEN_ACCESS).all()
            ),
            preview=login_entry or restricted,
            institution_entry=login_entry,
            pdf_url=pdf_url,
            pdf_button=pdf_button,
        )
