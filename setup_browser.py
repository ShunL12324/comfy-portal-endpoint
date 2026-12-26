"""Gets the Chromium browser that Playwright drives, and says how to install what is missing.

Python packages are never installed here: Playwright is in requirements.txt and comes with the
extension. System packages are never installed either, since that needs an administrator.
"""
import importlib.util
import re
import subprocess
import sys
from typing import Optional

from .logger import get_logger

logger = get_logger()

PLAYWRIGHT = "playwright"
CHROMIUM = "chromium"
SYSTEM_LIBRARIES = "system_libraries"


def _python(arguments: str) -> str:
    """A command line for the Python that runs ComfyUI, which is often not the one in the PATH."""
    executable = sys.executable or "python"
    if " " in executable:
        executable = f'"{executable}"'
    return f"{executable} {arguments}"


def how_to_fix(missing: str) -> str:
    """One text for the log, /cpe/health and a refused conversion."""
    if missing == PLAYWRIGHT:
        return (
            "Playwright is not installed, so workflows can't be converted. Run: "
            f"{_python('-m pip install playwright')} and restart ComfyUI."
        )
    if missing == CHROMIUM:
        return (
            "The Chromium browser of Playwright is not installed, so workflows can't be converted. Run: "
            f"{_python('-m playwright install chromium')}"
        )
    return (
        "Chromium can't start because system libraries are missing, so workflows can't be converted. "
        f"Run as root: {_python('-m playwright install-deps chromium')} "
        "(if that fails over libatomic.so.1, run this first: apt-get install libatomic1)"
    )


def missing_from_message(message: str) -> Optional[str]:
    """What Playwright says is missing, or None if its message is about something else."""
    if "Executable doesn't exist" in message:
        return CHROMIUM
    if "Host system is missing dependencies" in message or "error while loading shared libraries" in message:
        return SYSTEM_LIBRARIES
    return None


def _clean(line: str) -> str:
    """A line of Playwright's output without its progress bar, which many terminals show as garbage."""
    progress = re.search(r"(\d+%\s+of\s+[\d.]+\s+\w+)", line)
    if progress:
        return f"Downloading Chromium: {progress.group(1)}"
    return line.encode("ascii", errors="ignore").decode("ascii").strip()


def prepare() -> Optional[str]:
    """Download Chromium unless it is there already. Returns what is missing, or None.

    Never raises: the rest of the extension works without a browser.
    """
    if importlib.util.find_spec("playwright") is None:
        logger.error(how_to_fix(PLAYWRIGHT))
        return PLAYWRIGHT

    logger.info("Checking the Chromium browser. The first download can take a few minutes...")
    output = []
    try:
        # Playwright's own installer. It ends at once when the browser is there.
        with subprocess.Popen(
            [sys.executable, "-m", "playwright", "install", "chromium"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            encoding="utf-8",
            errors="replace",
        ) as process:
            for line in process.stdout:
                cleaned = _clean(line)
                if cleaned:
                    output.append(cleaned)
                    logger.info("[playwright] %s", cleaned)
        failed = process.returncode != 0
    except OSError as e:
        logger.error("Could not start Playwright's installer: %s", e)
        failed = True

    missing = missing_from_message("\n".join(output)) or (CHROMIUM if failed else None)
    if missing:
        logger.error(how_to_fix(missing))
    else:
        logger.info("Chromium is installed. It starts with the first conversion")
    return missing
