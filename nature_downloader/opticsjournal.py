import re
from urllib.parse import urljoin, urlsplit

from playwright.sync_api import Page

from .access import Evidence, visible_controls
from .resolver import Article, JQO_DOI_PATH, TaskError

PDF_CONTROL = re.compile(r"^(?:Get PDF|PDF 全文|PDF全文)$", re.IGNORECASE)
LOGIN_CONTROL = re.compile(r"^登录$")
GUEST = re.compile(r"游客[，,]\s*您好")


class OpticsJournalAdapter:
    login_instructions = "请在中国光学期刊网登录。登录成功后，若页面没有自动继续，请回到原论文。"

    def open_login(self, page: Page) -> None:
        choices = visible_controls(page, LOGIN_CONTROL)
        if choices:
            choices[0].click(timeout=6000)

    def inspect(self, page: Page, article: Article) -> Evidence:
        metadata = page.locator(
            'meta[name="citation_doi"], meta[name="citation_pdf_url"], '
            'meta[name="citation_fulltext_world_readable"]'
        ).evaluate_all(
            '(nodes) => Object.fromEntries(nodes.map(node => [node.name, node.content]))'
        )
        doi = metadata.get("citation_doi", "").strip().casefold().removeprefix("doi:").strip()
        if not JQO_DOI_PATH.fullmatch("/" + doi):
            raise TaskError("原文页未标示有效的《量子光学学报》 DOI。")

        pdf = urljoin(page.url, metadata.get("citation_pdf_url", ""))
        target = urlsplit(pdf)
        same_article_pdf = (
            target.scheme == "https"
            and target.netloc == urlsplit(page.url).netloc
            and target.path.casefold() == f"/articles/getarticlepdf/{article.id}"
        )
        readable = metadata.get("citation_fulltext_world_readable", "").casefold() == "true"
        if not (readable and same_article_pdf and visible_controls(page, PDF_CONTROL)):
            raise TaskError("原文页未显示可公开访问的同篇 PDF。")
        guest = page.get_by_text(GUEST).first.is_visible()
        return Evidence(
            access_meta="",
            open_access_badge=not guest,
            preview=guest,
            institution_entry=guest,
            pdf_url=None if guest else pdf,
            pdf_button=None,
        )
