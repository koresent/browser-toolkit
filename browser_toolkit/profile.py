import configparser
import json
import os
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Optional
from urllib.parse import quote


def _decompress_mozlz4(data: bytes) -> bytes:
    """Decompresses a Firefox mozLz40 block payload using stdlib only."""
    if len(data) < 12 or data[:8] != b"mozLz40\x00":
        raise ValueError("Invalid mozLz4 header")
    expected_len = struct.unpack("<I", data[8:12])[0]
    src = memoryview(data[12:])
    out = bytearray()
    i = 0
    n = len(src)
    while i < n:
        token = src[i]
        i += 1
        lit_len = token >> 4
        if lit_len == 15:
            while i < n:
                b = src[i]
                i += 1
                lit_len += b
                if b != 255:
                    break
        if i + lit_len > n:
            raise ValueError("Truncated mozLz4 literal")
        out.extend(src[i : i + lit_len])
        i += lit_len
        if i >= n:
            break
        if i + 2 > n:
            raise ValueError("Truncated mozLz4 offset")
        offset = src[i] | (src[i + 1] << 8)
        i += 2
        if offset == 0 or offset > len(out):
            raise ValueError("Invalid mozLz4 match offset")
        match_len = (token & 0x0F) + 4
        if match_len == 19:
            while i < n:
                b = src[i]
                i += 1
                match_len += b
                if b != 255:
                    break
        start = len(out) - offset
        if match_len <= offset:
            out.extend(out[start : start + match_len])
        else:
            for j in range(match_len):
                out.append(out[start + j])
    if len(out) != expected_len:
        raise ValueError(f"mozLz4 size mismatch: {len(out)} != {expected_len}")
    return bytes(out)


def _format_origin_attributes(attrs: object) -> Optional[str]:
    """Formats Firefox sessionstore originAttributes into a moz_cookies suffix.
    Returns None for private browsing cookies so they are never persisted."""
    if not attrs:
        return ""
    if isinstance(attrs, str):
        return None if "privateBrowsingId=" in attrs else attrs
    if not isinstance(attrs, dict):
        return ""
    if attrs.get("privateBrowsingId", 0):
        return None
    parts = []
    for key in sorted(attrs):
        val = attrs[key]
        if val in ("", 0, False, None):
            continue
        if isinstance(val, bool):
            parts.append(f"{key}=1")
        elif key == "partitionKey":
            parts.append(f"{key}={quote(str(val), safe='(),:.')}")
        else:
            parts.append(f"{key}={quote(str(val), safe='')}")
    return f"^{'&'.join(parts)}" if parts else ""


def _import_session_cookies(profile_dir: Path) -> int:
    """Copies live session cookies from sessionstore into the cloned cookies.sqlite
    before sessionstore files are stripped, so session-only auth (e.g. Argo CD) works."""
    cookies_db = profile_dir / "cookies.sqlite"
    if not cookies_db.exists():
        return 0

    candidates = [
        profile_dir / "sessionstore-backups" / "recovery.jsonlz4",
        profile_dir / "sessionstore.jsonlz4",
        profile_dir / "sessionstore-backups" / "recovery.baklz4",
    ]
    existing = [p for p in candidates if p.is_file()]
    if not existing:
        return 0

    existing.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    cookies = None
    for sess_file in existing:
        try:
            payload = json.loads(_decompress_mozlz4(sess_file.read_bytes()))
            if isinstance(payload, dict) and isinstance(payload.get("cookies"), list):
                cookies = payload["cookies"]
                break
        except (OSError, ValueError, json.JSONDecodeError):
            continue

    if not cookies:
        return 0

    now_ms = int(time.time() * 1000)
    now_us = int(time.time() * 1_000_000)
    # Give cloned session cookies a short expiry because moz_cookies drops session-only rows on close.
    expiry_ms = now_ms + 86_400_000

    conn: Optional[sqlite3.Connection] = None
    inserted = 0
    try:
        conn = sqlite3.connect(str(cookies_db))
        cur = conn.cursor()
        available_cols = {row[1] for row in cur.execute("PRAGMA table_info(moz_cookies)")}
        if not {"name", "value", "host", "path", "expiry"}.issubset(available_cols):
            return 0

        for cookie in cookies:
            if not isinstance(cookie, dict):
                continue
            host = cookie.get("host")
            name = cookie.get("name")
            if not host or not name:
                continue
            origin_attrs = _format_origin_attributes(cookie.get("originAttributes"))
            if origin_attrs is None:
                continue

            row_data = {
                "originAttributes": origin_attrs,
                "name": str(name),
                "value": str(cookie.get("value", "")),
                "host": str(host),
                "path": str(cookie.get("path", "/")),
                "expiry": expiry_ms,
                "lastAccessed": now_us,
                "creationTime": now_us,
                "isSecure": 1 if cookie.get("secure") else 0,
                "isHttpOnly": 1 if cookie.get("httponly") else 0,
                "inBrowserElement": 0,
                "sameSite": int(cookie.get("sameSite", 0) or 0),
                "schemeMap": int(cookie.get("schemeMap", 0) or 0),
                "isPartitionedAttributeSet": 1 if "partitionKey=" in origin_attrs else 0,
                "updateTime": now_us,
            }
            cols = [c for c in row_data if c in available_cols]
            placeholders = ", ".join("?" for _ in cols)
            col_sql = ", ".join(cols)
            cur.execute(
                f"INSERT OR REPLACE INTO moz_cookies ({col_sql}) VALUES ({placeholders})",
                [row_data[c] for c in cols],
            )
            inserted += 1
        conn.commit()
    except (sqlite3.Error, OSError):
        return 0
    finally:
        if conn is not None:
            conn.close()
    return inserted


