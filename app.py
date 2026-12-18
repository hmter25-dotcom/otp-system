"""Elevaraa Core Unified Server (API Mode for Custom Domain) - hardened build v8.1 (GitHub Sync + Unlimited Public + Netflix Cache).

Run in production (single process, many threads, keeps in-memory caches accurate):
    gunicorn -w 1 --threads 8 -b 0.0.0.0:$PORT app:app

Persistent storage on Render Free Tier:
    Set GITHUB_TOKEN (and optionally GITHUB_REPO, default: hmter25-dotcom/otp-system)
    so blocked_subs.json and sub_mappings.json survive cold starts and redeploys.

Optional env:
    TRUST_CF_IP=0   -> ignore the CF-Connecting-IP header (use it only behind Cloudflare).
"""
from __future__ import annotations

import atexit
import base64
import copy
import datetime
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import tempfile
import threading
import time
import uuid
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor, wait as futures_wait
from contextlib import contextmanager
from dataclasses import dataclass
from email import message_from_bytes
from email.header import decode_header
from email.message import Message
from email.utils import parsedate_to_datetime
from functools import lru_cache, wraps
from imaplib import IMAP4, IMAP4_SSL
from typing import Any, Callable, Iterator

import requests
from flask import Flask, jsonify, request
from flask_cors import CORS
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO"),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("elevaraa")


# --------------------------------------------------------------------------- #
# Settings
# --------------------------------------------------------------------------- #
def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _env_int(name: str, default: int) -> int:
    try:
        return int(_env(name, str(default)))
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    admin_password: str = ""
    email_account: str = ""
    email_password: str = ""
    disney_email_account: str = ""
    disney_email_password: str = ""
    youtube_secret: str = ""
    youtube_email: str = ""
    youtube_pass: str = ""
    imap_server: str = "imap.gmail.com"
    imap_port: int = 993
    imap_timeout: int = 15
    data_dir: str = "."
    blocklist_file: str = "blocked_subs.json"
    mapping_file: str = "sub_mappings.json"
    youtube_db: str = "youtube_links.db"
    backup_dir: str = "backups"
    netflix_api: str = "https://tv.ostories.me/api/dealer-subscriptions"
    netflix_timeout: int = 4
    netflix_cache_ttl: int = 5         # seconds; coalesces concurrent polling per subscription
    netflix_stale_ttl: int = 60        # seconds; fallback to last good data on brief upstream hiccup

    otp_link_base: str = "https://elevara1.shop/otp.netflix/?subscriptionId="
    yt_link_base: str = "https://elevara1.shop/yt/?token="

    allowed_origins: tuple[str, ...] = ("*",)
    trust_proxy: bool = True
    trust_cf_ip: bool = True           # honour CF-Connecting-IP (set TRUST_CF_IP=0 when not behind Cloudflare)

    rate_limit_per_min: int = 0        # 0 = disabled (no customer rate limits)
    otp_max_age: int = 600             # seconds; ignore OTP emails older than this. 0 = no check
    otp_cache_ttl: int = 2             # seconds; coalesces polling into one IMAP hit
    imap_max_connections: int = 4      # concurrent IMAP sessions per process

    backup_interval: int = 3600        # seconds between automatic snapshots. 0 = disabled
    backup_keep: int = 48              # number of snapshots to keep

    # GitHub persistent sync (empty branch = uses repository's default branch automatically)
    github_token: str = ""
    github_repo: str = "hmter25-dotcom/otp-system"
    github_branch: str = ""
    github_data_dir: str = "data"
    github_timeout: int = 10

    @classmethod
    def from_env(cls) -> "Settings":
        data_dir = _env("DATA_DIR", ".")
        try:
            os.makedirs(data_dir, exist_ok=True)
        except OSError:
            log.exception("Could not create DATA_DIR %s", data_dir)
        backup_dir = _env("BACKUP_DIR", os.path.join(data_dir, "backups"))
        origins = tuple(o.strip() for o in _env("ALLOWED_ORIGINS", "*").split(",") if o.strip())
        if not _env("DISNEY_DB_PATH"):
            os.environ["DISNEY_DB_PATH"] = os.path.join(data_dir, "disney_otp.sqlite3")
        return cls(
            admin_password=_env("ADMIN_PASSWORD"),
            email_account=_env("EMAIL_ACCOUNT"),
            email_password=_env("EMAIL_PASSWORD"),
            disney_email_account=_env("DISNEY_EMAIL_ACCOUNT"),
            disney_email_password=_env("DISNEY_EMAIL_PASSWORD"),
            youtube_secret=_env("YOUTUBE_SECRET"),
            youtube_email=_env("YOUTUBE_EMAIL"),
            youtube_pass=_env("YOUTUBE_PASS"),
            imap_server=_env("IMAP_SERVER", cls.imap_server),
            imap_port=_env_int("IMAP_PORT", cls.imap_port),
            imap_timeout=_env_int("IMAP_TIMEOUT", 15),
            data_dir=data_dir,
            blocklist_file=os.path.join(data_dir, "blocked_subs.json"),
            mapping_file=os.path.join(data_dir, "sub_mappings.json"),
            youtube_db=os.path.join(data_dir, "youtube_links.db"),
            backup_dir=backup_dir,
            netflix_timeout=_env_int("NETFLIX_TIMEOUT", 4),
            netflix_cache_ttl=max(0, _env_int("NETFLIX_CACHE_TTL", 5)),
            netflix_stale_ttl=max(0, _env_int("NETFLIX_STALE_TTL", 60)),
            otp_link_base=_env("OTP_LINK_BASE", cls.otp_link_base),
            yt_link_base=_env("YT_LINK_BASE", cls.yt_link_base),
            allowed_origins=origins or ("*",),
            trust_proxy=_env("TRUST_PROXY", "1") != "0",
            trust_cf_ip=_env("TRUST_CF_IP", "1") != "0",
            rate_limit_per_min=_env_int("RATE_LIMIT_PER_MIN", 0),
            otp_max_age=_env_int("OTP_MAX_AGE", 600),
            otp_cache_ttl=_env_int("OTP_CACHE_TTL", 2),
            imap_max_connections=max(1, _env_int("IMAP_MAX_CONNECTIONS", 4)),
            backup_interval=_env_int("BACKUP_INTERVAL", 3600),
            backup_keep=max(1, _env_int("BACKUP_KEEP", 48)),
            github_token=_env("GITHUB_TOKEN"),
            github_repo=_env("GITHUB_REPO", cls.github_repo),
            github_branch=_env("GITHUB_BRANCH", cls.github_branch),
            github_data_dir=_env("GITHUB_DATA_DIR", cls.github_data_dir).strip("/"),
            github_timeout=max(3, _env_int("GITHUB_TIMEOUT", cls.github_timeout)),
        )

    @property
    def admin_configured(self) -> bool:
        return bool(self.admin_password)

    @property
    def osn_configured(self) -> bool:
        return bool(self.email_account and self.email_password)

    @property
    def disney_configured(self) -> bool:
        return bool(self.disney_email_account and self.disney_email_password)

    @property
    def youtube_configured(self) -> bool:
        return bool(self.youtube_secret and self.youtube_email and self.youtube_pass)

    @property
    def github_configured(self) -> bool:
        return bool(self.github_token and self.github_repo)


