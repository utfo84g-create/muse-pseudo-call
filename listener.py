#!/usr/bin/env python3
"""Haas Resident Listener & Bridge for Muse.

Runs ``haas-gguf.exe --live-stdin`` as a resident child process, feeds 16 kHz mono
float32 microphone audio (or simulated WAV audio), and pastes finalized phrases
into the Muse Windows app input field.

SAFETY INVARIANTS:
- Starts in CONFIRMATION MODE: pastes only, the user reviews and presses Enter.
- AUTO-SEND MODE (Phase 2) is entered only by the user's explicit toggle
  (Ctrl+Alt+A hotkey, or --auto-send at launch). Only in that mode, and only
  after a successful paste plus a second foreground re-verification, is Enter
  sent automatically. After an auto-send, the microphone is gated while the
  speaker agent plays Muse's reply (driven by last_say.wav mtime + duration).
- PTT MODE (Phase 3) is toggled with Ctrl+Alt+P (or --ptt at launch): while
  it is on, microphone frames are forwarded to Haas only while the user
  holds the Right Ctrl key; on release, silence frames are fed so the
  phrase finalizes at once. The idle / max-armed auto-disarm timers do not
  fire in PTT mode, because no frames leave the listener while the key is
  up, so the open-microphone risk those timers guard against is absent.
- Verifies BOTH foreground process name AND window title before pasting (unless --dry-run).
- Never writes raw audio to disk.
- Logs only metadata (timestamp, character count, paste status) to listener.log;
  never logs recognized text content.
"""

from __future__ import annotations

import argparse
import atexit
import ctypes
from collections import deque
from datetime import datetime
import os
from pathlib import Path
import queue
import signal
import struct
import subprocess
import sys
import threading
import time
import wave
import winsound

import numpy as np

# ---------------------------------------------------------------------------
# Default paths & parameters
# ---------------------------------------------------------------------------
# Defaults are relative to this script's folder: place haas-gguf.exe and
# the Haas-ja GGUF model under .\haas\, or pass --bin / --model explicitly.
_BASE_DIR = Path(__file__).resolve().parent
DEFAULT_HAAS_BIN = _BASE_DIR / "haas" / "haas-gguf.exe"
DEFAULT_MODEL = _BASE_DIR / "haas" / "haas-ja-v1.5-q8_0.gguf"
DEFAULT_BACKEND = "cuda"
DEFAULT_METHOD = "draft"
DEFAULT_PAUSE_SECONDS = 1.0

SAMPLE_RATE = 16_000
FRAME_MS = 100
FRAME_SAMPLES = SAMPLE_RATE * FRAME_MS // 1000  # 1600 samples = 100 ms

# Safety timers (seconds)
DEFAULT_IDLE_TIMEOUT_SEC = 5 * 60      # 5 minutes without speech -> auto-disarm
DEFAULT_MAX_ARMED_SEC = 30 * 60        # 30 minutes continuous armed -> auto-disarm

# Echo guard (Phase 1): suppress microphone forwarding around paste
ECHO_GATE_PRE_SEC = 1.0
ECHO_GATE_POST_SEC = 1.0

# Foreground window verification defaults for Muse Windows app
# Both process name (exact exe basename match, case-insensitive) AND
# window title (substring match, case-insensitive) must match.
DEFAULT_TARGET_PROCESSES = (
    "muse.root.exe",
    "muse-connector.exe",
    "muselink.exe",
    "muse.exe",
)
DEFAULT_TARGET_TITLES = (
    "muse",
)

HOTKEY_COMBO = "ctrl+alt+m"
HOTKEY_AUTO_COMBO = "ctrl+alt+a"
HOTKEY_BG_COMBO = "ctrl+alt+b"
HOTKEY_INBOX_COMBO = "ctrl+alt+g"
HOTKEY_PTT_MODE_COMBO = "ctrl+alt+p"

# Push-to-talk (Phase 3): in PTT mode microphone frames reach Haas only
# while this key is held. On release the listener feeds a short run of
# silence frames so Haas finalizes the phrase immediately (transceiver
# behaviour) instead of waiting for the user to stop talking in open mode.
PTT_KEY_NAME = "right ctrl"
PTT_FLUSH_EXTRA_SEC = 0.5

# Game mode (inbox delivery): finalized phrases are written as text files
# into this folder; a watcher on the Muse side picks them up and forwards
# them into the voice chat. No focus movement, no clipboard, no foreground
# requirement at all, so it works while a fullscreen game is in front.
INBOX_DIR = _BASE_DIR / "voice-inbox"

# Background delivery (ON by default since 2026-12-19; Ctrl+Alt+B or
# --no-background switches to strict foreground-only mode): briefly switch
# focus to the Muse window, paste (and send, in auto-send mode), then
# return focus to the window the user was in. The foreground verification
# still runs after the switch, so a failed switch never pastes into the
# wrong window.
PENDING_TTL_SEC = 120.0               # held text older than this is dropped, never retried
PENDING_RETRY_MIN_INTERVAL_SEC = 5.0  # minimum gap between automatic retry attempts
PTT_MAX_HOLD_SEC = 120.0              # force-release a PTT hold whose key-up was missed

# Phase 2 auto-send: delay between paste and the automatic Enter (seconds)
AUTO_SEND_PASTE_TO_ENTER_SEC = 0.3

# Phase 2 playback gate: the speaker agent keeps the last played WAV here.
# Its mtime + WAV duration tell us how long Muse's voice is playing.
LAST_SAY_WAV = _BASE_DIR / "last_say.wav"
PLAYBACK_GATE_POLL_SEC = 0.25
PLAYBACK_GATE_BUFFER_SEC = 1.0
PLAYBACK_GATE_NO_PLAY_TIMEOUT_SEC = 60.0   # no playback started -> release gate
PLAYBACK_GATE_HARD_CAP_SEC = 120.0         # absolute gate limit after a send

# Haas emits 。but not ？. Sentence-final forms that are reliably questions;
# a trailing 。 after one of these is converted to ？ (readability fix only).
QUESTION_ENDINGS = (
    "ますかね",
    "ですかね",
    "でしょうか",
    "ますか",
    "ですか",
    "でしたか",
    "ましたか",
    "のですか",
    "んですか",
    "かしら",
    "かな",
    "かい",
)

SCRIPT_DIR = Path(__file__).resolve().parent
LOG_PATH = SCRIPT_DIR / "listener.log"

# Speech RMS threshold for resetting the 5-minute no-speech auto-disarm timer
SPEECH_RMS_THRESHOLD = 0.012  # matches haas live::kLoudDb (~ -38 dBFS)

# Delay after sending Ctrl+V before restoring the previous clipboard text
CLIPBOARD_RESTORE_DELAY_SEC = 0.5

# ANSI helpers
ANSI_RESET = "\x1b[0m"
ANSI_DIM = "\x1b[2m"


# ---------------------------------------------------------------------------
# Windows console / Win32 helpers
# ---------------------------------------------------------------------------
def enable_windows_ansi() -> bool:
    """Enable VT100/ANSI escape sequence processing on the Windows console."""
    if os.name != "nt":
        return True
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
            kernel32.SetConsoleMode(handle, mode.value | ENABLE_VIRTUAL_TERMINAL_PROCESSING)
            return True
    except Exception:
        pass
    return False


def _query_process_image_name(pid: int) -> str:
    """Return executable basename (lowercase) for a Windows PID."""
    import win32api
    import win32con
    import win32process

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

    # First try QueryFullProcessImageNameW with minimal required privileges
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if handle:
        try:
            buf_len = ctypes.c_uint32(1024)
            buf = ctypes.create_unicode_buffer(buf_len.value)
            if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(buf_len)):
                return os.path.basename(buf.value).lower()
        finally:
            kernel32.CloseHandle(handle)

    # Fallback to pywin32 GetModuleFileNameEx
    hproc = None
    try:
        hproc = win32api.OpenProcess(
            win32con.PROCESS_QUERY_INFORMATION | win32con.PROCESS_VM_READ, False, pid
        )
        full_path = win32process.GetModuleFileNameEx(hproc, 0)
        return os.path.basename(full_path).lower()
    except Exception:
        return ""
    finally:
        if hproc is not None:
            try:
                win32api.CloseHandle(hproc)
            except Exception:
                pass


