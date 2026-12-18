"""Validate PDFs from an official publisher ZIP; never trust archive filenames.

Archive validation is independent of the browser UI. Bulk UI is not enabled in
the Agent entry point until its actual publisher delivery has been verified.
"""
import html
import re
import unicodedata
from io import BytesIO
from pathlib import Path
from zipfile import BadZipFile,ZipFile
from pypdf import PdfReader
from .downloader import save_pdf
from .resolver import SD_PII, TaskError
from .validator import validate_pdf

def select_bulk_articles(page,piis: list[str]) -> None:
    """Use the visible checkbox label, preserving the site's own selection events."""
    wanted=set(piis)
    if not wanted or any(not isinstance(pii, str) or not SD_PII.fullmatch(pii) for pii in wanted):
        raise TaskError('ScienceDirect 批量选择需要合法 PII。')
    for pii in wanted:
        node=page.locator(f'input[type=checkbox][id="{pii}"]')
        if node.count()!=1 or not node.is_enabled() or not node.is_visible():
            raise TaskError('官方搜索结果未提供全部目标的可选条目，未启动批量下载。')
    states=page.locator('input[type=checkbox]').evaluate_all('(nodes)=>nodes.map(n=>({id:n.id,checked:n.checked}))')
    for state in states:
        pii=state['id']
        if not SD_PII.fullmatch(pii):continue
        expected=pii in wanted
        if state['checked']==expected:continue
        node=page.locator(f'input[type=checkbox][id="{pii}"]')
        label=page.locator(f'label[for="{pii}"]').filter(visible=True)
        if not label.count():
            label=page.locator('label').filter(has=page.locator(f'input[id="{pii}"]')).filter(visible=True)
        if label.count():label.first.click(timeout=5000)
        else:node.set_checked(expected,timeout=5000)
        if node.is_checked()!=expected:
            raise TaskError('ScienceDirect 可见控件尚未完成目标勾选，未启动批量下载。')

def _normalize(value: str) -> str:
    text=unicodedata.normalize('NFKC',re.sub(r'<[^>]*>','',html.unescape(value))).casefold()
    return ''.join(c for c in text if c.isalnum())

def save_bulk_archive(data: bytes,articles: list[dict],output_dir: Path) -> dict:
    if (any(not isinstance(row.get('pii'),str) or not SD_PII.fullmatch(row['pii']) for row in articles)
        or len({row['doi'].casefold() for row in articles})!=len(articles)
        or len({row['pii'] for row in articles})!=len(articles)):
        raise TaskError('ScienceDirect 批量目标需要互不重复的 DOI 和合法 PII。')
    results={row['doi'].casefold():dict(url=row['input'],doi=row['doi'],status='missing') for row in articles}
    ignored=0
    try:
        with ZipFile(BytesIO(data)) as archive:
            for member in archive.infolist():
                if member.is_dir() or not member.filename.casefold().endswith('.pdf'):continue
                payload=archive.read(member)
                try:
                    pages=validate_pdf(payload)
                    reader=PdfReader(BytesIO(payload))
                    text=_normalize(' '.join(page.extract_text() or '' for page in reader.pages[:2]))
                except (TaskError,KeyError,TypeError,ValueError,NotImplementedError):
                    ignored+=1;continue
                matches=[row for row in articles if _normalize(row['doi']) in text or
                         (row.get('title') and _normalize(row['title']) in text)]
                if len(matches)!=1:
                    ignored+=1;continue
                row=matches[0];key=row['doi'].casefold()
                if results[key]['status']=='ok':
                    ignored+=1;continue
                metrics=dict(delivery='sciencedirect_official_bulk_zip',identity_confirmed=True,pdf_pages=pages)
                path=save_pdf(payload,output_dir,'sciencedirect-'+row['pii'],metrics=metrics)
                results[key].update(status='ok',path=str(path.resolve()),metrics=metrics)
    except (BadZipFile,OSError,RuntimeError):
        raise TaskError('ScienceDirect 批量交付不是可读取的 ZIP 文件。') from None
    return dict(downloaded=sum(r['status']=='ok' for r in results.values()),total=len(articles),
                ignored_pdf_members=ignored,results=list(results.values()))

def save_bulk_delivery(data: bytes,articles: list[dict],output_dir: Path) -> dict:
    """The official one-article control can deliver PDF instead of a ZIP."""
    if data.startswith(b'%PDF-'):
        container=BytesIO()
        with ZipFile(container,'w') as archive:archive.writestr('publisher-original.pdf',data)
        result=save_bulk_archive(container.getvalue(),articles,output_dir)
        for item in result['results']:
            if item['status']=='ok':item['metrics']['delivery']='sciencedirect_official_bulk_pdf'
        return result
    return save_bulk_archive(data,articles,output_dir)