settings = Settings.from_env()
Config = settings  # backwards-compatible alias used by other modules

SUB_ID_PATTERN = re.compile(r"([a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12})", re.I)
SAFE_ID_PATTERN = re.compile(r"[a-z0-9-]{1,64}")
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,64}")
URL_PATTERN = re.compile(r"(https?://[^\s\"'<>)\]]+)")
OTP_SUBJECT_PATTERN = re.compile(r"\b(\d{4})\b")
DISNEY_CODE_PATTERN = re.compile(r"\b\d{6}\b")
HTML_STYLE_PATTERN = re.compile(r"<(style|script)[^>]*>.*?</\1>", re.I | re.S)
HTML_TAG_PATTERN = re.compile(r"<[^>]+>")

OSN_SCAN_LIMIT = 15
MAX_BULK_LINKS = 50
YT_LIST_LIMIT = 50
MAX_BODY_CHARS = 500_000  # cap on text scanned per email
STALE_TMP_SECONDS = 3600  # leftover *.tmp files older than this are removed at startup

# --------------------------------------------------------------------------- #
# App
# --------------------------------------------------------------------------- #
app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024
app.json.ensure_ascii = False
if settings.trust_proxy:
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)
CORS(
    app,
    resources={
        r"/*": {
            "origins": "*" if "*" in settings.allowed_origins else list(settings.allowed_origins),
            "methods": ["GET", "POST", "OPTIONS"],
            "allow_headers": ["Content-Type", "Accept", "X-Admin-Password"],
        }
    },
)

try:
    from canva import canva_bp

    app.register_blueprint(canva_bp)
except ImportError:
    pass  # optional module
except Exception:
    log.exception("Failed to register canva blueprint")

# --- ربط بوت التيليجرام الجديد ---
try:
    from elevaraa_otp_bot import tg_bp, start_telegram_watcher
    app.register_blueprint(tg_bp)
    start_telegram_watcher()
except Exception:
    log.exception("Telegram bot module import error")

# --- ربط مسارات ديزني (Disney OTP Blueprint) ---
try:
    from disney_otp import disney_otp_bp

    @disney_otp_bp.route("/api/disney/code-by-email", methods=["OPTIONS"])
    def _disney_code_by_email_preflight():
        return ("", 204)

    app.register_blueprint(disney_otp_bp)
except ImportError:
    log.warning("disney_otp module not found")
except Exception:
    log.exception("Failed to register disney_otp blueprint")


class RemoteSyncError(RuntimeError):
    """Raised when persistent GitHub sync fails during an admin write."""


def error(message: str, status: int, headers: dict[str, str] | None = None):
    resp = jsonify({"status": "error", "message": message})
    resp.status_code = status
    if headers:
        resp.headers.update(headers)
    return resp


@app.errorhandler(RemoteSyncError)
def _handle_sync_error(exc: RemoteSyncError):
    log.error("Remote sync error on %s: %s", request.path, exc)
    return error(str(exc), 502)


@app.errorhandler(Exception)
def _handle_exception(exc: Exception):
    if isinstance(exc, HTTPException):
        # Keep protocol-relevant headers (e.g. Allow on 405) without clobbering the JSON content-type.
        extra = {k: v for k, v in exc.get_headers() if k in ("Allow", "Retry-After")}
        return error(exc.name, exc.code or 500, extra)
    log.exception("Unhandled error on %s %s", request.method, request.path)
    return error("Internal server error", 500)


@app.after_request
def _security_headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    if request.is_secure:
        resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    if request.path.startswith(("/get-", "/api/", "/admin/")):
        resp.headers["Cache-Control"] = "no-store"
    return resp


# --------------------------------------------------------------------------- #
# Rate limiting (in-memory, per process)
# --------------------------------------------------------------------------- #
class SlidingWindowLimiter:
    def __init__(self, max_events: int, window_seconds: int):
        self.max_events, self.window = max_events, window_seconds
        self._lock = threading.Lock()
        self._events: dict[str, deque[float]] = defaultdict(deque)
        self._ops = 0

    def _prune(self, key: str, now: float) -> deque[float] | None:
        events = self._events.get(key)
        if not events:
            return None
        cutoff = now - self.window
        while events and events[0] <= cutoff:
            events.popleft()
        if not events:
            del self._events[key]
            return None
        return events

    def _maybe_sweep(self, now: float) -> None:
        self._ops += 1
        if self._ops % 512:
            return
        for key in list(self._events):
            self._prune(key, now)

    def is_limited(self, key: str) -> bool:
        with self._lock:
            now = time.monotonic()
            limited = len(self._prune(key, now) or ()) >= self.max_events
            self._maybe_sweep(now)
            return limited

    def record(self, key: str) -> None:
        with self._lock:
            now = time.monotonic()
            self._prune(key, now)
            self._events[key].append(now)
            self._maybe_sweep(now)

    def hit(self, key: str) -> bool:
        with self._lock:
            now = time.monotonic()
            if len(self._prune(key, now) or ()) >= self.max_events:
                return False
            self._events[key].append(now)
            self._maybe_sweep(now)
            return True

    def reset(self, key: str) -> None:
        with self._lock:
            self._events.pop(key, None)


FailureLimiter = SlidingWindowLimiter  # backwards-compatible alias
admin_limiter = SlidingWindowLimiter(max_events=10, window_seconds=300)
yt_limiter = SlidingWindowLimiter(max_events=30, window_seconds=600)