def get_foreground_window_info() -> tuple[int, str, str]:
    """Return (hwnd, process_name_lower, window_title) for the foreground window."""
    import win32gui
    import win32process

    hwnd = win32gui.GetForegroundWindow()
    if not hwnd:
        return 0, "", ""
    title = win32gui.GetWindowText(hwnd) or ""
    _, pid = win32process.GetWindowThreadProcessId(hwnd)
    proc_name = _query_process_image_name(pid) if pid else ""
    return hwnd, proc_name, title


def _open_clipboard_with_retry(attempts: int = 8, delay_sec: float = 0.025) -> None:
    import win32clipboard

    last_err: Exception | None = None
    for _ in range(attempts):
        try:
            win32clipboard.OpenClipboard()
            return
        except Exception as exc:
            last_err = exc
            time.sleep(delay_sec)
    raise RuntimeError(f"Failed to open clipboard after {attempts} attempts: {last_err}")


def _send_ctrl_v() -> None:
    """Send Ctrl+V keystroke via Win32 keybd_event. NEVER sends Enter."""
    import win32api
    import win32con

    VK_V = 0x56
    win32api.keybd_event(win32con.VK_CONTROL, 0, 0, 0)
    time.sleep(0.015)
    win32api.keybd_event(VK_V, 0, 0, 0)
    time.sleep(0.015)
    win32api.keybd_event(VK_V, 0, win32con.KEYEVENTF_KEYUP, 0)
    time.sleep(0.015)
    win32api.keybd_event(win32con.VK_CONTROL, 0, win32con.KEYEVENTF_KEYUP, 0)


def get_window_info(hwnd: int) -> tuple[str, str]:
    """Return (process basename lowercase, title) for an arbitrary window."""
    import win32gui
    import win32process

    try:
        title = win32gui.GetWindowText(hwnd) or ""
    except Exception:
        title = ""
    proc_name = ""
    try:
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        if pid:
            proc_name = _query_process_image_name(pid)
    except Exception:
        pass
    return proc_name, title


def _force_foreground(hwnd: int) -> bool:
    """Best-effort SetForegroundWindow that works around the Windows
    foreground lock (ALT tap + AttachThreadInput). Returns success."""
    import win32api
    import win32con
    import win32gui
    import win32process

    def _landed() -> bool:
        # SetForegroundWindow is asynchronous: the switch can land a few
        # hundred ms after the call. Poll briefly before declaring failure.
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            try:
                if win32gui.GetForegroundWindow() == hwnd:
                    return True
            except Exception:
                pass
            time.sleep(0.05)
        return False

    try:
        # An ALT key tap makes Windows treat the following call as user-driven.
        win32api.keybd_event(win32con.VK_MENU, 0, 0, 0)
        win32api.keybd_event(win32con.VK_MENU, 0, win32con.KEYEVENTF_KEYUP, 0)
        win32gui.SetForegroundWindow(hwnd)
        if _landed():
            return True
    except Exception:
        pass
    try:
        fg = win32gui.GetForegroundWindow()
        cur_tid = win32api.GetCurrentThreadId()
        fg_tid, _ = win32process.GetWindowThreadProcessId(fg)
        tgt_tid, _ = win32process.GetWindowThreadProcessId(hwnd)
        user32 = ctypes.windll.user32
        user32.AttachThreadInput(cur_tid, fg_tid, True)
        user32.AttachThreadInput(cur_tid, tgt_tid, True)
        try:
            win32gui.SetForegroundWindow(hwnd)
        finally:
            user32.AttachThreadInput(cur_tid, fg_tid, False)
            user32.AttachThreadInput(cur_tid, tgt_tid, False)
        return _landed()
    except Exception:
        return False


def _send_enter() -> None:
    """Send a single Enter keystroke via Win32 keybd_event.

    PHASE 2 ONLY: this is called exclusively from the auto-send path in
    MuseBridge.deliver(), after a successful paste and a foreground
    re-verification. It is never called in confirmation mode.
    """
    import win32api
    import win32con

    win32api.keybd_event(win32con.VK_RETURN, 0, 0, 0)
    time.sleep(0.015)
    win32api.keybd_event(win32con.VK_RETURN, 0, win32con.KEYEVENTF_KEYUP, 0)


def _fix_question_mark(text: str) -> str:
    """Convert a trailing 。 to ？ when the sentence clearly ends as a question.

    Haas recognizes punctuation but does not emit ？. Only conservative,
    reliably-interrogative endings are converted; anything else is untouched.
    """
    if text.endswith(("？", "?", "！", "!")):
        return text
    body = text[:-1] if text.endswith("。") else text
    if body.endswith("かどうか"):
        return text
    if body.endswith(QUESTION_ENDINGS):
        return body + "？"
    return text


def _wav_duration_sec(path: Path) -> float | None:
    """Return the playback duration (seconds) of a WAV file, or None on error."""
    try:
        with wave.open(str(path), "rb") as wf:
            rate = wf.getframerate()
            if rate <= 0:
                return None
            return wf.getnframes() / float(rate)
    except Exception:
        return None


def alert_beep() -> None:
    """Play a short warning beep."""
    try:
        winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
    except Exception:
        try:
            winsound.Beep(880, 180)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Event Logger (privacy-preserving: NO recognized text content)
