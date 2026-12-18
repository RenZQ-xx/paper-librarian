import re
from urllib.parse import urljoin

from playwright.sync_api import Page

from .access import Evidence, visible_controls
from .browser import visit
from .resolver import Article, pnas_path


PDF_LABEL = re.compile(r"^(?:PDF )?(?:(?:Download|View) )?PDF$", re.IGNORECASE)
LOGIN_LABEL = re.compile(
    r"^\s*(?:Institutional (?:login|sign in)|(?:Log in|Sign in) via your institution|Access through your institution)\s*$",
    re.IGNORECASE,
)
RESTRICTED = re.compile(
    r"^\s*(?:Get full access to this article|Purchase this article to access the full text)\.?\s*$|"
    r"You do not (?:currently )?have access to this (?:article|content)|"
    r"^(?:Log in|Sign in) to (?:view|access) (?:the )?full text\.?$",
    re.IGNORECASE,
)
PUBLIC_ACCESS = re.compile(r"^(?:Open|Free) Access$", re.IGNORECASE)


class PNASAdapter:
    login_instructions = (
        "请使用 PNAS 页面上的 Institutional Login 完成机构认证。"
        "若登录后未返回原论文，请在当前标签页重新打开原论文，或在终端按回车。"
    )

    @staticmethod
    def institution_url(page: Page) -> str | None:
        # The publisher sometimes renders the link inside an inert panel.
        links = page.locator('a[href*="/action/ssostart"]:visible').filter(has_text=LOGIN_LABEL)
        for href in links.evaluate_all("els => els.map(el => el.href)"):
            if pnas_path(href) == "/action/ssostart":
                return href
        return None

    def open_login(self, page: Page) -> None:
        url = self.institution_url(page)
        if url:
            visit(page, url)

    def inspect(self, page: Page, article: Article) -> Evidence:
        expected_pdf = f"/doi/pdf/10.1073/{article.id}"
        expected_viewer = f"/doi/epdf/10.1073/{article.id}"
        pdf_candidates = page.locator('meta[name="citation_pdf_url"]').evaluate_all(
            "nodes => nodes.map(node => node.content)"
        )
        download_button = None
        viewer = None
        for control in visible_controls(page, PDF_LABEL):
            href = control.get_attribute("href", timeout=1000)
            if not href:
                continue
            url = urljoin(page.url, href)
            path = (pnas_path(url) or "").lower().rstrip("/")
            if path == expected_pdf:
                pdf_candidates.append(url)
                download_button = control
                break
            if path == expected_viewer and viewer is None:
                viewer = control

        pdf_url = None
        for candidate in pdf_candidates:
            url = urljoin(page.url, candidate)
            if (pnas_path(url) or "").lower().rstrip("/") == expected_pdf:
                pdf_url = url
                break

        public_badge = any(label.is_visible() for label in page.get_by_text(PUBLIC_ACCESS).all())
        restricted = any(label.is_visible() for label in page.get_by_text(RESTRICTED).all())
        login_entry = self.institution_url(page) is not None or bool(visible_controls(page, LOGIN_LABEL))
        pdf_button = download_button or (viewer if pdf_url is not None else None)
        return Evidence(
            access_meta="",
            open_access_badge=public_badge,
            preview=restricted or (login_entry and pdf_button is None and not public_badge),
            institution_entry=login_entry,
            pdf_url=pdf_url,
            pdf_button=pdf_button,
        )