def client_ip() -> str:
    """Best-effort real client IP."""
    if settings.trust_cf_ip:
        cf_ip = request.headers.get("CF-Connecting-IP", "").strip()
        if cf_ip:
            return cf_ip
    return request.remote_addr or "unknown"


def _retry_after(limiter: SlidingWindowLimiter) -> dict[str, str]:
    return {"Retry-After": str(limiter.window)}


def rate_limited(limiter: SlidingWindowLimiter | None) -> Callable:
    def decorator(view: Callable) -> Callable:
        @wraps(view)
        def wrapper(*args: Any, **kwargs: Any):
            if limiter is not None and not limiter.hit(client_ip()):
                return error("محاولات كثيرة، حاول لاحقاً.", 429, _retry_after(limiter))
            return view(*args, **kwargs)

        return wrapper

    return decorator


def _public_limiter() -> SlidingWindowLimiter | None:
    if settings.rate_limit_per_min <= 0:
        return None
    return SlidingWindowLimiter(settings.rate_limit_per_min, 60)


otp_rl, netflix_rl, disney_rl = _public_limiter(), _public_limiter(), _public_limiter()


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode()).digest()


def admin_required(unauthorized_message: str) -> Callable:
    def decorator(view: Callable) -> Callable:
        @wraps(view)
        def wrapper(*args: Any, **kwargs: Any):
            if not settings.admin_configured:
                return error("Admin access is not configured", 503)
            ip = client_ip()
            if admin_limiter.is_limited(ip):
                return error("محاولات كثيرة، حاول لاحقاً.", 429, _retry_after(admin_limiter))
            data = request.get_json(silent=True)
            if not isinstance(data, dict):
                data = {}
            supplied = str(data.get("password") or request.headers.get("X-Admin-Password", ""))
            if not hmac.compare_digest(_digest(supplied), _digest(settings.admin_password)):
                admin_limiter.record(ip)
                log.warning("ADMIN auth failed ip=%s path=%s", ip, request.path)
                return error(unauthorized_message, 401)
            admin_limiter.reset(ip)
            log.info("ADMIN action ip=%s path=%s", ip, request.path)
            return view(data, *args, **kwargs)

        return wrapper

    return decorator


# --------------------------------------------------------------------------- #
# HTTP session + GitHub persistent JSON sync
# --------------------------------------------------------------------------- #
def build_http_session(retry_reads: bool = True) -> requests.Session:
    """retry_reads=False stops urllib3 from re-sending a request after a read timeout,
    so the configured timeout is the real worst-case latency."""
    session = requests.Session()
    retry = Retry(
        total=2,
        backoff_factor=0.3,
        status_forcelist=(502, 503, 504),
        read=None if retry_reads else 0,
    )
    session.mount("https://", HTTPAdapter(max_retries=retry, pool_connections=20, pool_maxsize=40))
    return session


http = build_http_session(retry_reads=False)


class GitHubFileSync:
    """Stores JSON files inside a GitHub repo via Contents API."""

    def __init__(self, cfg: Settings):
        self.token = cfg.github_token
        self.repo = cfg.github_repo
        self.branch = cfg.github_branch
        self.base_dir = cfg.github_data_dir
        self.timeout = cfg.github_timeout
        self._session = build_http_session()

    @property
    def enabled(self) -> bool:
        return bool(self.token and self.repo)

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "Elevaraa-Core-Sync",
        }

    def remote_path(self, filename: str) -> str:
        return f"{self.base_dir}/{filename}" if self.base_dir else filename

    def _url(self, path: str) -> str:
        return f"https://api.github.com/repos/{self.repo}/contents/{path}"

    def pull(self, path: str) -> tuple[Any | None, str | None, bool]:
        """Returns (data_or_none, sha_or_none, reachable)."""
        if not self.enabled:
            return None, None, False
        params = {"ref": self.branch} if self.branch else None
        try:
            resp = self._session.get(
                self._url(path), headers=self._headers(), params=params, timeout=self.timeout
            )
        except requests.RequestException:
            log.warning("GitHub pull network error for %s", path, exc_info=True)
            return None, None, False

        if resp.status_code == 404:
            return None, None, True
        if resp.status_code != 200:
            log.error("GitHub pull failed for %s: status=%s", path, resp.status_code)
            return None, None, False

        try:
            payload = resp.json()
            sha = payload.get("sha")
            raw_b64 = payload.get("content", "")
            content = base64.b64decode(raw_b64).decode("utf-8")
            return json.loads(content), sha, True
        except Exception:
            log.exception("GitHub pull decode failed for %s", path)
            return None, None, False

    def push(self, path: str, data: Any, sha: str | None, message: str) -> tuple[bool, str | None, str]:
        """Returns (ok, new_sha, error_message)."""
        if not self.enabled:
            return True, sha, ""
        encoded = base64.b64encode(
            json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
        ).decode("ascii")

        def _put(use_sha: str | None, include_branch: bool = True) -> requests.Response:
            body: dict[str, Any] = {"message": message, "content": encoded}
            if include_branch and self.branch:
                body["branch"] = self.branch
            if use_sha:
                body["sha"] = use_sha
            return self._session.put(
                self._url(path), headers=self._headers(), json=body, timeout=self.timeout
            )

        try:
            resp = _put(sha, include_branch=True)
            if resp.status_code in (404, 409, 422):
                _, latest_sha, reached = self.pull(path)
                if reached and latest_sha and latest_sha != sha:
                    resp = _put(latest_sha, include_branch=True)
                elif resp.status_code in (404, 422) and not sha and self.branch:
                    resp = _put(None, include_branch=False)
        except requests.RequestException:
            log.exception("GitHub push network error for %s", path)
            return False, sha, "تعذر الاتصال بـ GitHub للحفظ الدائم، حاول مرة أخرى."

        if resp.status_code in (200, 201):
            try:
                new_sha = resp.json().get("content", {}).get("sha") or sha
            except ValueError:
                new_sha = sha
            return True, new_sha, ""

        log.error("GitHub push failed for %s: status=%s body=%s", path, resp.status_code, resp.text[:250])
        if resp.status_code in (401, 403):
            return False, sha, "فشل الحفظ الدائم في GitHub: تحقق من صلاحية GITHUB_TOKEN (Contents: Read and write)."
        if resp.status_code == 404:
            return False, sha, "تعذر الوصول للمستودع في GitHub: تأكد من اسم GITHUB_REPO وصلاحية GITHUB_TOKEN عليه."
        return False, sha, f"فشل الحفظ الدائم في GitHub (رمز {resp.status_code})."


