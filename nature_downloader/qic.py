from urllib.parse import urljoin, urlsplit

from playwright.sync_api import Page

from .access import Evidence
from .resolver import Article, TaskError, qic_doi


class QICAdapter:
    def inspect(self, page: Page, article: Article) -> Evidence:
        doi = qic_doi(article.url)
        metadata = page.locator(
            'meta[name="citation_doi"], meta[name="citation_pdf_url"]'
        ).evaluate_all(
            '(nodes) => Object.fromEntries(nodes.map(node => [node.name, node.content]))'
        )
        if not doi or metadata.get("citation_doi", "").strip().casefold() != doi:
            raise TaskError("Quantum Information & Computation 论文页 DOI 与请求不一致。")

        pdf = urljoin(page.url, metadata.get("citation_pdf_url", ""))
        target = urlsplit(pdf)
        valid_pdf = (
            target.scheme == "https"
            and target.netloc == urlsplit(page.url).netloc
            and target.path.casefold() == f"/download/article/{doi}.pdf"
        )
        licensed = page.locator(
            'a[href^="https://creativecommons.org/licenses/"]'
        ).count() > 0
        if not (licensed and valid_pdf):
            raise TaskError("未找到同一 DOI 的开放获取 PDF。")
        return Evidence(
            access_meta="",
            open_access_badge=True,
            preview=False,
            institution_entry=False,
            pdf_url=pdf,
            pdf_button=None,
        )
