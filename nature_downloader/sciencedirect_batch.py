"""Download selected ScienceDirect papers through the publisher's ZIP UI."""
import html
import json
import logging
import re
import time
from collections import deque
from datetime import datetime,timedelta,timezone
from pathlib import Path
from urllib.parse import urlencode,urlsplit

from playwright.sync_api import Error
from .access import Access,detect_access
from .auth import AuthenticationRequired,wait_for_access
from .batch_resume import reusable_items,retry_deadline
from .batch_policy import BatchSizeExceeded, check_batch_size
from .browser import AccessStopped,BrowserVerificationRequired,browser_session,check_status,visit,wait_for_browser_verification
from .resolver import SD_PII,TaskError,browser_publisher,resolve_input,sciencedirect_pii,identify_article
from .sciencedirect import ScienceDirectAdapter
from .sciencedirect_bulk import save_bulk_delivery,select_bulk_articles
from .sciencedirect_routes import input_doi
from .timing import measure
from .workflow import process_article
from .tabs import prepare_session_tabs

log=logging.getLogger(__name__)

class SearchMissing(TaskError):
    code='bulk_search_missing'

def phrase(row: dict,full: bool=False) -> str:
    title=' '.join(re.sub(r'<[^>]*>','',html.unescape(row['title'])).translate(str.maketrans({'"':' ','“':' ','”':' '})).split())
    words=title.split() if full else title.split()[:6]
    while len(' '.join(words))>148:words.pop()
    if not words:raise TaskError('论文标题无法用于 ScienceDirect 的正式搜索字段。')
    return '"'+' '.join(words)+'"'

def plan_groups(rows: list[dict]) -> list[list[dict]]:
    groups=[];journals={}
    for row in rows:journals.setdefault(row.get('journal'),[]).append(row)
    for journal_rows in journals.values():
        group=[]
        for row in journal_rows:
            candidate=group+[row]
            if group and (len(' OR '.join(phrase(r) for r in candidate))>150 or len(candidate)>21):
                groups.append(group);group=[]
            group.append(row)
        if group:groups.append(group)
    return groups

def load_articles(input_file: Path,metadata_file: Path) -> list[dict]:
    entries=[line.strip() for line in input_file.read_text(encoding='utf-8-sig').splitlines() if line.strip()]
    check_batch_size(entries,publisher='ScienceDirect')
    values=[resolve_input(line) for line in entries]
    metadata=json.loads(metadata_file.read_text(encoding='utf-8'))
    if not values or not isinstance(metadata,list):raise TaskError('ScienceDirect 批量清单或书目元数据为空。')
    articles=[]
    for index,url in enumerate(values,1):
        if browser_publisher(url)!='ScienceDirect':raise TaskError('官方 ZIP 批量入口只接受 ScienceDirect 论文。')
        doi=input_doi(url);pii=sciencedirect_pii(url)
        matches=[r for r in metadata if isinstance(r,dict) and ((doi and str(r.get('doi','')).casefold()==doi) or (pii and r.get('pii')==pii))]
        if (len(matches)!=1 or not isinstance(matches[0].get('title'),str) or not matches[0]['title'].strip()
            or not isinstance(matches[0].get('doi'),str) or not matches[0]['doi'].casefold().startswith('10.1016/')
            or not isinstance(matches[0].get('pii'),str) or not SD_PII.fullmatch(matches[0]['pii'])):
            raise TaskError('每个 ScienceDirect 输入都需要唯一匹配的 DOI、标题和合法 PII 元数据。')
        row=dict(matches[0],index=index,input=url)
        row['article_url']='https://www.sciencedirect.com/science/article/pii/'+row['pii']
        articles.append(row)
    if len({r['doi'].casefold() for r in articles})!=len(articles) or len({r['pii'] for r in articles})!=len(articles):
        raise TaskError('ScienceDirect 批量清单包含重复论文。')
    return articles