github_sync = GitHubFileSync(settings)


# --------------------------------------------------------------------------- #
# JSON storage (atomic write + .bak copy + GitHub sync + read cache)
# --------------------------------------------------------------------------- #
def _fsync_dir(directory: str) -> None:
    if os.name == "nt":
        return
    try:
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def _cleanup_stale_tmp(directory: str) -> None:
    """Remove orphaned temp files left behind by a crash mid-write."""
    cutoff = time.time() - STALE_TMP_SECONDS
    try:
        for name in os.listdir(directory):
            if not name.endswith(".tmp"):
                continue
            path = os.path.join(directory, name)
            try:
                if os.path.isfile(path) and os.path.getmtime(path) < cutoff:
                    os.unlink(path)
            except OSError:
                pass
    except OSError:
        pass


class JsonStore:
    def __init__(self, path: str, default: Any, remote_name: str | None = None):
        self.path, self.default, self._lock = path, default, threading.Lock()
        self.remote_name = remote_name
        self.remote_path = github_sync.remote_path(remote_name) if remote_name else None
        self._remote_sha: str | None = None
        self._remote_synced: bool = False
        self._last_sync_attempt: float = 0.0
        self._cache: tuple[tuple, Any] | None = None
        self._cache_lock = threading.Lock()

    @property
    def bak_path(self) -> str:
        return f"{self.path}.bak"

    @property
    def is_remote_synced(self) -> bool:
        if not (github_sync.enabled and self.remote_path):
            return True
        return self._remote_synced

    @contextmanager
    def _guard(self) -> Iterator[None]:
        with self._lock:
            if fcntl is None:
                yield
                return
            with open(f"{self.path}.lock", "w") as lock_file:
                fcntl.flock(lock_file, fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(lock_file, fcntl.LOCK_UN)

    def _signature(self) -> tuple | None:
        try:
            st = os.stat(self.path)
        except OSError:
            return None
        return (st.st_ino, st.st_mtime_ns, st.st_size)

    def _load_file(self, path: str) -> Any:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, type(self.default)):
            raise ValueError(f"unexpected data type in {path}")
        return data

    def _quarantine(self) -> None:
        backup = f"{self.path}.corrupt-{int(time.time())}"
        try:
            os.replace(self.path, backup)
            log.error("Corrupt store %s moved to %s", self.path, backup)
        except OSError:
            log.exception("Could not quarantine corrupt store %s", self.path)

    def _restore_backup(self) -> Any | None:
        try:
            data = self._load_file(self.bak_path)
        except (OSError, ValueError):
            return None
        log.error("Store %s restored from %s", self.path, self.bak_path)
        try:
            self._write_local(data, make_backup=False)
        except Exception:
            log.exception("Could not rewrite restored store %s", self.path)
        return data

    def _read(self) -> Any:
        try:
            return self._load_file(self.path)
        except FileNotFoundError:
            pass
        except ValueError:
            log.exception("Corrupt data in %s", self.path)
            self._quarantine()
        except OSError:
            log.exception("I/O error reading %s", self.path)
            raise
        restored = self._restore_backup()
        return restored if restored is not None else copy.deepcopy(self.default)

    def _write_local(self, data: Any, make_backup: bool = True) -> None:
        directory = os.path.dirname(os.path.abspath(self.path)) or "."
        tmp_name = None
        try:
            with tempfile.NamedTemporaryFile(
                "w", dir=directory, delete=False, encoding="utf-8", suffix=".tmp"
            ) as tmp:
                tmp_name = tmp.name
                json.dump(data, tmp, ensure_ascii=False)
                tmp.flush()
                os.fsync(tmp.fileno())
            if make_backup and os.path.exists(self.path):
                try:
                    shutil.copy2(self.path, self.bak_path)
                except OSError:
                    log.exception("Could not refresh backup for %s", self.path)
            os.replace(tmp_name, self.path)
            _fsync_dir(directory)
            sig = self._signature()
            with self._cache_lock:
                self._cache = (sig, copy.deepcopy(data)) if sig else None
        except Exception:
            log.exception("Failed writing %s", self.path)
            if tmp_name:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
            raise

    def _sync_from_remote_locked(self, force: bool = False) -> bool:
        if not (github_sync.enabled and self.remote_path):
            return True
        if self._remote_synced and not force:
            return True
        now = time.monotonic()
        if not force and (now - self._last_sync_attempt) < 30:
            return False
        self._last_sync_attempt = now

        data, sha, reached = github_sync.pull(self.remote_path)
        if not reached:
            return False
        self._remote_sha = sha
        self._remote_synced = True
        if data is not None:
            if isinstance(data, type(self.default)):
                self._write_local(data, make_backup=False)
                log.info("Synced %s from GitHub (%s)", self.remote_name, settings.github_repo)
            else:
                log.warning("Ignoring remote %s due to unexpected JSON type", self.remote_path)
        return True

    def _ensure_synced_for_write_locked(self) -> None:
        """Prevent overwriting remote data with an unsynced empty local file."""
        if not (github_sync.enabled and self.remote_path):
            return
        if not self._remote_synced and not self._sync_from_remote_locked(force=True):
            raise RemoteSyncError("تعذر مزامنة البيانات الحالية من GitHub قبل الحفظ، أعد المحاولة بعد لحظات.")

    def _push_remote_locked(self, data: Any) -> None:
        if not (github_sync.enabled and self.remote_path):
            return
        ok, new_sha, err_msg = github_sync.push(
            self.remote_path, data, self._remote_sha, f"Sync {self.remote_name}"
        )
        if not ok:
            raise RemoteSyncError(err_msg)
        self._remote_sha = new_sha
        self._remote_synced = True

    def _commit_locked(self, data: Any, previous: Any) -> None:
        """Write locally, then push. Skip if nothing changed. Roll back local
        file if remote push fails so reported errors never leave partial state."""
        if data == previous and os.path.exists(self.path) and self.is_remote_synced:
            return
        self._write_local(data)
        try:
            self._push_remote_locked(data)
        except RemoteSyncError:
            try:
                self._write_local(previous, make_backup=False)
            except Exception:
                log.exception("Rollback of %s failed after remote sync error", self.path)
            raise

    def sync_from_remote(self, force: bool = False) -> bool:
        if not (github_sync.enabled and self.remote_path):
            return True
        with self._guard():
            return self._sync_from_remote_locked(force=force)

    def push_current_to_remote(self) -> None:
        if not (github_sync.enabled and self.remote_path):
            return
        with self._guard():
            self._ensure_synced_for_write_locked()
            self._push_remote_locked(self._read())

    def load(self) -> Any:
        if github_sync.enabled and self.remote_path and not self._remote_synced:
            self.sync_from_remote(force=False)
        sig = self._signature()
        if sig is not None:
            with self._cache_lock:
                if self._cache and self._cache[0] == sig:
                    return copy.deepcopy(self._cache[1])
        with self._guard():
            data = self._read()
            sig = self._signature()
            with self._cache_lock:
                self._cache = (sig, copy.deepcopy(data)) if sig else None
        return data

    def save(self, data: Any) -> None:
        with self._guard():
            self._ensure_synced_for_write_locked()
            previous = self._read()
            self._commit_locked(data, previous)

    @contextmanager
    def transaction(self) -> Iterator[Any]:
        with self._guard():
            self._ensure_synced_for_write_locked()
            data = self._read()
            previous = copy.deepcopy(data)
            yield data  # an exception here skips the write -> no partial state
            self._commit_locked(data, previous)

    def snapshot_to(self, dest_dir: str) -> None:
        with self._guard():
            if os.path.exists(self.path):
                shutil.copy2(self.path, os.path.join(dest_dir, os.path.basename(self.path)))