def find_zen_profile(custom_path: Optional[str] = None) -> Optional[Path]:
    """
    Locates the default Zen Browser profile directory.
    Checks custom path, ~/.config/zen/profiles.ini, and fallbacks.
    """
    if custom_path:
        p = Path(custom_path).expanduser().resolve()
        if p.exists() and p.is_dir():
            return p
        raise FileNotFoundError(f"Specified profile directory does not exist: {custom_path}")

    zen_config = Path("~/.config/zen").expanduser().resolve()
    if not zen_config.exists():
        # Fallback to standard Firefox config if Zen is not in default path
        ff_config = Path("~/.mozilla/firefox").expanduser().resolve()
        if ff_config.exists():
            zen_config = ff_config
        else:
            return None

    profiles_ini = zen_config / "profiles.ini"
    if profiles_ini.exists():
        config = configparser.ConfigParser()
        try:
            config.read(profiles_ini)
            # Check for Install sections first (modern Firefox/Zen multi-install mapping)
            for section in config.sections():
                if section.startswith("Install") and "Default" in config[section]:
                    rel_or_abs = config[section]["Default"]
                    target = zen_config / rel_or_abs
                    if target.exists() and target.is_dir():
                        return target

            # Check standard Profile sections
            for section in config.sections():
                if section.startswith("Profile"):
                    is_default = config[section].get("Default", "0") == "1"
                    if is_default:
                        path_str = config[section].get("Path", "")
                        is_rel = config[section].get("IsRelative", "1") == "1"
                        target = (zen_config / path_str) if is_rel else Path(path_str)
                        if target.exists() and target.is_dir():
                            return target
        except Exception as e:
            sys.stderr.write(f"[browser-toolkit] Error reading profiles.ini: {e}\n")

    # Common default folder
    default_dir = zen_config / "default"
    if default_dir.exists() and default_dir.is_dir():
        return default_dir

    return None