class BulkBrowser:
    def __init__(self,context,auth_timeout):
        prepare_session_tabs(context)
        self.context=context;self.page=context.new_page();self.auth_timeout=auth_timeout
        self.denials=[];self.downloads=[];self.pages=[self.page];self.authorized=set()
        self.page.on('download',self.record_download)
        context.on('page',self.watch_page);context.on('response',self.record_response)

    def record_download(self,download):self.downloads.append(download)
    def watch_page(self,page):
        self.pages.append(page);page.on('download',self.record_download)
    def record_response(self,response):
        try:
            host=urlsplit(response.url).hostname or ''
            if (response.frame.page in self.pages and (host=='www.sciencedirect.com' or host.endswith('.sciencedirectassets.com'))
                and response.status in {401,403,429,451} and response.request.resource_type in {'document','xhr','fetch'}
                and response.headers.get('cf-mitigated')!='challenge'):self.denials.append(response)
        except Error:pass
    def check_denial(self):
        if self.denials:
            response=self.denials[-1]
            check_status(response.status,'ScienceDirect 官方批量入口',response_host=urlsplit(response.url).hostname,retry_after=response.headers.get('retry-after'))

    def open_search(self,rows,full=False):
        self.denials=[]
        query=' OR '.join(phrase(r,full) for r in rows)
        params=dict(title=query,show=100)
        url='https://www.sciencedirect.com/search?'+urlencode(params)
        for navigation_attempt in range(2):
            response=self.page.goto(url,wait_until='domcontentloaded',timeout=40000)
            if response.headers.get('cf-mitigated')=='challenge' and self.auth_timeout is not None:
                class SearchTarget:
                    publisher='ScienceDirect'
                    def matches(self,candidate):return urlsplit(candidate).hostname=='www.sciencedirect.com' and urlsplit(candidate).path=='/search'
                wait_for_browser_verification(self.page,SearchTarget(),self.auth_timeout)
            else:check_status(response.status,'ScienceDirect 批量搜索',cf_mitigated=response.headers.get('cf-mitigated'),response_host=urlsplit(response.url).hostname,retry_after=response.headers.get('retry-after'))
            deadline=time.monotonic()+20;landed_home=False
            while time.monotonic()<deadline:
                self.check_denial()
                if urlsplit(self.page.url).path in {'','/'}:
                    landed_home=True;break
                if self.page.locator('input[id="select-all-results"]').is_visible():break
                self.page.wait_for_timeout(150)
            if landed_home and navigation_attempt==0:
                log.info('搜索恢复｜页面返回首页，在原会话恢复一次原检索。')
                continue
            break
        self.check_denial()
        if any(not self.page.locator(f'input[id="{r["pii"]}"]').is_visible() for r in rows):
            raise SearchMissing('官方搜索结果未覆盖全部目标，尚未创建下载任务。')
        for row in rows:
            if row['pii'] in self.authorized:continue
            text = self.page.locator(f'input[id="{row["pii"]}"]').evaluate(
                """(el, {pii, pattern}) => {
                    const valid = new RegExp('^' + pattern + '$');
                    let best = '';
                    for (let n = el.parentElement; n && n !== document.body; n = n.parentElement) {
                        const boxes = [...n.querySelectorAll('input[type=checkbox]')].filter(x => valid.test(x.id));
                        if (boxes.length > 1) break;
                        if (n.querySelector('a[href*="' + pii + '"]')) {
                            best = n.innerText;
                            if (/Full text access|Open access|Open archive/i.test(best)) return best;
                        }
                    }
                    return best;
                }""", {"pii": row['pii'], "pattern": SD_PII.pattern})
            if not re.search(r'Full text access|Open access|Open archive',text,re.I):
                self.authenticate(row)
                return self.open_search(rows,full)
        return url

    def authenticate(self,row):
        adapter=ScienceDirectAdapter();visit(self.page,row['article_url'],verification_timeout=self.auth_timeout)
        article=identify_article(self.page.url)
        article_page=self.page
        evidence=adapter.inspect(self.page,article)
        if detect_access(evidence) not in {Access.OPEN,Access.AVAILABLE}:
            if self.auth_timeout is None:raise AuthenticationRequired(adapter.login_instructions)
            article_page=wait_for_access(self.page,article,lambda tab:detect_access(adapter.inspect(tab,article)) in {Access.OPEN,Access.AVAILABLE},
                lambda tab:visit(tab,row['article_url'],verification_timeout=self.auth_timeout),lambda:False,
                self.auth_timeout,adapter.login_instructions)
        if adapter.article_doi(article_page)!=row['doi'].casefold():raise TaskError('ScienceDirect 权限检查返回的 DOI 与目标不符。')
        if article_page is not self.page and not article_page.is_closed():article_page.close()
        self.authorized.add(row['pii'])

    def download(self,rows,output_dir,metrics):
        self.downloads=[];self.denials=[]
        with measure(metrics,'selection_seconds'):select_bulk_articles(self.page,[r['pii'] for r in rows])
        controls=self.page.get_by_role('button',name=re.compile(r'^Download(?:\s|\()',re.I)).filter(visible=True)
        if controls.count()!=1:raise TaskError('ScienceDirect 未提供唯一的正式批量下载按钮。')
        label=controls.inner_text();count=re.search(r'(\d+)\s+articles?',label,re.I)
        if count and int(count[1])!=len(rows):raise TaskError('ScienceDirect 下载按钮的论文数量与选择不符。')
        with measure(metrics,'delivery_seconds'):
            controls.click(timeout=8000)
            deadline=time.monotonic()+60
            while not self.downloads and time.monotonic()<deadline:
                self.check_denial();self.page.wait_for_timeout(200)
            self.check_denial()
            if not self.downloads:raise TaskError('ScienceDirect 尚未交付批量 ZIP，已停止以免重复创建下载任务。')
            download=self.downloads[0]
            try:data=download.path().read_bytes()
            finally:download.delete()
        metrics['archive_bytes']=len(data)
        metrics['delivery_type']='pdf' if data.startswith(b'%PDF-') else 'zip' if data.startswith(b'PK') else 'other'
        with measure(metrics,'content_validation_seconds'):return save_bulk_delivery(data,rows,output_dir)

