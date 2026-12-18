import argparse
import json
import logging
import math
import sys
from contextlib import ExitStack
from pathlib import Path
from queue import Empty, Queue
from threading import Thread

from playwright.sync_api import Error

from .auth import AuthenticationRequired
from .article_routes import input_doi
from .paths import DOWNLOADS
from .browser import AccessStopped, BrowserVerificationRequired, RateLimited, browser_session
from .pmc import download_open_archive
from . import trusted_pdf
from .resolver import ADDITIONAL_PROFILES, ROYAL, TaskError, browser_publisher, resolve_input
from .workflow import process_article

log = logging.getLogger(__name__)


class Console:
    def __init__(self):
        self.lines: Queue[str | None] = Queue()
        self.finished = False
        Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        try:
            for line in sys.stdin:
                self.lines.put(line.strip())
        finally:
            self.lines.put(None)

    def next_url(self) -> str | None:
        if self.finished:
            return None
        print("输入论文 URL 或 DOI 链接（回车退出）> ", end="", flush=True)
        while True:
            try:
                return self.lines.get(timeout=0.25)
            except Empty:
                continue

    def confirmed(self) -> bool:
        try:
            line = self.lines.get_nowait()
        except Empty:
            return False
        if line is None:
            self.finished = True
            return False
        if line:
            log.info("认证｜当前任务仍在等待。登录完成后请直接按回车。")
            return False
        return True


def run_agent(url: str, output_dir: Path, auth_timeout: float | None) -> int:
    from .batch_resume import publication_info
    metrics = {}
    archive_url = None
    try:
        url = resolve_input(url)
        publisher = browser_publisher(url)
        output_dir = output_dir.resolve()
        console = Console() if auth_timeout is not None and sys.stdin.isatty() else None
        manual_resume = console.confirmed if console is not None else lambda: False
        try:
            with browser_session(publisher=publisher) as context:
                if publisher in {ROYAL, "arXiv", "De Gruyter Brill", "MDPI", trusted_pdf.PUBLISHER}:
                    path = process_article(context, url, output_dir, manual_resume, auth_timeout,
                                           metrics=metrics, expected_doi=input_doi(url))
                elif publisher in ADDITIONAL_PROFILES or publisher in {"中国光学期刊网", "Quantum Information & Computation", "ACM Digital Library", "Springer Nature Link"}:
                    path = process_article(
                        context, url, output_dir, manual_resume, auth_timeout, expected_doi=input_doi(url),
                    )
                else:
                    path = process_article(context, url, output_dir, manual_resume, auth_timeout)
        except AccessStopped as exc:
            if publisher != "Oxford Academic" or isinstance(exc, RateLimited):
                raise
            archived = download_open_archive(url, output_dir)
            if archived is None:
                raise
            path, archive_url = archived
    except (AuthenticationRequired, BrowserVerificationRequired) as exc:
        result = {"status": "needs_action", "code": exc.code, "message": str(exc)}
        if isinstance(exc, AuthenticationRequired) and exc.login_url is not None:
            result["login_url"] = exc.login_url
        exit_code = 2
    except TaskError as exc:
        result = {"status": "error", "code": exc.code, "message": str(exc)}
        exit_code = 1
    except Error:
        result = {"status": "error", "code": "browser_error", "message": "浏览器操作中断。"}
        exit_code = 1
    except OSError:
        result = {"status": "error", "code": "local_io_error", "message": "无法访问本地文件或目录。"}
        exit_code = 1
    except KeyboardInterrupt:
        result = {"status": "error", "code": "cancelled", "message": "用户取消。"}
        exit_code = 130
    else:
        result = {"status": "ok", "path": str(path)}
        if archive_url is not None:
            result.update(source="pubmed_central", source_url=archive_url)
        exit_code = 0
    result.update(publication_info(metrics))
    print(json.dumps(result), flush=True)
    return exit_code