class ZenProfileContext:
    """
    Context manager that creates a temporary copy of the Zen profile (using CoW reflink if available)
    removes lock, sync and background session restore files, and cleans up the temporary directory on exit.
    """

    def __init__(
        self,
        profile_path: Optional[str] = None,
        use_profile: bool = True,
        clean_styles: bool = False,
    ):
        self.profile_path = profile_path
        self.use_profile = use_profile
        self.clean_styles = clean_styles
        self.temp_dir: Optional[str] = None
        self.cloned_profile_path: Optional[Path] = None

    def __enter__(self) -> Optional[Path]:
        if not self.use_profile:
            return None

        src_profile = find_zen_profile(self.profile_path)
        if not src_profile:
            sys.stderr.write("[browser-toolkit] Warning: Zen profile not found. Proceeding with clean profile.\n")
            return None

        self.temp_dir = tempfile.mkdtemp(prefix="zen_audit_profile_")
        target_profile = Path(self.temp_dir) / "profile"

        # Clone using CoW reflink where supported (instantaneous on Btrfs/XFS)
        try:
            subprocess.run(
                ["cp", "-a", "--reflink=auto", str(src_profile), str(target_profile)],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            # Fallback to python shutil copytree if cp command fails
            shutil.copytree(src_profile, target_profile, symlinks=True, ignore_dangling_symlinks=True)

        self.cloned_profile_path = target_profile
        self._sanitize_cloned_profile(target_profile, src_profile=src_profile)
        return self.cloned_profile_path

    def _sanitize_cloned_profile(self, profile_dir: Path, src_profile: Optional[Path] = None) -> None:
        """
        Removes lock files, previous session tabs, sync state, and fixes NSS config
        so the browser starts cleanly with authentic logins without clashing with the running Zen instance.
        """
        # Lock files (handle symlinks properly even if dangling)
        for lock_name in ["lock", ".parentlock", "parent.lock"]:
            lock_file = profile_dir / lock_name
            if lock_file.is_symlink() or lock_file.exists():
                try:
                    lock_file.unlink()
                except OSError:
                    pass

        # Preserve live session-only cookies in the cloned cookies.sqlite before removing sessionstore.
        _import_session_cookies(profile_dir)

        # Session tabs (to prevent opening 50 previous tabs or Zen background sessions during test)
        for sess_name in [
            "sessionstore.jsonlz4",
            "zen-sessions.jsonlz4",
            "zen-live-folders.jsonlz4",
            "sessionCheckpoints.json",
        ]:
            sess_file = profile_dir / sess_name
            if sess_file.is_symlink() or sess_file.exists():
                try:
                    sess_file.unlink()
                except OSError:
                    pass

        for backup_dir_name in ["sessionstore-backups", "zen-sessions-backup", "sessionstore-logs"]:
            backup_dir = profile_dir / backup_dir_name
            if backup_dir.exists():
                shutil.rmtree(backup_dir, ignore_errors=True)

        # Fix NSS PKCS#11 configuration so NSS opens the cloned profile, not the live host profile
        pkcs11_file = profile_dir / "pkcs11.txt"
        if pkcs11_file.exists() and src_profile:
            try:
                content = pkcs11_file.read_text(encoding="utf-8")
                updated = content.replace(str(src_profile), str(profile_dir))
                pkcs11_file.write_text(updated, encoding="utf-8")
            except OSError:
                pass

        # Strip Mozilla Accounts / Firefox Sync credentials so the clone never synchronizes with Mozilla
        signed_in = profile_dir / "signedInUser.json"
        if signed_in.is_symlink() or signed_in.exists():
            try:
                signed_in.unlink()
            except OSError:
                pass

        weave_dir = profile_dir / "weave"
        if weave_dir.exists():
            shutil.rmtree(weave_dir, ignore_errors=True)

        # Strip origin DOM Cache API directories in the temporary clone so a build_id or
        # caches.sqlite schema mismatch between Zen and Playwright Firefox does not make
        # QuotaManager wipe the entire origin directory (including ls/, idb/, and fs/).
        storage_default = profile_dir / "storage" / "default"
        if storage_default.exists():
            for origin_dir in storage_default.iterdir():
                if not origin_dir.is_dir():
                    continue
                origin_cache = origin_dir / "cache"
                if origin_cache.exists():
                    shutil.rmtree(origin_cache, ignore_errors=True)

        # Strip Stylus storage in the temporary clone so candidate CSS can be tested without conflicts.
        if self.clean_styles and storage_default.exists():
            for db_file in storage_default.glob("moz-extension+++*/idb/*shtsyil.sqlite"):
                ext_storage = db_file.parent.parent
                shutil.rmtree(ext_storage, ignore_errors=True)

        # Inject preferences to disable crash popups, default browser checks, sync, webdriver flags, etc.
        user_js = profile_dir / "user.js"
        prefs = (
            "\n"
            "user_pref('browser.sessionstore.resume_from_crash', false);\n"
            "user_pref('browser.shell.checkDefaultBrowser', false);\n"
            "user_pref('toolkit.startup.max_resumed_crashes', -1);\n"
            "user_pref('browser.tabs.warnOnClose', false);\n"
            "user_pref('datareporting.policy.dataSubmissionEnabled', false);\n"
            "user_pref('identity.fxaccounts.enabled', false);\n"
            "user_pref('services.sync.engine.tabs', false);\n"
            "user_pref('services.sync.engine.bookmarks', false);\n"
            "user_pref('services.sync.engine.history', false);\n"
            "user_pref('services.sync.engine.passwords', false);\n"
            "user_pref('services.sync.engine.prefs', false);\n"
            "user_pref('services.sync.engine.addons', false);\n"
            "user_pref('dom.webdriver.enabled', false);\n"
            "user_pref('marionette.enabled', false);\n"
        )
        try:
            with open(user_js, "a", encoding="utf-8") as f:
                f.write(prefs)
        except Exception:
            pass

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if self.temp_dir and os.path.exists(self.temp_dir):
            try:
                shutil.rmtree(self.temp_dir, ignore_errors=True)
            except Exception as e:
                sys.stderr.write(f"[browser-toolkit] Error cleaning up temporary profile {self.temp_dir}: {e}\n")
