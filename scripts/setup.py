"""Windows bootstrap. Only the local, interactive CloakBrowser CLI may prompt for credentials."""
import argparse
from importlib import metadata
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import venv

ROOT = Path(__file__).resolve().parents[1]
PY = ROOT / ".venv" / "Scripts" / "python.exe"
NAME = "paper-librarian"


def run(*args, interactive=False):
    return subprocess.run([str(arg) for arg in args], cwd=ROOT,
                          stdin=None if interactive else subprocess.DEVNULL).returncode


def distribution_files():
    for item in ("SKILL.md", "agents/openai.yaml", "scripts/setup.py", "install.cmd",
                 "README.md", "LICENSE", "requirements.txt", "download_paper.py",
                 "期刊权限中心.cmd", "publisher-onboarding.md", "AGENTS.md",
                 "nature_downloader/catalog.json", "nature_downloader/dashboard.html",
                 "nature_downloader/permissions.html", "nature_downloader/permissions.ico"):
        yield Path(item)
    for source in sorted((ROOT / "nature_downloader").glob("*.py")):
        yield source.relative_to(ROOT)


def skill_location(home):
    """Allow a developer link to this checkout, never install into another link."""
    target = home.resolve() / "skills" / NAME
    resolved = target.resolve()
    if resolved == ROOT:
        return ROOT
    if target.is_symlink() or resolved != target:
        raise ValueError("Skill 目标指向其他目录，请检查安装位置。")
    return target


def register(destination):
    """Install from a source zip, never from local browser, output or venv folders."""
    if destination == ROOT:
        return
    files = list(distribution_files())
    for item in files:
        if (ROOT / item).resolve() != ROOT / item or not (ROOT / item).is_file():
            raise ValueError(f"源文件丢失或为链接，停止安装。{item}")
    if destination.exists():
        if all((destination / item).is_file() and
               (destination / item).read_bytes() == (ROOT / item).read_bytes() for item in files):
            return
        raise ValueError(f"已存在不同版本或本地修改，未覆盖。请先备份并移走 {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        staging = Path(tmp) / NAME
        for item in files:
            (staging / item).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / item, staging / item)
        staging.rename(destination)


def packages_ok():
    for line in (ROOT / "requirements.txt").read_text(encoding="utf8").splitlines():
        package, required = line.strip().split("==")
        try:
            if metadata.version(package) != required:
                return False
        except metadata.PackageNotFoundError:
            return False
    return run(PY, "-m", "pip", "check") == 0


def smoke():
    # Never open an existing USTC profile during a launch test.
    from nature_downloader import browser
    from unittest.mock import patch
    with tempfile.TemporaryDirectory() as tmp:
        with patch.object(browser, "SHARED_PROFILE_DIR", Path(tmp) / "test-profile"):
            with browser.browser_session(publisher="APS", shared=True) as ctx:
                if not any(p.url == "about:blank" for p in ctx.pages):
                    raise RuntimeError("未能打开空白页。")
    print("[OK] CloakBrowser 临时配置启动、关闭正常。没有检查学校或出版社权限。")


