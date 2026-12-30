#!/usr/bin/env python3
"""
CoinMarketCap Cryptocurrency Tracker v12.4

Production-oriented single-process CMC price poller.

Key improvements over v10:
- Correctly counts EVERY real HTTP attempt, including retryable responses.
- Separates HTTP/request metrics from logical operation metrics.
- Correctly classifies CMC structured errors, including errors returned with HTTP 200.
- Treats temporary rate-limit/server errors as retryable and permanent auth/plan/input
  errors as non-retryable.  Daily/monthly quota exhaustion is not hammered forever.
- Uses CMC numeric IDs optionally; symbols remain supported for convenience.
- Supports partial responses without losing valid symbols.
- Does not write stale/invalid cache entries back unless cache changed.
- Atomic cache writes use a unique temp file, fsync and directory fsync where supported.
- Fixed-rate polling uses a monotonic schedule and avoids cumulative drift.
- Retry waits are interruptible and honor Retry-After with a configured cap.
- Circuit breaker has CLOSED / OPEN / HALF_OPEN states with a single probe.
- Transport failures recreate the requests.Session.
- Adaptive interval increases after failures and decays toward the target after success.
- JSON mode keeps stdout machine-readable; logs go to stderr.
- Stronger CLI/environment validation and cleaner shutdown.
- Implements numeric CMC ID queries end-to-end instead of merely accepting --ids.
- Handles multiple CMC response shapes and fixes overdue fixed-rate scheduling.
- Rejects materially future-dated cache timestamps.
- Does not follow redirects with an API-key-bearing request.
- Retries transient 5xx responses (including CDN-generated errors).
- Limits circuit-breaker recovery probes to one actual HTTP attempt.
- Checks structured CMC errors even when returned with a non-2xx status.
- Validates returned asset identities before using their prices.

Additional improvements in v12.3:
- Keeps ID-based cache entries separate from ambiguous symbol-based entries.
- Restores ID-mode cached fallbacks and checks quote age before every comparison.
- Preserves JSON decimal precision and retries malformed nonempty quote responses.
- Honors capped Retry-After consistently and clears connection pools before retries.
- Rejects cache/log path collisions and avoids logging raw transport error details.

Additional improvements in v12.4:
- Handles malformed error codes and deeply nested corrupt cache files.
- Preserves retry backoff alongside server-provided minimum delays.
- Checks rotating-log backup aliases and safely handles literal cache filenames.
- Avoids raw fatal exception tracebacks and improves session cleanup.

Required environment variable:
    CMC_API_KEY

The default endpoint is the legacy v1 endpoint retained for compatibility. CMC's
current documentation recommends /v3/cryptocurrency/quotes/latest for new clients.
If using v3, prefer --ids because CMC documents IDs as the safest identifier.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import random
import signal
import sys
import tempfile
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, DecimalException, InvalidOperation, ROUND_HALF_UP
from email.utils import parsedate_to_datetime
from enum import Enum
from itertools import chain
from logging.handlers import RotatingFileHandler
from pathlib import Path
from statistics import fmean
from typing import Any, Iterator, Mapping, Sequence, TypeAlias
from urllib.parse import urlparse

import requests
from requests import Response, Session
from requests.adapters import HTTPAdapter
from requests.exceptions import RequestException

APP_NAME = "cmc-tracker"
APP_VERSION = "12.4"
DEFAULT_API_URL = "https://pro-api.coinmarketcap.com/v1/cryptocurrency/quotes/latest"
DEFAULT_CACHE_FILE = "cmc_price_cache.json"
DEFAULT_LOG_FILE = "cmc_tracker.log"
RETRYABLE_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})
PERMANENT_AUTH_STATUS = frozenset({401, 403})
Identifier: TypeAlias = str | int
TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
FALSE_VALUES = frozenset({"0", "false", "no", "off"})
# CMC's current docs list these structured errors as quota/rate-limit errors.
RETRYABLE_CMC_CODES = frozenset({1008, 1011})  # Per-minute / per-IP limits.
PERMANENT_CMC_CODES = frozenset({
    1001, 1002, 1003, 1004, 1005, 1006, 1007, 1009, 1010,
})


class ConfigError(ValueError):
    pass


class RetryableError(RuntimeError):
    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class PermanentAPIError(RuntimeError):
    pass


@dataclass(slots=True)
class Config:
    api_key: str = field(repr=False)
    api_url: str = DEFAULT_API_URL
    default_symbols: tuple[str, ...] = ("BTC",)
    default_ids: tuple[int, ...] = ()
    default_convert: str = "USD"
    default_interval: float = 60.0
    min_interval: float = 5.0
    max_interval: float = 3600.0
    interval_step: float = 5.0
    connect_timeout: float = 5.0
    read_timeout: float = 15.0
    max_retries: int = 5
    backoff_factor: float = 1.5
    max_backoff: float = 60.0
    max_retry_after: float = 3600.0
    failure_threshold: int = 5
    recovery_time: float = 120.0
    session_refresh_every: int = 500
    metrics_window: int = 100
    adaptive_interval: bool = True
    health_log_every: int = 10
    cache_file: Path = Path(DEFAULT_CACHE_FILE)
    cache_max_age: float = 86400.0
    cache_prune_age: float = 30 * 86400.0
    log_file: Path = field(default_factory=lambda: Path(DEFAULT_LOG_FILE))
    max_log_size: int = 10 * 1024 * 1024
    backup_count: int = 5
    jitter_mode: str = "full"
    proxy_url: str | None = field(default=None, repr=False)
    verify_tls: bool = True

    @property
    def timeout(self) -> tuple[float, float]:
        return self.connect_timeout, self.read_timeout

    def validate(self, *, require_api_key: bool = True) -> None:
        if require_api_key and not self.api_key:
            raise ConfigError("Missing environment variable: CMC_API_KEY")
        try:
            parsed = urlparse(self.api_url)
            if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                    or parsed.username is not None or parsed.password is not None
                    or parsed.fragment):
                raise ValueError
            parsed.port  # Validate the port before requests sees the URL.
        except ValueError as exc:
            raise ConfigError("CMC_API_URL must be a valid http(s) URL without credentials or fragment") from exc
        floats = {
            "default_interval": self.default_interval,
            "min_interval": self.min_interval,
            "max_interval": self.max_interval,
            "interval_step": self.interval_step,
            "connect_timeout": self.connect_timeout,
            "read_timeout": self.read_timeout,
            "backoff_factor": self.backoff_factor,
            "max_backoff": self.max_backoff,
            "max_retry_after": self.max_retry_after,
            "recovery_time": self.recovery_time,
            "cache_max_age": self.cache_max_age,
            "cache_prune_age": self.cache_prune_age,
        }
        for name, value in floats.items():
            if not math.isfinite(value) or value <= 0:
                raise ConfigError(f"{name} must be finite and > 0")
        ints = {
            "max_retries": self.max_retries,
            "failure_threshold": self.failure_threshold,
            "session_refresh_every": self.session_refresh_every,
            "metrics_window": self.metrics_window,
            "health_log_every": self.health_log_every,
            "max_log_size": self.max_log_size,
        }
        for name, value in ints.items():
            if value < 1:
                raise ConfigError(f"{name} must be >= 1")
        if self.backup_count < 0:
            raise ConfigError("backup_count cannot be negative")
        if self.min_interval > self.max_interval:
            raise ConfigError("min_interval cannot exceed max_interval")
        if not self.min_interval <= self.default_interval <= self.max_interval:
            raise ConfigError("default_interval must be within min_interval and max_interval")
        if self.jitter_mode not in {"none", "full", "equal"}:
            raise ConfigError("jitter_mode must be one of: none, full, equal")
        if self.proxy_url:
            try:
                proxy = urlparse(self.proxy_url)
                if proxy.scheme.lower() not in {"http", "https", "socks4", "socks4a", "socks5", "socks5h"} or not proxy.hostname:
                    raise ValueError
                proxy.port
            except ValueError as exc:
                raise ConfigError("CMC_PROXY_URL must be a valid HTTP(S) or SOCKS proxy URL") from exc
        if not require_api_key:
            return  # CLI paths may still override the environment defaults.
        # Rotating logs must never overwrite the cache, including on rollover.
        cache_path = self.cache_file.resolve()
        log_path = self.log_file.resolve()
        if (cache_path == log_path or
                (cache_path.parent == log_path.parent and
                 cache_path.name.startswith(log_path.name + ".") and
                 cache_path.name[len(log_path.name) + 1:].isdigit())):
            raise ConfigError("Cache file must differ from the log file and its backups")
        if cache_path.exists():
            for candidate in chain((self.log_file,), (
                self.log_file.with_name(f"{self.log_file.name}.{i}")
                for i in range(1, self.backup_count + 1)
            )):
                if candidate.exists() and cache_path.samefile(candidate):
                    raise ConfigError("Cache and log files or backups refer to the same file")


def env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    value = raw.strip().lower()
    if value in TRUE_VALUES:
        return True
    if value in FALSE_VALUES:
        return False
    raise ConfigError(f"{name} must be boolean")


def env_int(name: str, default: int, minimum: int | None = None) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer") from exc
    if minimum is not None and value < minimum:
        raise ConfigError(f"{name} must be >= {minimum}")
    return value


def env_float(name: str, default: float, minimum: float | None = None) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number") from exc
    if not math.isfinite(value):
        raise ConfigError(f"{name} must be finite")
    if minimum is not None and value < minimum:
        raise ConfigError(f"{name} must be >= {minimum}")
    return value


def load_config() -> Config:
    cfg = Config(
        api_key=os.getenv("CMC_API_KEY", "").strip(),
        api_url=os.getenv("CMC_API_URL", DEFAULT_API_URL).strip(),
        default_interval=env_float("CMC_INTERVAL", 60.0, 0.001),
        min_interval=env_float("CMC_MIN_INTERVAL", 5.0, 0.001),
        max_interval=env_float("CMC_MAX_INTERVAL", 3600.0, 0.001),
        interval_step=env_float("CMC_INTERVAL_STEP", 5.0, 0.001),
        connect_timeout=env_float("CMC_CONNECT_TIMEOUT", 5.0, 0.001),
        read_timeout=env_float("CMC_READ_TIMEOUT", 15.0, 0.001),
        max_retries=env_int("CMC_MAX_RETRIES", 5, 1),
        backoff_factor=env_float("CMC_BACKOFF_FACTOR", 1.5, 0.001),
        max_backoff=env_float("CMC_MAX_BACKOFF", 60.0, 0.001),
        max_retry_after=env_float("CMC_MAX_RETRY_AFTER", 3600.0, 0.001),
        failure_threshold=env_int("CMC_FAILURE_THRESHOLD", 5, 1),
        recovery_time=env_float("CMC_RECOVERY_TIME", 120.0, 0.001),
        session_refresh_every=env_int("CMC_SESSION_REFRESH_EVERY", 500, 1),
        metrics_window=env_int("CMC_METRICS_WINDOW", 100, 1),
        adaptive_interval=env_bool("CMC_ADAPTIVE_INTERVAL", True),
        health_log_every=env_int("CMC_HEALTH_LOG_EVERY", 10, 1),
        cache_file=Path(os.getenv("CMC_CACHE_FILE", DEFAULT_CACHE_FILE)).expanduser(),
        cache_max_age=env_float("CMC_CACHE_MAX_AGE", 86400.0, 0.001),
        cache_prune_age=env_float("CMC_CACHE_PRUNE_AGE", 30 * 86400.0, 0.001),
        log_file=Path(os.getenv("CMC_LOG_FILE", DEFAULT_LOG_FILE)).expanduser(),
        max_log_size=env_int("CMC_MAX_LOG_SIZE", 10 * 1024 * 1024, 1),
        backup_count=env_int("CMC_LOG_BACKUPS", 5, 0),
        jitter_mode=os.getenv("CMC_JITTER_MODE", "full").strip().lower(),
        proxy_url=os.getenv("CMC_PROXY_URL", "").strip() or None,
        verify_tls=env_bool("CMC_VERIFY_TLS", True),
    )
    cfg.validate(require_api_key=False)
    return cfg


class ColorFormatter(logging.Formatter):
    COLORS = {
        logging.DEBUG: "\033[90m",
        logging.INFO: "\033[96m",
        logging.WARNING: "\033[93m",
        logging.ERROR: "\033[91m",
        logging.CRITICAL: "\033[95m",
    }
    RESET = "\033[0m"

    def __init__(self, fmt: str, stream: object) -> None:
        super().__init__(fmt)
        self.stream = stream

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        if not getattr(self.stream, "isatty", lambda: False)() or os.getenv("NO_COLOR"):
            return text
        return f"{self.COLORS.get(record.levelno, '')}{text}{self.RESET}"


def setup_logging(cfg: Config, level: str, *, stderr: bool) -> logging.Logger:
    logger = logging.getLogger(APP_NAME)
    logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    logger.propagate = False
    for handler in logger.handlers[:]:
        logger.removeHandler(handler)
        handler.close()
    cfg.log_file.parent.mkdir(parents=True, exist_ok=True)
    fmt = "%(asctime)s | %(levelname)-8s | %(message)s"
    fh = RotatingFileHandler(
        cfg.log_file, maxBytes=cfg.max_log_size, backupCount=cfg.backup_count, encoding="utf-8"
    )
    fh.setFormatter(logging.Formatter(fmt))
    stream = sys.stderr if stderr else sys.stdout
    sh = logging.StreamHandler(stream)
    sh.setFormatter(ColorFormatter(fmt, stream))
    logger.addHandler(fh)
    logger.addHandler(sh)
    return logger


@dataclass(frozen=True, slots=True)
class MetricsSnapshot:
    operations_ok: int
    operations_failed: int
    requests: int
    success_rate: float
    avg_latency: float
    p95_latency: float


class Metrics:
    def __init__(self, window: int) -> None:
        self._lock = threading.Lock()
        self._ok = 0
        self._failed = 0
        self._requests = 0
        self._latencies: deque[float] = deque(maxlen=max(1, window))

    def record_request(self, latency: float) -> None:
        with self._lock:
            self._requests += 1
            self._latencies.append(max(0.0, latency))

    def record_operation(self, success: bool) -> None:
        with self._lock:
            if success:
                self._ok += 1
            else:
                self._failed += 1

    def snapshot(self) -> MetricsSnapshot:
        with self._lock:
            values = sorted(self._latencies)
            total = self._ok + self._failed
            idx = max(0, math.ceil(len(values) * 0.95) - 1) if values else 0
            return MetricsSnapshot(
                self._ok,
                self._failed,
                self._requests,
                self._ok / total * 100.0 if total else 0.0,
                fmean(values) if values else 0.0,
                values[idx] if values else 0.0,
            )

    def summary(self) -> str:
        s = self.snapshot()
        return (
            f"success={s.success_rate:.1f}% avg={s.avg_latency:.2f}s "
            f"p95={s.p95_latency:.2f}s ops_ok={s.operations_ok} "
            f"ops_fail={s.operations_failed} requests={s.requests}"
        )


class CircuitState(str, Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitBreaker:
    def __init__(self, threshold: int, recovery_time: float) -> None:
        self.threshold = threshold
        self.recovery_time = recovery_time
        self._lock = threading.Lock()
        self._failures = 0
        self._state = CircuitState.CLOSED
        self._opened_at = 0.0
        self._probe_in_flight = False

    def acquire(self) -> tuple[bool, float]:
        now = time.monotonic()
        with self._lock:
            if self._state is CircuitState.CLOSED:
                return True, 0.0
            if self._state is CircuitState.OPEN:
                remaining = self.recovery_time - (now - self._opened_at)
                if remaining > 0:
                    return False, remaining
                self._state = CircuitState.HALF_OPEN
                self._probe_in_flight = False
            if self._probe_in_flight:
                return False, self.recovery_time
            self._probe_in_flight = True
            return True, 0.0

    def success(self) -> None:
        with self._lock:
            self._failures = 0
            self._state = CircuitState.CLOSED
            self._probe_in_flight = False

    def failure(self) -> None:
        now = time.monotonic()
        with self._lock:
            self._probe_in_flight = False
            self._failures += 1
            if self._state is CircuitState.HALF_OPEN or self._failures >= self.threshold:
                self._state = CircuitState.OPEN
                self._opened_at = now

    def cancel_probe(self) -> None:
        with self._lock:
            self._probe_in_flight = False

    def snapshot(self) -> tuple[CircuitState, int]:
        with self._lock:
            return self._state, self._failures


@dataclass(frozen=True, slots=True)
class PricePoint:
    symbol: str
    convert: str
    price: Decimal
    fetched_at: str
    asset_id: int | None = None


class PriceCache:
    VERSION = 3

    def __init__(self, path: Path, logger: logging.Logger) -> None:
        self.path = path
        self.logger = logger
        self._lock = threading.Lock()

    def _cleanup_temps(self) -> None:
        try:
            # Another tracker process may still be writing its own temporary file.
            # Only remove old leftovers, never a potentially active writer's file.
            cutoff = time.time() - 86400
            prefix = f".{self.path.name}."
            for p in self.path.parent.iterdir():
                if not p.name.startswith(prefix) or not p.name.endswith(".tmp"):
                    continue
                try:
                    if p.is_file() and p.stat().st_mtime < cutoff:
                        p.unlink()
                except OSError:
                    pass
        except OSError:
            pass

    def load(self) -> dict[str, PricePoint]:
        with self._lock:
            self._cleanup_temps()
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                return {}
            except (OSError, ValueError, RecursionError) as exc:
                self.logger.warning("Ignoring unreadable cache %s: %s", self.path, exc)
                return {}
            if not isinstance(raw, Mapping) or raw.get("version") != self.VERSION:
                self.logger.warning("Ignoring cache with unsupported schema: %s", self.path)
                return {}
            items = raw.get("prices", {})
            if not isinstance(items, Mapping):
                return {}
            out: dict[str, PricePoint] = {}
            for key, item in items.items():
                if not isinstance(key, str) or not isinstance(item, Mapping):
                    continue
                try:
                    symbol = item["symbol"]
                    convert = item["convert"]
                    fetched_at = item["fetched_at"]
                    if not all(isinstance(v, str) and v.strip() for v in (symbol, convert, fetched_at)):
                        continue
                    symbol, convert = symbol.upper(), convert.upper()
                    asset_id = item.get("asset_id")
                    if asset_id is not None and (type(asset_id) is not int or asset_id <= 0):
                        continue
                    price = Decimal(str(item["price"]))
                    if not price.is_finite() or price < 0:
                        continue
                    identifier = asset_id if asset_id is not None else symbol
                    if key != cache_key(identifier, convert) or parse_iso_age(fetched_at) is None:
                        continue
                    out[key] = PricePoint(symbol, convert, price, fetched_at, asset_id)
                except (KeyError, TypeError, ValueError, InvalidOperation):
                    continue
            return out

    def save(self, prices: Mapping[str, PricePoint]) -> None:
        payload = {
            "version": self.VERSION,
            "updated_at": utc_now_iso(),
            "prices": {
                k: {
                    **{name: value for name, value in asdict(v).items() if value is not None},
                    "price": str(v.price),
                }
                for k, v in sorted(prices.items())
            },
        }
        encoded = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            # mkstemp provides a unique name even when several processes share a cache.
            fd, name = tempfile.mkstemp(
                prefix=f".{self.path.name}.", suffix=".tmp", dir=self.path.parent
            )
            tmp = Path(name)
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                    fh.write(encoded)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, self.path)
                try:
                    dir_fd = os.open(str(self.path.parent), os.O_RDONLY)
                    try:
                        os.fsync(dir_fd)
                    finally:
                        os.close(dir_fd)
                except OSError:
                    pass
            finally:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass


@dataclass(frozen=True, slots=True)
class FetchResult:
    prices: dict[str, Decimal]
    missing_symbols: tuple[str, ...] = ()
    retry_after: float | None = None
    permanent_error: str | None = None
    request_count: int = 0
    transport_failed: bool = False
    circuit_open: bool = False
    id_symbols: dict[int, str] = field(default_factory=dict)


# ---------- helpers ----------


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def cache_key(symbol: Identifier, convert: str) -> str:
    # The prefix cannot collide with a valid CLI symbol. Legacy symbol keys
    # retain their original format and remain readable.
    label = f"id:{symbol}" if isinstance(symbol, int) else symbol
    return f"{label}/{convert}"


def parse_iso_age(timestamp: str) -> float | None:
    try:
        dt = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - dt).total_seconds()
        # A materially future-dated cache entry is corrupt or came from a bad clock.
        if age < -300.0:
            return None
        return max(0.0, age)
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None


def prune_cache(cache: dict[str, PricePoint], max_age: float) -> int:
    removed = 0
    for key, point in list(cache.items()):
        age = parse_iso_age(point.fetched_at)
        if age is None or age > max_age:
            cache.pop(key, None)
            removed += 1
    return removed


def create_session(cfg: Config) -> Session:
    s = requests.Session()
    s.trust_env = cfg.proxy_url is None
    s.headers.update({
        "Accept": "application/json",
        "Accept-Encoding": "gzip, deflate",
        "X-CMC_PRO_API_KEY": cfg.api_key,
        "User-Agent": f"{APP_NAME}/{APP_VERSION}",
    })
    adapter = HTTPAdapter(pool_connections=4, pool_maxsize=4, max_retries=0, pool_block=True)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    if cfg.proxy_url:
        s.proxies.update({"http": cfg.proxy_url, "https": cfg.proxy_url})
    return s


def compute_backoff(attempt: int, cfg: Config) -> float:
    # Avoid enormous integer exponentiation for a misconfigured retry count.
    base = min(cfg.backoff_factor * (2.0 ** min(max(0, attempt - 1), 1023)), cfg.max_backoff)
    if cfg.jitter_mode == "full":
        return random.uniform(0.0, base)
    if cfg.jitter_mode == "equal":
        return base / 2 + random.uniform(0.0, base / 2)
    return base


def parse_retry_after(value: str | None, maximum: float) -> float | None:
    if not value:
        return None
    try:
        seconds = float(value.strip())
    except ValueError:
        try:
            dt = parsedate_to_datetime(value)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            seconds = (dt - datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            return None
    if not math.isfinite(seconds):
        return None
    return min(max(0.0, seconds), maximum)


def extract_error(payload: Mapping[str, Any]) -> tuple[int, str] | None:
    status = payload.get("status")
    if not isinstance(status, Mapping):
        return None
    raw_code = status.get("error_code", 0)
    if type(raw_code) is int:
        code = raw_code
    elif isinstance(raw_code, str):
        try:
            code = int(raw_code)
        except ValueError:
            code = -1
    else:
        code = -1
    if code == 0:
        return None
    return code, str(status.get("error_message") or f"CMC error {code}")


def check_cmc_error(
    payload: Mapping[str, Any], retry_after: float | None = None, *,
    http_status: int | None = None,
) -> None:
    error = extract_error(payload)
    if error is None:
        return
    code, message = error
    detail = f"CMC {code}: {message}"
    if code in RETRYABLE_CMC_CODES:
        # CMC minute limits normally reset after 60 seconds. Without a
        # Retry-After header, a generic 1-2 second backoff can exhaust credits.
        delay = 60.0 if retry_after is None else retry_after
        raise RetryableError(detail, delay)
    # Daily/monthly quota exhaustion, auth and plan errors need operator action
    # or a quota reset; do not endlessly retry HTTP 429 for these codes.
    if code in PERMANENT_CMC_CODES:
        raise PermanentAPIError(detail)
    # Unknown structured errors on transient HTTP responses can be generated
    # by gateways, rather than CMC. Known permanent CMC errors still win.
    if http_status is not None and (http_status in RETRYABLE_STATUS or 500 <= http_status < 600):
        raise RetryableError(f"HTTP {http_status}: {detail}", retry_after)
    if code == -1 and (http_status is None or 200 <= http_status < 300):
        raise RetryableError("Malformed CMC error code", retry_after)
    raise PermanentAPIError(f"Unrecognized {detail}")


def _matching_data_items(
    data: Mapping[str, Any], identifier: Identifier
) -> Iterator[Mapping[str, Any]]:
    """Yield matching CMC items, including alternatives in symbol-keyed lists.

    A matching dictionary key alone is not sufficient evidence: CMC endpoints
    may key results by either symbol or ID, and a malformed/mismatched item
    must never silently populate the cache under another requested asset.
    """
    key = str(identifier)
    seen: set[int] = set()

    def matches(item: Mapping[str, Any], *, direct: bool) -> bool:
        if isinstance(identifier, int):
            item_id = item.get("id")
            if item_id is None:
                return direct  # Compatibility with minimal, ID-keyed responses.
            if type(item_id) is int:
                return item_id == identifier
            if isinstance(item_id, str) and item_id.isascii() and item_id.isdigit():
                return item_id.lstrip("0") == str(identifier)
            return False
        symbol = item.get("symbol")
        return (direct and symbol is None) or (
            isinstance(symbol, str) and symbol.strip().upper() == identifier.upper()
        )

    # Prefer the requested key, but do not accept items identifying a different coin.
    # The fallback scan supports endpoint versions that choose different data keys.
    for direct, raw in chain(((True, data.get(key)),), ((False, v) for v in data.values())):
        items = raw if isinstance(raw, list) else (raw,)
        for item in items:
            if not isinstance(item, Mapping) or id(item) in seen:
                continue
            seen.add(id(item))
            if matches(item, direct=direct):
                yield item


def parse_prices(
    payload: Mapping[str, Any], identifiers: Sequence[Identifier], convert: str,
    *, matched_ids: dict[int, str] | None = None,
) -> tuple[dict[str, Decimal], tuple[str, ...]]:
    check_cmc_error(payload)

    data = payload.get("data")
    if not isinstance(data, Mapping):
        raise RetryableError("API response has no valid data object")

    prices: dict[str, Decimal] = {}
    missing: list[str] = []
    for identifier in identifiers:
        label = str(identifier)
        found = False
        for item in _matching_data_items(data, identifier):
            try:
                raw_symbol = item.get("symbol")
                if raw_symbol is None:
                    raw_symbol = label
                if not isinstance(raw_symbol, str):
                    continue
                symbol = raw_symbol.strip().upper()
                if not symbol or not symbol.isprintable():
                    continue
                quote = item["quote"]
                if not isinstance(quote, Mapping):
                    continue
                quote_item = quote.get(convert)
                if quote_item is None:
                    # Be tolerant of case differences in custom/older endpoints.
                    quote_item = next(
                        (v for k, v in quote.items() if str(k).upper() == convert), None
                    )
                if not isinstance(quote_item, Mapping):
                    continue
                value = Decimal(str(quote_item["price"]))
                if not value.is_finite() or value < 0:
                    continue
            except (KeyError, TypeError, ValueError, InvalidOperation):
                continue
            # Different CMC IDs can legitimately share a symbol. Never silently
            # replace an earlier price with another asset's quote.
            if isinstance(identifier, int) and symbol in prices:
                raise PermanentAPIError(
                    f"Multiple requested IDs use symbol {symbol!r}; "
                    "query these IDs separately to avoid ambiguous cache keys"
                )
            prices[symbol] = value
            if isinstance(identifier, int) and matched_ids is not None:
                matched_ids[identifier] = symbol
            found = True
            break
        if not found:
            missing.append(label)
    if not prices:
        detail = f"No valid price data for: {', '.join(map(str, identifiers))}"
        if data:
            # A nonempty but malformed response is not proof of invalid input.
            raise RetryableError(detail)
        raise PermanentAPIError(detail)
    return prices, tuple(missing)


def decode_response(
    response: Response,
    identifiers: Sequence[Identifier],
    convert: str,
    cfg: Config,
    *, matched_ids: dict[int, str] | None = None,
) -> tuple[dict[str, Decimal], tuple[str, ...]]:
    retry_after = parse_retry_after(response.headers.get("Retry-After"), cfg.max_retry_after)
    status = response.status_code
    if status == 429 and retry_after is None:
        # Even without a CMC error code, rate-limit responses should not be
        # retried in a tight exponential-backoff loop.
        retry_after = min(60.0, cfg.max_retry_after)

    # A quota/plan failure can arrive with HTTP 429, 5xx or even 200. Inspect
    # structured errors before applying the generic HTTP status classification.
    payload: Any = None
    try:
        payload = response.json(parse_float=Decimal)
    except (ValueError, DecimalException, RecursionError) as exc:
        if status == 429:
            raise RetryableError("HTTP 429: invalid JSON response", retry_after) from exc
        if 200 <= status < 300:
            raise RetryableError("Invalid JSON response", retry_after) from exc
    if isinstance(payload, Mapping):
        check_cmc_error(payload, retry_after, http_status=status)

    # CDN/proxy errors (e.g. 520/522/524) should not terminate the poller.
    if status in RETRYABLE_STATUS or 500 <= status < 600:
        raise RetryableError(f"HTTP {status}", retry_after)
    if status in PERMANENT_AUTH_STATUS:
        raise PermanentAPIError(f"HTTP {status}: check API key and plan permissions")
    if status == 402:
        raise PermanentAPIError("HTTP 402: CMC account/payment/plan activation problem")
    if not 200 <= status < 300:
        # Unstructured bodies may contain echoed credentials or proxy diagnostics.
        raise PermanentAPIError(f"HTTP {status}: unexpected non-success response")
    if not isinstance(payload, Mapping):
        raise RetryableError("Unexpected JSON root type", retry_after)
    try:
        return parse_prices(payload, identifiers, convert, matched_ids=matched_ids)
    except RetryableError as exc:
        if exc.retry_after is None:
            exc.retry_after = retry_after
        raise


def interruptible_wait(stop_event: threading.Event, seconds: float) -> bool:
    # threading.wait raises OverflowError on very large configured delays.
    deadline = time.monotonic() + max(0.0, seconds)
    while not stop_event.is_set():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        if stop_event.wait(min(remaining, threading.TIMEOUT_MAX / 2)):
            return True
    return True


def safe_error_text(message: object, cfg: Config) -> str:
    text = str(message)
    if cfg.api_key:
        text = text.replace(cfg.api_key, "[redacted]")
    if cfg.proxy_url:
        text = text.replace(cfg.proxy_url, "[redacted proxy]")
    return " ".join(text.splitlines())[:1000]


# ---------- fetch ----------


def fetch_prices(
    session: Session,
    cfg: Config,
    identifiers: Sequence[Identifier],
    convert: str,
    breaker: CircuitBreaker,
    metrics: Metrics,
    logger: logging.Logger,
    stop_event: threading.Event,
    *,
    id_mode: bool,
) -> FetchResult:
    if stop_event.is_set():
        return FetchResult({})
    allowed, wait = breaker.acquire()
    if not allowed:
        logger.warning("Circuit breaker OPEN/HALF_OPEN; next probe in %.1fs", wait)
        return FetchResult({}, retry_after=wait, circuit_open=True)

    key = "id" if id_mode else "symbol"
    params = {key: ",".join(map(str, identifiers)), "convert": convert, "skip_invalid": "true"}
    requests_made = 0
    last_wait: float | None = None
    transport_failed = False

    # A HALF_OPEN probe must represent only one HTTP request. Running the full
    # retry loop would hammer a service that the breaker is testing for recovery.
    max_attempts = 1 if breaker.snapshot()[0] is CircuitState.HALF_OPEN else cfg.max_retries
    for attempt in range(1, max_attempts + 1):
        if stop_event.is_set():
            breaker.cancel_probe()
            return FetchResult({}, request_count=requests_made, transport_failed=transport_failed)

        started = time.perf_counter()
        try:
            response = session.get(
                cfg.api_url,
                params=params,
                timeout=cfg.timeout,
                verify=cfg.verify_tls,
                allow_redirects=False,  # Do not forward the API key to another host.
            )
        except RequestException as exc:
            requests_made += 1
            metrics.record_request(time.perf_counter() - started)
            transport_failed = True
            last_wait = compute_backoff(attempt, cfg)
            # Exception strings can contain proxy credentials and request URLs.
            logger.warning("Attempt %d/%d transport error: %s", attempt, max_attempts, type(exc).__name__)
            # Closing the adapters clears stale pools now, not only after all retries.
            session.close()
        else:
            latency = time.perf_counter() - started
            requests_made += 1
            metrics.record_request(latency)
            try:
                matched_ids: dict[int, str] = {}
                prices, missing = decode_response(
                    response, identifiers, convert, cfg, matched_ids=matched_ids
                )
            except PermanentAPIError as exc:
                metrics.record_operation(False)
                breaker.cancel_probe()
                detail = safe_error_text(exc, cfg)
                logger.error("Permanent API error: %s", detail)
                return FetchResult({}, permanent_error=detail, request_count=requests_made,
                                   transport_failed=transport_failed)
            except RetryableError as exc:
                last_wait = compute_backoff(attempt, cfg)
                if exc.retry_after is not None:
                    last_wait = max(last_wait, min(cfg.max_retry_after, max(0.0, exc.retry_after)))
                logger.warning("Attempt %d/%d failed: %s", attempt, max_attempts, safe_error_text(exc, cfg))
            else:
                metrics.record_operation(True)
                breaker.success()
                logger.debug(
                    "HTTP %s in %.3fs | credits=%s remaining=%s",
                    response.status_code,
                    latency,
                    response.headers.get("X-RateLimit-Credit-Count", "?"),
                    response.headers.get("X-RateLimit-Remaining", "?"),
                )
                return FetchResult(prices, missing, request_count=requests_made,
                                   transport_failed=transport_failed, id_symbols=matched_ids)
            finally:
                response.close()

        if attempt < max_attempts:
            logger.debug("Retrying after %.2fs", last_wait or 0.0)
            if interruptible_wait(stop_event, last_wait or 0.0):
                breaker.cancel_probe()
                return FetchResult({}, request_count=requests_made, transport_failed=transport_failed)

    metrics.record_operation(False)
    breaker.failure()
    return FetchResult({}, retry_after=last_wait, request_count=requests_made,
                       transport_failed=transport_failed)


# ---------- presentation ----------


def format_price(price: Decimal) -> str:
    absolute = price.copy_abs()
    if absolute >= Decimal("1"):
        quant = Decimal("0.01")
    elif absolute >= Decimal("0.01"):
        quant = Decimal("0.000001")
    else:
        quant = Decimal("0.0000000001")
    try:
        rounded = price.quantize(quant, rounding=ROUND_HALF_UP)
        if price and not rounded:
            return f"{price:.8g}"
        return f"{rounded:,f}"
    except DecimalException:
        return str(price)


def emit_prices(prices: Mapping[str, Decimal], previous: Mapping[str, Decimal], convert: str, logger: logging.Logger, json_output: bool) -> None:
    ts = utc_now_iso()
    if json_output:
        print(json.dumps({
            "timestamp": ts,
            "convert": convert,
            "prices": {k: str(v) for k, v in prices.items()},
        }, ensure_ascii=False, sort_keys=True), flush=True)
        return
    for symbol, price in prices.items():
        old = previous.get(symbol)
        delta = ""
        if old is not None and old != 0:
            try:
                pct = (price - old) / old * Decimal("100")
                arrow = "↑" if pct > 0 else "↓" if pct < 0 else "→"
                delta = f" ({arrow} {pct:+.3f}%)"
            except DecimalException:
                logger.debug("Price change outside decimal range for %s", symbol)
        logger.info("[%s/%s] %s %s%s", symbol, convert, format_price(price), convert, delta)


def log_cached_prices(identifiers: Sequence[Identifier], convert: str, cache: Mapping[str, PricePoint], cfg: Config, logger: logging.Logger) -> None:
    for identifier in identifiers:
        point = cache.get(cache_key(identifier, convert))
        symbol = str(identifier) if not isinstance(identifier, int) else f"ID {identifier}"
        if point is not None and isinstance(identifier, int):
            symbol = f"{point.symbol} ({symbol})"
        if point is None:
            logger.error("[%s/%s] No current or cached price", symbol, convert)
            continue
        age = parse_iso_age(point.fetched_at)
        stale = age is None or age > cfg.cache_max_age
        age_text = "unknown" if age is None else f"{age:.0f}s"
        logger.warning("[%s/%s] Cached price %s %s (age=%s%s)", symbol, convert, format_price(point.price), convert, age_text, ", stale" if stale else "")


def next_interval_after_failure(current: float, target: float, retry_after: float | None, cfg: Config) -> float:
    floor = max(target, retry_after or 0.0)
    return min(cfg.max_interval, max(cfg.min_interval, floor, current + cfg.interval_step))


class ShutdownEvent(threading.Event):
    """Signal handlers only set a flag; never acquire an Event or logging lock."""

    def __init__(self) -> None:
        super().__init__()
        self.signum: int | None = None

    def is_set(self) -> bool:
        return self.signum is not None or super().is_set()

    def wait(self, timeout: float | None = None) -> bool:
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        while not self.is_set():
            remaining = 0.25 if deadline is None else deadline - time.monotonic()
            if remaining <= 0:
                return False
            if super().wait(min(remaining, 0.25)):
                return True
        return True


def install_signal_handlers(stop_event: ShutdownEvent) -> dict[int, Any]:
    def handler(signum: int, _frame: object) -> None:
        stop_event.signum = signum

    previous: dict[int, Any] = {}
    for signum in (signal.SIGINT, signal.SIGTERM):
        previous[signum] = signal.signal(signum, handler)
    return previous


# ---------- tracker ----------


def track_prices(
    cfg: Config, identifiers: Sequence[Identifier], convert: str, target_interval: float,
    logger: logging.Logger, *, id_mode: bool, once: bool, json_output: bool
) -> int:
    stop = ShutdownEvent()
    cache_store = PriceCache(cfg.cache_file, logger)
    cache = cache_store.load()
    removed = prune_cache(cache, cfg.cache_prune_age)
    if removed:
        logger.debug("Pruned %d cache entries", removed)
        try:
            cache_store.save(cache)
        except OSError as exc:
            logger.warning("Could not persist pruned cache: %s", exc)

    session = create_session(cfg)
    breaker = CircuitBreaker(cfg.failure_threshold, cfg.recovery_time)
    metrics = Metrics(cfg.metrics_window)
    current_interval = target_interval
    session_requests = 0
    cycle = 0
    exit_code = 0
    next_due = time.monotonic()

    logger.info("Tracking %s=%s in %s every %.1fs%s", "ids" if id_mode else "symbols", ",".join(map(str, identifiers)), convert, target_interval, " (one-shot)" if once else "")

    previous_handlers: dict[int, Any] = {}
    try:
        previous_handlers = install_signal_handlers(stop)
        while not stop.is_set():
            cycle += 1
            now = time.monotonic()
            if now < next_due and interruptible_wait(stop, next_due - now):
                break

            if session_requests >= cfg.session_refresh_every:
                session.close()
                session = create_session(cfg)
                session_requests = 0
                logger.debug("HTTP session refreshed after request threshold")

            result = fetch_prices(session, cfg, identifiers, convert, breaker, metrics, logger, stop, id_mode=id_mode)
            session_requests += result.request_count

            if stop.is_set() and not result.prices:
                break

            if result.transport_failed and not stop.is_set() and not once and not result.permanent_error:
                session.close()
                session = create_session(cfg)
                session_requests = 0
                logger.debug("HTTP session recreated after transport failure")

            if result.prices:
                # Compare by requested identity, not merely by the displayed symbol.
                # Check age on every cycle, including after prolonged outages.
                identities: dict[str, Identifier] = (
                    {symbol: asset_id for asset_id, symbol in result.id_symbols.items()}
                    if id_mode else {symbol: symbol for symbol in result.prices}
                )
                previous: dict[str, Decimal] = {}
                for symbol, identifier in identities.items():
                    point = cache.get(cache_key(identifier, convert))
                    if point is not None:
                        age = parse_iso_age(point.fetched_at)
                        if age is not None and age <= cfg.cache_max_age:
                            previous[symbol] = point.price
                emit_prices(result.prices, previous, convert, logger, json_output)
                ts = utc_now_iso()
                for symbol, identifier in identities.items():
                    cache[cache_key(identifier, convert)] = PricePoint(
                        symbol, convert, result.prices[symbol], ts,
                        identifier if isinstance(identifier, int) else None,
                    )
                if result.missing_symbols:
                    logger.warning("No valid current price for: %s", ", ".join(result.missing_symbols))
                    missing = tuple(int(x) for x in result.missing_symbols) if id_mode else result.missing_symbols
                    log_cached_prices(missing, convert, cache, cfg, logger)
                prune_cache(cache, cfg.cache_prune_age)
                try:
                    cache_store.save(cache)
                except OSError as exc:
                    logger.warning("Could not save cache: %s", exc)
                if cfg.adaptive_interval:
                    current_interval = max(target_interval, current_interval - cfg.interval_step)
            else:
                if not result.circuit_open:
                    log_cached_prices(identifiers, convert, cache, cfg, logger)
                if result.permanent_error:
                    exit_code = 2
                    logger.error("Stopping after permanent API error")
                    break
                if once:
                    exit_code = 1
                    break
                if cfg.adaptive_interval:
                    current_interval = next_interval_after_failure(current_interval, target_interval, result.retry_after, cfg)

            if cycle % cfg.health_log_every == 0:
                state, failures = breaker.snapshot()
                logger.info("Health | interval=%.1fs breaker=%s failures=%d | %s", current_interval, state.value, failures, metrics.summary())

            if once:
                break

            # Fixed-rate schedule. If the operation took longer than the interval, skip
            # missed slots rather than firing a burst of immediately overdue requests.
            scheduled = next_due + current_interval
            now = time.monotonic()
            if scheduled <= now:
                missed = math.floor((now - scheduled) / current_interval) + 1
                scheduled += missed * current_interval
            # Retry-After and circuit recovery are minimum delays from the
            # *last* attempt. Enforce them even with --no-adaptive, and even if
            # the value exceeds the normal maximum polling interval.
            if not result.prices and result.retry_after is not None:
                scheduled = max(scheduled, now + result.retry_after)
            next_due = scheduled

    finally:
        for signum, handler in previous_handlers.items():
            signal.signal(signum, handler)
        session.close()
        if stop.signum is not None:
            logger.info("Shutdown requested by signal %s", stop.signum)
        logger.info("Tracker stopped | %s", metrics.summary())
    return exit_code


# ---------- CLI ----------


def parse_symbols(value: str) -> tuple[str, ...]:
    symbols = tuple(dict.fromkeys(x.strip().upper() for x in value.split(",") if x.strip()))
    if not symbols:
        raise argparse.ArgumentTypeError("At least one symbol is required")
    if len(symbols) > 100:
        raise argparse.ArgumentTypeError("Maximum 100 symbols")
    invalid = [s for s in symbols if not s.replace("-", "").isalnum()]
    if invalid:
        raise argparse.ArgumentTypeError(f"Invalid symbols: {', '.join(invalid)}")
    return symbols


def parse_ids(value: str) -> tuple[int, ...]:
    try:
        ids = tuple(dict.fromkeys(int(x.strip()) for x in value.split(",") if x.strip()))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("IDs must be comma-separated integers") from exc
    if not ids or any(x <= 0 for x in ids):
        raise argparse.ArgumentTypeError("IDs must be positive integers")
    if len(ids) > 100:
        raise argparse.ArgumentTypeError("Maximum 100 IDs")
    return ids


def parse_arguments(cfg: Config) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Reliable CoinMarketCap price tracker", formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    identifiers = p.add_mutually_exclusive_group()
    identifiers.add_argument("--symbols", type=parse_symbols, default=None)
    identifiers.add_argument("--ids", type=parse_ids, default=None, help="CMC numeric IDs (recommended when supported by the endpoint)")
    p.add_argument("--convert", default=cfg.default_convert)
    p.add_argument("--interval", type=float, default=cfg.default_interval)
    p.add_argument("--cache-file", type=Path, default=cfg.cache_file)
    p.add_argument("--log-file", type=Path, default=cfg.log_file)
    p.add_argument("--proxy", default=cfg.proxy_url)
    p.add_argument("--no-adaptive", action="store_true")
    p.add_argument("--once", action="store_true")
    p.add_argument("--json", action="store_true")
    p.add_argument("--insecure", action="store_true")
    p.add_argument("--log-level", default="INFO", choices=("DEBUG", "INFO", "WARNING", "ERROR"))
    p.add_argument("--version", action="version", version=f"%(prog)s {APP_VERSION}")
    args = p.parse_args()
    args.convert = args.convert.strip().upper()
    if not args.convert or not args.convert.replace("-", "").isalnum():
        p.error("--convert must contain only letters, digits, or hyphens")
    if not math.isfinite(args.interval) or not cfg.min_interval <= args.interval <= cfg.max_interval:
        p.error(f"--interval must be between {cfg.min_interval} and {cfg.max_interval}")
    return args


def main() -> int:
    try:
        cfg = load_config()
        args = parse_arguments(cfg)
        cfg.cache_file = args.cache_file.expanduser()
        cfg.log_file = args.log_file.expanduser()
        cfg.proxy_url = args.proxy.strip() if args.proxy else None
        cfg.adaptive_interval = cfg.adaptive_interval and not args.no_adaptive
        cfg.verify_tls = cfg.verify_tls and not args.insecure
        cfg.validate()
        logger = setup_logging(cfg, args.log_level, stderr=args.json)
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Startup error: {exc}", file=sys.stderr)
        return 2

    if urlparse(cfg.api_url).scheme == "http":
        logger.warning("API URL uses unencrypted HTTP; API key will be transmitted without TLS")
    if not cfg.verify_tls:
        logger.warning("TLS certificate verification is disabled")
    if cfg.proxy_url and cfg.proxy_url.lower().startswith("socks"):
        logger.warning("SOCKS proxy requires requests[socks]/PySocks to be installed")

    try:
        if args.ids is not None or (args.symbols is None and cfg.default_ids):
            identifiers: Sequence[Identifier] = args.ids if args.ids is not None else cfg.default_ids
            id_mode = True
        else:
            identifiers = args.symbols if args.symbols is not None else cfg.default_symbols
            id_mode = False
        return track_prices(
            cfg, identifiers, args.convert, args.interval, logger,
            id_mode=id_mode, once=args.once, json_output=args.json
        )
    except KeyboardInterrupt:
        logger.info("Interrupted by user")
        return 130
    except Exception as exc:
        logger.error("Unhandled fatal error (%s): %s", type(exc).__name__, safe_error_text(exc, cfg))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