def run_sciencedirect_bulk(input_file: Path,metadata_file: Path,output_dir: Path,auth_timeout: float | None,
                          *,resume: bool=False,min_group_interval: float=0) -> int:
    output_dir=output_dir.resolve();path=output_dir/'batch-results.json';started=time.monotonic();ready=None
    report=dict(status='running',publisher='ScienceDirect',mode='official_search_bulk_zip',optimization_version=6,
        started_at_utc=datetime.now(timezone.utc).isoformat(),results=[],groups=[],metrics={},
        pdf_retries=0,network_recovered_articles=0,deferred_retries=0,expired_link_recovered_articles=0)
    def save():
        report['results'].sort(key=lambda r:r['index'])
        report.update(downloaded=sum(r['status']=='ok' for r in report['results']),reused_files=sum(bool(r.get('reused_existing_pdf')) for r in report['results']),
            elapsed_seconds=round(time.monotonic()-started,3),post_auth_seconds=round(time.monotonic()-ready,3) if ready is not None else None,
            pdf_requests=sum(bool(g.get('download_activated')) for g in report['groups']))
        report.update(new_downloads=report['downloaded']-report['reused_files'],coverage=report['downloaded']/report.get('total',1))
        output_dir.mkdir(parents=True,exist_ok=True);pending=path.with_suffix('.json.part')
        pending.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8');pending.replace(path)
    def add(rows,result):
        by_url={r['input'].casefold():r for r in rows}
        for item in result['results']:
            if item['status']!='ok':continue
            row=by_url[item['url'].casefold()]
            item.update(index=row['index'],elapsed_seconds=0,attempts=[dict(phase='official_bulk',status='ok')])
            item['metrics'].update(article_url=row['article_url'],article_doi=row['doi'].casefold())
            report['results']=[r for r in report['results'] if r['index']!=row['index']]+[item]
    def mark_ready():
        nonlocal ready
        if ready is None:
            ready=time.monotonic();report['first_article_ready_at_utc']=datetime.now(timezone.utc).isoformat()
    try:
        rows=load_articles(input_file,metadata_file);urls=[r['input'] for r in rows]
        prior={}
        if resume:
            try:prior=json.loads(path.read_text(encoding='utf-8'))
            except (OSError,ValueError):pass
        if not isinstance(prior,dict):prior={}
        cached=reusable_items(prior,urls,output_dir) if isinstance(prior,dict) and prior.get('publisher')=='ScienceDirect' else {}
        report.update(total=len(rows),results=list(cached.values()),resume=resume,min_group_interval_seconds=min_group_interval,
            pdf_count_definition='正式 ZIP 批量交付次数，不是论文数或底层 HTTP 请求数。',
            timing_definition='首组论文权限就绪至结束；包含之后搜索、交付、内容核验、主动节流和可能的人工等待。')
        save();deadline=retry_deadline(prior) if prior else None
        if len(cached)<len(rows):
            if deadline and deadline>datetime.now(timezone.utc):
                report.update(phase='publisher_cooldown',retry_not_before_utc=deadline.isoformat());save()
                log.info('冷却｜遵守服务器要求，暂不发起 ScienceDirect 请求。')
                with measure(report['metrics'],'publisher_cooldown_seconds'):
                    while datetime.now(timezone.utc)<deadline:time.sleep(.5)
            remaining=[r for r in rows if r['index'] not in cached]
            queue=deque((g,False) for g in plan_groups(remaining));last=None
            launched=time.monotonic()
            with browser_session(publisher='ScienceDirect') as context:
                browser=BulkBrowser(context,auth_timeout)
                report['metrics']['browser_launch_seconds']=round(time.monotonic()-launched,6)
                while queue:
                    group,full=queue.popleft();item=dict(indices=[r['index'] for r in group],dois=[r['doi'] for r in group],metrics={},status='running')
                    report['groups'].append(item);save();began=time.monotonic()
                    if last is not None and min_group_interval>0:
                        with measure(item['metrics'],'throttle_wait_seconds'):browser.page.wait_for_timeout(max(0,last+min_group_interval-time.monotonic())*1000)
                    last=time.monotonic();log.info('官方批量｜第 %d 组，%d 篇；已完成 %d/%d。',len(report['groups']),len(group),report['downloaded'],len(rows))
                    try:
                        with measure(item['metrics'],'navigation_seconds'):browser.open_search(group,full)
                    except SearchMissing:
                        item['status']='split'
                        if len(group)>1:
                            middle=len(group)//2;queue.appendleft((group[middle:],False));queue.appendleft((group[:middle],False))
                        elif not full:queue.appendleft((group,True))
                        else:
                            row=group[0];metrics={}
                            result_path=process_article(context,row['article_url'],output_dir,lambda:False,auth_timeout,
                                on_ready=mark_ready,metrics=metrics,page=browser.page,expected_doi=row['doi'].casefold())
                            add(group,dict(results=[dict(url=row['input'],status='ok',path=str(result_path),metrics=metrics)]));item['status']='native_fallback_ok'
                        item['elapsed_seconds']=round(time.monotonic()-began,3);save();continue
                    mark_ready()
                    item['download_activated']=True;save()
                    result=browser.download(group,output_dir,item['metrics']);add(group,result)
                    item.update(status='ok' if result['downloaded']==len(group) else 'partial',downloaded=result['downloaded'],elapsed_seconds=round(time.monotonic()-began,3))
                    save()
                    if item['status']!='ok':raise TaskError('ScienceDirect ZIP 未包含全部目标的可核验 PDF，已保留成功文件。')
        report['status']='ok' if report['downloaded']==len(rows) else 'partial';code=0 if report['status']=='ok' else 1
    except (AuthenticationRequired,BrowserVerificationRequired) as exc:
        report.update(status='needs_action',code=exc.code,message=str(exc));code=2
    except (TaskError,OSError,ValueError,Error) as exc:
        report.update(status='error',code=getattr(exc,'code','browser_error' if isinstance(exc,Error) else 'local_io_error'),
                      message=str(exc) if isinstance(exc,TaskError) else 'ScienceDirect 批量操作或元数据读取失败。');code=1
        if isinstance(exc,BatchSizeExceeded):
            report.update(max_batch_size=exc.max_batch_size,submitted_count=exc.submitted_count)
        if getattr(exc,'retry_after_seconds',None) is not None:
            report['retry_not_before_utc']=(datetime.now(timezone.utc)+timedelta(seconds=exc.retry_after_seconds)).isoformat()
    except KeyboardInterrupt:report['status']='cancelled';code=130
    if report['status']!='ok' and report['groups'] and report['groups'][-1]['status']=='running':
        report['groups'][-1].update(status='error',code=report.get('code','cancelled'),message=report.get('message','任务已中断。'))
    report.update(finished_at_utc=datetime.now(timezone.utc).isoformat(),phase='complete' if report['status']=='ok' else 'stopped')
    if report.get('total'):save()
    result={k:report[k] for k in ('status','total','downloaded','reused_files','new_downloads','elapsed_seconds','post_auth_seconds') if k in report}
    if report.get('total'):result.update(report_path=str(path))
    for key in ('code','message','retry_not_before_utc','max_batch_size','submitted_count'):
        if key in report:result[key]=report[key]
    print(json.dumps(result),flush=True);return code