def main(*, agent: bool = False) -> int:
    parser = argparse.ArgumentParser(description="本地学术论文 PDF 下载工具")
    parser.add_argument("url", nargs="?", help="受支持的论文网页 URL 或 DOI 链接")
    parser.add_argument("--output-dir", type=Path, default=DOWNLOADS, help="PDF 保存目录")
    parser.add_argument("--auth-timeout", type=float, default=900, help="浏览器验证或机构认证的等待秒数（默认 900）")
    if agent:
        parser.add_argument("--permissions", action="store_true", help="打开科大共享平台的桌面权限中心")
        parser.add_argument("--plan-only", action="store_true", help="仅生成任务计划，不打开浏览器")
        parser.add_argument("--lookup-titles", action=argparse.BooleanOptionalAction,
                            help="默认联网查询公开题名或作者、刊名、年卷页，未公开清单请用 --no-lookup-titles")
        parser.add_argument("--lookup-index", action="store_true", help="向 Semantic Scholar 查询未匹配的公开论文 ID")
        parser.add_argument("--per-article", action="store_true", help="恢复逐篇预检，忽略平台放行记录")
        parser.add_argument("--refresh-auth", action="store_true", help="同时复核公开平台代表页")
        parser.add_argument("--reauthenticate", action="store_true", help="科大共享平台重新发起机构认证，返回后复核样本")
        parser.add_argument("--sso-workers", type=int, choices=range(1, 15), default=1,
                            help="统一重新认证的登录并行上限，默认 1，最多 14 路（实验）")
        parser.add_argument("--auth-workers", type=int, choices=range(1,15),
                            help="共享平台预检并行数，默认 14，设为 1 可恢复串行")
        parser.add_argument("--quantum-arxiv", action="store_true",
                            help="Quantum 连接故障时向 OpenAlex 查询公开 DOI，验证 arXiv 作者版")
        parser.add_argument("--ieee-tail-pages", type=int, choices=range(1, 15),
                            help="IEEE 自适应工作页上限，默认共享全局上限")
        parser.add_argument("--aps-pages", type=int, choices=range(1, 15),
                            help="APS 自适应工作页上限，默认共享全局上限")
        parser.add_argument("--no-tail-parallel", action="store_true", help="保持平台间并行，每个平台只用一个下载工作页")
        parser.add_argument("--download-workers", type=int, choices=range(1,15),
                            help="无人值守下载总并行上限，默认 14，设为 1 可串行")
        parser.add_argument("--input-file", type=Path, help="文献清单，--multi 支持跨平台自动规划")
        parser.add_argument("--multi", action="store_true", help="跨平台清单，先集中检查权限，再无人值守下载")
        parser.add_argument("--preflight-only", action="store_true", help="只认证清单中的平台，不下载 PDF")
        parser.add_argument("--individual-profiles", action="store_true", help="混合清单全部使用原有的独立配置")
        parser.add_argument("--extend-sso", action="store_true", help="兼容旧命令，已验收的 14 个平台默认使用科大共享")
        parser.add_argument("--open-auth-list", action=argparse.BooleanOptionalAction,
                            help="打开桌面权限中心，集中认证时默认开启，逐篇模式使用原报告")
        parser.add_argument("--finish-auth", action="store_true", help="混合清单续跑时，允许在 PDF 交付阶段处理补充验证")
        parser.add_argument("--wait-for-auth", action="store_true", help="等待用户在浏览器里完成认证或验证")
        parser.add_argument('--resume',action='store_true',help='批量续跑：核验并复用上次完整文件，遵守上次服务器 Retry-After')
        parser.add_argument('--min-article-interval',type=float,default=0,help='批量新论文开始访问的最小间隔秒数，默认 0')
        parser.add_argument('--sciencedirect-bulk',action='store_true',help='ScienceDirect 使用搜索结果正式勾选及 ZIP 批量下载')
        parser.add_argument('--metadata-file',type=Path,help='官方 ZIP 模式的 DOI、PII、标题元数据；默认读取清单旁 manifest.json')
        parser.add_argument('--min-bulk-interval',type=float,default=0,help='官方 ZIP 模式相邻组开始访问的最小间隔秒数')
    else:
        parser.add_argument("--once", action="store_true", help="处理一篇论文后退出")
    args = parser.parse_args()
    if not math.isfinite(args.auth_timeout) or args.auth_timeout <= 0:
        parser.error("--auth-timeout 必须为有限的正数")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    if agent:
        if args.quantum_arxiv and (not args.multi or args.preflight_only or args.per_article or args.plan_only):
            parser.error("--quantum-arxiv 仅用于跨平台下载任务")
        if (args.ieee_tail_pages or args.aps_pages) and args.no_tail_parallel:
            parser.error("平台页数上限不能与 --no-tail-parallel 同时使用")
        if (args.download_workers is not None or args.no_tail_parallel or args.ieee_tail_pages or args.aps_pages) and (not args.multi or args.preflight_only or args.per_article):
            parser.error("--download-workers 和 --no-tail-parallel 仅用于跨平台下载任务")
        if args.auth_workers is not None and not args.multi:
            parser.error("--auth-workers 仅用于 --multi")
        if args.lookup_titles is not None and (not args.multi or args.per_article or args.preflight_only):
            parser.error("--lookup-titles 和 --no-lookup-titles 仅适用于跨平台任务规划")
        if (args.plan_only or args.lookup_index) and not args.multi:
            parser.error("--plan-only 和 --lookup-index 仅用于 --multi")
        if args.sso_workers > 1 and not args.reauthenticate:
            parser.error("并行登录需要 --reauthenticate")
        if args.auth_workers is not None and args.sso_workers > args.auth_workers:
            parser.error("--sso-workers 不能超过 --auth-workers")
        if args.permissions:
            if args.url or args.input_file or args.multi or args.reauthenticate:
                parser.error("--permissions 单独使用，不接受下载任务")
            from .permission_launcher import open_panel
            return 0 if open_panel() else 1
        if args.reauthenticate and (not (args.multi and args.preflight_only and args.wait_for_auth)
                                    or args.per_article or args.individual_profiles or args.refresh_auth):
            parser.error("--reauthenticate 仅用于科大共享 --multi --preflight-only --wait-for-auth，不能与 --refresh-auth 混用")
        if args.per_article and args.refresh_auth:
            parser.error("--per-article 与 --refresh-auth 不能同时使用")
        if (args.per_article or args.refresh_auth or args.preflight_only or args.individual_profiles or args.finish_auth or args.extend_sso or args.open_auth_list is not None) and not args.multi:
            parser.error("集中认证选项需要 --multi")
        if args.extend_sso and args.individual_profiles:
            parser.error("--extend-sso 和 --individual-profiles 不能同时使用")
        if args.multi and (args.input_file is None or args.sciencedirect_bulk):
            parser.error("--multi 需要 --input-file，不能与官方 ZIP 模式并用")
        if args.finish_auth and (not args.resume or not args.wait_for_auth or args.preflight_only):
            parser.error("--finish-auth 需要 --resume --wait-for-auth，不能与 --preflight-only 并用")
        if not math.isfinite(args.min_bulk_interval) or args.min_bulk_interval<0:
            parser.error('--min-bulk-interval 必须为有限非负数')
        if (args.sciencedirect_bulk or args.metadata_file or args.min_bulk_interval) and args.input_file is None:
            parser.error('官方 ZIP 批量参数需要 --input-file')
        if (args.metadata_file or args.min_bulk_interval) and not args.sciencedirect_bulk:
            parser.error('--metadata-file 和 --min-bulk-interval 需要 --sciencedirect-bulk')
        if not math.isfinite(args.min_article_interval) or args.min_article_interval<0:
            parser.error('--min-article-interval 必须为有限非负数')
        if (args.resume or args.min_article_interval) and args.input_file is None:
            parser.error('--resume 和 --min-article-interval 仅用于 --input-file')
        if args.input_file is not None:
            if args.url:
                parser.error("--input-file 与单篇 URL 不能同时使用")
            if args.multi:
                planned = not (args.per_article or args.preflight_only)
                if args.lookup_titles is None:
                    args.lookup_titles = planned
                if planned and args.output_dir.resolve() == DOWNLOADS.resolve():
                    from datetime import datetime
                    from secrets import token_hex
                    if args.resume and args.input_file.name == "task-plan.json":
                        args.output_dir = args.input_file.parent
                    else:
                        name = datetime.now().strftime("%Y%m%d-%H%M%S-") + token_hex(3)
                        args.output_dir = DOWNLOADS / "tasks" / name
                if args.plan_only:
                    if not planned or args.resume or args.finish_auth or args.wait_for_auth:
                        parser.error("--plan-only 只用于新建计划，不与预检、认证或续跑混用")
                    from .jobs import plan_only
                    return plan_only(args.input_file, args.output_dir, args.lookup_index, args.lookup_titles)
                from .multi import run_multi
                show = args.wait_for_auth if args.open_auth_list is None else args.open_auth_list
                if show and not args.per_article:
                    from .permission_launcher import open_panel
                    open_panel()
                    show = False
                return run_multi(args.input_file, args.output_dir, args.auth_timeout if args.wait_for_auth else None,
                                 resume=args.resume, preflight_only=args.preflight_only,
                                 individual=args.individual_profiles, finish_auth=args.finish_auth,
                                 extend_sso=args.extend_sso,
                                 open_auth_list=show, platform_auth=not args.per_article, force=args.refresh_auth,
                                 reauthenticate=args.reauthenticate,
                                 auth_workers=args.auth_workers or 14,
                                 sso_workers=args.sso_workers,
                                 planned=planned, lookup=args.lookup_index, lookup_titles=args.lookup_titles,
                                 ieee_tail_pages=args.ieee_tail_pages or 14, aps_pages=args.aps_pages or 14,
                                 download_workers=args.download_workers or 14, tail_parallel=not args.no_tail_parallel, quantum_arxiv=args.quantum_arxiv,
                                 interval=args.min_article_interval)
            if args.sciencedirect_bulk:
                if args.min_article_interval:
                    parser.error('官方 ZIP 模式请使用 --min-bulk-interval 设置组间隔')
                from .sciencedirect_batch import run_sciencedirect_bulk
                return run_sciencedirect_bulk(args.input_file,args.metadata_file or args.input_file.with_name('manifest.json'),args.output_dir,
                    args.auth_timeout if args.wait_for_auth else None,resume=args.resume,min_group_interval=args.min_bulk_interval)
            from .batch import run_batch
            return run_batch(args.input_file, args.output_dir, args.auth_timeout if args.wait_for_auth else None,
                             resume=args.resume,min_article_interval=args.min_article_interval)
        return run_agent(args.url or "", args.output_dir, args.auth_timeout if args.wait_for_auth else None)
    console = Console()
    once = args.once or (args.url is not None and not sys.stdin.isatty())
    status = 0
    try:
        value = args.url if args.url is not None else console.next_url()
        if not value:
            return 0
        with ExitStack() as browsers:
            context = None
            active_publisher = None
            while value:
                try:
                    url = resolve_input(value)
                    publisher = browser_publisher(url)
                    if context is None or publisher != active_publisher:
                        browsers.close()
                        context = None
                        context = browsers.enter_context(browser_session(publisher=publisher))
                        active_publisher = publisher
                    process_article(context, url, args.output_dir.resolve(), console.confirmed, args.auth_timeout)
                    status = 0
                except AccessStopped:
                    raise
                except TaskError as exc:
                    log.error("失败｜%s", exc)
                    status = 1
                except Error:
                    log.error("失败｜浏览器操作中断。请检查浏览器是否仍然打开。")
                    return 1
                if once:
                    break
                value = console.next_url()
        return status
    except TaskError as exc:
        log.error("失败｜%s", exc)
        return 1
    except KeyboardInterrupt:
        log.info("结束｜用户取消。")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
