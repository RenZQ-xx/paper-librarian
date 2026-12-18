import re
from urllib.parse import urljoin, urlsplit

from playwright.sync_api import Locator, Page

from .access import Evidence, visible_controls
from .pdf_viewer import read_native_pdf_retrying
from .resolver import ACM_HOSTS, Article, TaskError, acm_doi, publisher_path

LOGIN = re.compile(r"^(?:Institutional Login|Sign in via your institution)$", re.IGNORECASE)
RESTRICTED = re.compile(
    r"^(?:You do not have access|Purchase this article|Get Access|Sign in to access)\b", re.IGNORECASE,
)


def _is_pdf(url: str, doi: str) -> bool:
    path = publisher_path(url, ACM_HOSTS)
    return bool(path and path.casefold() == f"/doi/pdf/{doi}")


class ACMAdapter:
    login_instructions = "请使用 ACM Digital Library 的机构登录入口认证，完成后回到原论文。"

    @staticmethod
    def ustc_identity(page: Page) -> bool:
        # ACM shows the institution independently of its personal Sign in button.
        parts = urlsplit(page.url)
        if parts.scheme != "https" or parts.netloc != "dl.acm.org":
            return False
        labels = page.locator("header .institution .institution__name:visible").all_inner_texts()
        return any(" ".join(label.split()).casefold() in {
            "university of science and technology of china",
            "university of science and technology of china (ustc)",
            "中国科学技术大学",
        } for label in labels)

    def inspect(self, page: Page, article: Article) -> Evidence:
        doi = acm_doi(article.url)
        declared = page.locator('meta[name="citation_doi"], meta[name="publication_doi"]').evaluate_all(
            "(nodes) => nodes.map(node => node.content)"
        )
        if not doi or not declared:
            raise TaskError("ACM 原文页没有显示论文 DOI。")
        if any(value.strip().casefold() != doi for value in declared):
            raise TaskError("ACM 原文页 DOI 与论文地址不一致。")

        labels = page.locator("body").inner_text(timeout=5000).splitlines()
        restricted = any(RESTRICTED.match(label.strip()) for label in labels)
        button = None
        if not restricted:
            for control in page.locator('a[href*="/doi/pdf/"]').all():
                href = control.get_attribute("href") or ""
                if control.is_visible() and _is_pdf(urljoin(page.url, href), doi):
                    button = control
                    break
        return Evidence(
            access_meta="",
            open_access_badge=False,
            preview=restricted,
            institution_entry=restricted and (getattr(page.context, "_paper_ustc_shared", False) is True
                                               or bool(visible_controls(page, LOGIN))),
            pdf_url=None,
            pdf_button=button,
        )

    def open_login(self, page: Page) -> None:
        choices = visible_controls(page, LOGIN)
        if choices:
            choices[0].click(timeout=6000)


def read_acm_pdf(
    page: Page, link: Locator, article: Article, verification_timeout: float | None,
    *, metrics: dict | None = None, timeouts: tuple[int, ...] | None = None,
) -> bytes:
    doi = acm_doi(article.url)
    if doi is None:
        raise TaskError("无法确定 ACM PDF 对应的 DOI。")

    def matches(url: str) -> bool:
        return _is_pdf(url, doi)

    return read_native_pdf_retrying(
        page, link, article.publisher, matches_pdf=matches, matches_delivery=matches,
        verification_timeout=verification_timeout, metrics=metrics, timeouts=timeouts,
        use_keyboard=False,
    )
