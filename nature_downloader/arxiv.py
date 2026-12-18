import logging
import re
from urllib.parse import urljoin, urlsplit

from playwright.sync_api import Page

from .access import Evidence
from .resolver import ARXIV_VERSION, Article, TaskError, arxiv_id, arxiv_matches


class ArxivWithdrawn(TaskError):
    code = "arxiv_withdrawn"


def check_withdrawal(page, identifier, metrics):
    # Only arXiv status notices, never a keyword match in the paper or comments.
    notices = " ".join(page.locator(".error").all_text_contents())
    notices = " ".join(notices.casefold().split())
    newer = "a newer version of this paper has been withdrawn" in notices
    current = any(s.strip().casefold() == "withdrawn" for s in page.locator(".full-text li").all_text_contents())
    current = current or (not newer and "this paper has been withdrawn" in notices)
    if not (newer or current):
        return
    base = ARXIV_VERSION.sub("", identifier)
    version = ARXIV_VERSION.search(identifier)
    history = page.locator(".submission-history").inner_text() if page.locator(".submission-history").count() else ""
    entries = re.findall(r"\[v(\d+)\]([^\[]*)", history, re.I)
    withdrawn = [int(n) for n, line in entries if "(withdrawn)" in line.lower()]
    details = {"withdrawn_version": f"v{max(withdrawn)}"} if withdrawn else {}
    if newer and version and not current and int(version[0][1:]) not in withdrawn:
        details.update(version="arxiv_history", arxiv_version=version[0])
        logging.getLogger(__name__).warning("arXiv｜新版已撤回，按明确请求获取历史版本 %s。", version[0])
        if metrics is not None:
            metrics.update(details)
        return
    message = "arXiv 当前版本已撤回，未自动替换为历史版。"
    if current and withdrawn:
        prior = [int(n) for n, _ in entries if int(n) < max(withdrawn) and int(n) not in withdrawn]
        if prior:
            candidate = f"{base}v{max(prior)}"
            links = page.locator(".submission-history a[href]").evaluate_all("els=>els.map(a=>a.href)")
            if any(arxiv_id(url) == candidate for url in links):
                details["history_url"] = f"https://arxiv.org/abs/{candidate}"
                message += "可单独核对 " + details["history_url"]
    if metrics is not None:
        metrics.update(details)
    logging.getLogger(__name__).warning("arXiv｜%s · %s", identifier, message)
    raise ArxivWithdrawn(message)


class ArxivAdapter:
    def inspect(self, page: Page, article: Article, *, metrics=None) -> Evidence:
        identifier = arxiv_id(article.url)
        if identifier:
            check_withdrawal(page, identifier, metrics)
        links = page.locator("a.download-pdf[href]")
        for link in links.all():
            href = link.get_attribute("href", timeout=1200)
            pdf_url = urljoin(page.url, href or "")
            pdf_id = arxiv_id(pdf_url)
            if (
                identifier and pdf_id and urlsplit(pdf_url).path.startswith("/pdf/")
                and arxiv_matches(identifier, pdf_id)
            ):
                return Evidence("", True, False, False, pdf_url, None)
        raise TaskError("arXiv 摘要页没有交付与请求版本相符的 PDF 链接。")