blocked_store = JsonStore(settings.blocklist_file, [], remote_name="blocked_subs.json")
mappings_store = JsonStore(settings.mapping_file, {}, remote_name="sub_mappings.json")


def load_blocked() -> list:
    return blocked_store.load()


def load_mappings() -> dict:
    return mappings_store.load()


def blocked_id(entry: Any) -> Any:
    return entry.get("id") if isinstance(entry, dict) else entry


def clean_sub_id(raw: Any) -> str:
    match = SUB_ID_PATTERN.search(str(raw or ""))
    return match.group(1).lower() if match else str(raw or "").strip().lower()


# --------------------------------------------------------------------------- #
# YouTube link database
# --------------------------------------------------------------------------- #
_yt_ready = False
_yt_init_lock = threading.Lock()


def init_yt_db() -> None:
    """Create the schema once. Retried lazily if the first attempt failed."""
    global _yt_ready
    with _yt_init_lock:
        if _yt_ready:
            return
        conn = sqlite3.connect(settings.youtube_db, timeout=10)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE IF NOT EXISTS links (token TEXT PRIMARY KEY, used INTEGER NOT NULL DEFAULT 0)")
            conn.commit()
        finally:
            conn.close()
        _yt_ready = True


@contextmanager
def yt_db() -> Iterator[sqlite3.Connection]:
    if not _yt_ready:
        init_yt_db()
    conn = sqlite3.connect(settings.youtube_db, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA synchronous=FULL")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


try:
    init_yt_db()
except Exception:
    log.exception("Could not initialise YouTube DB at %s (will retry on first use)", settings.youtube_db)


def claim_yt_token(token: str) -> bool:
    with yt_db() as conn:
        return conn.execute("UPDATE links SET used = 1 WHERE token = ? AND used = 0", (token,)).rowcount == 1


def create_yt_tokens(count: int) -> list[str]:
    tokens: list[str] = []
    with yt_db() as conn:
        while len(tokens) < count:
            t = secrets.token_hex(8)
            if conn.execute("INSERT OR IGNORE INTO links (token, used) VALUES (?, 0)", (t,)).rowcount == 1:
                tokens.append(t)
    return tokens


# --------------------------------------------------------------------------- #
# Automatic snapshots (JSON files + consistent SQLite copy), published atomically
# --------------------------------------------------------------------------- #
_backup_lock = threading.Lock()


def snapshot_data() -> str | None:
    """Create a timestamped snapshot folder; prune old ones. Returns folder name."""
    with _backup_lock:
        stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
        final = os.path.join(settings.backup_dir, stamp)
        staging = os.path.join(settings.backup_dir, f".tmp-{stamp}-{os.getpid()}")
        try:
            shutil.rmtree(staging, ignore_errors=True)
            os.makedirs(staging, exist_ok=True)
            blocked_store.snapshot_to(staging)
            mappings_store.snapshot_to(staging)
            if os.path.exists(settings.youtube_db):
                src = sqlite3.connect(settings.youtube_db, timeout=10)
                try:
                    dst = sqlite3.connect(os.path.join(staging, "youtube_links.db"))
                    try:
                        src.backup(dst)  # safe while the DB is in use
                    finally:
                        dst.close()
                finally:
                    src.close()
            if os.path.exists(final):
                shutil.rmtree(final, ignore_errors=True)
            os.replace(staging, final)
            _fsync_dir(settings.backup_dir)

            entries = os.listdir(settings.backup_dir)
            for name in entries:
                if name.startswith(".tmp-") and os.path.join(settings.backup_dir, name) != staging:
                    path = os.path.join(settings.backup_dir, name)
                    try:
                        if time.time() - os.path.getmtime(path) > STALE_TMP_SECONDS:
                            shutil.rmtree(path, ignore_errors=True)
                    except OSError:
                        pass
            snaps = sorted(
                d for d in entries
                if not d.startswith(".") and os.path.isdir(os.path.join(settings.backup_dir, d))
            )
            for old in snaps[: -settings.backup_keep]:
                shutil.rmtree(os.path.join(settings.backup_dir, old), ignore_errors=True)
            return stamp
        except Exception:
            log.exception("Snapshot failed")
            shutil.rmtree(staging, ignore_errors=True)
            return None


_stop_backup = threading.Event()


def _backup_loop() -> None:
    while not _stop_backup.is_set():
        snapshot_data()
        if _stop_backup.wait(settings.backup_interval):
            break


def start_backup_thread() -> None:
    if settings.backup_interval <= 0:
        return
    threading.Thread(target=_backup_loop, name="backup", daemon=True).start()
    atexit.register(_stop_backup.set)


# --------------------------------------------------------------------------- #
# IMAP helpers
# --------------------------------------------------------------------------- #
IMAP_ERRORS = (IMAP4.error, OSError, TimeoutError)
_imap_slots = threading.BoundedSemaphore(settings.imap_max_connections)


@contextmanager
def imap_session(account: str, password: str) -> Iterator[IMAP4_SSL]:
    if not _imap_slots.acquire(timeout=settings.imap_timeout):
        raise TimeoutError("IMAP busy")
    mail = None
    try:
        mail = IMAP4_SSL(settings.imap_server, settings.imap_port, timeout=settings.imap_timeout)
        mail.login(account, password)
        yield mail
    finally:
        if mail is not None:
            try:
                mail.logout()
            except Exception:
                pass
        _imap_slots.release()


def decode_subject(raw_subject: Any) -> str:
    try:
        parts = decode_header(str(raw_subject or ""))
    except Exception:
        return str(raw_subject or "")
    out: list[str] = []
    for text, charset in parts:
        if isinstance(text, bytes):
            try:
                out.append(text.decode(charset or "utf-8", errors="ignore"))
            except LookupError:
                out.append(text.decode("utf-8", errors="ignore"))
        else:
            out.append(str(text))
    return "".join(out)


def _decode_part(part: Message) -> str:
    payload = part.get_payload(decode=True)
    if not payload:
        return ""
    try:
        return payload.decode(part.get_content_charset() or "utf-8", errors="ignore")
    except (LookupError, UnicodeError):
        return payload.decode("utf-8", errors="ignore")


def extract_message_texts(msg: Message) -> tuple[str, str]:
    plain: list[str] = []
    html: list[str] = []
    for part in msg.walk():
        ctype = part.get_content_type()
        if ctype == "text/plain":
            plain.append(_decode_part(part)[:MAX_BODY_CHARS])
        elif ctype == "text/html":
            raw = _decode_part(part)[:MAX_BODY_CHARS]
            html.append(HTML_TAG_PATTERN.sub(" ", HTML_STYLE_PATTERN.sub(" ", raw)))
    return "\n".join(plain), "\n".join(html)


def _is_too_old(msg: Message) -> bool:
    if settings.otp_max_age <= 0:
        return False
    try:
        sent = parsedate_to_datetime(msg.get("Date"))
        if sent.tzinfo is None:
            sent = sent.replace(tzinfo=datetime.timezone.utc)
    except Exception:
        return False
    age = (datetime.datetime.now(datetime.timezone.utc) - sent).total_seconds()
    return age > settings.otp_max_age


def find_osn_otp(mail: IMAP4_SSL) -> str | None:
    st, _ = mail.select("INBOX", readonly=True)
    if st != "OK":
        return None
    st, data = mail.search(None, '(FROM "osn")')
    if st != "OK":
        st, data = mail.search(None, "ALL")
    if st != "OK" or not data or not data[0]:
        return None
    for msg_id in reversed(data[0].split()[-OSN_SCAN_LIMIT:]):
        st, msg_data = mail.fetch(msg_id, "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])")
        if st != "OK":
            continue
        for part in msg_data:
            if not isinstance(part, tuple):
                continue
            msg = message_from_bytes(part[1])
            if "osn" not in str(msg.get("From", "")).lower():
                continue
            if _is_too_old(msg):
                continue
            match = OTP_SUBJECT_PATTERN.search(decode_subject(msg.get("Subject")))
            if match:
                return match.group(1)
    return None


_otp_cache: dict[str, Any] = {"value": None, "ts": 0.0}
_otp_cache_lock = threading.Lock()


def _cached_osn_otp() -> str | None:
    ttl = settings.otp_cache_ttl
    with _otp_cache_lock:
        if ttl > 0 and time.monotonic() - _otp_cache["ts"] < ttl:
            return _otp_cache["value"]
        try:
            with imap_session(settings.email_account, settings.email_password) as mail:
                value = find_osn_otp(mail)
        except IMAP_ERRORS:
            _otp_cache.update(value=None, ts=time.monotonic())
            raise
        _otp_cache.update(value=value, ts=time.monotonic())
        return value


@app.route("/get-otp", methods=["GET"])
@rate_limited(otp_rl)
def get_otp():
    if not settings.osn_configured:
        return error("الخدمة غير مفعّلة.", 503)
    try:
        otp = _cached_osn_otp()
        if otp:
            return jsonify({"status": "success", "otp": otp, "length": len(otp)})
    except IMAP_ERRORS:
        log.warning("OSN IMAP lookup failed", exc_info=True)
    return jsonify({"status": "waiting", "otp": None, "length": 0})


# --------------------------------------------------------------------------- #
# Netflix (with per-subscription TTL cache + concurrent request coalescing)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class NetflixEndpoint:
    key: str
    path: str
    code_fields: tuple[str, ...]
    email_fields: tuple[str, ...]


NETFLIX_ENDPOINTS = (
    NetflixEndpoint("signin_code", "signin-code", ("code", "signInCode"), ("email", "accountEmail")),
    NetflixEndpoint("temp_code", "temp-code", ("code", "tempCode"), ("email",)),
    NetflixEndpoint("login_code", "login-verification-code", ("code", "loginVerificationCode", "url"), ("email",)),
)
_netflix_pool = ThreadPoolExecutor(max_workers=32, thread_name_prefix="netflix")
atexit.register(_netflix_pool.shutdown, wait=False)

# Cache entry: bk -> (fetched_at, valid_until, payload)
_netflix_cache: dict[str, tuple[float, float, dict[str, Any]]] = {}
_netflix_inflight: dict[str, threading.Event] = {}
_netflix_cache_lock = threading.Lock()
_NETFLIX_CACHE_MAX = 500


def _empty_netflix_result() -> dict[str, Any]:
    return {
        "status": "success", "email": None, "signin_code": None,
        "temp_code": None, "login_code": None, "approval_url": None,
    }


def _has_netflix_data(res: dict[str, Any]) -> bool:
    return bool(
        res.get("email") or res.get("signin_code") or res.get("temp_code")
        or res.get("login_code") or res.get("approval_url")
    )


def _fetch_netflix(ep: NetflixEndpoint, headers: dict) -> dict | None:
    try:
        resp = http.get(f"{settings.netflix_api}/{ep.path}", headers=headers, timeout=settings.netflix_timeout)
        if resp.status_code != 200:
            return None
        data = resp.json()
        if not isinstance(data, dict):
            return None
        return {
            "code": next((data[f] for f in ep.code_fields if data.get(f)), None),
            "email": next((data[f] for f in ep.email_fields if data.get(f)), None),
        }
    except (requests.RequestException, ValueError):
        log.debug("Netflix endpoint %s failed", ep.path, exc_info=True)
        return None


def _query_netflix_upstream(bk: str) -> dict[str, Any]:
    result = _empty_netflix_result()
    headers = {
        "accept": "application/json",
        "referer": f"https://tv.ostories.me/?subscriptionId={bk}",
        "user-agent": "Mozilla/5.0",
        "x-api-key": bk,
    }
    deadline = settings.netflix_timeout * 2 + 2
    futures = [(ep, _netflix_pool.submit(_fetch_netflix, ep, headers)) for ep in NETFLIX_ENDPOINTS]
    done, pending = futures_wait([f for _, f in futures], timeout=deadline)
    for future in pending:
        future.cancel()
    for ep, future in futures:
        if future not in done:
            log.warning("Netflix endpoint %s timed out", ep.path)
            continue
        try:
            out = future.result()
        except Exception:
            log.warning("Netflix endpoint %s crashed", ep.path, exc_info=True)
            continue
        if out:
            result[ep.key] = out["code"]
            if not result["email"]:
                result["email"] = out["email"]
    for key in ("signin_code", "temp_code", "login_code"):
        match = URL_PATTERN.search(str(result.get(key) or ""))
        if match:
            result["approval_url"] = match.group(1)
    return result


def _get_netflix_cached(bk: str) -> dict[str, Any]:
    ttl = settings.netflix_cache_ttl
    if ttl <= 0:
        return _query_netflix_upstream(bk)

    now = time.monotonic()
    with _netflix_cache_lock:
        cached = _netflix_cache.get(bk)
        if cached and now < cached[1]:
            return copy.deepcopy(cached[2])
        inflight = _netflix_inflight.get(bk)
        if inflight is None:
            inflight = threading.Event()
            _netflix_inflight[bk] = inflight
            is_owner = True
        else:
            is_owner = False

    if not is_owner:
        inflight.wait(timeout=settings.netflix_timeout * 2 + 3)
        with _netflix_cache_lock:
            cached = _netflix_cache.get(bk)
            if cached:
                return copy.deepcopy(cached[2])
        return _empty_netflix_result()

    try:
        result = _query_netflix_upstream(bk)
        done_at = time.monotonic()
        with _netflix_cache_lock:
            if len(_netflix_cache) >= _NETFLIX_CACHE_MAX:
                oldest = sorted(_netflix_cache.items(), key=lambda kv: kv[1][1])[:100]
                for k, _ in oldest:
                    _netflix_cache.pop(k, None)
            if _has_netflix_data(result):
                _netflix_cache[bk] = (done_at, done_at + ttl, copy.deepcopy(result))
                return result
            prev = _netflix_cache.get(bk)
            if prev and _has_netflix_data(prev[2]) and (done_at - prev[0]) < settings.netflix_stale_ttl:
                _netflix_cache[bk] = (prev[0], done_at + 3, prev[2])
                return copy.deepcopy(prev[2])
            _netflix_cache[bk] = (done_at, done_at + 2, copy.deepcopy(result))
            return result
    finally:
        with _netflix_cache_lock:
            _netflix_inflight.pop(bk, None)
            inflight.set()


@app.route("/get-netflix", methods=["GET"])
@rate_limited(netflix_rl)
def get_netflix():
    sub_id = clean_sub_id(request.args.get("sub_id"))
    if not sub_id or not SAFE_ID_PATTERN.fullmatch(sub_id):
        return error("Invalid ID", 400)
    if sub_id in {blocked_id(b) for b in load_blocked()}:
        return jsonify({"status": "blocked", "message": "انتهت صلاحية هذا الرابط."}), 403

    bk = str(load_mappings().get(sub_id, sub_id))
    return jsonify(_get_netflix_cached(bk))


# --------------------------------------------------------------------------- #
# Disney (legacy IMAP alias endpoint)
# --------------------------------------------------------------------------- #
@lru_cache(maxsize=4)
def _disney_alias_pattern(account: str) -> re.Pattern[str]:
    local, _, domain = account.partition("@")
    return re.compile(rf"{re.escape(local)}\+[a-z0-9._-]{{1,64}}@{re.escape(domain)}", re.I)


@app.route("/get-disney", methods=["POST"])
@rate_limited(disney_rl)
def fetch_disney_code():
    if not settings.disney_configured:
        return error("الخدمة غير مفعّلة.", 503)
    body = request.get_json(silent=True)
    target_email = str((body if isinstance(body, dict) else {}).get("email", "")).strip().lower()
    if not _disney_alias_pattern(settings.disney_email_account.lower()).fullmatch(target_email):
        return error("إيميل غير صالح.", 400)
    try:
        with imap_session(settings.disney_email_account, settings.disney_email_password) as mail:
            st, _ = mail.select("INBOX")
            if st == "OK":
                st, data = mail.search(None, f'(TO "{target_email}" FROM "MyDisney")')
                if st == "OK" and data and data[0]:
                    latest_id = data[0].split()[-1]
                    st, msg_data = mail.fetch(latest_id, "(RFC822)")
                    if st == "OK":
                        for part in msg_data:
                            if not isinstance(part, tuple):
                                continue
                            plain, html = extract_message_texts(message_from_bytes(part[1]))
                            for text in (plain, html):
                                match = DISNEY_CODE_PATTERN.search(text)
                                if match:
                                    mail.store(latest_id, "+FLAGS", "\\Deleted")
                                    mail.expunge()
                                    return jsonify({"status": "success", "code": match.group(0)})
                    return jsonify({"status": "error", "message": "لم يتم التعرف على الكود."})
    except IMAP_ERRORS:
        log.warning("Disney IMAP lookup failed", exc_info=True)
        return error("تعذر الاتصال بالبريد.", 500)
    return jsonify({"status": "error", "message": "لم يتم العثور على رسالة."})


# --------------------------------------------------------------------------- #
# YouTube
# --------------------------------------------------------------------------- #
@app.route("/api/yt/<token>", methods=["GET"])
def youtube_magic_link_api(token: str):
    if request.method == "HEAD":
        return ("", 204)
    if not settings.youtube_configured:
        return error("الخدمة غير مفعّلة", 503)
    ip = client_ip()
    if yt_limiter.is_limited(ip):
        return error("محاولات كثيرة، حاول لاحقاً.", 429, _retry_after(yt_limiter))
    try:
        valid = bool(TOKEN_PATTERN.fullmatch(token)) and claim_yt_token(token)
    except sqlite3.Error:
        log.exception("YouTube DB error while claiming token")
        return error("Internal server error", 500)
    if not valid:
        yt_limiter.record(ip)
        return error("الرابط محروق أو غير صحيح", 403)
    return jsonify({
        "status": "success",
        "email": settings.youtube_email,
        "password": settings.youtube_pass,
        "secret": settings.youtube_secret,
    })


@app.route("/admin/youtube/list", methods=["POST"])
@admin_required("رمز المرور غير صحيح")
def admin_list_yt_links(data: dict):
    with yt_db() as conn:
        rows = conn.execute("SELECT token, used FROM links ORDER BY rowid DESC LIMIT ?", (YT_LIST_LIMIT,)).fetchall()
    return jsonify({
        "status": "success",
        "links": [{"token": r["token"], "used": bool(r["used"]), "url": f"{settings.yt_link_base}{r['token']}"} for r in rows],
    })


@app.route("/admin/youtube/generate_bulk", methods=["POST"])
@admin_required("رمز المرور غير صحيح")
def admin_generate_bulk_links(data: dict):
    try:
        count = max(1, min(int(data.get("count", 1)), MAX_BULK_LINKS))
    except (TypeError, ValueError):
        return error("عدد غير صالح", 400)
    return jsonify({"status": "success", "links": [f"{settings.yt_link_base}{t}" for t in create_yt_tokens(count)]})


# --------------------------------------------------------------------------- #
# Admin: Netflix link management
# --------------------------------------------------------------------------- #
@app.route("/admin/revoke-and-issue", methods=["POST"])
@admin_required("غير مصرح")
def admin_revoke_and_issue(data: dict):
    current_sub = clean_sub_id(data.get("sub_id", ""))
    if not current_sub or not SAFE_ID_PATTERN.fullmatch(current_sub):
        return error("الرابط مطلوب", 400)
    new_sub_id = str(uuid.uuid4())
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %I:%M %p")
    # Write mapping first so a replacement is always valid before blocking the old ID.
    with mappings_store.transaction() as mappings:
        original_target = mappings.get(current_sub, current_sub)
        mappings[new_sub_id] = original_target
    with blocked_store.transaction() as blocked:
        blocked[:] = [b for b in blocked if blocked_id(b) != current_sub]
        blocked.insert(0, {"id": current_sub, "date": stamp})
    return jsonify({
        "status": "success",
        "new_sub_id": new_sub_id,
        "new_link": f"{settings.otp_link_base}{new_sub_id}",
        "blocked": blocked,
        "synced": settings.github_configured,
    })


@app.route("/admin/unblock", methods=["POST"])
@admin_required("غير مصرح")
def admin_unblock(data: dict):
    target_id = clean_sub_id(data.get("sub_id", ""))
    if not target_id or not SAFE_ID_PATTERN.fullmatch(target_id):
        return error("الرابط مطلوب", 400)
    with blocked_store.transaction() as blocked:
        blocked[:] = [b for b in blocked if blocked_id(b) != target_id]
    return jsonify({
        "status": "success",
        "message": "تمت استعادة الصلاحية",
        "blocked": blocked,
        "synced": settings.github_configured,
    })


@app.route("/admin/list-blocked", methods=["POST"])
@admin_required("رمز المرور غير صحيح")
def admin_list_blocked(data: dict):
    return jsonify({"status": "success", "blocked": load_blocked(), "synced": settings.github_configured})


@app.route("/admin/backup", methods=["POST"])
@admin_required("غير مصرح")
def admin_backup(data: dict):
    if settings.github_configured:
        mappings_store.push_current_to_remote()
        blocked_store.push_current_to_remote()
    name = snapshot_data()
    if not name:
        return error("فشل النسخ الاحتياطي", 500)
    return jsonify({"status": "success", "snapshot": name, "synced": settings.github_configured})


@app.route("/", methods=["GET"])
def health_check():
    return jsonify({
        "status": "active",
        "service": "Elevaraa Core Unified API",
        "github_sync": settings.github_configured,
        "github_synced": mappings_store.is_remote_synced and blocked_store.is_remote_synced,
    })


# --------------------------------------------------------------------------- #
# Startup diagnostics & initial GitHub sync
# --------------------------------------------------------------------------- #
def _startup_checks() -> None:
    for name, ok in (
        ("admin", settings.admin_configured), ("osn", settings.osn_configured),
        ("disney", settings.disney_configured), ("youtube", settings.youtube_configured),
    ):
        if not ok:
            log.warning("Service '%s' is not configured and will return 503", name)
    if "*" in settings.allowed_origins:
        log.warning("ALLOWED_ORIGINS is '*'. Restrict it to your frontend domain in production.")
    if settings.admin_configured and len(settings.admin_password) < 12:
        log.warning("ADMIN_PASSWORD is short; use at least 12 characters.")
    if _env_int("WEB_CONCURRENCY", 1) > 1:
        log.warning(
            "WEB_CONCURRENCY > 1: rate limiters, OTP cache and the Telegram watcher are per-process. "
            "Run gunicorn with -w 1 and --threads instead."
        )
    if not os.access(settings.data_dir, os.W_OK):
        log.error("DATA_DIR %s is not writable - data will NOT be saved!", settings.data_dir)
    if settings.github_configured:
        log.info("GitHub sync enabled -> %s (branch: %s)", settings.github_repo, settings.github_branch or "default")
        mappings_store.sync_from_remote(force=True)
        blocked_store.sync_from_remote(force=True)
    elif settings.data_dir in (".", ""):
        log.warning("GITHUB_TOKEN not set and DATA_DIR is ephemeral; data will be lost on restart.")
    _cleanup_stale_tmp(settings.data_dir)


_startup_checks()
start_backup_thread()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=_env_int("PORT", 5000))
