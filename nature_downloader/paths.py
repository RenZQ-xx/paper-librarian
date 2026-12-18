"""Per-user state lives outside the source checkout and virtual environment."""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def user_home():
    override = os.environ.get("PAPER_LIBRARIAN_HOME")
    if override:
        home = Path(override).expanduser()
        if not home.is_absolute():
            raise ValueError("PAPER_LIBRARIAN_HOME 需要使用绝对路径。")
    elif os.name == "nt":
        home = Path(os.getenv("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "PaperLibrarian"
    else:
        home = Path(os.getenv("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "paper-librarian"
    home = home.resolve()
    if home.is_relative_to(ROOT):
        raise ValueError("文献员用户目录须位于程序目录之外。")
    return home


USER_HOME = user_home()
PROFILES = USER_HOME / "profiles"
PERMISSIONS = USER_HOME / "data" / "permissions"
DOWNLOADS = USER_HOME / "downloads"
SHARED_PROFILE = PROFILES / "ustc_profile"
