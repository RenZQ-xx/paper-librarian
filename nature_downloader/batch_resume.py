"""Resume only intact, previously verified PDFs and honor server cooldowns."""
import hashlib
from datetime import datetime,timedelta,timezone
from pathlib import Path
from time import monotonic
from .resolver import TaskError
from .validator import validate_pdf

PUBLICATION_FIELDS = ("source", "source_url", "version", "arxiv_version", "withdrawn_version", "history_url")


def publication_info(metrics):
    return {k: metrics[k] for k in PUBLICATION_FIELDS if k in metrics}

def reusable_items(prior: dict,urls: list[str],output_dir: Path) -> dict[int,dict]:
    records=prior.get('results',[])
    if not isinstance(records,list):return {}
    previous={r['url'].casefold():r for r in records if isinstance(r,dict) and isinstance(r.get('url'),str)
              and r.get('status')=='ok' and isinstance(r.get('metrics'),dict)}
    if prior.get("publisher") == "Trusted PDF":
        from .trusted_pdf import legacy_archive
        for old, record in list(previous.items()):
            if target := legacy_archive(old):
                previous.setdefault(target.casefold(), record)
    result={};root=output_dir.resolve()
    for index,url in enumerate(urls,1):
        item=previous.get(url.casefold())
        if item is None:continue
        started=monotonic()
        try:
            path=Path(item['path']).resolve();expected=item.get('metrics',{}).get('pdf_sha256')
            if path.parent!=root or path.suffix.casefold()!='.pdf' or not expected:continue
            data=path.read_bytes()
            if hashlib.sha256(data).hexdigest()!=expected:continue
            pages=validate_pdf(data)
        except (KeyError,TypeError,ValueError,OSError,TaskError):continue
        duration=round(monotonic()-started,6)
        metrics={k:v for k,v in item.get('metrics',{}).items() if k in {'article_url','article_doi','pdf_sha256'}}
        metrics.update(resume_validation_seconds=duration,pdf_pages=pages)
        metrics.update(publication_info(item["metrics"]))
        result[index]=dict(index=index,url=url,status='ok',path=str(path),metrics=metrics,
            elapsed_seconds=0,reused_existing_pdf=True,attempts=[dict(phase='resume',status='ok',elapsed_seconds=duration)])
    return result

def retry_deadline(prior: dict) -> datetime | None:
    values=[]
    try:
        if prior.get('retry_not_before_utc'):
            values.append(datetime.fromisoformat(prior['retry_not_before_utc']))
        if prior.get('finished_at_utc'):
            finished=datetime.fromisoformat(prior['finished_at_utc'])
            for item in prior.get('results',[]):
                seconds=item.get('retry_after_seconds')
                if item.get('code')=='rate_limited' and isinstance(seconds,int) and seconds>=0:
                    values.append(finished+timedelta(seconds=seconds))
    except (ValueError,TypeError,AttributeError):return None
    return max(v for v in values if v.tzinfo is not None) if any(v.tzinfo is not None for v in values) else None
