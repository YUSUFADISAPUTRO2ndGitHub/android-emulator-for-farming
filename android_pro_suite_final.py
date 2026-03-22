from __future__ import annotations
# ↑ Enables str|None and list[str] type hints on Python 3.9+ without error.

import os
import sys
import subprocess
import urllib.request
import zipfile
import threading
import time
import platform
import shutil
import re
import json
import ctypes
import tempfile
import importlib
import io
import logging
import queue
import traceback
import inspect
import random
from dataclasses import dataclass, field
from concurrent.futures import ThreadPoolExecutor, Future
from typing import Any, Callable, Optional


def _resolve_log_file() -> str | None:
    """
    Pick the first writable log path.

    On packaged apps, sandboxed launches, or hardened macOS environments, the
    user's home directory may be unreadable or unwritable at startup.  Logging
    must never be able to crash the application before the UI appears.
    """
    try:
        cwd = os.getcwd()
    except OSError:
        cwd = None

    candidates = [os.path.join(os.path.expanduser("~"), ".android_pro_suite.log")]
    if cwd:
        candidates.append(os.path.join(cwd, ".android_pro_suite.log"))
    candidates.append(os.path.join(tempfile.gettempdir(), "android_pro_suite.log"))
    for path in candidates:
        try:
            parent = os.path.dirname(path) or "."
            os.makedirs(parent, exist_ok=True)
            with open(path, "a", encoding="utf-8"):
                pass
            return path
        except OSError:
            continue
    return None


_TK_DIALOG_READY: bool | None = None