def check_runtime(args):
    install = args.action == "install"
    if not packages_ok():
        if not install:
            print("[缺少] 项目依赖缺失、版本不符或依赖冲突。")
            return 1
        if run(PY, "-m", "pip", "install", "--disable-pip-version-check", "--no-input",
               "-r", ROOT / "requirements.txt") or not packages_ok():
            print("[失败] 安装依赖失败，请检查 Python 版本、磁盘空间和包源。")
            return 1
    print("[OK] Python", sys.version.split()[0], "和依赖版本")
    sys.path.insert(0, str(ROOT))
    from nature_downloader.paths import DOWNLOADS, PERMISSIONS, PROFILES
    from nature_downloader.permissions import CATALOG, public_sample
    from nature_downloader.article_routes import BATCH_PUBLISHERS
    from nature_downloader.resolver import browser_publisher
    from nature_downloader.ustc import SHARED_PUBLISHERS
    from nature_downloader import permission_app, planner  # also checks Qt DLL loading
    from playwright.sync_api import sync_playwright
    from cloakbrowser import binary_info
    from cloakbrowser.license import resolve_license_key

    if (set(CATALOG) != BATCH_PUBLISHERS or not SHARED_PUBLISHERS <= CATALOG.keys() or
            any(not public_sample(row["url"]) or browser_publisher(row["url"]) != pub
                for pub, row in CATALOG.items())):
        print("[失败] 内置目录不完整或入口不匹配，请重新下载发行包。")
        return 1
    print(f"[OK] 界面组件、{len(CATALOG)} 个平台入口、{len(SHARED_PUBLISHERS)} 个科大平台")
    for directory in (PERMISSIONS, PROFILES, DOWNLOADS):
        directory.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=directory):
            pass
    print("[OK] 用户目录可写，下载位置", DOWNLOADS)

    with sync_playwright() as pw:
        chromium = Path(pw.chromium.executable_path)
    if install and not chromium.is_file():
        if run(PY, "-m", "playwright", "install", "chromium"):
            print("[失败] 无法安装 Playwright Chromium，请检查网络。")
            return 1
    playable = chromium.is_file()
    print("[OK]" if playable else "[缺少]", "Playwright Chromium")
    if not resolve_license_key() and args.interactive and sys.stdin.isatty():
        print("请在本机完成 CloakBrowser 官方登录。请勿将密钥发给 Codex。", flush=True)
        if run(PY, "-m", "cloakbrowser", "login", interactive=True):
            return 2
    if not resolve_license_key():
        print("[待本人登录] 请在本机运行此目录的 install.cmd，或在本机终端执行")
        print(f'& "{PY}" -m cloakbrowser login')
        print("完成后重新运行安装。")
        return 2
    print("[OK] 已检测到本机 CloakBrowser 许可配置。在线有效性由浏览器启动时确认。")
    if install and run(PY, "-m", "cloakbrowser", "install"):
        print("[失败] 请检查 CloakBrowser 许可和下载网络。")
        return 1
    if not binary_info()["installed"]:
        print("[缺少] 未发现 CloakBrowser 官方浏览器。")
        return 1
    print("[OK] CloakBrowser 浏览器已就绪")
    if not playable:
        return 1
    if args.smoke:
        smoke()
    return 0


def main():
    parser = argparse.ArgumentParser(description="Paper Librarian | 文献员")
    parser.add_argument("action", choices=("install", "doctor", "codex"))
    parser.add_argument("--interactive", action="store_true", help="仅供本人在终端登录")
    parser.add_argument("--smoke", action="store_true", help="使用临时配置启动浏览器一次")
    args = parser.parse_args()
    if args.interactive and args.action == "doctor":
        parser.error("doctor 不处理登录")
    if os.name != "nt" or sys.version_info[:2] != (3, 11) or sys.maxsize <= 2**32:
        print("此安装程序需要 Windows 及 64 位 Python 3.11。")
        return 1
    if args.action == "codex":
        home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser()
        if not home.is_absolute():
            raise ValueError("CODEX_HOME 应为绝对路径。")
        destination = skill_location(home)
        register(destination)
        print("Codex Skill 目录", destination, flush=True)
        return run(sys.executable, "-X", "utf8", destination / "scripts/setup.py", "install",
                   *(["--smoke"] if args.smoke else []),
                   *(["--interactive"] if args.interactive else []), interactive=args.interactive)
    if not PY.is_file():
        if args.action == "doctor":
            print("[缺少] 尚未创建项目 .venv。")
            return 1
        print("正在创建独立 Python 环境…", flush=True)
        venv.EnvBuilder(with_pip=True).create(ROOT / ".venv")
    if Path(sys.executable).absolute() != PY:
        return run(PY, "-X", "utf8", Path(__file__).resolve(), *sys.argv[1:], interactive=args.interactive)
    if Path(sys.prefix).resolve() != PY.parent.parent or sys.prefix == sys.base_prefix:
        raise ValueError("虚拟环境异常，请重新创建项目 .venv。")
    return check_runtime(args)


if __name__ == "__main__":
    try:
        code = main()
    except (ValueError, OSError, ImportError, subprocess.SubprocessError) as exc:
        print(f"[失败] {type(exc).__name__} {exc}", file=sys.stderr)
        code = 1
    except Exception as exc:
        print(f"[失败] {type(exc).__name__}，请检查本机依赖、浏览器许可和网络。", file=sys.stderr)
        code = 1
    if code == 1:
        print("修复后在项目目录运行 py -3.11 -X utf8 scripts/setup.py install")
    raise SystemExit(code)
