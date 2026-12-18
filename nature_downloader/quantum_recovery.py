"""Optional public author copies after a Quantum connection failure."""
import json
from http.client import HTTPException
import logging
from urllib.parse import urlsplit
from urllib.request import urlopen

from playwright.sync_api import Error

from .batch import execute_batch
from .resolver import (DOI_HOSTS, QUANTUM_DOI_PATH, TaskError, arxiv_id, quantum_article_id)
from .batch_resume import reusable_items

log = logging.getLogger(__name__)
CONNECTION = {"network_timeout", "network_connection_error", "quantum_unreachable"}


def journal_doi(url):
    parts = urlsplit(url)
    key = quantum_article_id(url)
    if key:
        return "10.22331/" + key
    if parts.netloc.lower() in DOI_HOSTS and QUANTUM_DOI_PATH.fullmatch(parts.path):
        return parts.path[1:].casefold()


def public_copy(doi):
    # A registry result is only a candidate. Never follow an arbitrary target.
    with urlopen("https://api.openalex.org/works/https://doi.org/" + doi, timeout=9) as response:
        data = json.load(response)
    if not isinstance(data, dict) or str(data.get("doi")).casefold() != "https://doi.org/" + doi:
        return None
    ids = set()
    for item in data.get("locations") or []:
        if not isinstance(item,dict):
            continue
        url = item.get("pdf_url")
        if isinstance(url,str) and url.startswith("https://arxiv.org/pdf/"):
            identifier = arxiv_id(url)
            if identifier:
                ids.add(identifier)
    if len(ids)==1:
        return "https://arxiv.org/abs/" + ids.pop()


def _accept(row, record):
    row.update(status="ok", fallback_url=record["url"], version="arxiv_author",
               path=record["path"], primary_code=row.pop("code", "previous_network_failure"))
    if record.get("reused_existing_pdf"):
        row["reused"] = True


def restore(rows, root):
    path = root/"platforms"/"Quantum"/"arXiv"
    try:
        prior = json.loads((path/"batch-results.json").read_text("utf8"))
        if prior.get("publisher")!="arXiv":
            return
        records = {x["metrics"]["article_doi"]:x for x in prior["results"]
                   if x.get("status")=="ok" and x.get("metrics",{}).get("article_doi")}
    except (OSError,ValueError,KeyError,TypeError,AttributeError):
        return
    for row in rows:
        key = journal_doi(row["url"])
        if row["status"]!="pending" or key not in records:
            continue
        entry = records[key]
        if not arxiv_id(entry["url"]):
            continue
        valid = reusable_items({"results":[entry]},[entry["url"]],path)
        if valid:
            _accept(row,valid[1])


def recover(rows, root, sessions, dashboard, save, cancel, interval):
    if any(r.get("code") in {"access_denied","browser_verification_required","rate_limited",
                             "authentication_required"} for r in rows):
        return
    candidates = [r for r in rows if r.get("code") in CONNECTION and r["status"]=="error"]
    if not candidates:
        return
    report = dashboard.report
    report.update(phase="downloading", current_platform="Quantum", author_copy=True)
    save()
    # Only the public DOI is submitted. arXiv must independently confirm it.
    selected, expected = [], {}
    for row in candidates:
        cancel()
        doi = journal_doi(row["url"])
        if not doi:
            continue
        report["current_index"] = row["index"]
        save()
        try:
            url = public_copy(doi)
        except (OSError,ValueError,HTTPException) as exc:
            log.warning("Quantum｜公开索引查询失败 %s",type(exc).__name__)
            if getattr(exc, "code", None) in (401,403,429):
                break
            continue
        if url and url not in expected:
            expected[url] = doi
            selected.append(row)
    if not selected:
        report.pop("author_copy",None)
        return
    log.info("Quantum｜%d 篇有 arXiv 候选，逐篇核对期刊 DOI，单列作者版。",len(selected))
    cancel()
    try:
        ctx = sessions.get("arXiv")
        def notify(index,status):
            row = selected[index-1]
            if status is None:
                report["current_index"] = row["index"]
                dashboard.watch(ctx,row)
            else:
                dashboard.done(ctx,row,status)

        code, _, result = execute_batch(list(expected),root/"platforms"/"Quantum"/"arXiv",None,
            resume=True,context=ctx,planned_platform="arXiv",expected_dois=expected,
            min_article_interval=interval,control_dir=root,on_article=notify)
        for entry in result["results"]:
            row = selected[entry["index"]-1]
            if entry["status"]=="ok" and entry["metrics"].get("article_doi")==journal_doi(row["url"]):
                _accept(row,entry)
            else:
                row["fallback_code"] = entry.get("code")
        if code==130:
            raise KeyboardInterrupt
    except (TaskError,Error,OSError) as exc:
        log.warning("Quantum｜作者版未完成 %s，保留期刊原始错误。",type(exc).__name__)
    finally:
        for row in selected:
            dashboard.delivered.pop(row["index"],None)
        report.pop("author_copy",None)
        save()