def _tk_dialogs_available() -> bool:
    """
    Probe whether it's safe to create Tk dialogs in *this* environment.

    On macOS without a GUI session, calling tkinter.Tk() can abort the Python
    process instead of raising an exception.  We therefore probe in a child
    process first so bootstrap checks degrade safely instead of hard-crashing.
    """
    global _TK_DIALOG_READY
    if _TK_DIALOG_READY is not None:
        return _TK_DIALOG_READY

    if platform.system() == "Linux" and not (
        os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    ):
        _TK_DIALOG_READY = False
        return False

    if getattr(sys, "frozen", False):
        _TK_DIALOG_READY = True
        return True

    try:
        probe = subprocess.run(
            [
                sys.executable,
                "-c",
                "import tkinter as tk; r=tk.Tk(); r.withdraw(); r.destroy()",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
        _TK_DIALOG_READY = probe.returncode == 0
    except Exception:
        _TK_DIALOG_READY = False
    return _TK_DIALOG_READY


def _bootstrap_message(kind: str, title: str, message: str):
    """
    Show a short setup message via Tk when safe, otherwise print to console.
    """
    if _tk_dialogs_available():
        import tkinter as _tk
        from tkinter import messagebox as _messagebox
        root = _tk.Tk()
        root.withdraw()
        try:
            show = {
                "info": _messagebox.showinfo,
                "warning": _messagebox.showwarning,
                "error": _messagebox.showerror,
            }.get(kind, _messagebox.showinfo)
            show(title, message, parent=root)
        finally:
            root.destroy()
        return

    stream = sys.stderr if kind == "error" else sys.stdout
    print(f"{title}: {message}", file=stream)


def _bootstrap_ask_yes_no(title: str, message: str) -> bool | None:
    """
    Return True/False when the user can be prompted, or None when prompting
    is impossible in the current environment.
    """
    if _tk_dialogs_available():
        import tkinter as _tk
        from tkinter import messagebox as _messagebox
        root = _tk.Tk()
        root.withdraw()
        try:
            return _messagebox.askyesno(title, message, parent=root)
        finally:
            root.destroy()

    if sys.stdin and sys.stdin.isatty():
        try:
            answer = input(f"{title}: {message}\nInstall now? [y/N]: ").strip().lower()
        except EOFError:
            return None
        return answer in ("y", "yes")

    return None

# ── Logging setup ──────────────────────────────────────────────────────────────
LOG_FILE = _resolve_log_file()
_log_handlers = [logging.StreamHandler(sys.stdout)]
if LOG_FILE:
    _log_handlers.insert(0, logging.FileHandler(LOG_FILE, encoding="utf-8"))
logging.basicConfig(
    level=logging.DEBUG,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=_log_handlers,
)
log = logging.getLogger("AndroidProSuite")
if not LOG_FILE:
    log.warning("Could not create a writable log file; file logging disabled.")

# ── Pre-flight: auto-install Python dependencies ───────────────────────────────
def ensure_dependencies():
    required = {
        "customtkinter":          "customtkinter",
        "packaging":              "packaging",
        "Pillow":                 "PIL",
        "opencv-python-headless": "cv2",
        "numpy":                  "numpy",   # FIX: was missing — crashed on fresh machines
    }
    missing = [pkg for pkg, mod in required.items() if not _can_import(mod)]
    if not missing:
        return

    prompt = (
        "Setup Required",
        f"Missing libraries: {', '.join(missing)}\n\n"
        "Install them now?\n(Requires internet connection)",
    )
    decision = _bootstrap_ask_yes_no(*prompt)
    if decision is None:
        _bootstrap_message(
            "error",
            "Missing Dependencies",
            "This app cannot start because required Python packages are missing:\n"
            f"  {', '.join(missing)}\n\n"
            "Install them with:\n"
            f"  {sys.executable} -m pip install {' '.join(missing)}",
        )
        sys.exit(1)

    if decision:
        try:
            subprocess.check_call(
                [sys.executable, "-m", "pip", "install", "--quiet"] + missing
            )
            _bootstrap_message(
                "info",
                "Success",
                "Dependencies installed. Restarting…",
            )
            if platform.system() == "Windows":
                subprocess.Popen([sys.executable] + sys.argv)
                sys.exit(0)
            else:
                os.execv(sys.executable, [sys.executable] + sys.argv)
        except Exception as exc:
            _bootstrap_message("error", "Failed", f"Auto-install failed:\n{exc}")
            sys.exit(1)
    else:
        sys.exit(0)


def _can_import(name: str) -> bool:
    try:
        importlib.import_module(name)
        return True
    except Exception:
        return False


ensure_dependencies()

import customtkinter as ctk
import tkinter as tk
from tkinter import messagebox, filedialog, ttk
from PIL import Image, ImageTk
import cv2
import numpy as np


def _assert_supported_macos_gui_runtime():
    """
    Stop early when launched with Apple's Command Line Tools Python/Tk.

    On modern macOS, that runtime is prone to blank or crashing GUI windows.
    We guide the user to the bundled Homebrew-based virtualenv instead of
    letting the app open a useless blank shell.
    """
    if platform.system() != "Darwin":
        return

    exe = os.path.realpath(sys.executable)
    tk_version = float(getattr(tk, "TkVersion", 0.0) or 0.0)
    using_apple_clt_python = "/Library/Developer/CommandLineTools/" in exe
    unsupported_tk = tk_version < 8.6
    if not (using_apple_clt_python or unsupported_tk):
        return

    script_dir = os.path.dirname(os.path.abspath(__file__))
    recommended = os.path.join(script_dir, ".venv312", "bin", "python")
    launch_hint = (
        f'cd "{script_dir}"\n'
        f'"{recommended}" android_pro_suite_final.py'
        if os.path.exists(recommended) else
        f'cd "{script_dir}"\n'
        f'/opt/homebrew/bin/python3.12 -m venv .venv312\n'
        f'./.venv312/bin/python -m pip install customtkinter packaging Pillow opencv-python-headless numpy\n'
        f'./.venv312/bin/python android_pro_suite_final.py'
    )
    msg = (
        "This app was launched with Apple's system Python/Tk runtime, which is "
        "known to cause blank or crashing windows on macOS.\n\n"
        f"Python: {exe}\n"
        f"Tk: {tk_version}\n\n"
        "Use the project's Homebrew-based environment instead:\n"
        f"{launch_hint}"
    )
    _bootstrap_message("error", "Unsupported macOS GUI Runtime", msg)
    raise SystemExit(msg)


_assert_supported_macos_gui_runtime()

# ── Platform paths ─────────────────────────────────────────────────────────────
def get_sdk_paths():
    home = os.path.expanduser("~")
    s = platform.system()
    if s == "Windows":
        return (
            os.path.join(home, "AppData", "Local", "Android", "Sdk"),
            "https://dl.google.com/android/repository/commandlinetools-win-14742923_latest.zip",
            ".bat", ".exe",
        )
    if s == "Darwin":
        return (
            os.path.join(home, "Library", "Android", "sdk"),
            "https://dl.google.com/android/repository/commandlinetools-mac-14742923_latest.zip",
            "", "",
        )
    if s == "Linux":
        return (
            os.path.join(home, "Android", "Sdk"),
            "https://dl.google.com/android/repository/commandlinetools-linux-14742923_latest.zip",
            "", "",
        )
    return "", "", "", ""


SDK_ROOT, CMD_URL, EXT, ADB_EXT = get_sdk_paths()


def get_java_home() -> str | None:
    """
    Return the active Java home directory when a real JDK/JRE is installed.

    On macOS, `/usr/bin/java` exists even when no Java runtime is installed.
    Relying on `shutil.which("java")` alone therefore produces false positives.
    """
    def _verified_java_home(candidate_home: str | None) -> str | None:
        if not candidate_home:
            return None
        java_exec = os.path.join(candidate_home, "bin", "java")
        if not os.path.exists(java_exec):
            return None
        try:
            result = subprocess.run(
                [java_exec, "-version"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
            if result.returncode == 0:
                return candidate_home
        except Exception:
            pass
        return None

    if platform.system() == "Darwin":
        try:
            result = subprocess.run(
                ["/usr/libexec/java_home"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            home = result.stdout.strip()
            if result.returncode == 0 and home:
                verified = _verified_java_home(home)
                if verified:
                    return verified
        except Exception:
            pass

        for candidate in (
            "/opt/homebrew/opt/openjdk/libexec/openjdk.jdk/Contents/Home",
            "/opt/homebrew/opt/openjdk@17/libexec/openjdk.jdk/Contents/Home",
            "/usr/local/opt/openjdk/libexec/openjdk.jdk/Contents/Home",
            "/usr/local/opt/openjdk@17/libexec/openjdk.jdk/Contents/Home",
        ):
            verified = _verified_java_home(candidate)
            if verified:
                return verified

    java = shutil.which("java")
    if not java:
        return None

    java_real = os.path.realpath(java)
    java_bin_dir = os.path.dirname(java_real)
    java_home = os.path.dirname(java_bin_dir)
    return _verified_java_home(java_home)


def build_java_env(base_env: dict | None = None) -> dict:
    env = dict(base_env or os.environ)
    java_home = get_java_home()
    if java_home:
        env["JAVA_HOME"] = java_home
        java_bin = os.path.join(java_home, "bin")
        env["PATH"] = java_bin + os.pathsep + env.get("PATH", "")
    return env


def is_java_installed() -> bool:
    java_home = get_java_home()
    if not java_home:
        return False
    try:
        result = subprocess.run(
            [os.path.join(java_home, "bin", "java"), "-version"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
        return result.returncode == 0
    except Exception:
        return False


def is_valid_number(s: str) -> bool:
    try:
        float(s)
        return True
    except (ValueError, TypeError):
        return False


def is_admin() -> bool:
    if platform.system() == "Windows":
        try:
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:
            return False
    return os.geteuid() == 0


# ── Java auto-installer ────────────────────────────────────────────────────────
def install_java(progress_callback=None, status_callback=None) -> bool:
    if is_java_installed():
        return True

    system = platform.system()
    arch   = platform.machine().lower()

    def _dl(url: str, ext: str) -> str:
        with tempfile.NamedTemporaryFile(delete=False, suffix=ext) as tmp:
            path = tmp.name

        def _hook(count, block, total):
            if total > 0 and progress_callback:
                progress_callback(min(int(count * block * 100 / total), 100))

        try:
            urllib.request.urlretrieve(url, path, _hook)
        except Exception as exc:
            try:
                os.remove(path)
            except OSError:
                pass
            raise exc
        return path

    installer_path = None
    try:
        if system == "Windows":
            url = (
                "https://github.com/adoptium/temurin17-binaries/releases/download/"
                "jdk-17.0.10%2B7/OpenJDK17U-jdk_x64_windows_hotspot_17.0.10_7.msi"
                if arch in ("amd64", "x86_64") else
                "https://github.com/adoptium/temurin17-binaries/releases/download/"
                "jdk-17.0.10%2B7/OpenJDK17U-jdk_x86-32_windows_hotspot_17.0.10_7.msi"
            )
            if status_callback: status_callback("Downloading Java for Windows…")
            installer_path = _dl(url, ".msi")
            if status_callback: status_callback("Installing Java (admin required)…")
            if not is_admin():
                # FIX: Use subprocess.list2cmdline for proper quoting of all
                # argv elements, preventing crashes or injection when paths
                # contain spaces or special characters.
                args = subprocess.list2cmdline(
                    [os.path.abspath(sys.argv[0])] + sys.argv[1:]
                )
                ctypes.windll.shell32.ShellExecuteW(
                    None, "runas", sys.executable, args, None, 1
                )
                sys.exit(0)
            subprocess.run(
                ["msiexec", "/i", installer_path, "/quiet", "/norestart"],
                check=True, timeout=600,
            )

        elif system == "Darwin":
            url = (
                "https://github.com/adoptium/temurin17-binaries/releases/download/"
                "jdk-17.0.10%2B7/OpenJDK17U-jdk_aarch64_mac_hotspot_17.0.10_7.pkg"
                if ("arm64" in arch or "aarch64" in arch) else
                "https://github.com/adoptium/temurin17-binaries/releases/download/"
                "jdk-17.0.10%2B7/OpenJDK17U-jdk_x64_mac_hotspot_17.0.10_7.pkg"
            )
            if status_callback: status_callback("Downloading Java for macOS…")
            installer_path = _dl(url, ".pkg")
            if status_callback: status_callback("Installing Java (sudo required)…")
            subprocess.run(
                ["osascript", "-e",
                 f'do shell script "installer -pkg \\"{installer_path}\\" -target /"'
                 " with administrator privileges"],
                check=True, timeout=600,
            )

        elif system == "Linux":
            for pm, args in (
                ("apt-get", ["install", "-y", "default-jdk"]),
                ("dnf",     ["install", "-y", "java-17-openjdk"]),
                ("yum",     ["install", "-y", "java-17-openjdk"]),
                ("pacman",  ["-S", "--noconfirm", "jdk17-openjdk"]),
                ("zypper",  ["install", "-y", "java-17-openjdk"]),
            ):
                if shutil.which(pm):
                    if status_callback: status_callback(f"Installing Java via {pm}…")
                    try:
                        subprocess.run(["sudo", pm] + args, check=True, timeout=300)
                        if is_java_installed():
                            return True
                    except Exception:
                        pass
            url = (
                "https://github.com/adoptium/temurin17-binaries/releases/download/"
                "jdk-17.0.10%2B7/OpenJDK17U-jdk_aarch64_linux_hotspot_17.0.10_7.tar.gz"
                if ("arm64" in arch or "aarch64" in arch) else
                "https://github.com/adoptium/temurin17-binaries/releases/download/"
                "jdk-17.0.10%2B7/OpenJDK17U-jdk_x64_linux_hotspot_17.0.10_7.tar.gz"
            )
            if status_callback: status_callback("Downloading Java tarball for Linux…")
            installer_path = _dl(url, ".tar.gz")
            jdk_dir = os.path.join(os.path.expanduser("~"), "jdk17")
            os.makedirs(jdk_dir, exist_ok=True)
            if status_callback: status_callback("Extracting Java…")
            subprocess.run(
                ["tar", "-xzf", installer_path, "-C", jdk_dir, "--strip-components=1"],
                check=True, timeout=180,
            )
            java_bin = os.path.join(jdk_dir, "bin")
            os.environ["JAVA_HOME"] = jdk_dir
            os.environ["PATH"] = java_bin + os.pathsep + os.environ.get("PATH", "")
        else:
            if status_callback: status_callback("Unsupported OS.")
            return False

    except Exception as exc:
        if status_callback: status_callback(f"Install failed: {exc}")
        return False
    finally:
        if installer_path and os.path.exists(installer_path):
            try:
                os.remove(installer_path)
            except OSError:
                pass

    return is_java_installed()


# ══════════════════════════════════════════════════════════════════════════════
# CORE RUNTIME LAYER
# ══════════════════════════════════════════════════════════════════════════════

class StepError(Exception):
    """Raised when a single automation step fails after all retries."""
    def __init__(self, message: str, step: "AutomationStep | None" = None,
                 recoverable: bool = True):
        super().__init__(message)
        self.step        = step
        self.recoverable = recoverable


# ── Structured step ────────────────────────────────────────────────────────────
@dataclass
class AutomationStep:
    """
    A single automation command in a canonical, structured format.

    All input sources (NLParser, text script, recorder, plugins) output this
    type so the AutomationEngine only has to implement dispatch once.

    cmd:      the command name  (e.g. "click", "wait_for", "set_state")
    args:     positional arguments as strings
    kwargs:   keyword arguments parsed from key=value tokens in the script line
              common kwargs: retry (int), timeout (float), fallback (str),
                             then (str), else_ (str, parsed from "else")
    raw:      the original text line (for logging)
    """
    cmd:    str
    args:   list  = field(default_factory=list)
    kwargs: dict  = field(default_factory=dict)
    raw:    str   = ""

    def __str__(self) -> str:
        return self.raw or f"{self.cmd} {' '.join(self.args)}"


# ── Per-device state ───────────────────────────────────────────────────────────
class DeviceState:
    """
    Mutable, per-device state bag.

    Scripts can read and write arbitrary keys via set_state / get_state.
    Predefined keys:
        current_screen (str)   — last known UI screen name
        logged_in (bool)       — set by login steps
        last_error (str)       — message from most recent StepError
        step_count (int)       — total steps executed
        fail_count (int)       — total steps that raised StepError
    """

    def __init__(self, device_id: str):
        self.device_id = device_id
        self._data: dict = {
            "current_screen": "unknown",
            "logged_in":      False,
            "last_error":     "",
            "step_count":     0,
            "fail_count":     0,
        }
        self._lock = threading.Lock()
        self.exec_log: list = []   # list of (timestamp, level, message)

    def set(self, key: str, value):
        with self._lock:
            self._data[key] = value

    def get(self, key: str, default=None):
        with self._lock:
            return self._data.get(key, default)

    def increment(self, key: str, by: int = 1):
        with self._lock:
            self._data[key] = self._data.get(key, 0) + by

    def snapshot(self) -> dict:
        with self._lock:
            return dict(self._data)

    def log_entry(self, level: str, msg: str):
        ts = time.strftime("%H:%M:%S")
        # FIX (Thread-Unsafe Logging): exec_log was appended outside the lock.
        # While CPython's GIL makes a bare list.append() atomic at the bytecode
        # level, the UI thread reads exec_log via slicing (_refresh_state_tree)
        # concurrently with worker threads appending.  A slice is *not* atomic —
        # it is a multi-step read that can interleave with an append mid-resize,
        # producing skipped entries or, on non-CPython runtimes, corruption.
        # Moving the append inside self._lock gives a proper happens-before
        # guarantee and makes the intent explicit for future maintainers.
        with self._lock:
            self.exec_log.append((ts, level, msg))
        log.debug("[%s] [%s] %s", self.device_id, level, msg)

    def __repr__(self):
        return f"DeviceState({self.device_id}, {self._data})"


# ── Script text → AutomationStep list ─────────────────────────────────────────
class ScriptParser:
    """
    Converts lines of the automation script textbox into AutomationStep objects.

    Extended syntax supported on top of the original commands:
      click 540 960 retry=3
      wait_for login.png timeout=10 retry=5
      imageclick ok.png retry=3 timeout=15
      set_state logged_in=true
      if_found banner.png then back else wait 1
      launch com.instagram.android
      keyevent 66
    """

    _KW_RE = re.compile(r"(\w+)=([^\s]+)")

    def parse_line(self, line: str) -> AutomationStep | None:
        line = line.strip()
        if not line or line.startswith("#"):
            return None

        # Split kwargs (key=value tokens) from positional args.
        # FIX (Argument Parsing Corruption): The original loop called
        # line.replace(m.group(0), "") inside the finditer loop.
        # str.replace() replaces *all* occurrences of its argument, so a
        # command like:
        #   type text=123 text=123
        # would have the second match already gone by the time the loop
        # reached it, corrupting `line` unpredictably.  Additionally, if a
        # kwarg value happened to appear verbatim elsewhere in the command
        # (e.g.  imageclick ok.png retry=3  where "ok.png" contains no "=",
        # but a contrived case like  type a=b  where "a=b" could appear
        # elsewhere) replace() could silently eat positional content.
        #
        # Fix: collect all matches via finditer first (the original line is
        # not mutated during iteration), then strip every kwarg token in a
        # single regex sub pass which correctly replaces only the actual
        # token spans, never touching anything outside them.
        kwargs = {}
        for m in self._KW_RE.finditer(line):
            kwargs[m.group(1)] = m.group(2)

        # Strip every key=value token from the line in one atomic pass.
        line = self._KW_RE.sub("", line).strip()

        tokens = line.split()
        if not tokens:
            return None

        cmd  = tokens[0].lower()
        args = tokens[1:]

        # Normalise types for common kwargs
        if "retry" in kwargs:
            try:
                kwargs["retry"] = int(kwargs["retry"])
            except ValueError:
                kwargs["retry"] = 1
        if "timeout" in kwargs:
            try:
                kwargs["timeout"] = float(kwargs["timeout"])
            except ValueError:
                kwargs["timeout"] = 8.0
        # Handle "else" keyword (reserved in Python, stored as else_)
        if "else" in kwargs:
            kwargs["else_"] = kwargs.pop("else")

        # Convert boolean-ish state values
        for k, v in list(kwargs.items()):
            if isinstance(v, str) and v.lower() in ("true", "yes"):
                kwargs[k] = True
            elif isinstance(v, str) and v.lower() in ("false", "no"):
                kwargs[k] = False

        return AutomationStep(
            cmd=cmd,
            args=args,
            kwargs=kwargs,
            raw=line.strip() + (
                " " + " ".join(f"{k}={v}" for k, v in kwargs.items())
                if kwargs else ""
            ),
        )

    def parse_text(self, text: str) -> list:
        steps = []
        for line in text.splitlines():
            step = self.parse_line(line)
            if step is not None:
                steps.append(step)
        return steps


# ── Central Automation Engine ──────────────────────────────────────────────────
class AutomationEngine:
    """
    The single dispatch point for all automation steps.

    Every input source — NLParser, text scripts, raw recorder, plugins —
    produces AutomationStep objects that this engine executes.  No caller
    should call adb directly; they submit a step and the engine handles:
      • Retry logic (retry=N kwarg)
      • Timeout enforcement (timeout=T kwarg)
      • Fallback commands (fallback=CMD kwarg)
      • if_found / if_not_found conditional branching
      • wait_for deterministic image polling (replaces bare wait)
      • set_state / get_state device state mutation
      • Per-step logging to DeviceState.exec_log
      • Clean cancellation via threading.Event
    """

    def __init__(
        self,
        adb_path_fn:    Callable[[], str | None],
        screencap_fn:   Callable[[str], bytes | None],
        match_image_fn: Callable[[bytes, str], tuple],
        status_cb:      Callable[[str], None] = lambda s: None,
        online_check_fn: Callable[[str], bool] | None = None,
    ):
        self._adb       = adb_path_fn
        self._screencap = screencap_fn
        self._match     = match_image_fn
        self._status    = status_cb
        # Optional heartbeat: callable(device_id) → bool.  When supplied,
        # _run_step checks the device is still online before every command.
        self._online_check = online_check_fn
        # Plugin-registered extra command handlers: cmd_name → callable
        self._extra_handlers: dict[str, Callable] = {}

    # ── Plugin integration ─────────────────────────────────────────────────────
    def register_command(self, cmd: str, handler: Callable):
        """Plugins call this to add new commands to the engine."""
        self._extra_handlers[cmd.lower()] = handler

    # ── Public API ─────────────────────────────────────────────────────────────
    def execute(
        self,
        steps:        list,
        device_state: DeviceState,
        cancel_event: threading.Event | None = None,
    ):
        """
        Run a full list of AutomationSteps on one device.
        Stops early if cancel_event is set.
        Returns (ok_count, fail_count).
        """
        ok = fail = 0
        for step in steps:
            if cancel_event and cancel_event.is_set():
                device_state.log_entry("CANCEL", "Execution cancelled.")
                break
            try:
                self.dispatch(step, device_state, cancel_event)
                ok += 1
            except StepError as e:
                fail += 1
                device_state.set("last_error", str(e))
                device_state.increment("fail_count")
                device_state.log_entry("ERROR", f"{step.cmd}: {e}")
                self._status(f"[{device_state.device_id}] FAIL: {e}")
                # Non-recoverable errors stop the script
                if not e.recoverable:
                    break
        return ok, fail

    def dispatch(
        self,
        step:         AutomationStep,
        device_state: DeviceState,
        cancel_event: threading.Event | None = None,
    ):
        """
        Execute one step with retry/fallback/timeout logic.
        Raises StepError on final failure.
        """
        device_state.increment("step_count")
        max_retries = max(1, step.kwargs.get("retry", 1))
        last_exc    = None

        for attempt in range(max_retries):
            if cancel_event and cancel_event.is_set():
                return
            try:
                self._run_step(step, device_state, cancel_event)
                device_state.log_entry(
                    "OK",
                    f"{step.cmd} {' '.join(step.args)}"
                    + (f" (attempt {attempt+1})" if attempt > 0 else ""),
                )
                return
            except StepError as exc:
                last_exc = exc
                device_state.log_entry(
                    "RETRY",
                    f"{step.cmd} attempt {attempt+1}/{max_retries}: {exc}",
                )
                if attempt < max_retries - 1:
                    time.sleep(0.6)

        # All retries exhausted — try fallback
        fallback_cmd = step.kwargs.get("fallback")
        if fallback_cmd:
            fb_step = ScriptParser().parse_line(fallback_cmd)
            if fb_step:
                device_state.log_entry("FALLBACK", fallback_cmd)
                try:
                    self._run_step(fb_step, device_state, cancel_event)
                    return
                except StepError as fb_exc:
                    raise StepError(
                        f"{step.cmd} failed after {max_retries} retries "
                        f"and fallback '{fallback_cmd}' also failed: {fb_exc}",
                        step=step,
                    ) from fb_exc

        raise last_exc or StepError(f"{step.cmd} failed", step=step)

    # ── Click jitter ────────────────────────────────────────────────────────────
    @staticmethod
    def _jitter(x: int, y: int, radius: int = 5) -> tuple:
        """
        Add a small random offset to tap coordinates to simulate human-like
        tapping variance.  This avoids bot-detection systems that fingerprint
        automation by recognising pixel-perfect repeated coordinates.

        radius — maximum pixel deviation in any direction (default 5 px).
        Scripts can override per-step:  click 540 960 jitter=0  to disable,
        or  imageclick login.png jitter=12  for a wider spread.
        """
        return (
            x + random.randint(-radius, radius),
            y + random.randint(-radius, radius),
        )

    # ── Visual debug helper ─────────────────────────────────────────────────────
    def _save_debug_image(
        self,
        device_id: str,
        step: AutomationStep,
        raw_png: bytes | None,
    ) -> str | None:
        """
        When a template-based step fails, run matchTemplate anyway (ignoring
        the confidence threshold), draw a red rectangle around the best-guess
        location, and save the annotated PNG as failure_debug_<device>.png
        in the user's home directory.

        This gives immediate visual feedback on *why* a template didn't match —
        whether the element wasn't on screen at all, or was just offset/scaled
        differently than expected.

        Returns the saved file path, or None if it could not be produced.
        Uses the same safe _cv2/_np import pattern as _match_template so it
        degrades gracefully on headless servers.
        """
        # Only meaningful for image-based commands
        img_path = None
        if step.cmd in ("imageclick", "wait_for") and step.args:
            img_path = step.args[0]
        if not img_path or not os.path.exists(img_path) or not raw_png:
            return None

        try:
            import cv2 as _cv2
            import numpy as _np
        except Exception as exc:
            log.warning("_save_debug_image: cv2/numpy unavailable — %s", exc)
            return None

        try:
            nparr    = _np.frombuffer(raw_png, _np.uint8)
            screen   = _cv2.imdecode(nparr, _cv2.IMREAD_COLOR)
            template = _cv2.imread(img_path)
            if screen is None or template is None:
                return None

            th, tw = template.shape[:2]
            ih, iw = screen.shape[:2]
            if tw > iw or th > ih:
                return None

            result               = _cv2.matchTemplate(screen, template, _cv2.TM_CCOEFF_NORMED)
            _, max_val, _, max_loc = _cv2.minMaxLoc(result)

            # Annotated overlay — red rectangle at best-guess match location
            debug = screen.copy()
            x1, y1 = max_loc
            x2, y2 = x1 + tw, y1 + th
            _cv2.rectangle(debug, (x1, y1), (x2, y2), (0, 0, 255), 3)
            label = f"Best match: {max_val:.2f} (threshold 0.80)"
            _cv2.putText(debug, label, (x1, max(y1 - 10, 20)),
                         _cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 0, 255), 2)

            # Sanitise device id for use in a filename
            safe_dev = re.sub(r"[^a-zA-Z0-9_\-]", "_", device_id)
            out_path = os.path.join(
                os.path.expanduser("~"),
                f"failure_debug_{safe_dev}.png",
            )
            _cv2.imwrite(out_path, debug)
            log.info(
                "Visual debug image saved: %s (confidence %.2f)", out_path, max_val
            )
            return out_path
        except Exception as exc:
            log.warning("_save_debug_image failed: %s", exc)
            return None

    # ── Step implementations ───────────────────────────────────────────────────
    def _run_step(
        self,
        step:         AutomationStep,
        ds:           DeviceState,
        cancel_event: threading.Event | None,
    ):
        adb = self._adb()
        dev = ds.device_id
        cmd = step.cmd
        a   = step.args
        kw  = step.kwargs

        # ── Device heartbeat (Recommended Next Step) ───────────────────────────
        # Check the device is still online before executing any command.
        # This surfaces "device offline" / "unauthorized" immediately as a
        # non-recoverable StepError instead of letting the command hang for
        # the full timeout and then producing a cryptic ADB error.
        # Pure wait/set_state/assert_state commands don't touch ADB, so we
        # skip the check for those to avoid unnecessary round-trips.
        if self._online_check and cmd not in ("wait", "set_state",
                                              "assert_state", "find_text"):
            if not self._online_check(dev):
                raise StepError(
                    f"Device '{dev}' is offline or unauthorised — "
                    "check emulator is running and ADB is connected.",
                    step=step,
                    recoverable=False,
                )

        # ── Plugin-registered commands ─────────────────────────────────────────
        if cmd in self._extra_handlers:
            self._extra_handlers[cmd](step, ds, adb, cancel_event)
            return

        # ── wait ───────────────────────────────────────────────────────────────
        if cmd == "wait":
            secs = float(a[0]) if a else 1.0
            deadline = time.monotonic() + secs
            while time.monotonic() < deadline:
                if cancel_event and cancel_event.is_set():
                    return
                time.sleep(min(0.1, deadline - time.monotonic()))
            return

        # ── wait_for — deterministic image-based waiting ───────────────────────
        if cmd == "wait_for":
            if not a:
                raise StepError("wait_for requires an image path", step=step)
            img_path = a[0]
            timeout  = float(kw.get("timeout", 10.0))
            deadline = time.monotonic() + timeout
            last_raw = None
            while time.monotonic() < deadline:
                if cancel_event and cancel_event.is_set():
                    return
                raw = self._screencap(dev)
                if raw:
                    last_raw = raw
                    x, y = self._match(raw, img_path)
                    if x is not None:
                        ds.log_entry("FOUND", f"wait_for {img_path} → ({x},{y})")
                        return
                time.sleep(0.8)
            # Timeout — save annotated debug image showing best-guess match
            debug_path = self._save_debug_image(dev, step, last_raw)
            debug_hint = (f" Debug image: {debug_path}" if debug_path else "")
            raise StepError(
                f"wait_for: '{img_path}' not found within {timeout}s.{debug_hint}",
                step=step,
            )

        # ── back ───────────────────────────────────────────────────────────────
        if cmd == "back":
            self._adb_run(adb, dev, ["shell", "input", "keyevent", "4"], kw)
            return

        # ── click ──────────────────────────────────────────────────────────────
        if cmd == "click":
            if len(a) < 2:
                raise StepError("click requires x y", step=step)
            jitter_r = int(kw.get("jitter", 5))
            cx, cy   = self._jitter(int(a[0]), int(a[1]), jitter_r)
            self._adb_run(adb, dev, ["shell", "input", "tap", str(cx), str(cy)], kw)
            return

        # ── type ───────────────────────────────────────────────────────────────
        if cmd == "type":
            if not a:
                raise StepError("type requires text", step=step)
            text = " ".join(a).replace(" ", "%s").replace("\\", "\\\\").replace('"', '\\"')
            self._adb_run(adb, dev, ["shell", "input", "text", text], kw, timeout=12)
            return

        # ── swipe ──────────────────────────────────────────────────────────────
        if cmd == "swipe":
            if len(a) < 4:
                raise StepError("swipe requires x1 y1 x2 y2", step=step)
            self._adb_run(
                adb, dev,
                ["shell", "input", "swipe", a[0], a[1], a[2], a[3]],
                kw, timeout=10,
            )
            return

        # ── keyevent ───────────────────────────────────────────────────────────
        if cmd == "keyevent":
            if not a:
                raise StepError("keyevent requires a key code", step=step)
            self._adb_run(adb, dev, ["shell", "input", "keyevent", a[0]], kw)
            return

        # ── launch ─────────────────────────────────────────────────────────────
        if cmd == "launch":
            if not a:
                raise StepError("launch requires a package name", step=step)
            self._adb_run(
                adb, dev,
                ["shell", "monkey", "-p", a[0],
                 "-c", "android.intent.category.LAUNCHER", "1"],
                kw, timeout=12,
            )
            return

        # ── imageclick ─────────────────────────────────────────────────────────
        if cmd == "imageclick":
            if not a:
                raise StepError("imageclick requires an image path", step=step)
            raw = self._screencap(dev)
            if not raw:
                raise StepError("imageclick: screencap returned nothing", step=step)
            x, y = self._match(raw, a[0])
            if x is None:
                # Save annotated debug image showing best-guess match location
                self._save_debug_image(dev, step, raw)
                raise StepError(
                    f"imageclick: '{a[0]}' not found on screen "
                    f"(debug image saved to ~/failure_debug_*.png)",
                    step=step,
                )
            jitter_r = int(kw.get("jitter", 5))
            jx, jy   = self._jitter(x, y, jitter_r)
            self._adb_run(
                adb, dev, ["shell", "input", "tap", str(jx), str(jy)], kw
            )
            return

        # ── if_found / if_not_found — conditional branching ────────────────────
        if cmd in ("if_found", "if_not_found"):
            if not a:
                raise StepError(f"{cmd} requires an image path", step=step)
            raw  = self._screencap(dev)
            x, _ = self._match(raw, a[0]) if raw else (None, None)
            found    = x is not None
            take_then = (found and cmd == "if_found") or \
                        (not found and cmd == "if_not_found")
            branch = kw.get("then") if take_then else kw.get("else_")
            if branch:
                fb_step = ScriptParser().parse_line(branch)
                if fb_step:
                    self._run_step(fb_step, ds, cancel_event)
            return

        # ── set_state key=value ─────────────────────────────────────────────────
        if cmd == "set_state":
            for part in a:
                if "=" in part:
                    k, _, v = part.partition("=")
                    ds.set(k, v)
            # also accept as kwargs
            for k, v in kw.items():
                if k not in ("retry", "timeout", "fallback", "then", "else_"):
                    ds.set(k, v)
            return

        # ── set variable_name value — inline variable injection ────────────────
        # Lets scripts define or overwrite DeviceState variables without the UI:
        #   set username MyAccount
        #   set target_user john_doe
        #   set greeting "Hello World"
        if cmd == "set":
            if len(a) < 2:
                raise StepError("set requires: set variable_name value", step=step)
            var_name = a[0]
            raw_val  = " ".join(a[1:]).strip().strip('"').strip("'")
            ds.set(var_name, raw_val)
            ds.log_entry("SET", f"set {var_name} = '{raw_val}'")
            return

        # ── assert_state key=expected (logs warning but does not halt) ──────────
        if cmd == "assert_state":
            for part in a:
                if "=" in part:
                    k, _, expected = part.partition("=")
                    actual = str(ds.get(k, ""))
                    if actual != expected:
                        ds.log_entry(
                            "WARN",
                            f"assert_state: {k} expected '{expected}' got '{actual}'",
                        )
            return

        # ── home ───────────────────────────────────────────────────────────────
        if cmd == "home":
            self._adb_run(adb, dev, ["shell", "input", "keyevent", "3"], kw)
            return

        # ── click_text "Button Label" — Accessibility Tree tap ─────────────────
        # Uses uiautomator dump to find a UI element by its visible text or
        # content-description and taps its centre.  Works without image templates.
        if cmd == "click_text":
            if not a:
                raise StepError("click_text requires a text argument", step=step)
            query   = " ".join(a)
            timeout = float(kw.get("timeout", 10.0))
            xml     = _ui_auto.dump(adb, dev, timeout=timeout)
            if not xml:
                raise StepError(
                    "click_text: uiautomator dump returned nothing — "
                    "is the device awake and unlocked?",
                    step=step,
                )
            coords = _ui_auto.find_by_text(xml, query)
            if coords is None:
                raise StepError(
                    f"click_text: no element with text '{query}' found in UI tree",
                    step=step,
                )
            x, y = coords
            jitter_r = int(kw.get("jitter", 5))
            jx, jy   = self._jitter(x, y, jitter_r)
            ds.log_entry("UI", f"click_text '{query}' → ({jx},{jy})")
            self._adb_run(adb, dev,
                          ["shell", "input", "tap", str(jx), str(jy)], kw)
            return

        # ── find_text "Label" var=found — query without tapping ────────────────
        # Stores "1" in DeviceState if found, "0" if not.  Never raises StepError
        # so scripts can use it for conditional branching:
        #   find_text "Log In" var=is_logged_out
        #   if_found login.png then click_text "Log In"
        if cmd == "find_text":
            if not a:
                raise StepError("find_text requires a text argument", step=step)
            query  = " ".join(a)
            var    = kw.get("var", "find_text_result")
            xml    = _ui_auto.dump(adb, dev, timeout=float(kw.get("timeout", 10.0)))
            found  = _ui_auto.find_by_text(xml, query) is not None if xml else False
            ds.set(var, "1" if found else "0")
            ds.log_entry("UI", f"find_text '{query}' → {'found' if found else 'not found'}")
            return

        # ── dump_ui var=ui_xml — store raw accessibility XML in DeviceState ────
        # Useful for debugging or feeding into a plugin for custom parsing.
        #   dump_ui var=tree
        #   # DeviceState["tree"] now contains the full uiautomator XML string
        if cmd == "dump_ui":
            var = kw.get("var", "ui_xml")
            xml = _ui_auto.dump(adb, dev, timeout=float(kw.get("timeout", 12.0)))
            if xml is None:
                raise StepError("dump_ui: uiautomator dump failed", step=step)
            ds.set(var, xml)
            texts = _ui_auto.all_texts(xml)
            ds.set("ui_visible_texts", json.dumps(texts[:50]))   # first 50 elements
            ds.log_entry("UI", f"dump_ui: {len(xml)} chars, {len(texts)} text nodes")
            return

        # ── wait_text "Label" timeout=10 — poll until element appears ──────────
        # Combines uiautomator polling with a timeout — the deterministic
        # equivalent of `wait N` for text-based UI detection.
        if cmd == "wait_text":
            if not a:
                raise StepError("wait_text requires a text argument", step=step)
            query    = " ".join(a)
            timeout  = float(kw.get("timeout", 10.0))
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if cancel_event and cancel_event.is_set():
                    return
                xml    = _ui_auto.dump(adb, dev, timeout=6.0)
                coords = _ui_auto.find_by_text(xml, query) if xml else None
                if coords is not None:
                    ds.log_entry("UI", f"wait_text '{query}' appeared")
                    return
                time.sleep(1.0)
            raise StepError(
                f"wait_text: '{query}' not found in UI tree within {timeout}s",
                step=step,
            )

        # ── read_text x1 y1 x2 y2 var=my_var — OCR a screen region ────────────
        # Takes a screencap, crops to the given bounding box (pixel coords at
        # full device resolution), runs OCR, and stores the result in DeviceState.
        #
        #   read_text 100 200 400 500 var=button_label
        #   # DeviceState["button_label"] = "Log In"
        #
        # If no coordinates are given, OCRs the entire screen.
        if cmd == "read_text":
            var     = kw.get("var", "ocr_result")
            raw_png = self._screencap(dev)
            if not raw_png:
                raise StepError("read_text: screencap returned nothing", step=step)
            try:
                coords = [int(v) for v in a[:4]]
                x1, y1, x2, y2 = coords if len(coords) == 4 else (0, 0, 0, 0)
            except (ValueError, IndexError):
                x1 = y1 = x2 = y2 = 0
            text = _ocr.read_bytes(raw_png, x1, y1, x2, y2)
            ds.set(var, text)
            ds.log_entry("OCR", f"read_text [{x1},{y1},{x2},{y2}] → '{text[:60]}'")
            return

        # ── read_screen var=my_var — OCR the full screen ───────────────────────
        # Shorthand for read_text with no coordinates.
        #   read_screen var=page_content
        if cmd == "read_screen":
            var     = kw.get("var", "screen_text")
            raw_png = self._screencap(dev)
            if not raw_png:
                raise StepError("read_screen: screencap returned nothing", step=step)
            text = _ocr.read_bytes(raw_png)
            ds.set(var, text)
            ds.log_entry("OCR", f"read_screen → '{text[:80]}'")
            return

        # ── assert_screen_text expected=Login — fail if text not on screen ─────
        # Runs full-screen OCR and raises StepError if expected text is absent.
        # Uses retry=N / fallback=CMD like any other step.
        #
        #   assert_screen_text expected=Welcome retry=2
        if cmd == "assert_screen_text":
            expected = str(kw.get("expected", " ".join(a))).strip().lower()
            if not expected:
                raise StepError("assert_screen_text requires expected=<text>",
                                step=step)
            raw_png = self._screencap(dev)
            if not raw_png:
                raise StepError("assert_screen_text: screencap returned nothing",
                                step=step)
            found_text = _ocr.read_bytes(raw_png).lower()
            if expected not in found_text:
                raise StepError(
                    f"assert_screen_text: '{expected}' not found on screen "
                    f"(got: '{found_text[:120]}')",
                    step=step,
                )
            ds.log_entry("OCR", f"assert_screen_text '{expected}' ✓")
            return

        raise StepError(f"Unknown command: '{cmd}'", step=step, recoverable=False)

    # ── ADB helper ─────────────────────────────────────────────────────────────
    def _adb_run(
        self,
        adb:     str,
        device:  str,
        args:    list,
        kw:      dict,
        timeout: float = 7.0,
    ):
        if not adb:
            raise StepError("ADB path not found — is the SDK installed?",
                            recoverable=False)
        t = float(kw.get("timeout", timeout))
        try:
            # PIPE-BUFFER SAFETY: capture_output=True (i.e. PIPE for both
            # stdout and stderr) is safe for all short-output ADB commands
            # (tap, swipe, keyevent, launch, etc.) because subprocess.run()
            # calls communicate() internally, which drains both pipes in
            # parallel threads.  The timeout= parameter ensures that if a
            # deadlock somehow occurs the call raises TimeoutExpired rather
            # than hanging forever.
            #
            # Commands that stream LARGE data (screencap, logcat, screen
            # recording) MUST NOT route through this helper — they use
            # subprocess.Popen with incremental reads (see _screencap).
            # check=False is explicit so we handle returncode ourselves and
            # produce a descriptive StepError rather than a bare CalledProcessError.
            result = subprocess.run(
                [adb, "-s", device] + args,
                capture_output=True,
                timeout=t,
                check=False,
            )
            if result.returncode != 0:
                err = result.stderr.decode(errors="replace").strip()
                # FIX (Hidden ADB Errors): some ADB builds write errors to
                # stdout; fall back there when stderr is empty.
                if not err:
                    err = result.stdout.decode(errors="replace").strip()
                if not err:
                    err = f"(no output — exit code {result.returncode})"
                raise StepError(f"ADB returned {result.returncode}: {err}")
        except subprocess.TimeoutExpired as e:
            raise StepError(f"ADB timed out after {t}s") from e
        except StepError:
            raise
        except Exception as e:
            raise StepError(f"ADB error: {e}") from e


# ── Plugin system ──────────────────────────────────────────────────────────────
class PluginBase:
    """
    Base class for automation plugins.

    To create a plugin, subclass PluginBase, override the relevant methods,
    and save the file anywhere.  Use the Plugin Manager in the sidebar to load it.

    Example minimal plugin:
        class MyPlugin(PluginBase):
            name    = "My Bot"
            version = "1.0"

            def get_commands(self):
                return {
                    "my_tap": self._my_tap,
                }

            def _my_tap(self, step, device_state, adb, cancel_event):
                # step.args / step.kwargs available
                pass

            def get_nl_patterns(self):
                return [
                    (r"tap my widget", lambda m, v, **kw: ["my_tap 100 200"]),
                ]
    """
    name:    str = "unnamed"
    version: str = "1.0"

    def register(
        self,
        parser:  "NLParser",
        engine:  AutomationEngine,
        ui:      Any,   # AndroidProSuite instance
    ):
        """Called once when plugin is loaded.  Register commands and NL patterns."""
        for cmd, handler in self.get_commands().items():
            engine.register_command(cmd, handler)
        for pattern, producer in self.get_nl_patterns():
            parser.add_pattern(pattern, producer)

    def get_commands(self) -> dict:
        """Return {cmd_name: callable(step, device_state, adb, cancel_event)}."""
        return {}

    def get_nl_patterns(self) -> list:
        """
        Return [(regex_pattern, producer)] where producer(match, variables,
        app, screen_w, screen_h) → list[str] of script lines.
        """
        return []

    def describe(self) -> str:
        return f"{self.name} v{self.version}"


class PluginRegistry:
    """Loads, stores, and queries all active plugins."""

    def __init__(self):
        self._plugins: list = []

    def load_from_file(self, path: str) -> PluginBase | None:
        """Dynamically import a .py file and find a PluginBase subclass."""
        spec   = importlib.util.spec_from_file_location("_plugin", path)
        module = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(module)
        except Exception as exc:
            log.error("Plugin load error (%s): %s", path, exc)
            return None

        for name, obj in inspect.getmembers(module, inspect.isclass):
            if issubclass(obj, PluginBase) and obj is not PluginBase:
                instance = obj()
                self._plugins.append(instance)
                log.info("Plugin loaded: %s", instance.describe())
                return instance
        return None

    def activate_all(self, parser, engine, ui):
        for plugin in self._plugins:
            try:
                plugin.register(parser, engine, ui)
            except Exception as exc:
                log.error("Plugin register error (%s): %s", plugin.name, exc)

    def names(self) -> list:
        return [p.describe() for p in self._plugins]

    def remove(self, index: int):
        if 0 <= index < len(self._plugins):
            self._plugins.pop(index)


# ── Execution Manager — ThreadPoolExecutor with cancel & queue ─────────────────
class ExecutionManager:
    """
    Runs AutomationStep lists across multiple devices simultaneously.

    Each device gets its own thread inside a ThreadPoolExecutor.
    A cancel event per device (plus a global cancel) allows fine-grained
    cancellation.  All result messages are queued for thread-safe UI delivery.
    """

    def __init__(self, engine: AutomationEngine, max_workers: int = 16):
        self._engine      = engine
        self._pool        = ThreadPoolExecutor(max_workers=max_workers,
                                               thread_name_prefix="apm-worker")
        self._futures:    dict = {}   # device_id → Future
        self._cancel:     dict = {}   # device_id → threading.Event
        self._global_cancel = threading.Event()
        self.result_queue: queue.Queue = queue.Queue()
        # FIX (Ghost Thread Race): _futures and _cancel are written by the
        # spawner (run_on_devices), read+written by cancel_all/cancel_device,
        # and read by is_running — all potentially on different threads.
        # This lock serialises every dict access so a "Cancel All" fired while
        # threads are still being spawned never misses a freshly added event.
        self._lock = threading.Lock()

    # ── Run ────────────────────────────────────────────────────────────────────
    def run_on_devices(
        self,
        steps:       list,
        devices:     list,
        device_states: dict,   # device_id → DeviceState (created by caller)
        on_complete: Callable | None = None,
    ) -> dict:
        """
        Submit steps to all devices.  Returns {device_id: Future}.
        Caller should not block; listen on result_queue for messages.

        FIX (Orphaned Threads): The original implementation called
        self._futures.clear() and self._cancel.clear() unconditionally at
        the top of this method.  When run_bot() dispatches scripts in a loop
        (one _run_steps_on_devices call per device), every iteration wiped
        the tracking state for previously submitted devices:

          • self._futures.clear() — the app lost references to all earlier
            device Futures, making it impossible to check whether they
            finished or to join them on shutdown.
          • self._cancel.clear() — their threading.Event handles were
            destroyed, so cancel_all() / cancel_device() could no longer
            signal them.  "Cancel All" only stopped the last-submitted
            device; every earlier device ran unchecked to completion.

        Fix: Remove both blanket clears.  The per-device loop below already
        writes into self._futures[dev] and self._cancel[dev] by key, so new
        submissions coexist safely with already-running ones.  We still
        clear only the *global* cancel event so a new batch isn't born
        pre-cancelled from a previous cancel_all() call.
        """
        # Reset the global cancel flag for the incoming batch only.
        # Per-device futures/events are updated per-key below — blanket
        # clears would orphan any in-progress device threads.
        self._global_cancel.clear()

        # FIX (Ghost Thread Race + Memory Leak): Both the pruning step and the
        # submission loop mutate self._futures / self._cancel.  Concurrent
        # calls from cancel_all() / cancel_device() also read these dicts.
        # Holding self._lock for the entire block guarantees that:
        #  • A cancel_all() fired mid-submission sees a consistent dict and
        #    signals every thread that has already been registered — no ghosts.
        #  • Completed-future pruning and new submissions are one atomic step,
        #    so the dict never holds stale Future objects between operations.
        with self._lock:
            # Prune completed futures first (memory-leak prevention).
            completed_devs = [dev for dev, fut in self._futures.items()
                              if fut.done()]
            for dev in completed_devs:
                self._futures.pop(dev, None)
                self._cancel.pop(dev, None)

            for dev in devices:
                ev = threading.Event()
                # If the global cancel was set before we got the lock, pre-set
                # the per-device event so the newly submitted thread exits
                # immediately rather than running unchecked.
                if self._global_cancel.is_set():
                    ev.set()
                self._cancel[dev] = ev
                ds = device_states.setdefault(dev, DeviceState(dev))
                future = self._pool.submit(
                    self._run_one, steps, dev, ds, ev, on_complete
                )
                self._futures[dev] = future

            return dict(self._futures)

    def _run_one(
        self,
        steps:       list,
        device_id:   str,
        ds:          DeviceState,
        cancel_ev:   threading.Event,
        on_complete: Callable | None,
    ):
        self.result_queue.put(("START", device_id, f"Starting {len(steps)} steps…"))
        ok = fail = 0
        try:
            ok, fail = self._engine.execute(steps, ds, cancel_ev)
        except Exception as exc:
            fail += 1
            tb = traceback.format_exc()
            self.result_queue.put(("ERROR", device_id, f"Unhandled: {exc}"))
            log.error("ExecutionManager unhandled on %s:\n%s", device_id, tb)
        finally:
            self.result_queue.put(
                ("DONE", device_id,
                 f"Done — {ok} ok, {fail} failed. "
                 f"State: {json.dumps(ds.snapshot(), default=str)}")
            )
            if on_complete:
                try:
                    on_complete(device_id, ok, fail, ds)
                except Exception:
                    pass

    # ── Cancel ─────────────────────────────────────────────────────────────────
    def cancel_device(self, device_id: str):
        with self._lock:
            ev = self._cancel.get(device_id)
        if ev:
            ev.set()
            self.result_queue.put(("CANCEL", device_id, "Cancellation requested."))

    def cancel_all(self):
        self._global_cancel.set()
        # FIX (Ghost Thread Race): take a locked snapshot of all current
        # per-device events before iterating.  Without the lock, a background
        # spawner thread inserting new keys concurrently could either cause
        # "RuntimeError: dictionary changed size during iteration" or leave a
        # just-registered thread without its cancel event being set.
        with self._lock:
            events = list(self._cancel.values())
        for ev in events:
            ev.set()
        self.result_queue.put(("CANCEL", "*", "All devices cancelled."))

    def is_running(self) -> bool:
        with self._lock:
            futures = list(self._futures.values())
        return any(not f.done() for f in futures)

    def shutdown(self):
        self.cancel_all()
        self._pool.shutdown(wait=False)


# ══════════════════════════════════════════════════════════════════════════════
# UIAutomatorHelper
# Uses `adb shell uiautomator dump` to fetch the live accessibility tree, then
# parses the XML to find UI elements by visible text, content-description, or
# resource-id.  No extra Python dependencies — pure stdlib XML parsing.
#
# Enabled commands (all route through AutomationEngine.dispatch):
#   click_text "Log In"              — find element whose text/desc == value, tap
#   find_text  "Log In" var=found    — 1/0 stored in DeviceState; no tap
#   dump_ui    var=ui_xml            — pull raw XML into DeviceState for inspection
#   wait_text  "Log In" timeout=10   — poll until element appears, then tap
# ══════════════════════════════════════════════════════════════════════════════
class UIAutomatorHelper:
    """
    Wraps `adb shell uiautomator dump` + XML parsing to make the Android
    accessibility tree queryable from the automation engine.

    The dump is written to /sdcard/window_dump.xml on the device, pulled
    over ADB as text, and parsed with stdlib xml.etree.ElementTree — no
    extra dependencies needed.
    """

    REMOTE_DUMP = "/sdcard/window_dump.xml"

    def dump(self, adb: str, device: str, timeout: float = 10.0) -> str | None:
        """
        Run uiautomator dump on the device and return the XML string,
        or None on failure.

        FIX (Silent Failure): The original implementation did not inspect the
        dump command's output or return code.  If /sdcard is not mounted,
        storage is full, or the device is locked, uiautomator writes an error
        message to stdout/stderr instead of XML and exits non-zero.  We now:
          • Check the dump subcommand's return code and output for error tokens.
          • Validate that the pulled file starts with '<' (is actual XML).
          • Return None explicitly on any of these failure paths so callers can
            raise a meaningful StepError instead of crashing on a parse error.
        """
        try:
            # Some builds write to stdout, others only to the file
            dump_result = subprocess.run(
                [adb, "-s", device, "shell",
                 f"uiautomator dump {self.REMOTE_DUMP}"],
                capture_output=True, timeout=timeout,
            )
            dump_stdout = dump_result.stdout.decode(errors="replace").lower()
            dump_stderr = dump_result.stderr.decode(errors="replace").lower()

            # Detect known failure indicators: storage errors, locked screen,
            # or explicit "error" / "failed" strings from uiautomator.
            failure_tokens = ("error", "failed", "exception", "permission denied",
                              "not mounted", "read-only")
            if dump_result.returncode != 0 or any(
                tok in dump_stdout or tok in dump_stderr
                for tok in failure_tokens
            ):
                log.warning(
                    "UIAutomator dump reported an error on %s "
                    "(rc=%d): stdout=%r stderr=%r",
                    device, dump_result.returncode,
                    dump_stdout[:200], dump_stderr[:200],
                )
                return None

            result = subprocess.run(
                [adb, "-s", device, "shell", "cat", self.REMOTE_DUMP],
                capture_output=True, timeout=timeout,
            )
            xml_bytes = result.stdout
            if not xml_bytes:
                log.warning(
                    "UIAutomator dump pulled an empty file on %s — "
                    "/sdcard may not be mounted or storage is full.", device
                )
                return None

            xml = xml_bytes.decode("utf-8", errors="replace")
            # Sanity-check: the file must begin with a valid XML declaration
            # or an element tag.  If not, the dump silently wrote an error
            # string (e.g. "java.lang.RuntimeException: …") to the file.
            if not xml.lstrip().startswith("<"):
                log.warning(
                    "UIAutomator dump file on %s does not contain XML "
                    "(content: %r…) — device may be locked or SD card absent.",
                    device, xml[:120],
                )
                return None

            return xml
        except Exception as exc:
            log.warning("UIAutomator dump failed on %s: %s", device, exc)
            return None

    def find_by_text(self, xml: str, query: str) -> tuple | None:
        """
        Search the accessibility tree for a node whose `text` or
        `content-desc` attribute matches `query` (case-insensitive).
        Returns the centre (x, y) of the node's bounds, or None.
        """
        if not xml:
            return None
        import xml.etree.ElementTree as ET
        try:
            root = ET.fromstring(xml)
        except ET.ParseError as exc:
            log.warning("UIAutomator XML parse error: %s", exc)
            return None

        query_lower = query.strip().lower()
        for node in root.iter("node"):
            text     = (node.get("text", "") or "").strip().lower()
            desc     = (node.get("content-desc", "") or "").strip().lower()
            res_id   = (node.get("resource-id", "") or "").strip().lower()
            if query_lower in (text, desc) or query_lower in res_id:
                bounds = node.get("bounds", "")
                # Bounds format: "[x1,y1][x2,y2]"
                m = re.findall(r"\[(\d+),(\d+)\]", bounds)
                if len(m) == 2:
                    x1, y1 = int(m[0][0]), int(m[0][1])
                    x2, y2 = int(m[1][0]), int(m[1][1])
                    return (x1 + x2) // 2, (y1 + y2) // 2
        return None

    def all_texts(self, xml: str) -> list:
        """
        Return a list of all non-empty text/content-desc values in the tree.
        Useful for `read_ui` data extraction.
        """
        if not xml:
            return []
        import xml.etree.ElementTree as ET
        texts = []
        try:
            root = ET.fromstring(xml)
            for node in root.iter("node"):
                t = (node.get("text", "") or "").strip()
                d = (node.get("content-desc", "") or "").strip()
                if t and t not in texts:
                    texts.append(t)
                if d and d not in texts and d != t:
                    texts.append(d)
        except ET.ParseError:
            pass
        return texts


# ══════════════════════════════════════════════════════════════════════════════
# OCRHelper
# Reads text from a screen region using EasyOCR (preferred, pure Python,
# auto-downloads its own models on first use) with pytesseract as fallback.
#
# Neither library is in the mandatory install list because:
#   • EasyOCR downloads ~1.8 GB of models on first use (large but automatic)
#   • pytesseract requires the system `tesseract` binary to be present
#
# The helper offers to install EasyOCR on first use if neither backend is
# available.  Once installed, model downloads happen silently.
#
# Enabled commands:
#   read_text x1 y1 x2 y2 var=my_var   — OCR that region → DeviceState
#   read_screen var=my_var              — OCR full screen  → DeviceState
#   assert_screen_text expected=Login   — fail if text not found anywhere
# ══════════════════════════════════════════════════════════════════════════════
class OCRHelper:
    """
    Thin wrapper around EasyOCR / pytesseract that pulls a screencap,
    optionally crops it to a bounding box, and returns extracted text.

    Backend resolution order:
        1. easyocr   (pip install easyocr)   — pure Python, no system dep
        2. pytesseract (pip install pytesseract) + system tesseract binary
        3. None → raises StepError with install instructions
    """

    _easyocr_reader = None          # cached across calls to avoid re-loading
    _backend: str | None = None     # "easyocr" | "pytesseract" | None

    @classmethod
    def _resolve_backend(cls) -> str:
        if cls._backend:
            return cls._backend
        if _can_import("easyocr"):
            cls._backend = "easyocr"
            return "easyocr"
        if _can_import("pytesseract") and shutil.which("tesseract"):
            cls._backend = "pytesseract"
            return "pytesseract"
        cls._backend = "none"
        return "none"

    @classmethod
    def _offer_install(cls):
        """
        Prompt once to install easyocr; return True if now available.

        FIX (Headless Blocking): The original implementation called
        tk.messagebox unconditionally.  In a headless or unattended run
        (no DISPLAY, no GUI, CI, server) this blocks indefinitely waiting
        for user input that can never arrive, halting the entire automation.

        We now probe for a usable Tk display first.  If none is available,
        we log a warning and return False so the caller can raise a
        descriptive StepError instead of hanging.
        """
        if not _tk_dialogs_available():
            log.warning(
                "OCR backend unavailable and no GUI display detected "
                "(headless / server mode).  Install EasyOCR manually:\n"
                "  pip install easyocr\n"
                "or install Tesseract and:  pip install pytesseract"
            )
            return False

        try:
            ans = _bootstrap_ask_yes_no(
                "OCR Engine Not Found",
                "OCR commands require EasyOCR.\n\n"
                "Install it now? (~1.8 GB of model data will download on first use.)\n\n"
                "Alternative: install Tesseract via your OS package manager and\n"
                "then  pip install pytesseract",
            )
            if ans:
                try:
                    subprocess.check_call(
                        [sys.executable, "-m", "pip", "install", "--quiet", "easyocr"]
                    )
                    cls._backend = None   # reset so it re-detects
                    return cls._resolve_backend() == "easyocr"
                except Exception as exc:
                    log.error("EasyOCR install failed: %s", exc)
        except Exception as exc:
            log.error("OCR install dialog failed: %s", exc)
        return False

    @classmethod
    def _get_easyocr_reader(cls):
        if cls._easyocr_reader is None:
            import easyocr
            cls._easyocr_reader = easyocr.Reader(["en"], verbose=False)
        return cls._easyocr_reader

    @classmethod
    def read_bytes(
        cls,
        raw_png: bytes,
        x1: int = 0, y1: int = 0,
        x2: int = 0, y2: int = 0,
    ) -> str:
        """
        Run OCR on raw PNG bytes.
        If x1/y1/x2/y2 are all non-zero the image is cropped to that region
        before recognition.  Returns the extracted text string.
        Raises StepError if no backend is available.
        """
        backend = cls._resolve_backend()
        if backend == "none":
            if not cls._offer_install():
                raise StepError(
                    "No OCR backend available.  Install EasyOCR:\n"
                    "  pip install easyocr\n"
                    "or install Tesseract + pip install pytesseract",
                    recoverable=False,
                )
            backend = cls._resolve_backend()
            if backend == "none":
                raise StepError("OCR backend still unavailable after install attempt.",
                                recoverable=False)

        # Decode bytes → PIL Image
        img = Image.open(io.BytesIO(raw_png)).convert("RGB")
        if x1 or y1 or x2 or y2:
            iw, ih = img.size
            bx1 = max(0, min(iw, x1))
            by1 = max(0, min(ih, y1))
            bx2 = max(0, min(iw, x2)) if x2 else iw
            by2 = max(0, min(ih, y2)) if y2 else ih
            if bx2 > bx1 and by2 > by1:
                img = img.crop((bx1, by1, bx2, by2))

        if backend == "easyocr":
            reader  = cls._get_easyocr_reader()
            results = reader.readtext(np.array(img), detail=0)
            return " ".join(results).strip()

        if backend == "pytesseract":
            import pytesseract
            # FIX: Pytesseract's behaviour with an in-memory PIL Image object
            # varies by Tesseract version and OS — some builds expect a file
            # path or a raw NumPy array.  Converting to NumPy first is the
            # universally safe approach that works on all configurations.
            return pytesseract.image_to_string(np.array(img)).strip()

        return ""


# Singleton helpers shared by the engine
_ui_auto = UIAutomatorHelper()
_ocr     = OCRHelper()


# ══════════════════════════════════════════════════════════════════════════════
# NL Bot — Natural Language → text script lines (feeds into ScriptParser)
# ══════════════════════════════════════════════════════════════════════════════
class NLParser:
    """
    Rule-based natural language → script line converter.

    Plugins can inject extra patterns via add_pattern().
    Output is text lines (not AutomationStep) so the preview textbox stays
    the canonical "source of truth" that humans can inspect and edit.
    """

    PACKAGES: dict = {
        "instagram":  "com.instagram.android",
        "tiktok":     "com.zhiliaoapp.musically",
        "facebook":   "com.facebook.katana",
        "twitter":    "com.twitter.android",
        "x":          "com.twitter.android",
        "youtube":    "com.google.android.youtube",
        "whatsapp":   "com.whatsapp",
        "telegram":   "com.telegram.messenger",
        "snapchat":   "com.snapchat.android",
        "chrome":     "com.android.chrome",
        "settings":   "com.android.settings",
        "camera":     "com.android.camera2",
        "maps":       "com.google.android.apps.maps",
    }

    APP_UI: dict = {
        "instagram": {
            "home_tab":       (54,   1820),
            "search_tab":     (270,  1820),
            "reels_tab":      (540,  1820),
            "shop_tab":       (810,  1820),
            "profile_tab":    (1026, 1820),
            "search_bar":     (540,  150),
            "first_result":   (540,  300),
            "story_first":    (100,  250),
            "story_second":   (300,  250),
            "like_button":    (75,   1450),
            "comment_button": (215,  1450),
            "share_button":   (355,  1450),
            "follow_button":  (810,  380),
            "message_button": (540,  380),
            "username_field": (540,  700),
            "password_field": (540,  830),
            "login_button":   (540,  960),
            "post_first":     (180,  600),
            "scroll_down":    (540,  1200, 540, 400),
            "scroll_up":      (540,  400,  540, 1200),
        },
        "tiktok": {
            "home_tab":       (54,   1820),
            "search_tab":     (270,  1820),
            "profile_tab":    (1026, 1820),
            "search_bar":     (540,  120),
            "first_result":   (540,  300),
            "like_button":    (1020, 900),
            "follow_button":  (540,  380),
            "username_field": (540,  600),
            "password_field": (540,  750),
            "login_button":   (540,  900),
            "scroll_down":    (540,  1400, 540, 400),
            "scroll_up":      (540,  400,  540, 1400),
        },
        "twitter": {
            "home_tab":       (54,   1820),
            "search_tab":     (270,  1820),
            "profile_tab":    (1026, 1820),
            "search_bar":     (540,  120),
            "like_button":    (810,  1600),
            "retweet_button": (540,  1600),
            "reply_button":   (200,  1600),
            "compose_button": (990,  1730),
            "scroll_down":    (540,  1200, 540, 400),
            "scroll_up":      (540,  400,  540, 1200),
        },
    }

    KEY_CODES: dict = {
        "enter":       "66",
        "back":        "4",
        "home":        "3",
        "tab":         "61",
        "delete":      "67",
        "search":      "84",
        "menu":        "82",
        "volume_up":   "24",
        "volume_down": "25",
        "power":       "26",
        "camera":      "27",
        "space":       "62",
    }

    VAR_RE = re.compile(r"\{([^}]+)\}")

    def __init__(self):
        # Extra patterns loaded by plugins: (compiled_regex, producer_fn)
        self._extra: list = []

    def add_pattern(self, pattern: str, producer: Callable):
        self._extra.append((re.compile(pattern, re.IGNORECASE), producer))

    def _sub_vars(self, text: str, variables: dict) -> str:
        return self.VAR_RE.sub(
            lambda m: str(variables.get(m.group(1).strip(), m.group(0))),
            text,
        )

    def _scale(self, coord, sw: int, sh: int):
        bw, bh = 1080, 1920
        if len(coord) == 2:
            return int(coord[0]*sw/bw), int(coord[1]*sh/bh)
        return (int(coord[0]*sw/bw), int(coord[1]*sh/bh),
                int(coord[2]*sw/bw), int(coord[3]*sh/bh))

    def _zone(self, app: str, zone: str, sw: int, sh: int):
        c = self.APP_UI.get(app, {}).get(zone)
        return self._scale(c, sw, sh) if c else None

    def parse(
        self,
        text:      str,
        variables: dict,
        app:       str  = "generic",
        screen_w:  int  = 1080,
        screen_h:  int  = 1920,
    ) -> list:
        app   = app.lower().strip()
        lines = []

        for raw in text.splitlines():
            raw = raw.strip()
            if not raw:
                continue
            if raw.startswith("#"):
                lines.append(raw)
                continue

            line  = self._sub_vars(raw, variables)
            lower = line.lower()

            # ── Plugin extra patterns first ────────────────────────────────────
            matched = False
            for pattern, producer in self._extra:
                m = pattern.match(lower)
                if m:
                    result = producer(m, variables, app=app,
                                      screen_w=screen_w, screen_h=screen_h)
                    lines.extend(result or [])
                    matched = True
                    break
            if matched:
                continue

            # ── Built-in patterns ──────────────────────────────────────────────
            # wait
            m = re.match(r"wait\s+(\d+\.?\d*)\s*(?:second|sec|s)?s?$", lower)
            if m:
                lines.append(f"wait {m.group(1)}"); continue

            # wait for image
            m = re.match(r"wait\s+for\s+(.+\.png)\s*(?:timeout=(\d+))?$", lower)
            if m:
                t = m.group(2) or "10"
                lines.append(f"wait_for {m.group(1)} timeout={t}"); continue

            # back
            if re.match(r"(?:go\s+)?back$", lower):
                lines.append("back"); continue

            # home
            if re.match(r"(?:go\s+)?home$", lower):
                lines.append("keyevent 3"); continue

            # press key
            m = re.match(r"press\s+(?:the\s+)?(\w+)\s+key$", lower)
            if m:
                code = self.KEY_CODES.get(m.group(1))
                lines.append(f"keyevent {code}" if code else f"# Unknown key: {m.group(1)}")
                continue

            # press enter
            if re.match(r"(?:press|tap|hit)\s+enter$", lower):
                lines.append("keyevent 66"); continue

            # open app
            m = re.match(r"(?:open|launch|start|go to)\s+(.+)$", lower)
            if m:
                pkg = self.PACKAGES.get(m.group(1).strip())
                if pkg:
                    lines += [f"# Open {m.group(1)}", f"launch {pkg}", "wait 3"]
                else:
                    lines.append(f"# [open]: unknown app '{m.group(1)}'")
                continue

            # type
            m = re.match(r"(?:type|enter|input|write|fill in?|put in?)\s+(.+)$", lower)
            if m:
                lines.append(f"type {m.group(1)}"); continue

            # username is X
            m = re.match(
                r"(?:username|user name|user|email|login id|account)\s+"
                r"(?:is|=|:)\s*(.+)$", lower)
            if m:
                z = self._zone(app, "username_field", screen_w, screen_h)
                if z: lines += [f"click {z[0]} {z[1]}", "wait 0.5"]
                lines.append(f"type {m.group(1)}"); continue

            # password is X
            m = re.match(r"(?:password|pass|passcode|pin)\s+(?:is|=|:)\s*(.+)$", lower)
            if m:
                z = self._zone(app, "password_field", screen_w, screen_h)
                if z: lines += [f"click {z[0]} {z[1]}", "wait 0.5"]
                lines.append(f"type {m.group(1)}"); continue

            # log in
            if re.search(r"\b(?:log\s*in|sign\s*in|login|sign\s*up)\b", lower):
                z = self._zone(app, "login_button", screen_w, screen_h)
                lines += ([f"# Tap login", f"click {z[0]} {z[1]}", "wait 3"]
                           if z else ["imageclick login_button.png retry=3", "wait 3"])
                lines.append("set_state logged_in=true")
                continue

            # search
            m = re.match(r"search\s+(?:for\s+)?(?:username\s+)?(?:user\s+)?(.+)$", lower)
            if m:
                q = m.group(1).strip()
                zt = self._zone(app, "search_tab", screen_w, screen_h)
                if zt: lines += [f"click {zt[0]} {zt[1]}", "wait 1"]
                zb = self._zone(app, "search_bar", screen_w, screen_h)
                if zb: lines += [f"click {zb[0]} {zb[1]}", "wait 0.5"]
                lines += [f"type {q}", "wait 1", "keyevent 66", "wait 2"]
                continue

            # view first result / view profile
            if re.search(
                r"(?:view|open|tap|click)\s+(?:the\s+)?(?:first|top)\s+result"
                r"|view\s+(?:the\s+)?(?:user\s+)?profile"
                r"|open\s+(?:the\s+)?profile"
                r"|go\s+to\s+(?:their\s+)?profile", lower):
                z = self._zone(app, "first_result", screen_w, screen_h)
                lines += ([f"# Open profile", f"click {z[0]} {z[1]}", "wait 2"]
                           if z else ["imageclick first_result.png retry=3"])
                continue

            # newest story
            if re.search(
                r"(?:find|open|view|tap|watch)\s+"
                r"(?:the\s+)?(?:newest|latest|most\s+recent|first)\s+"
                r"(?:posted\s+)?story", lower):
                z = self._zone(app, "story_first", screen_w, screen_h)
                lines += ([f"# Tap newest story", f"click {z[0]} {z[1]}", "wait 2"]
                           if z else ["imageclick story_ring.png retry=3"])
                continue

            # like post
            if re.search(r"like\s+(?:the\s+)?(?:post|photo|image|picture|reel|video)", lower):
                z = self._zone(app, "like_button", screen_w, screen_h)
                lines += ([f"# Like", f"click {z[0]} {z[1]}"]
                           if z else ["imageclick like_button.png retry=3"])
                continue

            # follow
            if re.search(r"\bfollow\b", lower):
                z = self._zone(app, "follow_button", screen_w, screen_h)
                lines += ([f"click {z[0]} {z[1]}"]
                           if z else ["imageclick follow_button.png retry=3"])
                continue

            # comment
            m = re.match(r"comment\s+(?:saying\s+)?(?:with\s+)?(.+)$", lower)
            if m:
                z = self._zone(app, "comment_button", screen_w, screen_h)
                if z: lines += [f"click {z[0]} {z[1]}", "wait 1"]
                lines += [f"type {m.group(1)}", "keyevent 66"]; continue
            if re.search(r"\bcomment\b", lower):
                z = self._zone(app, "comment_button", screen_w, screen_h)
                lines += ([f"click {z[0]} {z[1]}"]
                           if z else ["imageclick comment_button.png retry=3"])
                continue

            # scroll
            m = re.match(r"scroll\s+(down|up)(?:\s+(\d+)\s*times?)?", lower)
            if m:
                direction = m.group(1)
                count = int(m.group(2) or 1)
                zk = "scroll_down" if direction == "down" else "scroll_up"
                z  = self._zone(app, zk, screen_w, screen_h)
                if z is None:
                    z = ((540,1200,540,400) if direction == "down"
                         else (540,400,540,1200))
                for _ in range(count):
                    lines += [f"swipe {z[0]} {z[1]} {z[2]} {z[3]}", "wait 0.5"]
                continue

            # swipe direction
            m = re.match(r"swipe\s+(left|right|up|down)", lower)
            if m:
                d = m.group(1)
                cx, cy = screen_w//2, screen_h//2
                dx, dy = screen_w//3, screen_h//4
                sv = {"left":(cx+dx,cy,cx-dx,cy),"right":(cx-dx,cy,cx+dx,cy),
                      "up":(cx,cy+dy,cx,cy-dy),"down":(cx,cy-dy,cx,cy+dy)}[d]
                lines.append(f"swipe {sv[0]} {sv[1]} {sv[2]} {sv[3]}"); continue

            # click at coordinates
            m = re.match(r"(?:tap|click|press)\s+(?:at\s+)?(\d+)\s+(\d+)$", lower)
            if m:
                lines.append(f"click {m.group(1)} {m.group(2)}"); continue

            # tab navigation
            m = re.match(r"(?:go\s+to|tap|open)\s+(?:the\s+)?(\w+)\s+tab$", lower)
            if m:
                tn = m.group(1) + "_tab"
                z  = self._zone(app, tn, screen_w, screen_h)
                lines += ([f"# {m.group(1)} tab", f"click {z[0]} {z[1]}", "wait 1"]
                           if z else [f"imageclick {tn}.png"])
                continue

            # screenshot
            if re.search(r"take\s+(?:a\s+)?screenshot", lower):
                lines += ["keyevent 26", "wait 0.5"]; continue

            # set state manually
            m = re.match(r"set\s+state\s+(\w+)\s*=\s*(.+)$", lower)
            if m:
                lines.append(f"set_state {m.group(1)}={m.group(2)}"); continue

            # ── Accessibility Tree commands ────────────────────────────────────
            # click button/element that says X
            m = re.match(
                r"(?:click|tap|press)\s+"
                r"(?:the\s+)?(?:button|element|item|text|label|link)?\s*"
                r"(?:that\s+)?(?:says?|with\s+text|labeled?|named?)\s+"
                r"[\"']?(.+?)[\"']?$",
                lower,
            )
            if m:
                label = m.group(1).strip().strip("\"'")
                lines.append(f"# Click UI element: '{label}'")
                lines.append(f'click_text {label} retry=2')
                continue

            # wait for element/button/text to appear
            m = re.match(
                r"wait\s+(?:for\s+)?(?:the\s+)?(?:button|element|text|label)?\s*"
                r"[\"']?(.+?)[\"']?\s+to\s+appear(?:\s+timeout=(\d+))?$",
                lower,
            )
            if m:
                label   = m.group(1).strip().strip("\"'")
                timeout = m.group(2) or "10"
                lines.append(f"wait_text {label} timeout={timeout}")
                continue

            # find/check if element with text exists
            m = re.match(
                r"(?:find|check|look\s+for)\s+"
                r"(?:the\s+)?(?:button|element|text|label)?\s*"
                r"[\"']?(.+?)[\"']?\s*(?:on\s+(?:the\s+)?screen)?$",
                lower,
            )
            if m:
                label = m.group(1).strip().strip("\"'")
                lines.append(f"find_text {label} var=find_result")
                continue

            # read text from region / bounding box
            m = re.match(
                r"read\s+text\s+(?:from\s+)?(?:region\s+)?"
                r"(\d+)\s+(\d+)\s+(\d+)\s+(\d+)"
                r"(?:\s+(?:into|save\s+(?:to|as)|var(?:iable)?=)\s*(\w+))?$",
                lower,
            )
            if m:
                x1, y1, x2, y2 = m.group(1), m.group(2), m.group(3), m.group(4)
                var = m.group(5) or "ocr_result"
                lines.append(f"# OCR region [{x1},{y1}] → [{x2},{y2}]")
                lines.append(f"read_text {x1} {y1} {x2} {y2} var={var}")
                continue

            # read / extract all text from the screen
            m = re.match(
                r"(?:read|extract|get|scan)\s+"
                r"(?:all\s+)?(?:the\s+)?text\s+"
                r"(?:from\s+)?(?:the\s+)?(?:full\s+)?screen"
                r"(?:\s+(?:into|var(?:iable)?=)\s*(\w+))?$",
                lower,
            )
            if m:
                var = m.group(1) or "screen_text"
                lines.append(f"read_screen var={var}")
                continue

            # check that expected text appears on screen
            m = re.match(
                r"(?:verify|assert|confirm|check)\s+"
                r"(?:that\s+)?(?:the\s+)?(?:text\s+)?"
                r"[\"']?(.+?)[\"']?\s+"
                r"(?:is\s+)?(?:on|visible\s+on|appears?\s+on)\s+(?:the\s+)?screen",
                lower,
            )
            if m:
                expected = m.group(1).strip().strip("\"'")
                lines.append(f"assert_screen_text expected={expected} retry=2")
                continue

            # dump the full UI tree
            if re.search(
                r"dump\s+(?:the\s+)?(?:ui|accessibility|interface)\s+"
                r"(?:tree|layout|hierarchy)",
                lower,
            ):
                lines.append("dump_ui var=ui_xml")
                continue

            # unrecognised
            lines.append(f"# [?] {line}")

        return lines

    def example_instructions(self) -> str:
        return (
            "# Example — Instagram bot\n"
            "# Fill in variables in the Variables panel first.\n\n"
            "open instagram\n"
            "username is {username}\n"
            "password is {password}\n"
            "log in\n"
            "wait 3\n"
            "# -- UI Automator: click by text (no image template needed) --\n"
            "click the button that says Log In\n"
            "wait for the text Home to appear timeout=10\n"
            "search for username {target_user}\n"
            "view profile\n"
            "find newest posted story\n"
            "wait 5\n"
            "back\n"
            "like the post\n"
            "follow\n"
            "# -- OCR: read and verify text on screen --\n"
            "read all text from the screen into page_text\n"
            "verify that Welcome appears on screen\n"
        )


# ══════════════════════════════════════════════════════════════════════════════
# Main Application
# ══════════════════════════════════════════════════════════════════════════════
class AndroidProSuite(ctk.CTk):
    def __init__(self):
        super().__init__()
        self.title("Universal Android Multi-Manager (2026) – Pro Edition")
        self.geometry("1340x880")
        self.minsize(980, 660)
        self.protocol("WM_DELETE_WINDOW", self.on_closing)

        machine   = platform.machine().lower()
        processor = platform.processor().lower()
        if any(k in machine + processor
               for k in ("arm64", "aarch64", "m1", "m2", "m3", "m4")):
            self.arch = "arm64-v8a"
        elif "arm" in machine:
            self.arch = "armeabi-v7a"
        else:
            self.arch = "x86_64"

        # ── Thread-safe signals ────────────────────────────────────────────────
        self.monitor_active    = True
        self._recording        = threading.Event()
        self.recording_lock    = threading.Lock()
        self.record_process    = None
        self._emulator_procs: list = []   # FIX: tracked emulator Popen handles
        self.mirror_active     = threading.Event()
        self.mirror_device     = None
        self.raw_record_active = threading.Event()

        # Per-device calibration
        self.touch_max_x:  dict = {}
        self.touch_max_y:  dict = {}
        self.screen_width: dict = {}
        self.screen_height: dict = {}

        # ── Core runtime ───────────────────────────────────────────────────────
        self._nl_parser   = NLParser()
        self._script_parser = ScriptParser()
        self._engine      = AutomationEngine(
            adb_path_fn    = self.get_adb_path,
            screencap_fn   = self._screencap,
            match_image_fn = self._match_template,
            status_cb      = self.update_status,
            online_check_fn = self.is_device_online,
        )
        self._exec_mgr    = ExecutionManager(self._engine)
        self._plugin_reg  = PluginRegistry()

        # Per-device state: device_id → DeviceState
        self._device_states: dict = {}

        # Multi-account bot script map
        self.script_map: dict = {}

        # NL Bot variables
        self._nl_vars: dict = {}
        self._nl_var_rows:  list = []

        # Mirror / template state — main thread only
        self.canvas_width       = 400
        self.canvas_height      = 800
        self.current_pil_image  = None
        self.full_res_pil_image = None
        self.scale_ratio        = 1.0
        self.image_offset_x     = 0
        self.image_offset_y     = 0
        self.current_image      = None

        self.selection_mode = False
        self.start_x = self.start_y = None
        self.rect_id = None

        # Raw event record/replay
        self.raw_record_proc: subprocess.Popen | None = None
        self.raw_event_log:   list = []
        self.raw_record_dev:  str | None = None
        self._last_raw_file:  str | None = None

        self._mirror_fps = 2

        self.setup_ui()
        self.check_sdk_status()
        self.schedule_refresh()
        self.after(500, self.check_java_and_offer_install)
        self.after(200, self._poll_result_queue)

    # ── Recording property ─────────────────────────────────────────────────────
    @property
    def recording(self) -> bool:
        return self._recording.is_set()

    @recording.setter
    def recording(self, val: bool):
        self._recording.set() if val else self._recording.clear()

    def on_closing(self):
        self.monitor_active = False
        self._recording.clear()
        self.mirror_active.clear()
        self.raw_record_active.clear()
        self._exec_mgr.shutdown()
        for proc in (self.record_process, self.raw_record_proc):
            if proc:
                try:
                    proc.terminate()
                except OSError:
                    pass
        # FIX (Zombie Processes): Reap any tracked emulator Popen handles that
        # are still running when the app closes.  We use poll() first so we
        # never block on a long-running process — terminate() sends SIGTERM /
        # TerminateProcess and returns immediately; the OS cleans up the rest.
        for proc in list(self._emulator_procs):
            try:
                if proc.poll() is None:   # still running
                    proc.terminate()
            except OSError:
                pass
        self._emulator_procs.clear()
        self.destroy()

    # ── Engine helpers ─────────────────────────────────────────────────────────
    def _screencap(self, device: str) -> bytes | None:
        adb = self.get_adb_path()
        if not adb:
            return None
        try:
            r = subprocess.run(
                [adb, "-s", device, "exec-out", "screencap", "-p"],
                capture_output=True, timeout=8,
            )
            return r.stdout if r.stdout else None
        except Exception:
            return None

    def _match_template(self, raw_bytes: bytes, image_path: str) -> tuple:
        if not os.path.exists(image_path):
            return None, None
        # FIX (Missing cv2/numpy Error Handling): bare references to cv2 and np
        # at module level pass the ensure_dependencies() check, but can still
        # fail at runtime in two distinct ways:
        #
        #  1. A user may have the full "opencv-python" package installed instead
        #     of "opencv-python-headless".  On a Linux server without X11
        #     libraries the cv2 import succeeds but the first GUI-related call
        #     raises "libGL.so.1: cannot open shared object file".
        #
        #  2. numpy may have been installed but later corrupted or partially
        #     upgraded, producing an ImportError or AttributeError only when
        #     its internals are first exercised.
        #
        # Wrapping the imports here (re-import is essentially free — Python
        # caches modules in sys.modules) lets us catch both failure modes and
        # return (None, None) with a logged warning instead of propagating an
        # unhandled exception up through the engine and crashing the script.
        try:
            import cv2 as _cv2
            import numpy as _np
        except Exception as exc:
            log.warning(
                "_match_template: OpenCV or NumPy unavailable (%s). "
                "Image matching skipped.  On headless Linux install "
                "opencv-python-headless instead of opencv-python.", exc
            )
            return None, None
        try:
            nparr    = _np.frombuffer(raw_bytes, _np.uint8)
            img      = _cv2.imdecode(nparr, _cv2.IMREAD_COLOR)
            template = _cv2.imread(image_path)
            if img is None or template is None:
                return None, None
            th, tw = template.shape[:2]
            ih, iw = img.shape[:2]
            if tw > iw or th > ih:
                return None, None
            result   = _cv2.matchTemplate(img, template, _cv2.TM_CCOEFF_NORMED)
            _, max_val, _, max_loc = _cv2.minMaxLoc(result)
            if max_val < 0.80:
                return None, None
            return max_loc[0] + tw // 2, max_loc[1] + th // 2
        except Exception as exc:
            log.warning("_match_template error (%s): %s", image_path, exc)
            return None, None

    # ── Result queue pump (polls ExecutionManager output → log panel) ──────────
    def _poll_result_queue(self):
        try:
            while True:
                kind, device_id, msg = self._exec_mgr.result_queue.get_nowait()
                line = f"[{device_id}] {kind}: {msg}"
                self._append_exec_log(line)
                if kind == "DONE":
                    self._refresh_state_tree()
        except queue.Empty:
            pass
        except Exception:
            pass
        self.after(250, self._poll_result_queue)

    def _append_exec_log(self, text: str):
        def _append():
            try:
                if hasattr(self, "_exec_log_box") and self._exec_log_box.winfo_exists():
                    self._exec_log_box.configure(state="normal")
                    self._exec_log_box.insert("end", text + "\n")
                    self._exec_log_box.see("end")
                    self._exec_log_box.configure(state="disabled")
            except Exception:
                pass

        try:
            if threading.current_thread() is threading.main_thread():
                _append()
            elif self.winfo_exists():
                self.after(0, _append)
        except Exception:
            pass

    # ══════════════════════════════════════════════════════════════════════════
    # UI Construction
    # ══════════════════════════════════════════════════════════════════════════
    def setup_ui(self):
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=0)

        # ── Sidebar ────────────────────────────────────────────────────────────
        self.sidebar = ctk.CTkFrame(self, width=240, corner_radius=0)
        self.sidebar.grid(row=0, column=0, sticky="nsew")

        self.status_dot = ctk.CTkLabel(
            self.sidebar, text="●", text_color="red", font=("Arial", 20)
        )
        self.status_dot.pack(pady=(18, 0))
        self.status_text = ctk.CTkLabel(
            self.sidebar, text="SDK: Not Found",
            font=("Arial", 11), wraplength=210,
        )
        self.status_text.pack(pady=(0, 8), padx=10)

        self.setup_btn = ctk.CTkButton(
            self.sidebar, text="Auto-Setup SDK", command=self.start_setup
        )
        self.setup_btn.pack(pady=5, padx=20)
        ctk.CTkButton(
            self.sidebar, text="Restart ADB Server", command=self.restart_adb
        ).pack(pady=3, padx=20)

        # Config
        ctk.CTkLabel(
            self.sidebar, text="── Preset Config ──",
            font=("Arial", 10), text_color="gray",
        ).pack(pady=(14, 3))
        ctk.CTkButton(
            self.sidebar, text="💾 Save Config",
            command=self.save_config, width=180,
        ).pack(pady=2, padx=20)
        ctk.CTkButton(
            self.sidebar, text="📂 Load Config",
            command=self.load_config, width=180,
        ).pack(pady=2, padx=20)

        # Plugin manager
        ctk.CTkLabel(
            self.sidebar, text="── Plugins ──",
            font=("Arial", 10), text_color="gray",
        ).pack(pady=(14, 3))
        self._plugin_listbox = tk.Listbox(
            self.sidebar, height=4, bg="#2b2b2b", fg="white",
            selectbackground="#555", bd=0, highlightthickness=0,
        )
        self._plugin_listbox.pack(fill="x", padx=18, pady=2)

        plugin_btn = ctk.CTkFrame(self.sidebar)
        plugin_btn.pack(fill="x", padx=18, pady=2)
        ctk.CTkButton(
            plugin_btn, text="Load Plugin .py",
            command=self._load_plugin_file, width=120, height=26,
        ).pack(side="left", padx=2)
        ctk.CTkButton(
            plugin_btn, text="Remove",
            command=self._remove_plugin, width=80, height=26,
            fg_color="#5a0000",
        ).pack(side="left", padx=2)

        # Tabs
        self.tabview = ctk.CTkTabview(self)
        self.tabview.grid(row=0, column=1, sticky="nsew", padx=10, pady=10)
        for name in (
            "Emulator Farm", "Automation", "NL Bot",
            "Monitor", "APK Installer", "Screen Mirror",
        ):
            self.tabview.add(name)

        self._build_emulator_tab()
        self._build_automation_tab()
        self._build_nl_bot_tab()
        self._build_monitor_tab()
        self._build_apk_tab()
        self._build_mirror_tab()

        # Status bar
        self.status_bar = ctk.CTkLabel(
            self, text="Ready", anchor="w", fg_color="#2b2b2b", corner_radius=0
        )
        self.status_bar.grid(
            row=1, column=0, columnspan=2, sticky="ew", padx=10, pady=(0, 10)
        )
        self.refresh_mirror_devices()

    # ── Plugin management ──────────────────────────────────────────────────────
    def _load_plugin_file(self):
        fp = filedialog.askopenfilename(
            filetypes=[("Python Plugin", "*.py")],
            title="Select Plugin File",
        )
        if not fp:
            return

        # FIX (Plugin Security): PluginRegistry.load_from_file uses importlib
        # to execute arbitrary Python source directly in the main application
        # process and memory namespace.  A malicious or untested plugin can
        # read/write files, open network connections, or crash the app.
        # We always present an explicit security acknowledgement before loading
        # so users cannot accidentally load plugins from untrusted sources.
        if not messagebox.askyesno(
            "Security Warning — Plugin Load",
            f"You are about to load and execute a Python plugin file:\n\n"
            f"  {fp}\n\n"
            "Plugins run arbitrary code inside this application with full\n"
            "access to your system.  Only load plugins from sources you\n"
            "completely trust.\n\n"
            "Continue loading this plugin?",
            icon="warning",
        ):
            return

        plugin = self._plugin_reg.load_from_file(fp)
        if plugin:
            try:
                plugin.register(self._nl_parser, self._engine, self)
            except Exception as exc:
                messagebox.showerror("Plugin Error", f"Failed to activate:\n{exc}")
                return
            self._plugin_listbox.insert("end", plugin.describe())
            self.update_status(f"Plugin loaded: {plugin.describe()}")
        else:
            messagebox.showerror(
                "Plugin Error",
                "No PluginBase subclass found in that file.\n"
                "Your plugin class must inherit from PluginBase.",
            )

    def _remove_plugin(self):
        sel = self._plugin_listbox.curselection()
        if not sel:
            return
        idx = sel[0]
        self._plugin_reg.remove(idx)
        self._plugin_listbox.delete(idx)
        self.update_status("Plugin removed (restart to clear its commands).")

    # ══════════════════════════════════════════════════════════════════════════
    # Tab: Emulator Farm
    # ══════════════════════════════════════════════════════════════════════════
    def _build_emulator_tab(self):
        tab = self.tabview.tab("Emulator Farm")
        tab.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(
            tab, text="Create Multiple Identical Emulators",
            font=("Arial", 15, "bold"),
        ).pack(anchor="w", pady=(8, 4))

        cf = ctk.CTkFrame(tab)
        cf.pack(fill="x", pady=6)
        self.name_entry  = ctk.CTkEntry(cf, placeholder_text="Base Name (e.g. DevBot)")
        self.name_entry.grid(row=0, column=0, padx=8, pady=8)
        self.count_entry = ctk.CTkEntry(cf, placeholder_text="Count (e.g. 3)")
        self.count_entry.grid(row=0, column=1, padx=8, pady=8)
        self.ram_entry   = ctk.CTkEntry(cf, placeholder_text="RAM MB (e.g. 2048)")
        self.ram_entry.grid(row=0, column=2, padx=8, pady=8)

        self.headless_var = tk.BooleanVar(value=False)
        ctk.CTkCheckBox(
            cf, text="Headless (no GUI)", variable=self.headless_var
        ).grid(row=1, column=0, padx=8, pady=4, sticky="w")

        self.use_webcam_var = tk.BooleanVar(value=False)
        ctk.CTkCheckBox(
            cf, text="Map host webcam → emulator camera (webcam0)",
            variable=self.use_webcam_var,
        ).grid(row=1, column=1, columnspan=2, padx=8, pady=4, sticky="w")

        # FIX: Android version selector — was hardcoded to 33, which fails if
        # the image is unavailable or deprecated on the user's machine.
        api_row = ctk.CTkFrame(cf)
        api_row.grid(row=2, column=0, columnspan=3, padx=8, pady=4, sticky="w")
        ctk.CTkLabel(api_row, text="Android API level:").pack(side="left", padx=(0, 8))
        self._api_var = tk.StringVar(value="33")
        self._api_combo = ctk.CTkComboBox(
            api_row,
            variable=self._api_var,
            values=["33", "32", "31", "30", "29", "28"],
            width=80,
        )
        self._api_combo.pack(side="left")
        ctk.CTkLabel(api_row, text="Image type:").pack(side="left", padx=(12, 8))
        self._available_image_map = {"google_apis": ["33", "32", "31", "30", "29", "28"]}
        self._image_tag_var = tk.StringVar(value="google_apis")
        self._image_tag_combo = ctk.CTkComboBox(
            api_row,
            variable=self._image_tag_var,
            values=["google_apis"],
            width=190,
            command=self._on_image_tag_change,
        )
        self._image_tag_combo.pack(side="left")
        ctk.CTkLabel(
            api_row,
            text="  (Query images to detect Play Store variants)",
            font=("Arial", 10), text_color="gray",
        ).pack(side="left", padx=8)
        ctk.CTkButton(
            api_row, text="🔍 Query Available Images",
            width=190, command=self._query_available_images,
        ).pack(side="left", padx=8)

        ctk.CTkButton(
            cf, text="Generate Fleet", command=self.bulk_create
        ).grid(row=3, column=0, columnspan=3, pady=8, sticky="ew", padx=8)
        self.after(0, self._load_local_image_options)

        ctk.CTkLabel(
            tab, text="Proxy Settings", font=("Arial", 12, "bold")
        ).pack(anchor="w", pady=(10, 2))
        pf = ctk.CTkFrame(tab)
        pf.pack(fill="x", pady=4)
        ctk.CTkLabel(pf, text="Host:").grid(row=0, column=0, padx=5)
        self.proxy_host = ctk.CTkEntry(pf, placeholder_text="e.g. 192.168.1.100")
        self.proxy_host.grid(row=0, column=1, padx=5)
        ctk.CTkLabel(pf, text="Port:").grid(row=0, column=2, padx=5)
        self.proxy_port = ctk.CTkEntry(pf, placeholder_text="8080")
        self.proxy_port.grid(row=0, column=3, padx=5)
        ctk.CTkButton(
            pf, text="Set Proxy on All", command=self.set_proxy_all
        ).grid(row=1, column=0, columnspan=4, pady=8, sticky="ew", padx=5)

        # AVD Management
        ctk.CTkLabel(
            tab, text="AVD Management", font=("Arial", 12, "bold")
        ).pack(anchor="w", pady=(12, 2))

        avd_outer = ctk.CTkFrame(tab)
        avd_outer.pack(fill="both", expand=True, pady=4)
        avd_outer.grid_columnconfigure(0, weight=1)
        avd_outer.grid_rowconfigure(0, weight=1)

        avd_tree_f = tk.Frame(avd_outer)
        avd_tree_f.grid(row=0, column=0, sticky="nsew", padx=8, pady=4)
        self.avd_tree = ttk.Treeview(
            avd_tree_f,
            columns=("AVD Name", "Status", "API"),
            show="headings", height=5,
        )
        for col, w in (("AVD Name", 200), ("Status", 100), ("API", 60)):
            self.avd_tree.heading(col, text=col)
            self.avd_tree.column(col, width=w)
        avd_sb = ttk.Scrollbar(avd_tree_f, orient="vertical",
                                command=self.avd_tree.yview)
        self.avd_tree.configure(yscrollcommand=avd_sb.set)
        self.avd_tree.pack(side="left", fill="both", expand=True)
        avd_sb.pack(side="right", fill="y")

        avd_btn = ctk.CTkFrame(avd_outer)
        avd_btn.grid(row=1, column=0, sticky="ew", padx=8, pady=4)
        for lbl, cmd, color in (
            ("🔄 Refresh", self.refresh_avd_list,    "#1a4a7a"),
            ("▶ Start",   self.start_selected_avd,   "#2a7a2a"),
            ("⏹ Stop",    self.stop_selected_avd,    "#8B8000"),
            ("🗑 Delete",  self.delete_selected_avd,  "#8B0000"),
            ("🗑 All",     self.delete_all_avds,       "#550000"),
        ):
            ctk.CTkButton(
                avd_btn, text=lbl, command=cmd, fg_color=color, width=110
            ).pack(side="left", padx=3)

    # ══════════════════════════════════════════════════════════════════════════
    # Tab: Automation
    # ══════════════════════════════════════════════════════════════════════════
    def _build_automation_tab(self):
        tab = self.tabview.tab("Automation")
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(2, weight=1)  # script box expands
        tab.grid_rowconfigure(5, weight=1)  # log box expands

        # Toolbar row 1: script I/O + recorder
        tb1 = ctk.CTkFrame(tab)
        tb1.grid(row=0, column=0, sticky="ew", padx=4, pady=4)
        ctk.CTkButton(tb1, text="💾 Save Script", command=self.save_script
                      ).pack(side="left", padx=4)
        ctk.CTkButton(tb1, text="📂 Load Script", command=self.load_script
                      ).pack(side="left", padx=4)
        self.record_btn = ctk.CTkButton(
            tb1, text="🎥 Start Recording",
            fg_color="red", command=self.toggle_recording,
        )
        self.record_btn.pack(side="left", padx=4)

        # Toolbar row 2: raw event record/replay
        tb2 = ctk.CTkFrame(tab)
        tb2.grid(row=1, column=0, sticky="ew", padx=4, pady=(0, 4))
        ctk.CTkLabel(
            tb2, text="⚡ Raw Replay:",
            font=("Arial", 11, "bold"),
        ).pack(side="left", padx=8)
        self.raw_record_btn = ctk.CTkButton(
            tb2, text="🔴 Raw Record", fg_color="#8B0000", width=120,
            command=self.toggle_raw_record,
        )
        self.raw_record_btn.pack(side="left", padx=4)
        ctk.CTkButton(
            tb2, text="▶ Replay Raw", fg_color="#004080", width=120,
            command=self.replay_raw_on_all,
        ).pack(side="left", padx=4)
        self.raw_file_lbl = ctk.CTkLabel(
            tb2, text="No file recorded", font=("Arial", 10), text_color="gray"
        )
        self.raw_file_lbl.pack(side="left", padx=8)

        # Script textbox
        self.auto_box = ctk.CTkTextbox(tab, height=200)
        self.auto_box.grid(row=2, column=0, sticky="nsew", padx=8, pady=4)
        self.auto_box.insert(
            "1.0",
            "# Commands: click x y | wait N | wait_for img.png timeout=10\n"
            "#  type text | back | swipe x1 y1 x2 y2 | imageclick img.png\n"
            "#  keyevent CODE | launch com.pkg | set_state key=val\n"
            "#  if_found img.png then CMD else CMD | retry=N fallback=CMD\n"
            "# ── UI Automator (accessibility tree) ──────────────────────────\n"
            "#  click_text Log In            — tap by visible text, no template\n"
            "#  find_text  Log In var=found  — check presence, result in state\n"
            "#  wait_text  Log In timeout=10 — poll until element appears\n"
            "#  dump_ui    var=ui_xml        — store full XML tree in state\n"
            "# ── OCR (screen reading) ───────────────────────────────────────\n"
            "#  read_text 100 200 400 500 var=label — OCR a region\n"
            "#  read_screen var=page_text            — OCR full screen\n"
            "#  assert_screen_text expected=Welcome  — fail if text absent\n\n"
            "click 500 1000 retry=3\nwait 2\ntype Hello World\nback\n"
            "# click_text Log In retry=3\n"
            "# wait_text  Home timeout=10\n"
            "# read_text 0 0 1080 200 var=header\n",
        )

        # Run / Cancel row
        rc = ctk.CTkFrame(tab)
        rc.grid(row=3, column=0, sticky="ew", padx=8, pady=4)
        ctk.CTkButton(
            rc, text="▶ Run on All Active Devices",
            fg_color="green", height=36, command=self.run_script,
        ).pack(side="left", padx=4, fill="x", expand=True)
        ctk.CTkButton(
            rc, text="⏹ Cancel All",
            fg_color="#8B0000", height=36, width=120,
            command=self._cancel_all_execution,
        ).pack(side="left", padx=4)

        # Clipboard sync
        cb_outer = ctk.CTkFrame(tab)
        cb_outer.grid(row=4, column=0, sticky="ew", padx=8, pady=4)
        ctk.CTkLabel(
            cb_outer, text="Clipboard Sync:", font=("Arial", 12, "bold")
        ).pack(side="left", padx=6)
        self.clipboard_entry = ctk.CTkEntry(
            cb_outer, placeholder_text="Text to push to all device clipboards…"
        )
        self.clipboard_entry.pack(side="left", fill="x", expand=True, padx=4)
        ctk.CTkButton(
            cb_outer, text="📋 PC Clipboard", width=130,
            command=self._paste_from_pc_clipboard,
        ).pack(side="left", padx=2)
        ctk.CTkButton(
            cb_outer, text="Push to All", fg_color="#2a7a2a", width=120,
            command=self.send_clipboard_to_all,
        ).pack(side="left", padx=(2, 6))

        # Execution log panel
        ctk.CTkLabel(
            tab, text="Execution Log", font=("Arial", 11, "bold")
        ).grid(row=5, column=0, sticky="w", padx=10, pady=(6, 0))
        self._exec_log_box = ctk.CTkTextbox(tab, height=120, state="disabled")
        self._exec_log_box.grid(row=6, column=0, sticky="nsew", padx=8, pady=(2, 4))
        tab.grid_rowconfigure(6, weight=1)
        ctk.CTkButton(
            tab, text="Clear Log", height=24, width=90,
            command=lambda: (
                self._exec_log_box.configure(state="normal"),
                self._exec_log_box.delete("1.0", "end"),
                self._exec_log_box.configure(state="disabled"),
            ),
        ).grid(row=7, column=0, sticky="e", padx=10, pady=2)

        # Multi-account bot
        bf_outer = ctk.CTkFrame(tab)
        bf_outer.grid(row=8, column=0, sticky="ew", padx=8, pady=4)
        ctk.CTkLabel(
            bf_outer, text="Multi-Account Bot:", font=("Arial", 12, "bold")
        ).pack(side="left", padx=6)
        ctk.CTkButton(
            bf_outer, text="Load Script Map", command=self.load_script_map
        ).pack(side="left", padx=4)
        ctk.CTkButton(
            bf_outer, text="Run Bot", fg_color="purple", command=self.run_bot
        ).pack(side="left", padx=4)

    # ══════════════════════════════════════════════════════════════════════════
    # Tab: NL Bot
    # ══════════════════════════════════════════════════════════════════════════
    def _build_nl_bot_tab(self):
        tab = self.tabview.tab("NL Bot")
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_columnconfigure(1, weight=1)
        tab.grid_rowconfigure(2, weight=1)

        # Header
        hdr = ctk.CTkFrame(tab)
        hdr.grid(row=0, column=0, columnspan=2, sticky="ew", padx=6, pady=(8, 4))
        ctk.CTkLabel(
            hdr, text="🤖 NL Bot — type actions in plain English",
            font=("Arial", 14, "bold"),
        ).pack(side="left", padx=10)
        ctk.CTkLabel(hdr, text="App:").pack(side="left", padx=(20, 4))
        self._nl_app_var = tk.StringVar(value="instagram")
        ctk.CTkComboBox(
            hdr, variable=self._nl_app_var,
            values=["instagram","tiktok","twitter","facebook",
                    "youtube","whatsapp","telegram","generic"],
            width=130,
        ).pack(side="left", padx=4)
        ctk.CTkLabel(hdr, text="Screen W×H:").pack(side="left", padx=(16, 4))
        self._nl_sw_var = tk.StringVar(value="1080")
        ctk.CTkEntry(hdr, textvariable=self._nl_sw_var, width=60).pack(side="left")
        ctk.CTkLabel(hdr, text="×").pack(side="left", padx=2)
        self._nl_sh_var = tk.StringVar(value="1920")
        ctk.CTkEntry(hdr, textvariable=self._nl_sh_var, width=60).pack(side="left")

        # Variables panel
        var_outer = ctk.CTkFrame(tab)
        var_outer.grid(row=1, column=0, columnspan=2, sticky="ew", padx=6, pady=4)
        var_outer.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            var_outer,
            text="Variables  (use {variable_name} in your instructions)",
            font=("Arial", 11, "bold"),
        ).grid(row=0, column=0, sticky="w", padx=8, pady=(6, 2))
        self._nl_var_frame = ctk.CTkScrollableFrame(var_outer, height=110)
        self._nl_var_frame.grid(row=1, column=0, sticky="ew", padx=8, pady=4)
        self._nl_var_frame.grid_columnconfigure(1, weight=1)
        vc = ctk.CTkFrame(var_outer)
        vc.grid(row=2, column=0, sticky="w", padx=8, pady=(0, 6))
        ctk.CTkButton(
            vc, text="+ Add Variable", width=130, command=self._nl_add_var_row
        ).pack(side="left", padx=4)
        ctk.CTkButton(
            vc, text="− Remove Last", width=130,
            command=self._nl_remove_last_var, fg_color="#5a0000"
        ).pack(side="left", padx=4)
        self._nl_add_var_row("username", "")
        self._nl_add_var_row("password", "")
        self._nl_add_var_row("target_user", "")

        # Instruction pane
        left = ctk.CTkFrame(tab)
        left.grid(row=2, column=0, sticky="nsew", padx=(6, 3), pady=4)
        left.grid_rowconfigure(1, weight=1)
        left.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            left, text="Your instructions (plain English):", font=("Arial", 11, "bold")
        ).grid(row=0, column=0, sticky="w", padx=8, pady=(6, 2))
        self._nl_input = ctk.CTkTextbox(left)
        self._nl_input.grid(row=1, column=0, sticky="nsew", padx=8, pady=(0, 6))
        self._nl_input.insert("1.0", self._nl_parser.example_instructions())

        # Preview pane
        right = ctk.CTkFrame(tab)
        right.grid(row=2, column=1, sticky="nsew", padx=(3, 6), pady=4)
        right.grid_rowconfigure(1, weight=1)
        right.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            right, text="Translated Script (editable):", font=("Arial", 11, "bold")
        ).grid(row=0, column=0, sticky="w", padx=8, pady=(6, 2))
        self._nl_preview = ctk.CTkTextbox(right)
        self._nl_preview.grid(row=1, column=0, sticky="nsew", padx=8, pady=(0, 6))

        # Action buttons
        foot = ctk.CTkFrame(tab)
        foot.grid(row=3, column=0, columnspan=2, sticky="ew", padx=6, pady=(0, 6))
        ctk.CTkButton(
            foot, text="🔄 Translate", fg_color="#1a5a8a",
            height=34, width=160, command=self._nl_translate,
        ).pack(side="left", padx=6, pady=6)
        ctk.CTkButton(
            foot, text="📋 Copy to Automation", fg_color="#2a5a2a",
            height=34, width=180, command=self._nl_copy_to_automation,
        ).pack(side="left", padx=4, pady=6)
        ctk.CTkButton(
            foot, text="▶ Run NL Bot on All Devices", fg_color="#4a007a",
            height=34, width=210, command=self._nl_run_on_all,
        ).pack(side="left", padx=4, pady=6)
        ctk.CTkButton(
            foot, text="⏹ Cancel", fg_color="#8B0000",
            height=34, width=90, command=self._cancel_all_execution,
        ).pack(side="left", padx=4, pady=6)
        ctk.CTkLabel(
            foot,
            text="Variables in {curly_braces} are substituted before running.",
            font=("Arial", 9), text_color="gray",
        ).pack(side="left", padx=10)

    def _nl_add_var_row(self, name: str = "", value: str = ""):
        row_idx = len(self._nl_var_rows)
        nv, vv  = tk.StringVar(value=name), tk.StringVar(value=value)
        self._nl_var_rows.append((nv, vv))
        f = self._nl_var_frame
        ctk.CTkLabel(f, text="{", width=10).grid(row=row_idx, column=0, padx=(4,0), pady=3)
        ctk.CTkEntry(f, textvariable=nv, width=110,
                     placeholder_text="name").grid(row=row_idx, column=1, padx=2, pady=3, sticky="ew")
        ctk.CTkLabel(f, text="}", width=10).grid(row=row_idx, column=2, padx=(0,4))
        ctk.CTkLabel(f, text="=", width=15).grid(row=row_idx, column=3)
        ctk.CTkEntry(f, textvariable=vv, width=190,
                     placeholder_text="value").grid(row=row_idx, column=4, padx=4, pady=3, sticky="ew")

    def _nl_remove_last_var(self):
        if not self._nl_var_rows:
            return
        # FIX (Widget Destruction Overkill / Flicker): The original
        # implementation destroyed *every* widget in _nl_var_frame and then
        # recreated all remaining rows from scratch.  With many variables this
        # caused a visible full-frame flicker and wasted O(n) grid operations
        # every time the user clicked "Remove Last".
        #
        # Fix: each row occupies exactly 5 widgets (label "{", name entry,
        # label "}", label "=", value entry) laid out with .grid().  We
        # remove the last row's (name_var, value_var) pair from _nl_var_rows
        # to get its grid row index, then destroy only those 5 widgets by
        # finding children whose grid row matches.  Everything else stays
        # untouched — zero flicker, O(1) widget operations.
        last_row_idx = len(self._nl_var_rows) - 1
        self._nl_var_rows.pop()          # drop the (nv, vv) pair
        # Destroy widgets that occupy the target grid row
        for widget in list(self._nl_var_frame.winfo_children()):
            try:
                info = widget.grid_info()
                if int(info.get("row", -1)) == last_row_idx:
                    widget.destroy()
            except Exception:
                pass

    def _nl_collect_vars(self) -> dict:
        return {nv.get().strip(): vv.get().strip()
                for nv, vv in self._nl_var_rows if nv.get().strip()}

    def _nl_translate(self):
        text  = self._nl_input.get("1.0", "end-1c")
        app   = self._nl_app_var.get()
        vars_ = self._nl_collect_vars()
        try:
            sw, sh = int(self._nl_sw_var.get()), int(self._nl_sh_var.get())
        except ValueError:
            sw, sh = 1080, 1920
        lines = self._nl_parser.parse(text, vars_, app=app,
                                      screen_w=sw, screen_h=sh)
        self._nl_preview.delete("1.0", "end")
        self._nl_preview.insert("1.0", "\n".join(lines))
        n = len([l for l in lines if not l.startswith("#")])
        self.update_status(f"Translated {n} actions for {app}.")

    def _nl_copy_to_automation(self):
        script = self._nl_preview.get("1.0", "end-1c")
        if not script.strip():
            self._nl_translate()
            script = self._nl_preview.get("1.0", "end-1c")
        self.auto_box.delete("1.0", "end")
        self.auto_box.insert("1.0", script)
        self.tabview.set("Automation")
        self.update_status("NL script copied to Automation tab.")

    def _nl_run_on_all(self):
        self._nl_translate()
        script = self._nl_preview.get("1.0", "end-1c")
        if not script.strip():
            messagebox.showwarning("Empty", "No script to run.")
            return
        steps   = self._script_parser.parse_text(script)
        devices = self.get_active_devices()
        if not devices:
            messagebox.showwarning("No Devices", "No active devices found.")
            return
        self._run_steps_on_devices(steps, devices)

    # ══════════════════════════════════════════════════════════════════════════
    # Tab: Monitor — with device state viewer
    # ══════════════════════════════════════════════════════════════════════════
    def _build_monitor_tab(self):
        tab = self.tabview.tab("Monitor")
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(0, weight=1)

        top = ctk.CTkFrame(tab)
        top.grid(row=0, column=0, sticky="nsew", padx=10, pady=6)
        top.grid_columnconfigure(0, weight=3)
        top.grid_columnconfigure(1, weight=2)
        top.grid_rowconfigure(0, weight=1)

        # Left: device treeview
        left = tk.Frame(top)
        left.grid(row=0, column=0, sticky="nsew", padx=(4, 6), pady=4)
        self.device_tree = ttk.Treeview(
            left, columns=("Device","CPU","RAM","Proxy"), show="headings"
        )
        for col, w in (("Device",130),("CPU",100),("RAM",120),("Proxy",160)):
            self.device_tree.heading(col, text=col)
            self.device_tree.column(col, width=w)
        dt_sb = ttk.Scrollbar(left, orient="vertical",
                               command=self.device_tree.yview)
        self.device_tree.configure(yscrollcommand=dt_sb.set)
        self.device_tree.pack(side="left", fill="both", expand=True)
        dt_sb.pack(side="right", fill="y")
        self.device_tree.bind("<<TreeviewSelect>>", self._on_device_selected)

        # Right: per-device state viewer
        right = ctk.CTkFrame(top)
        right.grid(row=0, column=1, sticky="nsew", padx=(0, 4), pady=4)
        right.grid_rowconfigure(1, weight=1)
        right.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(
            right, text="Device State", font=("Arial", 12, "bold")
        ).grid(row=0, column=0, sticky="w", padx=8, pady=(6, 2))
        self._state_text = ctk.CTkTextbox(right, state="disabled", width=260)
        self._state_text.grid(row=1, column=0, sticky="nsew", padx=8, pady=(0,6))

        # Controls
        ctrl = ctk.CTkFrame(tab)
        ctrl.grid(row=1, column=0, sticky="ew", padx=10, pady=4)
        ctk.CTkButton(ctrl, text="Refresh Now", command=self.refresh_devices
                      ).pack(side="left", pady=4, padx=5)
        self.auto_refresh_var = tk.BooleanVar(value=True)
        ctk.CTkCheckBox(
            ctrl, text="Auto-refresh (5 s)", variable=self.auto_refresh_var
        ).pack(side="left", padx=10)

        # GPS panel
        ctk.CTkLabel(
            tab, text="GPS Passthrough", font=("Arial", 12, "bold")
        ).grid(row=2, column=0, sticky="w", padx=14, pady=(10, 2))
        gf = ctk.CTkFrame(tab)
        gf.grid(row=3, column=0, sticky="ew", padx=10, pady=4)
        ctk.CTkLabel(gf, text="Lat:").grid(row=0, column=0, padx=6, pady=6)
        self.gps_lat = ctk.CTkEntry(gf, placeholder_text="e.g. 37.422", width=120)
        self.gps_lat.grid(row=0, column=1, padx=6)
        ctk.CTkLabel(gf, text="Lon:").grid(row=0, column=2, padx=6)
        self.gps_lon = ctk.CTkEntry(gf, placeholder_text="e.g. -122.084", width=120)
        self.gps_lon.grid(row=0, column=3, padx=6)
        ctk.CTkButton(
            gf, text="Set GPS Selected", command=self._gps_selected, width=160
        ).grid(row=0, column=4, padx=6)
        ctk.CTkButton(
            gf, text="Set GPS ALL", command=self._gps_all,
            fg_color="#5a3a8a", width=140
        ).grid(row=0, column=5, padx=6)

    def _on_device_selected(self, _event=None):
        sel = self.device_tree.selection()
        if not sel:
            return
        dev_id = self.device_tree.item(sel[0], "values")[0]
        self._refresh_state_tree(dev_id)

    def _refresh_state_tree(self, device_id: str | None = None):
        if device_id is None:
            sel = self.device_tree.selection()
            if not sel:
                return
            device_id = self.device_tree.item(sel[0], "values")[0]
        ds = self._device_states.get(device_id)
        if ds is None:
            text = f"No state recorded yet for:\n{device_id}"
        else:
            snap = ds.snapshot()
            text = "\n".join(f"  {k}: {v}" for k, v in snap.items())
            # FIX (Thread-Unsafe Log Read): take a locked snapshot of exec_log
            # before slicing so this UI-thread read is consistent with the
            # locked write in DeviceState.log_entry().
            with ds._lock:
                log_snapshot = list(ds.exec_log[-10:])
            if log_snapshot:
                text += "\n\nExecution log (last 10):\n"
                text += "\n".join(
                    f"  [{ts}] {lvl}: {msg}"
                    for ts, lvl, msg in log_snapshot
                )
        try:
            if self._state_text.winfo_exists():
                self._state_text.configure(state="normal")
                self._state_text.delete("1.0", "end")
                self._state_text.insert("1.0", text)
                self._state_text.configure(state="disabled")
        except Exception:
            pass

    # ── Tab: APK Installer ─────────────────────────────────────────────────────
    def _build_apk_tab(self):
        tab = self.tabview.tab("APK Installer")
        tab.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(tab, text="Select APK file:").pack(anchor="w", pady=(10, 0))
        self.apk_path_var = tk.StringVar()
        ctk.CTkEntry(
            tab, textvariable=self.apk_path_var, placeholder_text="Path to .apk"
        ).pack(fill="x", padx=10, pady=5)
        ctk.CTkButton(tab, text="Browse", command=self.browse_apk).pack(pady=5)
        ctk.CTkButton(
            tab, text="Install on All Devices", command=self.install_apk_all
        ).pack(pady=20)

    # ── Tab: Screen Mirror ─────────────────────────────────────────────────────
    def _build_mirror_tab(self):
        tab = self.tabview.tab("Screen Mirror")
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(1, weight=1)

        ctrl = ctk.CTkFrame(tab)
        ctrl.grid(row=0, column=0, sticky="ew", padx=10, pady=5)
        ctk.CTkLabel(ctrl, text="Device:").pack(side="left", padx=5)
        self.mirror_device_var   = tk.StringVar()
        self.mirror_device_combo = ctk.CTkComboBox(
            ctrl, variable=self.mirror_device_var, values=[], width=200
        )
        self.mirror_device_combo.pack(side="left", padx=5)
        for label, cmd in (
            ("Refresh List",     self.refresh_mirror_devices),
            ("▶ Start Mirror",   self.start_mirror),
            ("■ Stop Mirror",    self.stop_mirror),
            ("Capture Template", self.enable_selection_mode),
        ):
            ctk.CTkButton(ctrl, text=label, command=cmd).pack(side="left", padx=4)
        ctk.CTkLabel(ctrl, text="FPS:").pack(side="left", padx=(15, 2))
        self._fps_lbl = ctk.CTkLabel(ctrl, text="2", width=25)
        # FIX: capped at 2 FPS — screencap -p is PNG-encode + USB transfer on every
        # frame; going above 2 FPS causes severe CPU spikes on the emulator and
        # produces worse lag, not better responsiveness.
        ctk.CTkSlider(
            ctrl, from_=1, to=2, number_of_steps=1, width=80,
            command=self._on_fps_change,
        ).pack(side="left")
        self._fps_lbl.pack(side="left", padx=2)
        ctk.CTkLabel(
            ctrl, text="(max 2 — screencap limitation)",
            font=("Arial", 9), text_color="gray",
        ).pack(side="left", padx=(2, 6))

        self.mirror_canvas = tk.Canvas(tab, bg="black", highlightthickness=0)
        self.mirror_canvas.grid(row=1, column=0, sticky="nsew", padx=10, pady=10)
        self.mirror_canvas.bind("<Configure>", self._on_canvas_configure)

    def _on_fps_change(self, val):
        self._mirror_fps = max(1, int(float(val)))
        self._fps_lbl.configure(text=str(self._mirror_fps))

    def _on_canvas_configure(self, event):
        self.canvas_width  = event.width
        self.canvas_height = event.height

    # ══════════════════════════════════════════════════════════════════════════
    # Config Save / Load
    # ══════════════════════════════════════════════════════════════════════════
    def _collect_config(self) -> dict:
        nl_vars = {nv.get().strip(): vv.get().strip()
                   for nv, vv in self._nl_var_rows if nv.get().strip()}
        return {
            "fleet": {
                "base_name":  self.name_entry.get().strip(),
                "count":      self.count_entry.get().strip(),
                "ram":        self.ram_entry.get().strip(),
                "headless":   self.headless_var.get(),
                "use_webcam": self.use_webcam_var.get(),
            },
            "proxy": {
                "host": self.proxy_host.get().strip(),
                "port": self.proxy_port.get().strip(),
            },
            "script": self.auto_box.get("1.0", "end-1c"),
            "gps": {
                "lat": self.gps_lat.get().strip(),
                "lon": self.gps_lon.get().strip(),
            },
            "nl_bot": {
                "app":          self._nl_app_var.get(),
                "screen_w":     self._nl_sw_var.get(),
                "screen_h":     self._nl_sh_var.get(),
                "instructions": self._nl_input.get("1.0", "end-1c"),
                "variables":    nl_vars,
            },
        }

    def _apply_config(self, cfg: dict):
        fleet = cfg.get("fleet", {})
        for attr, key in (
            (self.name_entry,  "base_name"),
            (self.count_entry, "count"),
            (self.ram_entry,   "ram"),
        ):
            if fleet.get(key):
                attr.delete(0, "end"); attr.insert(0, fleet[key])
        self.headless_var.set(fleet.get("headless", False))
        self.use_webcam_var.set(fleet.get("use_webcam", False))

        proxy = cfg.get("proxy", {})
        for attr, key in ((self.proxy_host,"host"),(self.proxy_port,"port")):
            if proxy.get(key):
                attr.delete(0, "end"); attr.insert(0, proxy[key])

        if cfg.get("script"):
            self.auto_box.delete("1.0", "end")
            self.auto_box.insert("1.0", cfg["script"])

        gps = cfg.get("gps", {})
        if gps.get("lat"):
            self.gps_lat.delete(0, "end"); self.gps_lat.insert(0, gps["lat"])
        if gps.get("lon"):
            self.gps_lon.delete(0, "end"); self.gps_lon.insert(0, gps["lon"])

        nl = cfg.get("nl_bot", {})
        if nl.get("app"):     self._nl_app_var.set(nl["app"])
        if nl.get("screen_w"): self._nl_sw_var.set(nl["screen_w"])
        if nl.get("screen_h"): self._nl_sh_var.set(nl["screen_h"])
        if nl.get("instructions"):
            self._nl_input.delete("1.0", "end")
            self._nl_input.insert("1.0", nl["instructions"])
        nl_vars = nl.get("variables", {})
        for w in self._nl_var_frame.winfo_children():
            w.destroy()
        self._nl_var_rows.clear()
        if nl_vars:
            for k, v in nl_vars.items():
                self._nl_add_var_row(k, v)
        else:
            self._nl_add_var_row("username", "")
            self._nl_add_var_row("password", "")
            self._nl_add_var_row("target_user", "")

    def save_config(self):
        fp = filedialog.asksaveasfilename(
            defaultextension=".json",
            filetypes=[("Config files","*.json"),("All files","*.*")],
            title="Save Preset Config",
        )
        if not fp: return
        try:
            with open(fp, "w", encoding="utf-8") as f:
                json.dump(self._collect_config(), f, indent=2)
            self.update_status(f"Config saved: {os.path.basename(fp)}")
        except Exception as exc:
            messagebox.showerror("Save Error", f"Could not save config:\n{exc}")

    def load_config(self):
        fp = filedialog.askopenfilename(
            filetypes=[("Config files","*.json"),("All files","*.*")],
            title="Load Preset Config",
        )
        if not fp: return
        try:
            with open(fp, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            self._apply_config(cfg)
            self.update_status(f"Config loaded: {os.path.basename(fp)}")
        except Exception as exc:
            messagebox.showerror("Load Error", f"Could not load config:\n{exc}")

    # ══════════════════════════════════════════════════════════════════════════
    # Central Run Helper — uses ExecutionManager
    # ══════════════════════════════════════════════════════════════════════════
    def _run_steps_on_devices(self, steps: list, devices: list):
        """
        Submit a step list to all devices via ExecutionManager.
        Creates DeviceState entries if they don't exist yet.
        Result messages arrive via result_queue and are appended to the log.
        """
        if not steps:
            messagebox.showwarning("Empty Script", "No runnable steps found.")
            return

        for dev in devices:
            self._device_states.setdefault(dev, DeviceState(dev))

        self.update_status(
            f"Dispatching {len(steps)} steps on {len(devices)} device(s)…"
        )
        self._append_exec_log(
            f"=== Run started: {len(steps)} steps × {len(devices)} devices ==="
        )

        def on_complete(device_id, ok, fail, ds):
            self.update_status(
                f"[{device_id}] finished — {ok} ok, {fail} failed."
            )

        self._exec_mgr.run_on_devices(
            steps=steps,
            devices=devices,
            device_states=self._device_states,
            on_complete=on_complete,
        )

    def _cancel_all_execution(self):
        self._exec_mgr.cancel_all()
        self.update_status("Cancellation sent to all running devices.")
        self._append_exec_log("=== CANCEL ALL requested ===")

    # ══════════════════════════════════════════════════════════════════════════
    # AVD Management
    # ══════════════════════════════════════════════════════════════════════════
    def _list_avds(self) -> list:
        avdmanager = self._resolve_sdk_tool("avdmanager")
        java_env = build_java_env()
        avds = []
        try:
            out = subprocess.check_output(
                [avdmanager, "list", "avd"],
                text=True, stderr=subprocess.DEVNULL, timeout=15,
                env=java_env,
            )
            current_name = current_api = None
            for line in out.splitlines():
                m = re.match(r"\s*Name:\s*(.+)", line)
                if m:
                    current_name = m.group(1).strip(); current_api = "?"
                m2 = re.match(r"\s*Based on:\s*Android\s*([\d.]+)", line)
                if m2 and current_name:
                    current_api = m2.group(1)
                if re.match(r"\s*-{4,}", line) and current_name:
                    avds.append({"name": current_name, "api": current_api,
                                 "running": False})
                    current_name = None
            if current_name:
                avds.append({"name": current_name, "api": current_api or "?",
                             "running": False})
        except Exception:
            pass

        adb = self.get_adb_path()
        for dev in self.get_active_devices():
            if "emulator" in dev and adb:
                try:
                    out = subprocess.check_output(
                        [adb, "-s", dev, "emu", "avd", "name"],
                        text=True, timeout=3, stderr=subprocess.DEVNULL,
                    ).strip().splitlines()
                    if out:
                        for a in avds:
                            if a["name"] == out[0].strip():
                                a["running"] = True
                except Exception:
                    pass
        return avds

    def refresh_avd_list(self):
        def worker():
            avds = self._list_avds()
            self.after(0, lambda a=avds: self._populate_avd_tree(a))
        threading.Thread(target=worker, daemon=True).start()

    def _populate_avd_tree(self, avds: list):
        self.avd_tree.delete(*self.avd_tree.get_children())
        for a in avds:
            status = "● Running" if a["running"] else "○ Stopped"
            self.avd_tree.insert("", "end", iid=a["name"],
                                 values=(a["name"], status, a["api"]))

    def _selected_avd_names(self) -> list:
        return [self.avd_tree.item(i, "values")[0]
                for i in self.avd_tree.selection()]

    def start_selected_avd(self):
        names = self._selected_avd_names()
        if not names:
            messagebox.showwarning("No Selection", "Select one or more AVDs."); return
        emulator = self._resolve_sdk_tool("emulator")
        def worker():
            # FIX (Zombie Processes): prune already-finished handles before
            # adding new ones, keeping the list bounded to live processes only.
            self._emulator_procs = [p for p in self._emulator_procs
                                    if p.poll() is None]
            for name in names:
                self.update_status(f"Starting {name}…")
                cmd = [emulator, "-avd", name, "-no-snapshot-save", "-no-boot-anim"]
                if self.headless_var.get(): cmd.append("-no-window")
                proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL)
                self._emulator_procs.append(proc)
                time.sleep(2)
            self.update_status(f"Started {len(names)} emulator(s).")
            time.sleep(4); self.after(0, self.refresh_avd_list)
        threading.Thread(target=worker, daemon=True).start()

    def stop_selected_avd(self):
        names = self._selected_avd_names()
        if not names:
            messagebox.showwarning("No Selection", "Select one or more AVDs."); return
        adb = self.get_adb_path()
        def worker():
            for dev in self.get_active_devices():
                if "emulator" not in dev: continue
                try:
                    out = subprocess.check_output(
                        [adb, "-s", dev, "emu", "avd", "name"],
                        text=True, timeout=3, stderr=subprocess.DEVNULL,
                    ).strip().splitlines()
                    if out and out[0].strip() in names:
                        subprocess.run([adb, "-s", dev, "emu", "kill"],
                                       timeout=5, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL)
                except Exception:
                    pass
            time.sleep(2); self.after(0, self.refresh_avd_list)
        threading.Thread(target=worker, daemon=True).start()

    def delete_selected_avd(self):
        names = self._selected_avd_names()
        if not names:
            messagebox.showwarning("No Selection", "Select one or more AVDs."); return
        if not messagebox.askyesno(
            "Confirm Delete",
            f"Permanently delete {len(names)} AVD(s)?\n\n"
            + "\n".join(names) + "\n\nThis cannot be undone.",
        ): return
        self._do_delete_avds(names)

    def delete_all_avds(self):
        avds = [self.avd_tree.item(i, "values")[0]
                for i in self.avd_tree.get_children()]
        if not avds:
            messagebox.showinfo("Empty", "No AVDs to delete."); return
        if not messagebox.askyesno(
            "Confirm Delete ALL",
            f"Permanently delete ALL {len(avds)} AVDs?\nThis cannot be undone.",
        ): return
        self._do_delete_avds(avds)

    def _do_delete_avds(self, names: list):
        avdmanager = self._resolve_sdk_tool("avdmanager")
        def worker():
            java_env = build_java_env()
            failed = []
            for name in names:
                self.update_status(f"Deleting {name}…")
                try:
                    subprocess.run(
                        [avdmanager, "delete", "avd", "-n", name],
                        check=True, timeout=15,
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        env=java_env,
                    )
                except Exception:
                    failed.append(name)
            ok  = len(names) - len(failed)
            msg = f"Deleted {ok}/{len(names)} AVDs."
            if failed: msg += f"\nFailed: {', '.join(failed)}"
            self.update_status(msg)
            self.after(0, lambda: messagebox.showinfo("AVD Deleted", msg))
            self.after(0, self.refresh_avd_list)
        threading.Thread(target=worker, daemon=True).start()

    # ══════════════════════════════════════════════════════════════════════════
    # ADB helpers
    # ══════════════════════════════════════════════════════════════════════════
    # ── Device heartbeat ───────────────────────────────────────────────────────
    def is_device_online(self, device: str) -> bool:
        """
        Return True only if *device* is listed as 'device' (authorised and
        online) in `adb devices`.  Returns False for 'offline', 'unauthorized',
        or any ADB error.

        Used by the AutomationEngine as a pre-step heartbeat so scripts fail
        fast with a clear StepError("Device offline") rather than hanging on a
        timed-out ADB command and producing a cryptic error 10 seconds later.
        """
        adb = self.get_adb_path()
        if not adb:
            return False
        try:
            out = subprocess.check_output(
                [adb, "devices"],
                text=True, timeout=4, stderr=subprocess.DEVNULL,
            )
            for line in out.splitlines():
                parts = line.split()
                if (len(parts) >= 2
                        and parts[0] == device
                        and parts[1] == "device"):
                    return True
        except Exception:
            pass
        return False

    def get_adb_path(self) -> str | None:
        p = os.path.join(SDK_ROOT, "platform-tools", f"adb{ADB_EXT}")
        return p if os.path.exists(p) else None

    def ensure_adb_server(self) -> bool:
        adb = self.get_adb_path()
        if not adb: return False
        try:
            subprocess.run([adb, "devices"], timeout=3, check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
        except Exception:
            pass
        self.update_status("ADB not responding — restarting…")
        try:
            subprocess.run([adb, "kill-server"], timeout=5, check=False,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(1)
            subprocess.run([adb, "start-server"], timeout=15, check=False,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.update_status("ADB server restarted.")
            return True
        except Exception:
            self.update_status("Could not restart ADB server.")
            return False

    def restart_adb(self):
        threading.Thread(
            target=lambda: (self.ensure_adb_server(),
                            self.after(0, self.refresh_devices)),
            daemon=True,
        ).start()

    def get_active_devices(self) -> list:
        if not self.ensure_adb_server(): return []
        adb = self.get_adb_path()
        if not adb: return []
        try:
            out = subprocess.check_output(
                [adb, "devices"], text=True,
                stderr=subprocess.DEVNULL, timeout=6,
            )
            return [
                line.split()[0]
                for line in out.splitlines()
                if not line.startswith("List of devices")
                and len(line.split()) >= 2
                and line.split()[1] == "device"
            ]
        except Exception:
            return []

    def update_status(self, text: str):
        try:
            if self.winfo_exists():
                display = text if len(text) <= 80 else text[:77] + "…"
                self.after(0, lambda d=display: self.status_text.configure(text=d))
                self.after(0, lambda d=display: self.status_bar.configure(text=d))
        except (tk.TclError, RuntimeError):
            pass

    def _resolve_sdk_tool(self, name: str) -> str:
        bin_dir = os.path.join(SDK_ROOT, "cmdline-tools", "latest", "bin")
        found = shutil.which(name, path=bin_dir)
        if found: return found
        emu_dir = os.path.join(SDK_ROOT, "emulator")
        found = shutil.which(name, path=emu_dir)
        if found: return found
        return os.path.join(bin_dir, f"{name}{EXT}")

    # ══════════════════════════════════════════════════════════════════════════
    # SDK Management
    # ══════════════════════════════════════════════════════════════════════════
    def check_sdk_status(self):
        if not SDK_ROOT:
            self.status_dot.configure(text_color="red")
            self.status_text.configure(text="SDK: Unsupported OS")
            self.setup_btn.configure(state="disabled"); return
        if self.get_adb_path():
            self.status_dot.configure(text_color="green")
            self.status_text.configure(text="SDK: Ready")
            self.setup_btn.configure(state="disabled")
        else:
            self.status_dot.configure(text_color="orange")
            self.status_text.configure(text="SDK: Needs Install")
            self.setup_btn.configure(state="normal")

    def start_setup(self):
        if not SDK_ROOT:
            messagebox.showerror("Error", "Unsupported Operating System."); return
        if not is_java_installed():
            # FIX: Pass _confirm_and_start_setup as the on_success callback.
            # The old pattern checked is_java_installed() immediately after
            # calling check_java_and_offer_install(), which always returned
            # False because the install thread hadn't finished yet, causing
            # setup to abort silently.  The callback is now invoked on the
            # main thread only once the background install confirms success.
            self.check_java_and_offer_install(on_success=self._confirm_and_start_setup)
            return
        self._confirm_and_start_setup()

    def _confirm_and_start_setup(self):
        """Continue SDK setup after Java is confirmed installed."""
        if messagebox.askyesno(
            "Confirm",
            f"Download & configure Android SDK (~1.5 GB)?\n"
            f"Platform: {platform.system()} ({self.arch})",
        ):
            self.setup_btn.configure(state="disabled")
            threading.Thread(target=self.setup_engine, daemon=True).start()

    def setup_engine(self):
        zip_path = os.path.join(SDK_ROOT, "tools.zip")
        try:
            os.makedirs(SDK_ROOT, exist_ok=True)
            self.update_status("Downloading SDK Command-Line Tools… 0%")

            def reporthook(count, block, total):
                if total > 0:
                    pct = min(int(count*block*100/total), 100)
                    self.update_status(f"Downloading SDK Tools… {pct}%")

            urllib.request.urlretrieve(CMD_URL, zip_path, reporthook)
            self.update_status("Extracting SDK Tools…")
            cmdtools_root = os.path.join(SDK_ROOT, "cmdline-tools")
            if os.path.exists(cmdtools_root): shutil.rmtree(cmdtools_root)
            with zipfile.ZipFile(zip_path, "r") as zf:
                zf.extractall(SDK_ROOT)

            extracted = os.path.join(SDK_ROOT, "cmdline-tools")
            latest    = os.path.join(extracted, "latest")
            os.makedirs(latest, exist_ok=True)
            for item in os.listdir(extracted):
                if item == "latest": continue
                src = os.path.join(extracted, item)
                dst = os.path.join(latest, item)
                if os.path.exists(dst):
                    shutil.rmtree(dst) if os.path.isdir(dst) else os.remove(dst)
                shutil.move(src, dst)

            if platform.system() != "Windows":
                bin_dir = os.path.join(latest, "bin")
                if os.path.exists(bin_dir):
                    for fn in os.listdir(bin_dir):
                        fp = os.path.join(bin_dir, fn)
                        if os.path.isfile(fp): os.chmod(fp, 0o755)

            self.update_status("Installing SDK packages…")
            sdkmanager = os.path.join(latest, "bin", f"sdkmanager{EXT}")
            java_env = build_java_env()
            # FIX: use user-selected API level rather than hardcoded 33
            api_level  = getattr(self, "_api_var", None)
            api_level  = api_level.get().strip() if api_level else "33"
            image_tag = self._selected_system_image_tag()
            if not api_level.isdigit():
                api_level = "33"
            subprocess.run(
                [sdkmanager, "--licenses"],
                input="y\n"*200, text=True,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=120,
                env=java_env,
            )
            subprocess.run(
                [sdkmanager, "platform-tools", "emulator",
                 f"platforms;android-{api_level}",
                 f"system-images;android-{api_level};{image_tag};{self.arch}"],
                check=True, timeout=1200, stdout=subprocess.DEVNULL,
                env=java_env,
            )
            self.update_status("SDK Setup Complete!")
            self.after(0, self.check_sdk_status)
            self.after(0, lambda: messagebox.showinfo("Success", "Android SDK installed!"))

        except subprocess.TimeoutExpired:
            self.update_status("SDK setup timed out.")
            self.after(0, lambda: messagebox.showerror("Timeout", "SDK setup took too long."))
            self.after(0, lambda: self.setup_btn.configure(state="normal"))
        except Exception as exc:
            self.update_status("SDK Setup Failed.")
            self.after(0, lambda: messagebox.showerror("Error", f"SDK Setup Failed:\n{exc}"))
            self.after(0, lambda: self.setup_btn.configure(state="normal"))
        finally:
            try: os.remove(zip_path)
            except OSError: pass

    def check_java_and_offer_install(self, on_success=None):
        """
        FIX (Main Thread Blocking): install_java uses subprocess.run with
        timeouts up to 600 s.  Calling it synchronously on the main thread
        freezes the entire GUI.  This method now:
          1. Always runs the actual install in a background daemon thread.
          2. Accepts an optional `on_success` callback that is scheduled back
             on the main thread via self.after() once the install confirms OK.
             Callers must NOT check is_java_installed() immediately after this
             call returns — the result is delivered through the callback instead.
        """
        if is_java_installed():
            if on_success:
                on_success()
            return
        if not messagebox.askyesno(
            "Java Required",
            "Java is required for the Android SDK.\n\n"
            "Auto-install Java 17 now?\n"
            "(May prompt for administrator / sudo password)",
        ): return

        win = ctk.CTkToplevel(self)
        win.title("Installing Java")
        win.geometry("420x180")
        win.transient(self); win.grab_set(); win.resizable(False, False)
        label = ctk.CTkLabel(win, text="Initialising…", font=("Arial", 12))
        label.pack(pady=20)
        bar = ctk.CTkProgressBar(win)
        bar.pack(pady=10, padx=20, fill="x"); bar.set(0)

        def _thread():
            def _status(msg): self.after(0, lambda: label.configure(text=msg))
            def _prog(pct):
                self.after(0, lambda: bar.set(pct/100))
                self.after(0, lambda: label.configure(text=f"Downloading… {pct}%"))
            # install_java runs subprocess.run (up to 600 s) — safe here because
            # we are already in a daemon background thread, not the main thread.
            ok = install_java(progress_callback=_prog, status_callback=_status)
            self.after(0, win.destroy)
            if ok:
                self.after(0, lambda: messagebox.showinfo("Java Ready", "Java installed!"))
                # Deliver the success continuation on the main thread only after
                # the install is confirmed complete.
                if on_success:
                    self.after(0, on_success)
            else:
                self.after(0, lambda: messagebox.showerror(
                    "Java Install Failed",
                    "Auto-install did not complete.\n"
                    "Install Java 17 manually: https://adoptium.net/",
                ))

        threading.Thread(target=_thread, daemon=True).start()

    # ══════════════════════════════════════════════════════════════════════════
    # Emulator Farm
    # ══════════════════════════════════════════════════════════════════════════
    def _load_local_image_options(self):
        system_images_root = os.path.join(SDK_ROOT or "", "system-images")
        available_map: dict[str, list[str]] = {}
        if os.path.isdir(system_images_root):
            for api_name in os.listdir(system_images_root):
                match = re.fullmatch(r"android-(\d+)", api_name)
                if not match:
                    continue
                api_level = match.group(1)
                for image_tag in ("google_apis_playstore", "google_apis"):
                    image_dir = os.path.join(system_images_root, api_name, image_tag, self.arch)
                    if os.path.isdir(image_dir):
                        available_map.setdefault(image_tag, []).append(api_level)

        if not available_map:
            return

        for image_tag, apis in list(available_map.items()):
            available_map[image_tag] = sorted(set(apis), key=int, reverse=True)

        tag_values = [
            tag for tag in ("google_apis_playstore", "google_apis")
            if available_map.get(tag)
        ]
        selected = "google_apis_playstore" if available_map.get("google_apis_playstore") else tag_values[0]
        self._available_image_map = available_map
        self._image_tag_combo.configure(values=tag_values)
        self._image_tag_var.set(selected)
        self._update_api_choices_for_image_tag(selected)

    def _selected_system_image_tag(self) -> str:
        image_tag_var = getattr(self, "_image_tag_var", None)
        image_tag = image_tag_var.get().strip() if image_tag_var else "google_apis"
        if image_tag not in {"google_apis", "google_apis_playstore"}:
            return "google_apis"
        return image_tag

    def _update_api_choices_for_image_tag(self, selected_tag: str | None = None):
        tag = selected_tag or self._selected_system_image_tag()
        available_map = getattr(self, "_available_image_map", {}) or {}
        apis = available_map.get(tag) or available_map.get("google_apis")
        if not apis:
            apis = ["33", "32", "31", "30", "29", "28"]
        current_api = self._api_var.get().strip()
        self._api_combo.configure(values=apis)
        self._api_var.set(current_api if current_api in apis else apis[0])

    def _on_image_tag_change(self, selected_tag: str):
        self._update_api_choices_for_image_tag(selected_tag)

    def _query_available_images(self):
        """
        Query sdkmanager --list to find which system image variants are
        available for this machine's architecture, then populate the selectors.
        Runs in background so the UI stays responsive.
        """
        sdkmanager = self._resolve_sdk_tool("sdkmanager")
        self.update_status("Querying available system images…")

        def worker():
            java_env = build_java_env()
            try:
                out = subprocess.check_output(
                    [sdkmanager, "--list"],
                    text=True, stderr=subprocess.DEVNULL, timeout=60,
                    env=java_env,
                )
                pattern = re.compile(
                    r"system-images;android-(\d+);"
                    r"(google_apis(?:_playstore)?);"
                    + re.escape(self.arch)
                )
                available_map: dict[str, list[str]] = {}
                for match in pattern.finditer(out):
                    api_level, image_tag = match.group(1), match.group(2)
                    available_map.setdefault(image_tag, []).append(api_level)

                for image_tag, apis in list(available_map.items()):
                    available_map[image_tag] = sorted(set(apis), key=int, reverse=True)

                if not available_map:
                    self.update_status(
                        f"No compatible images found for {self.arch}."
                    )
                    return

                tag_values = [
                    tag for tag in ("google_apis_playstore", "google_apis")
                    if available_map.get(tag)
                ]
                current_tag = self._selected_system_image_tag()
                if current_tag not in tag_values:
                    current_tag = (
                        "google_apis_playstore"
                        if "google_apis_playstore" in tag_values
                        else tag_values[0]
                    )

                status_parts = []
                for tag in tag_values:
                    label = "Play Store" if tag == "google_apis_playstore" else "Google APIs"
                    status_parts.append(f"{label}: " + ", ".join(available_map[tag]))

                self.after(
                    0,
                    lambda available=available_map, tags=tag_values, selected=current_tag,
                           status=", ".join(status_parts): (
                        setattr(self, "_available_image_map", available),
                        self._image_tag_combo.configure(values=tags),
                        self._image_tag_var.set(selected),
                        self._update_api_choices_for_image_tag(selected),
                        self.update_status(
                            f"Found images for {self.arch}: {status}"
                        ),
                    ),
                )
            except subprocess.TimeoutExpired:
                self.update_status("sdkmanager query timed out.")
            except Exception as exc:
                self.update_status(f"Image query failed: {exc}")

        threading.Thread(target=worker, daemon=True).start()

    def bulk_create(self):
        base      = self.name_entry.get().strip()
        count_str = self.count_entry.get().strip()
        ram_str   = self.ram_entry.get().strip()
        if not base:
            messagebox.showerror("Input Error", "Enter a base name."); return
        if not count_str.isdigit() or int(count_str) <= 0:
            messagebox.showerror("Input Error", "Count must be a positive integer."); return
        if not ram_str.isdigit() or int(ram_str) < 512:
            messagebox.showerror("Input Error", "RAM must be >= 512 MB."); return
        if not self.get_adb_path():
            messagebox.showerror("SDK Error", "SDK not installed — run Auto-Setup first."); return

        count, ram = int(count_str), ram_str
        headless   = self.headless_var.get()
        use_webcam = self.use_webcam_var.get()
        # FIX: read user-selected API level, fall back to 33
        api_level  = self._api_var.get().strip() or "33"
        image_tag  = self._selected_system_image_tag()

        def worker():
            try:
                avdmanager = self._resolve_sdk_tool("avdmanager")
                emulator   = self._resolve_sdk_tool("emulator")
                java_env   = build_java_env()
                for i in range(1, count+1):
                    name = f"{base}_{i}"
                    self.update_status(f"Creating emulator: {name}")
                    proc = subprocess.Popen(
                        [avdmanager, "create", "avd", "-n", name,
                         "-k", f"system-images;android-{api_level};{image_tag};{self.arch}",
                         "--force"],
                        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL, text=True, env=java_env,
                    )
                    proc.communicate(input="no\n")

                    avd_home = os.environ.get("ANDROID_AVD_HOME") or \
                               os.path.join(os.path.expanduser("~"), ".android", "avd")
                    config = os.path.join(avd_home, f"{name}.avd", "config.ini")
                    if os.path.exists(config):
                        with open(config, "a", encoding="utf-8") as f:
                            f.write(
                                f"\nhw.ramSize={ram}\n"
                                "hw.lcd.width=720\nhw.lcd.height=1280\n"
                                "hw.lcd.density=320\nhw.sdCard=yes\n"
                                "disk.dataPartition.size=4G\n"
                            )
                            if use_webcam:
                                f.write("hw.camera.back=webcam0\nhw.camera.front=webcam0\n")

                    self.update_status(f"Launching: {name}")
                    cmd = [emulator, "-avd", name, "-no-snapshot-save", "-no-boot-anim"]
                    if headless: cmd.append("-no-window")
                    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    self._emulator_procs.append(proc)
                    time.sleep(3)

                self.update_status(f"All {count} emulators launched.")
                self.after(0, lambda: messagebox.showinfo("Success",
                           f"{count} emulators created."))
                self.after(0, self.refresh_avd_list)
            except Exception as exc:
                self.update_status("Emulator creation failed.")
                self.after(0, lambda: messagebox.showerror("Error", str(exc)))

        threading.Thread(target=worker, daemon=True).start()

    def set_proxy_all(self):
        host = self.proxy_host.get().strip()
        port = self.proxy_port.get().strip()
        if not host or not port.isdigit():
            messagebox.showerror("Proxy Error", "Enter valid host and numeric port."); return
        proxy   = f"{host}:{port}"
        devices = self.get_active_devices()
        if not devices:
            messagebox.showwarning("No Devices", "No active devices found."); return
        adb = self.get_adb_path()
        def worker():
            failed = []
            for dev in devices:
                try:
                    subprocess.run(
                        [adb, "-s", dev, "shell", "settings", "put",
                         "global", "http_proxy", proxy],
                        check=True, timeout=5,
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    )
                except Exception:
                    failed.append(dev)
            ok  = len(devices) - len(failed)
            msg = f"Proxy {proxy} set on {ok}/{len(devices)} devices."
            if failed: msg += f"\nFailed: {', '.join(failed)}"
            self.after(0, lambda: messagebox.showinfo("Proxy Applied", msg))
        threading.Thread(target=worker, daemon=True).start()

    # ══════════════════════════════════════════════════════════════════════════
    # GPS Passthrough
    # ══════════════════════════════════════════════════════════════════════════
    def set_gps(self, device: str, latitude: float, longitude: float) -> bool:
        adb = self.get_adb_path()
        if not adb: return False
        try:
            subprocess.run(
                [adb, "-s", device, "emu", "geo", "fix",
                 str(longitude), str(latitude)],
                check=True,
                timeout=5, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            return True
        except Exception as exc:
            self.update_status(f"GPS error on {device}: {exc}")
            return False

    def _gps_parse(self):
        lat_s, lon_s = self.gps_lat.get().strip(), self.gps_lon.get().strip()
        if not is_valid_number(lat_s) or not is_valid_number(lon_s):
            messagebox.showerror("GPS Error", "Enter valid decimal lat/lon values.")
            return None, None
        return float(lat_s), float(lon_s)

    def _gps_selected(self):
        lat, lon = self._gps_parse()
        if lat is None: return
        sel = self.device_tree.selection()
        if not sel:
            messagebox.showwarning("No Selection", "Select a device in the Monitor list.")
            return
        dev_id = self.device_tree.item(sel[0], "values")[0]
        threading.Thread(
            target=lambda: self.update_status(
                f"GPS → {lat},{lon} on {dev_id}."
                if self.set_gps(dev_id, lat, lon)
                else f"GPS failed on {dev_id}."
            ),
            daemon=True,
        ).start()

    def _gps_all(self):
        lat, lon = self._gps_parse()
        if lat is None: return
        devices = self.get_active_devices()
        if not devices:
            messagebox.showwarning("No Devices", "No active devices found."); return
        def worker():
            results = [self.set_gps(d, lat, lon) for d in devices]
            self.update_status(f"GPS set on {sum(results)}/{len(devices)} devices.")
        threading.Thread(target=worker, daemon=True).start()

    # ══════════════════════════════════════════════════════════════════════════
    # Clipboard Sync
    # ══════════════════════════════════════════════════════════════════════════
    def _paste_from_pc_clipboard(self):
        try:
            text = self.clipboard_get()
            self.clipboard_entry.delete(0, "end")
            self.clipboard_entry.insert(0, text)
        except tk.TclError:
            messagebox.showwarning("Clipboard Empty", "Nothing in PC clipboard.")

    def send_clipboard_to_all(self):
        """
        Push text to every connected device's clipboard / input field.

        Android 10+ (API 29+) blocks background clipboard writes from ADB
        unless the caller is the active IME or a privileged app.  The old
        `am broadcast clipper.set` relied on a third-party app, and
        `service call clipboard` is rejected on API 29+.

        FIX: We use `adb shell input text` which types the content directly
        into whatever field is currently focused.  This is native, needs no
        helper APK, and works on every Android version the suite supports.
        For workflows that need the clipboard buffer itself (paste later),
        the note in the UI explains the limitation.
        """
        text = self.clipboard_entry.get().strip()
        if not text:
            messagebox.showwarning("Empty", "Enter text to push."); return
        devices = self.get_active_devices()
        if not devices:
            messagebox.showwarning("No Devices", "No active devices found."); return
        adb = self.get_adb_path()
        def worker():
            failed = []
            for dev in devices:
                try:
                    # Escape for ADB shell: spaces → %s, special chars escaped
                    escaped = (
                        text
                        .replace("\\", "\\\\")
                        .replace('"',  '\\"')
                        .replace("'",  "\\'")
                        .replace(" ",  "%s")
                        .replace("&",  "\\&")
                        .replace(";",  "\\;")
                        .replace("<",  "\\<")
                        .replace(">",  "\\>")
                        .replace("|",  "\\|")
                        .replace("(",  "\\(")
                        .replace(")",  "\\)")
                    )
                    result = subprocess.run(
                        [adb, "-s", dev, "shell", "input", "text", escaped],
                        capture_output=True, text=True, timeout=8,
                    )
                    if result.returncode != 0:
                        failed.append(dev)
                except Exception:
                    failed.append(dev)
            ok  = len(devices) - len(failed)
            msg = f"Text typed into focused field on {ok}/{len(devices)} devices."
            if failed: msg += f"\nFailed: {', '.join(failed)}"
            self.update_status(msg)
            self.after(0, lambda: messagebox.showinfo("Clipboard / Text Input", msg))
        threading.Thread(target=worker, daemon=True).start()

    # ══════════════════════════════════════════════════════════════════════════
    # Script runner — uses unified ExecutionManager
    # ══════════════════════════════════════════════════════════════════════════
    def run_script(self):
        devices = self.get_active_devices()
        if not devices:
            messagebox.showwarning("No Devices", "No active devices found."); return
        text  = self.auto_box.get("1.0", "end-1c")
        steps = self._script_parser.parse_text(text)
        if not steps:
            messagebox.showwarning("Empty Script", "No runnable commands found."); return
        self._run_steps_on_devices(steps, devices)

    # ── adb_worker kept for compatibility with multi-account bot ───────────────
    def adb_worker(self, adb: str, device: str, cmd: str, parts: list):
        """
        Legacy shim — routes through AutomationEngine.dispatch() so behaviour
        is identical to the unified path.
        """
        step = AutomationStep(cmd=cmd, args=parts[1:], raw=" ".join(parts))
        ds   = self._device_states.setdefault(device, DeviceState(device))
        try:
            self._engine.dispatch(step, ds)
        except StepError as exc:
            self.update_status(f"[{device}] {exc}")

    # ══════════════════════════════════════════════════════════════════════════
    # Multi-account Bot
    # ══════════════════════════════════════════════════════════════════════════
    def load_script_map(self):
        fp = filedialog.askopenfilename(filetypes=[("JSON files","*.json")])
        if fp:
            try:
                with open(fp, "r", encoding="utf-8") as f:
                    self.script_map = json.load(f)
                self.update_status(
                    f"Script map loaded ({len(self.script_map)} devices).")
            except Exception as exc:
                messagebox.showerror("Load Error", f"Cannot parse JSON:\n{exc}")

    def run_bot(self):
        if not self.script_map:
            messagebox.showwarning("No Map", "Load a JSON script map first."); return
        devices = self.get_active_devices()
        if not devices:
            messagebox.showwarning("No Devices", "No active devices found."); return
        adb = self.get_adb_path()

        # Build per-device steps from script map, then submit each independently
        def worker():
            for dev in devices:
                sf = self.script_map.get(dev)
                if sf and os.path.exists(sf):
                    with open(sf, "r", encoding="utf-8") as f:
                        text = f.read()
                    steps = self._script_parser.parse_text(text)
                    self._run_steps_on_devices(steps, [dev])
                else:
                    self.update_status(f"No script for {dev} — skipped.")

        threading.Thread(target=worker, daemon=True).start()

    # ══════════════════════════════════════════════════════════════════════════
    # Device Monitor — live CPU + RAM
    # ══════════════════════════════════════════════════════════════════════════
    def schedule_refresh(self):
        if not self.monitor_active: return
        if self.auto_refresh_var.get():
            self.refresh_devices()
        self.after(5000, self.schedule_refresh)

    def refresh_devices(self):
        threading.Thread(target=self._collect_and_refresh, daemon=True).start()

    def _collect_and_refresh(self):
        adb = self.get_adb_path()
        if not adb: return
        rows = []
        for dev in self.get_active_devices():
            cpu   = self._get_cpu(adb, dev)
            ram   = self._get_ram(adb, dev)
            proxy = ""
            try:
                out = subprocess.check_output(
                    [adb, "-s", dev, "shell", "settings", "get",
                     "global", "http_proxy"],
                    text=True, timeout=3, stderr=subprocess.DEVNULL,
                ).strip()
                if out and out.lower() not in ("null", ""):
                    proxy = out
            except Exception:
                pass
            rows.append((dev, cpu, ram, proxy))
        self.after(0, lambda r=rows: self._update_device_tree(r))

    def _get_cpu(self, adb: str, device: str) -> str:
        try:
            out = subprocess.check_output(
                [adb, "-s", device, "shell", "cat", "/proc/loadavg"],
                text=True, timeout=3, stderr=subprocess.DEVNULL,
            ).strip()
            return f"{out.split()[0]} load"
        except Exception:
            pass
        try:
            out = subprocess.check_output(
                [adb, "-s", device, "shell", "top", "-n", "1", "-m", "3"],
                text=True, timeout=5, stderr=subprocess.DEVNULL,
            )
            for line in out.splitlines():
                m = re.search(r"User\s+(\d+)%", line)
                if m: return f"{m.group(1)}% usr"
        except Exception:
            pass
        return "N/A"

    def _get_ram(self, adb: str, device: str) -> str:
        try:
            out = subprocess.check_output(
                [adb, "-s", device, "shell", "cat", "/proc/meminfo"],
                text=True, timeout=3, stderr=subprocess.DEVNULL,
            )
            mem = {}
            for line in out.splitlines():
                p = line.split()
                if len(p) >= 2:
                    try: mem[p[0].rstrip(":")] = int(p[1])
                    except ValueError: pass
            total    = mem.get("MemTotal", 0)
            avail    = mem.get("MemAvailable", mem.get("MemFree", 0))
            used_mb  = (total - avail) // 1024
            total_mb = total // 1024
            if total_mb > 0: return f"{used_mb}/{total_mb} MB"
        except Exception:
            pass
        try:
            out = subprocess.check_output(
                [adb, "-s", device, "shell", "dumpsys", "meminfo"],
                text=True, timeout=5, stderr=subprocess.DEVNULL,
            )
            m = re.search(r"Used RAM:\s*([\d,]+)K", out)
            if m: return f"{int(m.group(1).replace(',',''))//1024} MB used"
        except Exception:
            pass
        return "N/A"

    def _update_device_tree(self, rows: list):
        # FIX (UI Refresh Rate Hitch): With 10+ emulators, calling
        # tree.item(iid, values=row) on every row every 5 s causes measurable
        # UI stuttering because each call triggers a Tk redraw of that row,
        # even when nothing changed.  We maintain a row-value cache keyed by
        # device_id; tree.item() is only called when the tuple of values has
        # actually changed since the last refresh.  Insertions and deletions
        # are always applied — only same-device same-value updates are skipped.
        if not hasattr(self, "_device_tree_cache"):
            self._device_tree_cache: dict = {}   # dev_id → last values tuple

        existing = {
            self.device_tree.item(i, "values")[0]: i
            for i in self.device_tree.get_children()
        }
        new_ids = {row[0] for row in rows}

        for row in rows:
            row_tuple = tuple(row)
            dev_id    = row_tuple[0]
            if dev_id in existing:
                # Only push to Tk when values actually differ — avoids
                # spurious redraws when CPU/RAM stats haven't changed.
                if self._device_tree_cache.get(dev_id) != row_tuple:
                    self.device_tree.item(existing[dev_id], values=row_tuple)
                    self._device_tree_cache[dev_id] = row_tuple
            else:
                self.device_tree.insert("", "end", values=row_tuple)
                self._device_tree_cache[dev_id] = row_tuple

        for dev_id, item in existing.items():
            if dev_id not in new_ids:
                self.device_tree.delete(item)
                self._device_tree_cache.pop(dev_id, None)

    # ══════════════════════════════════════════════════════════════════════════
    # APK Installer
    # ══════════════════════════════════════════════════════════════════════════
    def browse_apk(self):
        fp = filedialog.askopenfilename(filetypes=[("APK files","*.apk")])
        if fp: self.apk_path_var.set(fp)

    def install_apk_all(self):
        apk = self.apk_path_var.get().strip()
        if not apk or not os.path.isfile(apk):
            messagebox.showerror("Error", "Select a valid APK file."); return
        devices = self.get_active_devices()
        adb     = self.get_adb_path()
        if not devices or not adb:
            messagebox.showwarning("No Devices", "No active devices or SDK not ready."); return
        def worker():
            failed = []
            for dev in devices:
                try:
                    subprocess.run(
                        [adb, "-s", dev, "install", "-r", apk],
                        check=True, timeout=120,
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    )
                except Exception:
                    failed.append(dev)
            ok  = len(devices) - len(failed)
            msg = f"Installed on {ok}/{len(devices)} devices."
            if failed: msg += f"\nFailed on: {', '.join(failed)}"
            self.after(0, lambda: messagebox.showinfo("APK Install", msg))
        threading.Thread(target=worker, daemon=True).start()

    # ══════════════════════════════════════════════════════════════════════════
    # Screen Mirror
    # ══════════════════════════════════════════════════════════════════════════
    def refresh_mirror_devices(self):
        """
        Refresh the mirror-device dropdown without blocking the UI thread.

        During startup, `get_active_devices()` may need to probe or restart ADB.
        Doing that synchronously inside UI construction can leave the window
        blank until those subprocess timeouts finish.
        """
        def worker():
            devices = self.get_active_devices()
            self.after(0, lambda d=devices: self._apply_mirror_devices(d))

        threading.Thread(target=worker, daemon=True).start()

    def _apply_mirror_devices(self, devices: list):
        try:
            if self.mirror_device_combo.winfo_exists():
                self.mirror_device_combo.configure(values=devices)
                self.mirror_device_var.set(devices[0] if devices else "")
        except Exception:
            pass

    def start_mirror(self):
        if self.mirror_active.is_set(): return
        device = self.mirror_device_var.get()
        if not device:
            messagebox.showwarning("No Device", "Select a device first."); return
        self.mirror_device = device
        self.mirror_active.set()
        threading.Thread(target=self.mirror_loop, daemon=True).start()

    def stop_mirror(self):
        self.mirror_active.clear()
        self.after(0, lambda: self.mirror_canvas.delete("all"))

    def mirror_loop(self):
        adb = self.get_adb_path()
        if not adb: return

        while self.mirror_active.is_set():
            try:
                raw = self._screencap(self.mirror_device)
                if raw:
                    full_img = Image.open(io.BytesIO(raw))
                    orig_w, orig_h = full_img.size
                    c_w, c_h = self.canvas_width, self.canvas_height
                    scaled = full_img.copy()
                    if c_w > 10 and c_h > 10:
                        scaled.thumbnail((c_w, c_h), Image.Resampling.LANCZOS)
                    ratio = (
                        min(c_w/orig_w, c_h/orig_h)
                        if orig_w > 0 and orig_h > 0 else 1.0
                    )
                    off_x = (c_w - scaled.width)  // 2
                    off_y = (c_h - scaled.height) // 2
                    photo = ImageTk.PhotoImage(scaled)

                    def _draw(p=photo, si=scaled, fi=full_img,
                              r=ratio, ox=off_x, oy=off_y):
                        try:
                            if self.winfo_exists():
                                self.current_pil_image  = si
                                self.full_res_pil_image = fi
                                self.scale_ratio        = r
                                self.image_offset_x     = ox
                                self.image_offset_y     = oy
                                self.current_image      = p
                                self.mirror_canvas.delete("all")
                                self.mirror_canvas.create_image(
                                    ox, oy, anchor="nw", image=p
                                )
                        except (tk.TclError, RuntimeError):
                            pass

                    self.after(0, _draw)

            except Exception as exc:
                self.update_status(f"Mirror error: {exc}")

            interval = 1.0 / max(1, self._mirror_fps)
            deadline = time.monotonic() + interval
            while time.monotonic() < deadline:
                if not self.mirror_active.is_set(): return
                time.sleep(0.1)

    # ══════════════════════════════════════════════════════════════════════════
    # Template Capture — full-resolution crop via scale_ratio
    # ══════════════════════════════════════════════════════════════════════════
    def enable_selection_mode(self):
        if not self.mirror_active.is_set() or self.full_res_pil_image is None:
            messagebox.showwarning("Mirror Not Active", "Start the mirror first."); return
        self.selection_mode = True
        self.mirror_canvas.config(cursor="crosshair")
        self.mirror_canvas.bind("<ButtonPress-1>",   self.on_mouse_down)
        self.mirror_canvas.bind("<B1-Motion>",        self.on_mouse_move)
        self.mirror_canvas.bind("<ButtonRelease-1>", self.on_mouse_up)
        self.update_status("Drag to select the template region.")

    def disable_selection_mode(self):
        self.selection_mode = False
        self.mirror_canvas.config(cursor="")
        for seq in ("<ButtonPress-1>", "<B1-Motion>", "<ButtonRelease-1>"):
            self.mirror_canvas.unbind(seq)
        if self.rect_id:
            self.mirror_canvas.delete(self.rect_id); self.rect_id = None
        self.start_x = self.start_y = None

    def on_mouse_down(self, event):
        if not self.selection_mode: return
        self.start_x, self.start_y = event.x, event.y
        if self.rect_id: self.mirror_canvas.delete(self.rect_id)
        self.rect_id = self.mirror_canvas.create_rectangle(
            event.x, event.y, event.x, event.y,
            outline="red", width=2, dash=(4, 4),
        )

    def on_mouse_move(self, event):
        if self.selection_mode and self.start_x is not None and self.rect_id:
            self.mirror_canvas.coords(
                self.rect_id, self.start_x, self.start_y, event.x, event.y
            )

    def on_mouse_up(self, event):
        if not self.selection_mode or self.start_x is None: return
        cx1 = min(self.start_x, event.x); cx2 = max(self.start_x, event.x)
        cy1 = min(self.start_y, event.y); cy2 = max(self.start_y, event.y)
        ratio = max(self.scale_ratio, 1e-6)
        sx1, sy1 = cx1 - self.image_offset_x, cy1 - self.image_offset_y
        sx2, sy2 = cx2 - self.image_offset_x, cy2 - self.image_offset_y
        fr = self.full_res_pil_image; fw, fh = fr.size
        rx1 = max(0, min(fw, int(sx1/ratio)))
        ry1 = max(0, min(fh, int(sy1/ratio)))
        rx2 = max(0, min(fw, int(sx2/ratio)))
        ry2 = max(0, min(fh, int(sy2/ratio)))
        if rx2-rx1 < 5 or ry2-ry1 < 5:
            messagebox.showerror("Too Small", "Selection too small — try again.")
            self.disable_selection_mode(); return
        cropped = fr.crop((rx1, ry1, rx2, ry2))
        fp = filedialog.asksaveasfilename(
            defaultextension=".png", filetypes=[("PNG image","*.png")],
            title="Save Template Image (full resolution)",
        )
        if fp:
            try:
                cropped.save(fp)
                self.update_status(
                    f"Template saved {rx2-rx1}x{ry2-ry1}px: {os.path.basename(fp)}"
                )
            except Exception as exc:
                messagebox.showerror("Save Error", f"Could not save:\n{exc}")
        else:
            self.update_status("Template capture cancelled.")
        self.disable_selection_mode()

    # ══════════════════════════════════════════════════════════════════════════
    # Script Recorder (text-mode click translator)
    # ══════════════════════════════════════════════════════════════════════════
    def get_touch_max(self, device: str):
        adb = self.get_adb_path()
        if not adb: return None, None
        try:
            out = subprocess.check_output(
                [adb, "-s", device, "shell", "getevent", "-p"],
                text=True, stderr=subprocess.DEVNULL, timeout=5,
            )
            max_x = max_y = None
            for line in out.splitlines():
                if "ABS_MT_POSITION_X" in line:
                    m = re.search(r"max (\d+)", line)
                    if m: max_x = int(m.group(1))
                elif "ABS_MT_POSITION_Y" in line:
                    m = re.search(r"max (\d+)", line)
                    if m: max_y = int(m.group(1))
            return max_x, max_y
        except Exception:
            return None, None

    def get_screen_resolution(self, device: str):
        adb = self.get_adb_path()
        if not adb: return 0, 0
        try:
            out = subprocess.check_output(
                [adb, "-s", device, "shell", "wm", "size"], text=True, timeout=3,
            )
            m = re.search(r"(\d+)x(\d+)", out)
            if m: return int(m.group(1)), int(m.group(2))
        except Exception:
            pass
        return 0, 0

    def toggle_recording(self):
        with self.recording_lock:
            if not self.recording:
                self.recording = True
                self.record_btn.configure(text="⏹ Stop Recording", fg_color="gray")
                self.update_status("Recording — tap on device…")
                threading.Thread(target=self.record_events, daemon=True).start()
            else:
                self.recording = False
                self.record_btn.configure(text="🎥 Start Recording", fg_color="red")
                self.update_status("Recording stopped.")
                if self.record_process:
                    try: self.record_process.terminate()
                    except OSError: pass
                    self.record_process = None

    def record_events(self):
        adb     = self.get_adb_path()
        devices = self.get_active_devices()
        if not adb or not devices:
            self.recording = False
            self.after(0, lambda: self.record_btn.configure(
                text="🎥 Start Recording", fg_color="red"
            ))
            self.update_status("Recording failed: no devices."); return

        device       = devices[0]
        max_x, max_y = self.get_touch_max(device)
        if max_x is None or max_y is None: max_x = max_y = 32767

        w, h = self.get_screen_resolution(device)
        if w == 0 or h == 0: w, h = 1080, 1920

        self.touch_max_x[device]   = max_x
        self.touch_max_y[device]   = max_y
        self.screen_width[device]  = w
        self.screen_height[device] = h

        cur_x = cur_y = None
        try:
            self.record_process = subprocess.Popen(
                [adb, "-s", device, "shell", "getevent", "-t"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, bufsize=1,
            )
            while self.recording:
                line = self.record_process.stdout.readline()
                if not line:
                    if self.record_process.poll() is not None: break
                    continue
                parts_l = line.strip().split()
                if len(parts_l) < 6: continue
                try:
                    ev_type = int(parts_l[3], 16)
                    ev_code = int(parts_l[4], 16)
                    raw_val = int(parts_l[5], 16) & 0xFFFFFFFF
                    value   = ctypes.c_int32(raw_val).value
                except (ValueError, IndexError):
                    continue
                if ev_type == 3:
                    if ev_code == 0x35: cur_x = value
                    elif ev_code == 0x36: cur_y = value
                elif ev_type == 1:
                    if ev_code == 0x14A and value == 0:
                        if cur_x is not None and cur_y is not None:
                            sx = max(0, min(w, int(cur_x*w/max_x)))
                            sy = max(0, min(h, int(cur_y*h/max_y)))
                            self.after(0,
                                lambda x=sx, y=sy: self.insert_click_command(x, y))
                            cur_x = cur_y = None
        except Exception as exc:
            self.update_status(f"Recording error: {exc}")
        finally:
            if self.record_process:
                try: self.record_process.terminate()
                except OSError: pass
                self.record_process = None
            self.recording = False
            self.after(0, lambda: self.record_btn.configure(
                text="🎥 Start Recording", fg_color="red"
            ))
            self.update_status("Recording stopped.")

    def insert_click_command(self, x: int, y: int):
        text = self.auto_box.get("1.0", "end-1c")
        if text and not text.endswith("\n"): text += "\n"
        self.auto_box.delete("1.0", "end")
        self.auto_box.insert("1.0", f"{text}click {x} {y}\n")
        self.auto_box.see("end")

    def save_script(self):
        script = self.auto_box.get("1.0", "end-1c")
        if not script.strip():
            messagebox.showwarning("Empty", "Script is empty."); return
        fp = filedialog.asksaveasfilename(
            defaultextension=".txt", filetypes=[("Text files","*.txt")]
        )
        if fp:
            with open(fp, "w", encoding="utf-8") as f: f.write(script)
            self.update_status(f"Script saved: {os.path.basename(fp)}")

    def load_script(self):
        fp = filedialog.askopenfilename(filetypes=[("Text files","*.txt")])
        if fp:
            with open(fp, "r", encoding="utf-8") as f: content = f.read()
            self.auto_box.delete("1.0", "end")
            self.auto_box.insert("1.0", content)
            self.update_status(f"Script loaded: {os.path.basename(fp)}")

    # ══════════════════════════════════════════════════════════════════════════
    # Raw Event Record / Replay  (touch + key events, zero-latency sendevent)
    # ══════════════════════════════════════════════════════════════════════════
    def find_touch_device(self, device: str) -> str | None:
        adb = self.get_adb_path()
        if not adb: return None
        try:
            out = subprocess.check_output(
                [adb, "-s", device, "shell", "getevent", "-p"],
                text=True, stderr=subprocess.DEVNULL, timeout=6,
            )
            current_dev = None
            for line in out.splitlines():
                dm = re.match(r"\s*add device \d+:\s*(/dev/input/\S+)", line)
                if dm: current_dev = dm.group(1)
                elif "ABS_MT_POSITION_X" in line and current_dev:
                    return current_dev
        except Exception:
            pass
        return None

    def toggle_raw_record(self):
        if self.raw_record_active.is_set(): self._stop_raw_record()
        else: self._start_raw_record()

    def _start_raw_record(self):
        devices = self.get_active_devices()
        adb     = self.get_adb_path()
        if not devices or not adb:
            messagebox.showwarning("No Devices", "No active device found."); return
        device    = devices[0]
        touch_dev = self.find_touch_device(device)
        if touch_dev is None:
            messagebox.showerror(
                "Device Not Found",
                "Could not identify the touch input device.\n"
                "Ensure the emulator is running and unlocked.",
            ); return
        self.raw_record_dev = touch_dev
        self.raw_event_log  = []
        self.raw_record_active.set()
        self.raw_record_btn.configure(text="⏹ Stop Raw", fg_color="#555555")
        self.update_status(f"Raw recording ({touch_dev}) — touch & key events…")

        def _reader():
            try:
                self.raw_record_proc = subprocess.Popen(
                    [adb, "-s", device, "shell", "getevent", "-t", touch_dev],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    text=True, bufsize=1,
                )
                t_start = None
                while self.raw_record_active.is_set():
                    line = self.raw_record_proc.stdout.readline()
                    if not line:
                        if self.raw_record_proc.poll() is not None: break
                        continue
                    parts = line.strip().split()
                    if len(parts) < 6: continue
                    ts_raw = parts[0].strip("[]")
                    try:
                        ts    = float(ts_raw)
                        etype = int(parts[3], 16)
                        ecode = int(parts[4], 16)
                        eval_ = ctypes.c_int32(
                            int(parts[5], 16) & 0xFFFFFFFF
                        ).value
                    except (ValueError, IndexError):
                        continue
                    if t_start is None: t_start = ts
                    self.raw_event_log.append({
                        "t": round(ts - t_start, 6),
                        "type": etype, "code": ecode, "value": eval_,
                    })
            except Exception as exc:
                self.update_status(f"Raw record error: {exc}")
            finally:
                if self.raw_record_proc:
                    try: self.raw_record_proc.terminate()
                    except OSError: pass
                    self.raw_record_proc = None

        threading.Thread(target=_reader, daemon=True).start()

    def _stop_raw_record(self):
        self.raw_record_active.clear()
        if self.raw_record_proc:
            try: self.raw_record_proc.terminate()
            except OSError: pass
            self.raw_record_proc = None
        self.raw_record_btn.configure(text="🔴 Raw Record", fg_color="#8B0000")
        if not self.raw_event_log:
            self.update_status("Raw recording stopped — no events captured."); return

        touch_evts = sum(1 for e in self.raw_event_log if e["type"] == 3)
        key_evts   = sum(1 for e in self.raw_event_log if e["type"] == 1)
        syn_evts   = sum(1 for e in self.raw_event_log if e["type"] == 0)
        self.update_status(
            f"Captured {len(self.raw_event_log)} events: "
            f"{touch_evts} touch, {key_evts} key, {syn_evts} sync"
        )
        fp = filedialog.asksaveasfilename(
            defaultextension=".json", filetypes=[("Raw Event Log","*.json")],
            title="Save Raw Event Recording",
        )
        if fp:
            with open(fp, "w", encoding="utf-8") as f:
                json.dump(
                    {"device": self.raw_record_dev, "events": self.raw_event_log,
                     "summary": {"total": len(self.raw_event_log),
                                 "touch": touch_evts, "key": key_evts,
                                 "sync": syn_evts}},
                    f, indent=2,
                )
            self._last_raw_file = fp
            self.raw_file_lbl.configure(
                text=os.path.basename(fp), text_color="lightgreen"
            )
            self.update_status(
                f"Saved {len(self.raw_event_log)} events → {os.path.basename(fp)}"
            )
        else:
            self.update_status("Raw recording discarded.")

    def replay_raw_on_all(self):
        fp = self._last_raw_file
        if not fp or not os.path.exists(fp):
            fp = filedialog.askopenfilename(
                filetypes=[("Raw Event Log","*.json")],
                title="Select Raw Event File to Replay",
            )
        if not fp or not os.path.exists(fp):
            messagebox.showwarning("No File", "No raw event file selected."); return
        try:
            with open(fp, "r", encoding="utf-8") as f:
                data = json.load(f)
            events = data.get("events", [])
        except Exception as exc:
            messagebox.showerror("Load Error", f"Cannot read event file:\n{exc}"); return
        if not events:
            messagebox.showwarning("Empty", "Event file contains no events."); return
        devices = self.get_active_devices()
        if not devices:
            messagebox.showwarning("No Devices", "No active devices found."); return

        def _replay_on(dev: str):
            adb       = self.get_adb_path()
            touch_dev = self.find_touch_device(dev) or "/dev/input/event1"
            lines = ["#!/system/bin/sh"]
            prev_t = 0.0
            for evt in events:
                delta = evt["t"] - prev_t; prev_t = evt["t"]
                if delta >= 0.002: lines.append(f"sleep {delta:.4f}")
                lines.append(
                    f"sendevent {touch_dev} {evt['type']} {evt['code']} {evt['value']}"
                )
            script = "\n".join(lines)
            remote = "/sdcard/apm_replay.sh"

            # FIX (Windows File Lock): write the temp script, guarantee the
            # file is fully closed, THEN push and execute it.
            # On Windows, a file opened for writing is exclusively locked by
            # the OS.  The original code ran both subprocess.run calls inside
            # the `with os.fdopen(...) as fh:` block, so the file handle was
            # still held open when `adb push` tried to open tmp_path for
            # reading — triggering a PermissionError / sharing violation that
            # completely breaks raw event replay on Windows.
            # Fix: the two subprocess calls are now outside the with block.
            # The `with` statement calls fh.close() at its __exit__, which
            # releases the Windows lock before any external process touches
            # the file.  The finally clause still guarantees cleanup.
            tmp_fd, tmp_path = tempfile.mkstemp(suffix=".sh")
            try:
                # Phase 1 — write and CLOSE the file (releases Windows lock).
                with os.fdopen(tmp_fd, "w", encoding="utf-8") as fh:
                    fh.write(script)

                # Phase 2 — file is now closed/unlocked; safe for adb to read.
                subprocess.run(
                    [adb, "-s", dev, "push", tmp_path, remote],
                    timeout=10, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                subprocess.run(
                    [adb, "-s", dev, "shell", f"sh {remote}"],
                    timeout=120, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
            except Exception as exc:
                self.update_status(f"Replay error on {dev}: {exc}")
            finally:
                # Always cleans up — the fd was already closed by fdopen above
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

        self.update_status(
            f"Replaying {len(events)} events on {len(devices)} device(s)…"
        )
        threads = [
            threading.Thread(target=_replay_on, args=(d,), daemon=True)
            for d in devices
        ]
        for t in threads: t.start()
        def _done():
            for t in threads: t.join()
            self.update_status("Raw replay complete.")
        threading.Thread(target=_done, daemon=True).start()


# ── Entry point ────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    ctk.set_appearance_mode("dark")
    ctk.set_default_color_theme("blue")
    app = AndroidProSuite()
    try:
        app.mainloop()
    except Exception:
        # FIX (Global Exception Catch): Without this, any unhandled exception
        # that escapes mainloop causes the window to vanish with no traceback
        # visible.  Logging to LOG_FILE first ensures the crash is always
        # captured even when stdout/stderr are not attached (e.g. double-click
        # launch on Windows, or nohup on Linux).
        log.critical(
            "Unhandled exception — application crashed:\n%s",
            traceback.format_exc(),
        )
        raise