# ---------------------------------------------------------------------------
class EventLogger:
    """Logs phrase finalization metadata only (timestamp, char count, paste result)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def log_finalized(self, char_count: int, result: str) -> None:
        ts = datetime.now().astimezone().isoformat(timespec="seconds")
        line = f"{ts}\tevent=FINALIZED\tchars={char_count}\tresult={result}\n"
        with self._lock:
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(line)


# ---------------------------------------------------------------------------
# Confirmation-Mode Bridge (Foreground verification + Paste only, NO Enter)
# ---------------------------------------------------------------------------
class MuseBridge:
    """Pastes finalized phrases into Muse; sends Enter only in auto-send mode."""

    def __init__(
        self,
        *,
        target_processes: tuple[str, ...],
        target_titles: tuple[str, ...],
        dry_run: bool,
        event_logger: EventLogger,
        auto_send: bool = False,
    ) -> None:
        self.target_processes = tuple(p.lower() for p in target_processes)
        self.target_titles = tuple(t.lower() for t in target_titles)
        self.dry_run = dry_run
        self.event_logger = event_logger
        self.auto_send = auto_send
        self.background_mode = False
        self.inbox_mode = False
        self._inbox_seq = 0
        self.pending_text: str | None = None
        self.pending_reason: str | None = None
        self.pending_since: float | None = None

    def set_pending(self, text: str, reason: str) -> None:
        self.pending_text = text
        self.pending_reason = reason
        self.pending_since = time.monotonic()

    def clear_pending(self) -> None:
        self.pending_text = None
        self.pending_reason = None
        self.pending_since = None

    def is_muse_foreground(self) -> tuple[bool, str, str]:
        """Check whether the foreground window matches BOTH process name and title."""
        hwnd, proc_name, title = get_foreground_window_info()
        if not hwnd:
            return False, proc_name, title
        proc_ok = proc_name in self.target_processes
        title_lower = title.lower()
        title_ok = any(sub in title_lower for sub in self.target_titles)
        return (proc_ok and title_ok), proc_name, title

    def find_muse_window(self) -> int:
        """Find a visible Muse window (any position, not just foreground)."""
        import win32gui

        matches: list[int] = []

        def _cb(hwnd: int, _extra: object) -> bool:
            try:
                if win32gui.IsWindowVisible(hwnd):
                    proc_name, title = get_window_info(hwnd)
                    if proc_name in self.target_processes and any(
                        sub in title.lower() for sub in self.target_titles
                    ):
                        matches.append(hwnd)
            except Exception:
                pass
            return True

        try:
            win32gui.EnumWindows(_cb, None)
        except Exception:
            pass
        return matches[0] if matches else 0

    def deliver(self, text: str) -> str:
        """Handle a finalized phrase. Returns result status string."""
        # Defense in depth for "never auto-send": a pasted newline could act
        # as a submit trigger depending on the input field, so flatten all
        # line breaks / tabs to spaces before anything reaches the clipboard.
        cleaned = " ".join(text.replace("\r", " ").replace("\n", " ").replace("\t", " ").split())
        if not cleaned:
            return "EMPTY"
        cleaned = _fix_question_mark(cleaned)

        if self.dry_run:
            print(f"WOULD PASTE: {cleaned}", flush=True)
            if self.auto_send:
                print("WOULD SEND: Enter（自動送信モード）", flush=True)
                print("[ゲート] (dry-run) 再生ゲートの開始・解除をシミュレーションしました", flush=True)
            self.event_logger.log_finalized(len(cleaned), "DRY_RUN")
            return "DRY_RUN"

        if self.inbox_mode:
            return self._deliver_inbox(cleaned)

        ok, proc_name, title = self.is_muse_foreground()
        if not ok:
            if self.background_mode:
                hwnd = self.find_muse_window()
                if hwnd:
                    return self._deliver_background(cleaned, hwnd)
            self.set_pending(cleaned, "SKIPPED_NOT_MUSE")
            print(
                f"[警告] 最前面が Muse ではありません "
                f"(process={proc_name or 'unknown'}, title={title!r}) — "
                f"貼り付けずテキストを保留しました（{len(cleaned)}文字）",
                flush=True,
            )
            alert_beep()
            self.event_logger.log_finalized(len(cleaned), "SKIPPED_NOT_MUSE")
            return "SKIPPED_NOT_MUSE"

        return self._paste_and_maybe_send(cleaned, background=False)

    def _deliver_inbox(self, cleaned: str) -> str:
        """Game mode: drop the phrase as a text file into the voice inbox.
        A watcher forwards it to Muse; no window or clipboard is touched."""
        try:
            INBOX_DIR.mkdir(parents=True, exist_ok=True)
            self._inbox_seq += 1
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:21]
            name = f"phrase-{stamp}-{self._inbox_seq:04d}.txt"
            (INBOX_DIR / name).write_text(cleaned, encoding="utf-8")
        except Exception as exc:
            self.set_pending(cleaned, "PASTE_ERROR")
            print(f"[エラー] 受信箱への投函に失敗しました: {exc}", flush=True)
            alert_beep()
            self.event_logger.log_finalized(len(cleaned), "INBOX_ERROR")
            return "INBOX_ERROR"
        print(f"[受信箱] 投函しました：{cleaned}", flush=True)
        self.event_logger.log_finalized(len(cleaned), "INBOX")
        return "INBOX"

    def _deliver_background(self, cleaned: str, hwnd: int) -> str:
        """Deliver while Muse is not foreground: switch focus to the Muse
        window, paste (and send in auto-send mode), then give focus back."""
        import win32gui

        prev_hwnd = 0
        try:
            prev_hwnd = win32gui.GetForegroundWindow() or 0
        except Exception:
            prev_hwnd = 0

        try:
            if not _force_foreground(hwnd):
                self.set_pending(cleaned, "BG_SWITCH_FAILED")
                print("[警告] Muse 窓への切替に失敗しました — テキストを保留します", flush=True)
                alert_beep()
                self.event_logger.log_finalized(len(cleaned), "BG_SWITCH_FAILED")
                return "BG_SWITCH_FAILED"
            time.sleep(0.15)
            ok, _, _ = self.is_muse_foreground()
            if not ok:
                self.set_pending(cleaned, "BG_SWITCH_FAILED")
                self.event_logger.log_finalized(len(cleaned), "BG_SWITCH_FAILED")
                return "BG_SWITCH_FAILED"
            return self._paste_and_maybe_send(cleaned, background=True)
        finally:
            # Give focus back whenever we may hold it (including the case
            # where the switch landed but a later check failed).
            if prev_hwnd and prev_hwnd != hwnd:
                try:
                    if win32gui.IsWindow(prev_hwnd) and (
                        win32gui.GetForegroundWindow() == hwnd
                    ):
                        _force_foreground(prev_hwnd)
                except Exception:
                    pass

    def _paste_and_maybe_send(self, cleaned: str, *, background: bool) -> str:
        suffix = "_BG" if background else ""
        try:
            self._paste_with_clipboard_restore(cleaned)
        except Exception as exc:
            self.set_pending(cleaned, "PASTE_ERROR")
            print(f"[エラー] 貼り付け処理に失敗しました: {exc}", flush=True)
            alert_beep()
            self.event_logger.log_finalized(len(cleaned), "PASTE_ERROR")
            return "PASTE_ERROR"

        self.clear_pending()
        if self.auto_send:
            # Auto-send: brief settle, foreground re-verification, then Enter.
            time.sleep(AUTO_SEND_PASTE_TO_ENTER_SEC)
            ok, proc_name, title = self.is_muse_foreground()
            if not ok:
                print(
                    f"[警告] 自動送信を中止しました（最前面が変化: process={proc_name or 'unknown'}, "
                    f"title={title!r}）— 貼ったまま保留します",
                    flush=True,
                )
                alert_beep()
                self.event_logger.log_finalized(len(cleaned), "PASTED_SEND_SKIPPED")
                return "PASTED_SEND_SKIPPED"
            _send_enter()
            print(f"[状態] 確定→貼付＋自動送信{'（BG）' if background else ''}：{cleaned}", flush=True)
            self.event_logger.log_finalized(len(cleaned), "PASTED_SENT" + suffix)
            return "PASTED_SENT" + suffix

        print("[状態] 確定→貼付済み", flush=True)
        print(
            f"貼付済み：{cleaned}（送信は Enter、やめるなら入力欄を空に）",
            flush=True,
        )
        self.event_logger.log_finalized(len(cleaned), "PASTED" + suffix)
        return "PASTED" + suffix

    def _paste_with_clipboard_restore(self, text: str) -> None:
        import win32clipboard
        import win32con

        saved_text: str | None = None
        had_unicode_text = False

        # 1. Backup current clipboard text and set new finalized text
        _open_clipboard_with_retry()
        try:
            # Image/file data coexisting with text (e.g. an image copied
            # together with a caption) would be destroyed by EmptyClipboard
            # and cannot be restored from a text-only backup: refuse, like
            # the non-text-only case below.
            _fmt = 0
            while True:
                _fmt = win32clipboard.EnumClipboardFormats(_fmt)
                if _fmt == 0:
                    break
                if _fmt in (
                    win32con.CF_BITMAP,
                    win32con.CF_DIB,
                    win32con.CF_DIBV5,
                    win32con.CF_ENHMETAFILE,
                    win32con.CF_HDROP,
                ):
                    raise RuntimeError(
                        "clipboard holds image/file data alongside text; "
                        "refusing to overwrite it"
                    )
            if win32clipboard.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT):
                had_unicode_text = True
                saved_text = win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT)
            elif win32clipboard.CountClipboardFormats() > 0:
                # Clipboard holds non-text data (image/files/...). Emptying it
                # would destroy data we cannot restore, so refuse to paste.
                raise RuntimeError(
                    "clipboard holds non-text data; refusing to overwrite it"
                )
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, text)
        finally:
            win32clipboard.CloseClipboard()

        # 2. Re-verify foreground right before sending Ctrl+V (defense in depth)
        try:
            ok, proc_name, title = self.is_muse_foreground()
            if not ok:
                raise RuntimeError(
                    f"Foreground changed before paste (process={proc_name}, title={title!r})"
                )
            _send_ctrl_v()
            time.sleep(CLIPBOARD_RESTORE_DELAY_SEC)
        finally:
            # 3. Restore previous clipboard text (attempt even if the paste
            # check failed) -- unless the clipboard changed after our paste,
            # which means the user copied something new in the meantime;
            # restoring then would destroy their fresh copy.
            try:
                _open_clipboard_with_retry()
                try:
                    changed = (
                        win32clipboard.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT)
                        and win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT) != text
                    )
                    if changed:
                        print(
                            "[情報] クリップボードが貼付後に変わっていたため、復元をスキップしました",
                            flush=True,
                        )
                    else:
                        win32clipboard.EmptyClipboard()
                        if had_unicode_text and saved_text is not None:
                            win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, saved_text)
                finally:
                    win32clipboard.CloseClipboard()
            except Exception as restore_exc:
                print(
                    f"[警告] クリップボードの復元に失敗しました: {restore_exc}",
                    file=sys.stderr,
                    flush=True,
                )


# ---------------------------------------------------------------------------
# Haas GGUF --live-stdin child process wrapper
# ---------------------------------------------------------------------------
class HaasLiveProcess:
    """Manages resident ``haas-gguf.exe --live-stdin`` child process."""

    def __init__(
        self,
        binary: Path,
        model: Path,
        *,
        backend: str = DEFAULT_BACKEND,
        method: str = DEFAULT_METHOD,
        pause_seconds: float = DEFAULT_PAUSE_SECONDS,
    ) -> None:
        self.binary = binary
        self.model = model
        self.backend = backend
        self.method = method
        self.pause_seconds = pause_seconds
        self.proc: subprocess.Popen[bytes] | None = None
        self._stderr_lines: deque[str] = deque(maxlen=50)
        self._stderr_thread: threading.Thread | None = None
        self._closed = False

    def start(self, ready_timeout: float = 60.0) -> None:
        if not self.binary.exists():
            raise FileNotFoundError(f"haas-gguf binary not found: {self.binary}")
        if not self.model.exists():
            raise FileNotFoundError(f"model file not found: {self.model}")

        cmd = [
            str(self.binary),
            "-m",
            str(self.model),
            "--live-stdin",
            "--backend",
            self.backend,
            "--method",
            self.method,
            "--pause",
            f"{self.pause_seconds:.2f}",
        ]
        self.proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self._stderr_thread = threading.Thread(
            target=self._drain_stderr, name="haas-stderr", daemon=True
        )
        self._stderr_thread.start()

        # Wait for READY line with timeout via helper thread
        ready_q: queue.Queue[str | Exception] = queue.Queue(maxsize=1)

        def _read_ready() -> None:
            try:
                assert self.proc is not None and self.proc.stdout is not None
                raw = self.proc.stdout.readline()
                ready_q.put(raw.decode("utf-8", errors="replace").strip())
            except Exception as exc:
                ready_q.put(exc)

        t = threading.Thread(target=_read_ready, daemon=True)
        t.start()
        try:
            res = ready_q.get(timeout=ready_timeout)
        except queue.Empty:
            self.terminate()
            raise TimeoutError(
                f"Timed out waiting {ready_timeout:.0f}s for haas-gguf READY. "
                f"stderr: {self.stderr_summary()}"
            )
        if isinstance(res, Exception):
            self.terminate()
            raise RuntimeError(f"Error reading haas-gguf READY: {res}")
        if res != "READY":
            self.terminate()
            raise RuntimeError(
                f"Expected READY from haas-gguf, got {res!r}. stderr: {self.stderr_summary()}"
            )

    def _drain_stderr(self) -> None:
        assert self.proc is not None and self.proc.stderr is not None
        for raw in self.proc.stderr:
            line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            if line:
                self._stderr_lines.append(line)

    def stderr_summary(self) -> str:
        return " | ".join(self._stderr_lines)

    def send_frame(self, samples: np.ndarray) -> tuple[str, str]:
        """Send one float32 mono frame and read the matching ``committed\\tdraft`` line."""
        if self.proc is None or self.proc.stdin is None or self.proc.stdout is None:
            raise RuntimeError("haas-gguf process is not running")
        pcm = np.ascontiguousarray(samples, dtype="<f4")
        if pcm.size == 0:
            return "", ""
        self.proc.stdin.write(struct.pack("<I", pcm.size))
        self.proc.stdin.write(pcm.tobytes())
        self.proc.stdin.flush()

        raw = self.proc.stdout.readline()
        if not raw:
            raise RuntimeError(
                f"haas-gguf exited unexpectedly (rc={self.proc.poll()}): {self.stderr_summary()}"
            )
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        committed, _, draft = line.partition("\t")
        return committed, draft

    def finish(self, timeout: float = 15.0) -> str:
        """Send 0-sample flush marker, read final committed line, and exit cleanly."""
        if self._closed or self.proc is None:
            return ""
        self._closed = True
        final_committed = ""
        try:
            if self.proc.poll() is None and self.proc.stdin is not None:
                try:
                    self.proc.stdin.write(struct.pack("<I", 0))
                    self.proc.stdin.flush()
                    self.proc.stdin.close()
                except OSError:
                    pass
            if self.proc.stdout is not None:
                raw = self.proc.stdout.readline()
                if raw:
                    final_committed = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            try:
                self.proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=3)
        finally:
            self._close_pipes()
        return final_committed

    def terminate(self) -> None:
        """Force-close child process immediately (e.g., on console close / error)."""
        if self._closed or self.proc is None:
            return
        self._closed = True
        try:
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=2)
        finally:
            self._close_pipes()

    def _close_pipes(self) -> None:
        if self.proc is None:
            return
        for pipe in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            if pipe is not None and not pipe.closed:
                try:
                    pipe.close()
                except OSError:
                    pass


# ---------------------------------------------------------------------------
# Microphone capture abstraction (sounddevice primary, PyAudio fallback)
# ---------------------------------------------------------------------------
class MicCapture:
    """Captures 16 kHz mono float32 microphone audio in ~100 ms frames."""

    def __init__(self, on_frame, device: int | str | None = None) -> None:
        self._on_frame = on_frame
        self._device = device
        self._backend: str | None = None
        self._sd = None
        self._sd_stream = None
        self._pa = None
        self._pa_instance = None
        self._pa_stream = None
        self._init_backend()

    def _init_backend(self) -> None:
        try:
            import sounddevice as sd

            self._sd = sd
            self._backend = "sounddevice"
            return
        except Exception as sd_err:
            try:
                import pyaudio

                self._pa = pyaudio
                self._backend = "pyaudio"
                return
            except Exception as pa_err:
                raise RuntimeError(
                    f"Neither sounddevice ({sd_err}) nor PyAudio ({pa_err}) is available."
                )

    @property
    def backend_name(self) -> str:
        return self._backend or "none"

    def open(self) -> None:
        if self._backend == "sounddevice":
            if self._sd_stream is not None:
                return

            def _cb(indata, frames, time_info, status) -> None:
                if indata is not None and len(indata) > 0:
                    self._on_frame(indata[:, 0].copy(), time.monotonic())

            self._sd_stream = self._sd.InputStream(
                samplerate=SAMPLE_RATE,
                channels=1,
                dtype="float32",
                blocksize=FRAME_SAMPLES,
                device=self._device,
                callback=_cb,
            )
            self._sd_stream.start()
        elif self._backend == "pyaudio":
            if self._pa_stream is not None:
                return
            self._pa_instance = self._pa.PyAudio()

            def _pa_cb(in_data, frame_count, time_info, status_flags):
                arr = np.frombuffer(in_data, dtype="<f4").copy()
                self._on_frame(arr, time.monotonic())
                return (None, self._pa.paContinue)

            self._pa_stream = self._pa_instance.open(
                format=self._pa.paFloat32,
                channels=1,
                rate=SAMPLE_RATE,
                input=True,
                frames_per_buffer=FRAME_SAMPLES,
                input_device_index=self._device if isinstance(self._device, int) else None,
                stream_callback=_pa_cb,
            )
            self._pa_stream.start_stream()

    def close(self) -> None:
        if self._sd_stream is not None:
            try:
                self._sd_stream.stop()
            except Exception:
                pass
            try:
                self._sd_stream.close()
            except Exception:
                pass
            self._sd_stream = None
        if self._pa_stream is not None:
            try:
                self._pa_stream.stop_stream()
            except Exception:
                pass
            try:
                self._pa_stream.close()
            except Exception:
                pass
            self._pa_stream = None
        if self._pa_instance is not None:
            try:
                self._pa_instance.terminate()
            except Exception:
                pass
            self._pa_instance = None


# ---------------------------------------------------------------------------
# WAV reader for --simulate mode
# ---------------------------------------------------------------------------
def load_wav_float32_16k(path: Path) -> np.ndarray:
    """Read a 16 kHz mono WAV file (16-bit PCM or 32-bit float) as float32 [-1, 1]."""
    with wave.open(str(path), "rb") as wf:
        ch = wf.getnchannels()
        sr = wf.getframerate()
        sw = wf.getsampwidth()
        nframes = wf.getnframes()
        raw = wf.readframes(nframes)

    if sr != SAMPLE_RATE:
        raise ValueError(f"{path}: expected {SAMPLE_RATE} Hz WAV, got {sr} Hz")
    if ch != 1:
        raise ValueError(f"{path}: expected mono (1 ch) WAV, got {ch} ch")

    if sw == 2:
        pcm = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    elif sw == 4:
        pcm = np.frombuffer(raw, dtype="<f4").copy()
    else:
        raise ValueError(f"{path}: unsupported sample width {sw * 8}-bit (expected 16-bit PCM or 32-bit float)")
    return np.ascontiguousarray(pcm, dtype="<f4")


# ---------------------------------------------------------------------------
# Main Resident Listener Controller
# ---------------------------------------------------------------------------
class HaasListener:
    def __init__(
        self,
        *,
        haas_bin: Path,
        model: Path,
        backend: str,
        method: str,
        pause_seconds: float,
        target_processes: tuple[str, ...],
        target_titles: tuple[str, ...],
        dry_run: bool,
        idle_timeout_sec: float,
        max_armed_sec: float,
        mic_device: int | str | None,
        enable_hotkey: bool,
        auto_send: bool = False,
        background_mode: bool = True,
        inbox_mode: bool = False,
        ptt_mode: bool = False,
    ) -> None:
        self.haas = HaasLiveProcess(
            haas_bin,
            model,
            backend=backend,
            method=method,
            pause_seconds=pause_seconds,
        )
        self.event_logger = EventLogger(LOG_PATH)
        self.bridge = MuseBridge(
            target_processes=target_processes,
            target_titles=target_titles,
            dry_run=dry_run,
            event_logger=self.event_logger,
            auto_send=auto_send,
        )
        self.bridge.background_mode = background_mode
        self.bridge.inbox_mode = inbox_mode
        self.idle_timeout_sec = idle_timeout_sec
        self.max_armed_sec = max_armed_sec
        self.mic_device = mic_device
        self.enable_hotkey = enable_hotkey

        self.ansi_enabled = enable_windows_ansi()
        self.stop_event = threading.Event()
        self._state_lock = threading.Lock()

        # Arming & auto-disarm timer state
        now = time.monotonic()
        self._armed = True
        self._armed_since = now
        self._last_speech_ts = now

        # Echo guard state (Phase 1: suppress mic input 1s before/after paste)
        self._echo_gate_active = False
        self._echo_gate_until = 0.0

        # Playback gate state (Phase 2: mic closed while Muse's reply plays)
        self._playback_gate_until_mono = 0.0
        self._playback_gate_gen = 0

        # Pending-retry throttle
        self._last_pending_retry_ts = 0.0

        # PTT state (Phase 3: frames forwarded only while Right Ctrl is held)
        self.ptt_mode = ptt_mode
        self._ptt_held = False
        self._ptt_press_ts = 0.0
        self._ptt_frames_in_hold = 0
        self._ptt_flush_requested = False

        # Serializes bridge.deliver() between the audio thread and pending retry
        self._deliver_lock = threading.Lock()

        # Game-mode flag file heartbeat (watcher tightens its polling while
        # this file's content timestamp is fresh)
        self._gamemode_flag_last = 0.0

        # Audio frame queue: (float32_ndarray, monotonic_timestamp)
        self._audio_q: queue.Queue[tuple[np.ndarray, float]] = queue.Queue(maxsize=200)
        self._mic: MicCapture | None = None

        # Transcript tracking
        self._committed_so_far = ""
        self._last_draft = ""
        self._state_label = ""
        self.finalized_phrases: deque[str] = deque(maxlen=1000)

        # Hotkey & watchdog
        self._hotkey_registered = False
        self._watchdog_thread: threading.Thread | None = None

    # ---- Status display helpers ----
    def _set_status(self, label: str) -> None:
        if label != self._state_label:
            self._state_label = label
            print(f"[状態] {label}", flush=True)

    def _print_draft(self, draft: str) -> None:
        if draft == self._last_draft:
            return
        self._last_draft = draft
        if not draft:
            return
        self._set_status("聞き取り中")
        if self.ansi_enabled:
            print(f"{ANSI_DIM}[下書き] {draft}{ANSI_RESET}", flush=True)
        else:
            print(f"[下書き] {draft}", flush=True)

    # ---- Hotkey & Watchdog ----
    def register_hotkey(self) -> None:
        if not self.enable_hotkey:
            return
        import keyboard

        keyboard.add_hotkey(HOTKEY_COMBO, self.toggle_armed)
        keyboard.add_hotkey(HOTKEY_AUTO_COMBO, self.toggle_auto_send)
        keyboard.add_hotkey(HOTKEY_BG_COMBO, self.toggle_background)
        keyboard.add_hotkey(HOTKEY_INBOX_COMBO, self.toggle_inbox)
        keyboard.add_hotkey(HOTKEY_PTT_MODE_COMBO, self.toggle_ptt_mode)
        keyboard.on_press_key(PTT_KEY_NAME, self._on_ptt_press, suppress=False)
        keyboard.on_release_key(PTT_KEY_NAME, self._on_ptt_release, suppress=False)
        self._hotkey_registered = True
        print(f"[初期化] ホットキー登録完了: {HOTKEY_COMBO.upper()}（武装／解除トグル）", flush=True)
        print(f"[初期化] ホットキー登録完了: {HOTKEY_AUTO_COMBO.upper()}（自動送信トグル）", flush=True)
        print(f"[初期化] ホットキー登録完了: {HOTKEY_BG_COMBO.upper()}（後景配信トグル）", flush=True)
        print(f"[初期化] ホットキー登録完了: {HOTKEY_INBOX_COMBO.upper()}（ゲームモード／受信箱トグル）", flush=True)
        print(f"[初期化] ホットキー登録完了: {HOTKEY_PTT_MODE_COMBO.upper()}（PTTモードトグル）", flush=True)
        print(f"[初期化] PTTキー登録完了: {PTT_KEY_NAME.upper()}（押している間だけ聞き取り）", flush=True)
        self._print_mode()

    def _print_mode(self) -> None:
        if self.bridge.inbox_mode:
            print("[モード] ゲームモード（受信箱へ投函）", flush=True)
            return
        send = "AUTO送信" if self.bridge.auto_send else "確認モード"
        reach = "後景配信OK" if self.bridge.background_mode else "最前面のみ"
        mic = "PTT（右Ctrlを押している間だけON）" if self.ptt_mode else "常時ON"
        print(f"[モード] {send} ／ {reach} ／ マイク{mic}", flush=True)

    def toggle_auto_send(self) -> None:
        self.bridge.auto_send = not self.bridge.auto_send
        self._print_mode()

    def toggle_background(self) -> None:
        self.bridge.background_mode = not self.bridge.background_mode
        if self.bridge.background_mode:
            print("[後景] 後景配信 ON（既定）：Muse が最前面でなくても一瞬切り替えて届けます", flush=True)
        else:
            print("[後景] 後景配信 OFF：最前面の時だけ届ける厳密モードです（既定に戻すにはもう一度 Ctrl+Alt+B）", flush=True)
        self._print_mode()

    def toggle_inbox(self) -> None:
        self.bridge.inbox_mode = not self.bridge.inbox_mode
        self._set_gamemode_flag(self.bridge.inbox_mode)
        self._print_mode()

    def toggle_ptt_mode(self) -> None:
        with self._state_lock:
            self.ptt_mode = not self.ptt_mode
            self._ptt_held = False
            self._ptt_frames_in_hold = 0
            self._ptt_flush_requested = False
            enabled = self.ptt_mode
        if enabled:
            print("[PTT] PTTモード ON：右Ctrlを押している間だけ聞き取ります（自動解除タイマーはPTT中は止まります）", flush=True)
            self._set_status("PTT待機中（右Ctrl長押しで聞き取り）")
        else:
            # The auto-disarm timers were paused while in PTT mode; restart
            # them from now so returning to always-on does not disarm at once.
            with self._state_lock:
                now = time.monotonic()
                self._armed_since = now
                self._last_speech_ts = now
            print("[PTT] PTTモード OFF：常時ONに戻りました", flush=True)
            self._set_status("待機中（武装・マイク開）")
        self._print_mode()

    def _on_ptt_press(self, event: object = None) -> None:
        with self._state_lock:
            if not self.ptt_mode or not self._armed or self._ptt_held:
                return
            self._ptt_held = True
            self._ptt_press_ts = time.monotonic()
            self._ptt_frames_in_hold = 0
            self._ptt_flush_requested = False
        print("[PTT] 聞き取り開始（右Ctrl押下中）", flush=True)
        self._set_status("PTT聞き取り中")

    def _on_ptt_release(self, event: object = None) -> None:
        flush = False
        with self._state_lock:
            if not self._ptt_held:
                return
            self._ptt_held = False
            if self.ptt_mode and self._ptt_frames_in_hold > 0:
                self._ptt_flush_requested = True
                flush = True
        if flush:
            print("[PTT] キーを離しました — 無音を流してフレーズを確定します", flush=True)
            self._set_status("PTT確定中")

    def _maybe_flush_ptt(self) -> None:
        """After a PTT release, feed silence frames so Haas finalizes the
        phrase at once. Called from the live loop when the audio queue is
        empty, so the silence lands after every held frame was sent."""
        with self._state_lock:
            if not self._ptt_flush_requested:
                return
            self._ptt_flush_requested = False
            if not self._armed:
                return
        silence_frames = int(
            max(1.5, self.haas.pause_seconds + PTT_FLUSH_EXTRA_SEC)
            * SAMPLE_RATE
            // FRAME_SAMPLES
        )
        zero_frame = np.zeros(FRAME_SAMPLES, dtype="<f4")
        for _ in range(silence_frames):
            if self.stop_event.is_set():
                break
            committed, draft = self.haas.send_frame(zero_frame)
            self._handle_haas_output(committed, draft, live_echo_gate=True)
        if self._is_armed():
            self._set_status(
                "PTT待機中（右Ctrl長押しで聞き取り）"
                if self.ptt_mode
                else "待機中（武装・マイク開）"
            )

    def _set_gamemode_flag(self, on: bool) -> None:
        try:
            if on:
                INBOX_DIR.mkdir(parents=True, exist_ok=True)
                (INBOX_DIR / "gamemode.on").write_text(
                    str(int(time.time())), encoding="utf-8"
                )
                self._gamemode_flag_last = time.monotonic()
            else:
                (INBOX_DIR / "gamemode.on").unlink(missing_ok=True)
        except Exception:
            pass

    def _refresh_gamemode_flag(self) -> None:
        if not self.bridge.inbox_mode:
            return
        if time.monotonic() - self._gamemode_flag_last < 15.0:
            return
        self._set_gamemode_flag(True)

    def unregister_hotkey(self) -> None:
        if self._hotkey_registered:
            try:
                import keyboard

                keyboard.unhook_all_hotkeys()
                # on_press_key / on_release_key hooks (PTT) are not hotkeys;
                # remove every remaining hook as well.
                try:
                    keyboard.unhook_all()
                except Exception:
                    pass
            except Exception:
                pass
            self._hotkey_registered = False

    def start_watchdog(self) -> None:
        self._watchdog_thread = threading.Thread(
            target=self._watchdog_loop, name="auto-disarm-watchdog", daemon=True
        )
        self._watchdog_thread.start()
        print(
            f"[初期化] 自動解除タイマー開始: 無発話 {int(self.idle_timeout_sec)}秒 / "
            f"連続武装 {int(self.max_armed_sec)}秒",
            flush=True,
        )

    def _watchdog_loop(self) -> None:
        while not self.stop_event.wait(1.0):
            reason: str | None = None
            now = time.monotonic()
            with self._state_lock:
                # In PTT mode no frames leave the listener while the key is
                # up, so the open-microphone risk behind auto-disarm is
                # absent; the timers only guard the always-on mode.
                if self._armed and not self.ptt_mode:
                    if now - self._last_speech_ts >= self.idle_timeout_sec:
                        reason = f"無発話が {int(self.idle_timeout_sec // 60)}分 続いたため自動解除しました"
                    elif now - self._armed_since >= self.max_armed_sec:
                        reason = f"連続武装が {int(self.max_armed_sec // 60)}分 に達したため自動解除しました"
            if reason:
                self.set_armed(False, reason=reason)
            # PTT stuck-key guard: if a key-release event was missed (focus
            # moved to an elevated window, a mouse-software hold toggle,
            # ...), the hold would keep the microphone open indefinitely
            # because the auto-disarm timers do not run in PTT mode.
            ptt_stuck = False
            with self._state_lock:
                if (
                    self.ptt_mode
                    and self._ptt_held
                    and self._ptt_press_ts
                    and now - self._ptt_press_ts > PTT_MAX_HOLD_SEC
                ):
                    ptt_stuck = True
            if ptt_stuck:
                print(
                    f"[PTT] 押下が {int(PTT_MAX_HOLD_SEC)}秒を超えたため強制解除します"
                    "（キー離しの取りこぼし対策）",
                    flush=True,
                )
                self._on_ptt_release()
            self._maybe_retry_pending()
            self._refresh_gamemode_flag()

    def _maybe_retry_pending(self) -> None:
        """Re-deliver text held back by the foreground guard once delivery
        looks possible: Muse in the foreground, or background mode with a
        Muse window present. Paste errors are not retried automatically."""
        bridge = self.bridge
        if bridge.dry_run or not self._is_armed():
            return
        if not bridge.pending_text:
            return
        if bridge.pending_reason not in ("SKIPPED_NOT_MUSE", "BG_SWITCH_FAILED"):
            return
        now = time.monotonic()
        if (
            bridge.pending_since is not None
            and now - bridge.pending_since > PENDING_TTL_SEC
        ):
            print(
                f"[リトライ] 保留テキストが {int(PENDING_TTL_SEC)}秒を超えたため"
                f"破棄しました（{len(bridge.pending_text)}文字）",
                flush=True,
            )
            bridge.clear_pending()
            return
        if now - self._last_pending_retry_ts < PENDING_RETRY_MIN_INTERVAL_SEC:
            return
        ok, _, _ = bridge.is_muse_foreground()
        if not ok and not (bridge.background_mode and bridge.find_muse_window()):
            return
        self._last_pending_retry_ts = now
        with self._deliver_lock:
            text = bridge.pending_text
            if not text:
                return
            bridge.clear_pending()
            print(f"[リトライ] 保留テキストを届け直します（{len(text)}文字）", flush=True)
            result = bridge.deliver(text)
        if result in ("PASTED_SENT", "PASTED_SENT_BG", "INBOX"):
            self._start_playback_gate(time.time())

    def toggle_armed(self) -> None:
        with self._state_lock:
            target = not self._armed
        self.set_armed(target, reason="ホットキー操作")

    def set_armed(self, armed: bool, *, reason: str = "") -> None:
        with self._state_lock:
            if self._armed == armed:
                return
            self._armed = armed
            now = time.monotonic()
            if armed:
                self._armed_since = now
                self._last_speech_ts = now

        if armed:
            if self._mic is not None:
                try:
                    self._mic.open()
                except Exception as exc:
                    print(f"[エラー] マイクの再オープンに失敗しました: {exc}", flush=True)
                    with self._state_lock:
                        self._armed = False
                    return
            print(f"[武装] マイクを開きました（{reason}）", flush=True)
            self._set_status("待機中（武装・マイク開）")
        else:
            if self._mic is not None:
                self._mic.close()
            self._drain_audio_queue()
            print(
                f"[解除] {reason} — マイクを閉じました（{HOTKEY_COMBO.upper()} で再開）",
                flush=True,
            )
            self._set_status("解除中（マイク閉）")

    def _is_armed(self) -> bool:
        with self._state_lock:
            return self._armed

    def _touch_speech(self) -> None:
        with self._state_lock:
            self._last_speech_ts = time.monotonic()

    # ---- Audio queue & echo gate ----
    def _on_mic_frame(self, samples: np.ndarray, ts: float) -> None:
        with self._state_lock:
            if not self._armed:
                return
            if self._echo_gate_active or ts < self._echo_gate_until:
                return
            if ts < self._playback_gate_until_mono:
                return
            if self.ptt_mode and not self._ptt_held:
                return
            if self.ptt_mode:
                self._ptt_frames_in_hold += 1
        try:
            self._audio_q.put_nowait((samples, ts))
        except queue.Full:
            # Drop oldest frame to keep latency bounded
            try:
                self._audio_q.get_nowait()
                self._audio_q.put_nowait((samples, ts))
            except Exception:
                pass

    def _drain_audio_queue(self, older_than_cutoff: float | None = None) -> int:
        dropped = 0
        kept: list[tuple[np.ndarray, float]] = []
        while True:
            try:
                item = self._audio_q.get_nowait()
            except queue.Empty:
                break
            if older_than_cutoff is not None and item[1] < older_than_cutoff:
                kept.append(item)
            else:
                dropped += 1
        for item in kept:
            try:
                self._audio_q.put_nowait(item)
            except queue.Full:
                break
        return dropped

    # ---- Haas output processing ----
    def _handle_haas_output(self, committed: str, draft: str, *, live_echo_gate: bool) -> None:
        if draft:
            self._touch_speech()
            self._print_draft(draft)

        if committed and committed != self._committed_so_far:
            if committed.startswith(self._committed_so_far):
                new_phrase = committed[len(self._committed_so_far) :].strip()
            else:
                new_phrase = committed.strip()
            self._committed_so_far = committed
            self._last_draft = ""

            if new_phrase:
                self._touch_speech()
                self.finalized_phrases.append(new_phrase)
                self._deliver_with_echo_gate(new_phrase, live_echo_gate=live_echo_gate)
                if self._is_armed():
                    self._set_status("待機中（武装・マイク開）")

    def _deliver_with_echo_gate(self, phrase: str, *, live_echo_gate: bool) -> None:
        if not live_echo_gate:
            with self._deliver_lock:
                self.bridge.deliver(phrase)
            return

        now = time.monotonic()
        # Activate echo gate and discard any queued mic frames from the pre-paste window (1s)
        with self._state_lock:
            self._echo_gate_active = True
        self._drain_audio_queue(older_than_cutoff=now - ECHO_GATE_PRE_SEC)
        result = ""
        try:
            with self._deliver_lock:
                result = self.bridge.deliver(phrase)
        finally:
            post_until = time.monotonic() + ECHO_GATE_POST_SEC
            with self._state_lock:
                self._echo_gate_until = post_until
                self._echo_gate_active = False
        if result in ("PASTED_SENT", "PASTED_SENT_BG"):
            self._start_playback_gate(time.time())

    # ---- Playback gate (Phase 2) ----
    def _start_playback_gate(self, sent_wall_ts: float) -> None:
        print("[ゲート] 再生ゲートの監視を開始しました", flush=True)
        with self._state_lock:
            self._playback_gate_gen += 1
            gen = self._playback_gate_gen
        t = threading.Thread(
            target=self._playback_gate_loop,
            args=(sent_wall_ts, gen),
            name="playback-gate",
            daemon=True,
        )
        t.start()

    def _playback_gate_loop(self, sent_wall_ts: float, gen: int) -> None:
        no_play_deadline = sent_wall_ts + PLAYBACK_GATE_NO_PLAY_TIMEOUT_SEC
        hard_cap = sent_wall_ts + PLAYBACK_GATE_HARD_CAP_SEC
        gate_until_wall = 0.0
        announced = False
        while not self.stop_event.is_set():
            now = time.time()
            try:
                mtime = LAST_SAY_WAV.stat().st_mtime
            except OSError:
                mtime = 0.0
            if mtime > sent_wall_ts:
                dur = _wav_duration_sec(LAST_SAY_WAV)
                if dur is not None:
                    new_until = mtime + dur + PLAYBACK_GATE_BUFFER_SEC
                    if new_until > gate_until_wall:
                        gate_until_wall = new_until
                        with self._state_lock:
                            if gen == self._playback_gate_gen:
                                self._playback_gate_until_mono = (
                                    time.monotonic() + (gate_until_wall - now)
                                )
                        if not announced:
                            print("[ゲート] 再生中のためマイクを閉じています", flush=True)
                            announced = True
            if gate_until_wall and now >= gate_until_wall:
                break
            if not gate_until_wall and now >= no_play_deadline:
                print("[ゲート] 再生が始まらなかったためゲートを解除しました", flush=True)
                with self._state_lock:
                    if gen == self._playback_gate_gen:
                        self._playback_gate_until_mono = 0.0
                return
            if now >= hard_cap:
                break
            time.sleep(PLAYBACK_GATE_POLL_SEC)
        with self._state_lock:
            if gen == self._playback_gate_gen:
                self._playback_gate_until_mono = 0.0
        print("[ゲート] 解除しました（マイク再開）", flush=True)

    # ---- Run modes ----
    def run_simulate(self, wav_paths: list[Path]) -> int:
        """Simulate microphone input from one or more 16 kHz mono WAV files."""
        print(
            f"[起動] haas-gguf.exe 起動中 (backend={self.haas.backend}, method={self.haas.method})...",
            flush=True,
        )
        self.haas.start()
        print("[起動] haas-gguf READY", flush=True)

        self.register_hotkey()
        self.start_watchdog()
        self._set_status("待機中（シミュレーション）")

        silence_frames = int(max(1.5, self.haas.pause_seconds + 0.5) * SAMPLE_RATE // FRAME_SAMPLES)
        zero_frame = np.zeros(FRAME_SAMPLES, dtype="<f4")

        try:
            for idx, wav_path in enumerate(wav_paths, start=1):
                audio = load_wav_float32_16k(wav_path)
                dur_s = audio.size / SAMPLE_RATE
                print(
                    f"\n--- [SIMULATE {idx}/{len(wav_paths)}] {wav_path.name} ({dur_s:.2f}s) ---",
                    flush=True,
                )
                for start in range(0, audio.size, FRAME_SAMPLES):
                    if self.stop_event.is_set():
                        break
                    chunk = audio[start : start + FRAME_SAMPLES]
                    committed, draft = self.haas.send_frame(chunk)
                    self._handle_haas_output(committed, draft, live_echo_gate=False)

                # Feed trailing silence so PhraseSegmenter commits the phrase naturally
                for _ in range(silence_frames):
                    if self.stop_event.is_set():
                        break
                    committed, draft = self.haas.send_frame(zero_frame)
                    self._handle_haas_output(committed, draft, live_echo_gate=False)

            final_committed = self.haas.finish()
            if final_committed:
                self._handle_haas_output(final_committed, "", live_echo_gate=False)
            print(
                f"\n[終了] シミュレーション完了: 確定フレーズ数={len(self.finalized_phrases)}, "
                f"haas exit={self.haas.proc.returncode if self.haas.proc else 'N/A'}",
                flush=True,
            )
            return 0
        finally:
            self.cleanup()

    def run_live(self) -> int:
        """Run resident live microphone loop."""
        print(
            f"[起動] haas-gguf.exe 起動中 (backend={self.haas.backend}, method={self.haas.method})...",
            flush=True,
        )
        self.haas.start()
        print("[起動] haas-gguf READY", flush=True)

        self._mic = MicCapture(self._on_mic_frame, device=self.mic_device)
        print(f"[初期化] マイク取得バックエンド: {self._mic.backend_name} (16kHz mono float32)", flush=True)

        self.register_hotkey()
        self.start_watchdog()

        print(
            f"[設定] 最前面検証: process in {self.bridge.target_processes} "
            f"AND title contains any of {self.bridge.target_titles}",
            flush=True,
        )
        if self.bridge.auto_send:
            print(
                "[安全] 自動送信モード（--auto-send 指定）：貼付後に Enter まで自動で送ります。"
                "コンソール窓を閉じるか Ctrl+C で終了します。",
                flush=True,
            )
        else:
            print(
                "[安全] 確認モードのみ（Enter 自動送信なし）。"
                "コンソール窓を閉じるか Ctrl+C で終了します。",
                flush=True,
            )

        self._mic.open()
        self._set_status(
            "PTT待機中（右Ctrl長押しで聞き取り）"
            if self.ptt_mode
            else "待機中（武装・マイク開）"
        )

        try:
            while not self.stop_event.is_set():
                try:
                    samples, ts = self._audio_q.get(timeout=0.1)
                except queue.Empty:
                    self._maybe_flush_ptt()
                    continue

                with self._state_lock:
                    if not self._armed:
                        continue
                    if self._echo_gate_active or ts < self._echo_gate_until:
                        continue

                rms = float(np.sqrt(np.mean(samples * samples))) if samples.size else 0.0
                if rms >= SPEECH_RMS_THRESHOLD:
                    self._touch_speech()

                committed, draft = self.haas.send_frame(samples)
                self._handle_haas_output(committed, draft, live_echo_gate=True)

            self.haas.finish()
            return 0
        except KeyboardInterrupt:
            print("\n[終了] Ctrl+C を受信しました。終了します...", flush=True)
            self.haas.finish()
            return 0
        finally:
            self.cleanup()

    def cleanup(self) -> None:
        self.stop_event.set()
        if self.bridge.inbox_mode:
            self._set_gamemode_flag(False)
        self.unregister_hotkey()
        if self._mic is not None:
            self._mic.close()
        self.haas.terminate()


# ---------------------------------------------------------------------------
# Console close / signal handler registration
# ---------------------------------------------------------------------------
def _install_close_handlers(listener: HaasListener) -> None:
    def _sig_handler(signum, frame) -> None:
        listener.stop_event.set()

    signal.signal(signal.SIGINT, _sig_handler)
    signal.signal(signal.SIGTERM, _sig_handler)
    atexit.register(listener.cleanup)

    if os.name == "nt":
        try:
            import win32api

            def _ctrl_handler(ctrl_type: int) -> bool:
                # CTRL_CLOSE_EVENT = 2, CTRL_LOGOFF_EVENT = 5, CTRL_SHUTDOWN_EVENT = 6
                if ctrl_type in (2, 5, 6):
                    listener.cleanup()
                    return False
                if ctrl_type in (0, 1):  # CTRL_C_EVENT, CTRL_BREAK_EVENT
                    listener.stop_event.set()
                    return True
                return False

            win32api.SetConsoleCtrlHandler(_ctrl_handler, True)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Haas Phase 1 resident listener & Muse confirmation-mode bridge (no auto-Enter)."
    )
    p.add_argument("--bin", type=Path, default=DEFAULT_HAAS_BIN, help="Path to haas-gguf.exe")
    p.add_argument("--model", type=Path, default=DEFAULT_MODEL, help="Path to GGUF model")
    p.add_argument("--backend", default=DEFAULT_BACKEND, help="Haas backend (default: cuda)")
    p.add_argument(
        "--method",
        default=DEFAULT_METHOD,
        choices=("draft", "stream"),
        help="Haas --live-stdin method (default: draft for phrase commit + live draft)",
    )
    p.add_argument(
        "--pause",
        type=float,
        default=DEFAULT_PAUSE_SECONDS,
        help="Silence duration in seconds to finalize a phrase (default: 1.0)",
    )
    p.add_argument(
        "--simulate",
        nargs="+",
        action="extend",
        type=Path,
        default=None,
        help="Simulate microphone input using one or more 16 kHz mono WAV files",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Skip foreground verification and print 'WOULD PASTE: <text>' instead of pasting",
    )
    p.add_argument(
        "--auto-send",
        action="store_true",
        help="Start in Phase 2 auto-send mode (paste + Enter). Default: confirmation mode. "
        "Can also be toggled at runtime with Ctrl+Alt+A.",
    )
    p.add_argument(
        "--background",
        dest="background",
        action="store_true",
        default=True,
        help="Background delivery (default: ON): deliver even when Muse is not "
        "the foreground window, via a brief focus switch. Can also be toggled at "
        "runtime with Ctrl+Alt+B.",
    )
    p.add_argument(
        "--no-background",
        dest="background",
        action="store_false",
        help="Start in strict foreground-only mode (background delivery OFF). "
        "Can also be toggled at runtime with Ctrl+Alt+B.",
    )
    p.add_argument(
        "--inbox",
        action="store_true",
        help="Start in game mode (inbox delivery): phrases are written to the voice "
        "inbox folder instead of pasting. Can also be toggled with Ctrl+Alt+G.",
    )
    p.add_argument(
        "--ptt",
        action="store_true",
        help="Start in push-to-talk mode: microphone frames reach Haas only while "
        "the Right Ctrl key is held, and releasing it finalizes the phrase. "
        "Can also be toggled at runtime with Ctrl+Alt+P.",
    )
    p.add_argument(
        "--target-proc",
        action="append",
        default=None,
        help="Allowed foreground process name(s) for Muse (repeatable, e.g. muse-connector.exe)",
    )
    p.add_argument(
        "--target-title",
        action="append",
        default=None,
        help="Required foreground window title substring(s) for Muse (repeatable, case-insensitive)",
    )
    p.add_argument(
        "--idle-timeout",
        type=float,
        default=DEFAULT_IDLE_TIMEOUT_SEC,
        help="Auto-disarm after N seconds of no speech (default: 300)",
    )
    p.add_argument(
        "--max-armed",
        type=float,
        default=DEFAULT_MAX_ARMED_SEC,
        help="Auto-disarm after N seconds continuous armed (default: 1800)",
    )
    p.add_argument(
        "--device",
        default=None,
        help="Optional microphone input device index or name",
    )
    p.add_argument(
        "--no-hotkey",
        action="store_true",
        help="Disable global hotkey registration (default: enabled)",
    )
    return p


def main() -> int:
    # Ensure UTF-8 stdout/stderr on Windows consoles
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    args = build_arg_parser().parse_args()

    target_procs = tuple(args.target_proc) if args.target_proc else DEFAULT_TARGET_PROCESSES
    target_titles = tuple(args.target_title) if args.target_title else DEFAULT_TARGET_TITLES

    mic_device: int | str | None = args.device
    if isinstance(mic_device, str) and mic_device.isdigit():
        mic_device = int(mic_device)

    listener = HaasListener(
        haas_bin=args.bin,
        model=args.model,
        backend=args.backend,
        method=args.method,
        pause_seconds=args.pause,
        target_processes=target_procs,
        target_titles=target_titles,
        dry_run=args.dry_run,
        idle_timeout_sec=args.idle_timeout,
        max_armed_sec=args.max_armed,
        mic_device=mic_device,
        enable_hotkey=not args.no_hotkey,
        auto_send=args.auto_send,
        background_mode=args.background,
        inbox_mode=args.inbox,
        ptt_mode=args.ptt,
    )
    _install_close_handlers(listener)
    if args.inbox:
        listener._set_gamemode_flag(True)

    if args.simulate:
        return listener.run_simulate(args.simulate)
    return listener.run_live()


if __name__ == "__main__":
    raise SystemExit(main())
