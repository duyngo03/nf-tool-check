import asyncio
import functools as _functools

# Python 3.8 compat: asyncio.to_thread was added in 3.9.
if hasattr(asyncio, "to_thread"):
    _to_thread = asyncio.to_thread
else:
    async def _to_thread(func, *args, **kwargs):
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(None, _functools.partial(func, *args, **kwargs))
import html as html_lib
import json
import logging
import re
import os
import tempfile
import threading
from typing import Any, Dict, List, Optional, Tuple
import time
import zipfile
from datetime import datetime
from urllib.parse import urlparse
import requests
from fastapi import Depends, FastAPI, Header, HTTPException
from bs4 import BeautifulSoup
from pydantic import BaseModel, Field
try:
    from dotenv import load_dotenv
except ImportError:
    load_dotenv = None

import main as checker

# httpx is a new hard dep introduced by Spec 1 (async path). Kept optional so
# `python -c "import service_api"` still works in older envs — the async path
# refuses to run without it, but the sync legacy path is unaffected.
try:
    import httpx
except ImportError:  # pragma: no cover - environment probe
    httpx = None  # type: ignore

# APScheduler drives the ProxyScrape background refresh. Optional for the same
# reason — falls back to sync inline behavior if the dep isn't installed yet.
try:
    from apscheduler.schedulers.asyncio import AsyncIOScheduler
except ImportError:  # pragma: no cover - environment probe
    AsyncIOScheduler = None  # type: ignore


if load_dotenv:
    load_dotenv()


logger = logging.getLogger("nf_tool_check.service_api")


# ---------------------------------------------------------------------------
# Feature flags — every default is the OLD / SAFE behavior. Ops flips them
# one at a time. Do NOT rename these; the names are the shared spec contract.
# ---------------------------------------------------------------------------
def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


class _Settings:
    """Frozen-ish view of Spec 1 feature flags read from env at startup.

    Values are re-read lazily on each access so tests / ops can flip an env
    var without restarting the whole process during a rollout.
    """

    @property
    def CHECKER_ASYNC_MODE(self) -> bool:
        return _env_bool("CHECKER_ASYNC_MODE", False)

    @property
    def TV_HTTP_MODE(self) -> bool:
        # Default ON: TV activation runs as pure HTTP (no Chrome/Selenium).
        # Set TV_HTTP_MODE=false to fall back to the Selenium emulator.
        return _env_bool("TV_HTTP_MODE", True)

    @property
    def FRESHNESS_CONTRACT_ENABLED(self) -> bool:
        return _env_bool("FRESHNESS_CONTRACT_ENABLED", False)

    @property
    def CHECKER_HTTPS_VERIFY(self) -> bool:
        return _env_bool("CHECKER_HTTPS_VERIFY", True)

    @property
    def CHECKER_HTTP2(self) -> bool:
        return _env_bool("CHECKER_HTTP2", True)

    @property
    def LOG_TOKENS(self) -> bool:
        return _env_bool("LOG_TOKENS", False)

    @property
    def PROXYSCRAPE_REFRESH_SEC(self) -> int:
        try:
            return max(30, int(os.getenv("PROXYSCRAPE_REFRESH_SEC", "300")))
        except (TypeError, ValueError):
            return 300


settings = _Settings()


def _log_or_print_token(kind: str, token: Optional[str]) -> None:
    """Gate raw token output behind LOG_TOKENS. Default is the redacted line."""
    if settings.LOG_TOKENS:
        print(f"{kind}: {token}")
        return
    token_str = str(token or "")
    logger.info(
        "%s generated, length=%d, prefix=%s...",
        kind,
        len(token_str),
        token_str[:8] if token_str else "",
    )


# ---------------------------------------------------------------------------
# Shared async httpx client — created lazily on first use so importing this
# module (e.g. `python -c "import service_api"`) doesn't require httpx.
# ---------------------------------------------------------------------------
_httpx_client: "Optional[httpx.AsyncClient]" = None
_httpx_client_lock = asyncio.Lock()


async def get_httpx() -> "httpx.AsyncClient":
    """Return the process-wide shared httpx.AsyncClient, building it lazily."""
    global _httpx_client
    if httpx is None:
        raise RuntimeError("httpx is not installed; async checker path unavailable")
    if _httpx_client is not None:
        return _httpx_client
    async with _httpx_client_lock:
        if _httpx_client is None:
            _httpx_client = httpx.AsyncClient(
                timeout=httpx.Timeout(
                    connect=5.0, read=15.0, write=5.0, pool=5.0
                ),
                limits=httpx.Limits(
                    max_connections=100,
                    max_keepalive_connections=20,
                    keepalive_expiry=30.0,
                ),
                verify=settings.CHECKER_HTTPS_VERIFY,
                http2=settings.CHECKER_HTTP2,
                follow_redirects=False,
                trust_env=False,
            )
    return _httpx_client


# ---------------------------------------------------------------------------
# ProxyScrape background pool — refreshed every PROXYSCRAPE_REFRESH_SEC by
# AsyncIOScheduler. The request path only reads from _proxy_pool; no more
# 20-second inline HTTP fetch on the hot login-link path.
# ---------------------------------------------------------------------------
_proxy_pool: List[Dict[str, str]] = []
_proxy_pool_lock = asyncio.Lock()
_proxy_scheduler: "Optional[AsyncIOScheduler]" = None


async def _refresh_proxy_pool() -> None:
    """Fetch ProxyScrape and swap into the module-level pool under a lock."""
    if httpx is None:
        logger.warning("httpx not available; skipping proxy refresh")
        return
    try:
        async with httpx.AsyncClient(timeout=20.0, trust_env=False) as client:
            response = await client.get(FALLBACK_PROXY_LIST_URL)
    except Exception as exc:  # network / DNS — keep the old pool
        logger.warning("ProxyScrape refresh failed: %s", exc)
        return
    if response.status_code != 200 or not response.text:
        logger.warning(
            "ProxyScrape refresh returned status=%s len=%s",
            response.status_code,
            len(response.text or ""),
        )
        return
    parsed = []
    for line in response.text.splitlines():
        proxy = checker._parse_proxy_line(line)
        if not proxy:
            continue
        # httpx AsyncClient only natively speaks http/https/socks5 (socks5 via socksio).
        # ProxyScrape returns socks4/socks5/http; drop socks4 to avoid runtime ValueError.
        scheme = ""
        proxy_url = proxy.get("http") or proxy.get("https") or ""
        if "://" in proxy_url:
            scheme = proxy_url.split("://", 1)[0].lower()
        if scheme in {"http", "https", "socks5", "socks5h"}:
            parsed.append(proxy)
    deduped = _dedupe_proxies(parsed)
    async with _proxy_pool_lock:
        _proxy_pool.clear()
        _proxy_pool.extend(deduped)
    logger.info("ProxyScrape pool refreshed: %d proxies", len(deduped))


async def _snapshot_proxy_pool() -> List[Dict[str, str]]:
    async with _proxy_pool_lock:
        return list(_proxy_pool)


# ---------------------------------------------------------------------------
# OpenTelemetry — OTLP HTTP exporter to env OTEL_EXPORTER_OTLP_ENDPOINT.
# Optional import so the module still loads without OTel deps installed.
# ---------------------------------------------------------------------------
_otel_initialized = False
_tracer = None


def _init_otel() -> None:
    """Wire OTLP HTTP tracing + FastAPI/httpx auto-instrumentation once."""
    global _otel_initialized, _tracer
    if _otel_initialized:
        return
    try:
        from opentelemetry import trace
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
            OTLPSpanExporter,
        )
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
        from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
    except ImportError as exc:
        logger.warning("OpenTelemetry deps missing; tracing disabled: %s", exc)
        _otel_initialized = True
        return

    endpoint = os.getenv(
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "http://otel-collector:4318/v1/traces",
    )
    service_name = os.getenv("OTEL_SERVICE_NAME", "nf-tool-check")

    provider = TracerProvider(
        resource=Resource.create({"service.name": service_name})
    )
    provider.add_span_processor(
        BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint))
    )
    trace.set_tracer_provider(provider)
    _tracer = trace.get_tracer("nf_tool_check")

    try:
        FastAPIInstrumentor.instrument_app(app)
    except Exception as exc:  # already-instrumented in some envs
        logger.warning("FastAPI OTel instrument failed: %s", exc)
    try:
        HTTPXClientInstrumentor().instrument()
    except Exception as exc:
        logger.warning("HTTPX OTel instrument failed: %s", exc)

    _otel_initialized = True


class _NullSpan:
    """No-op context manager used when OTel is unavailable."""

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def set_attribute(self, *_a, **_kw) -> None:  # noqa: D401
        pass


def _span(name: str):
    if _tracer is None:
        return _NullSpan()
    return _tracer.start_as_current_span(name)


FALLBACK_PROXY_LIST_URL = (
    "https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies&proxy_format=protocolipport&format=text"
)
RETRYABLE_STATUS_CODES = {403, 429, 500, 502, 503, 504}


def _positive_int_env(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, str(default))))
    except (TypeError, ValueError):
        return default


SELENIUM_PAGE_LOAD_TIMEOUT_SECONDS = _positive_int_env("SELENIUM_PAGE_LOAD_TIMEOUT_SECONDS", 30)
SELENIUM_MAX_CONCURRENT = _positive_int_env("SELENIUM_MAX_CONCURRENT", 2)
SELENIUM_QUEUE_TIMEOUT_SECONDS = _positive_int_env("SELENIUM_QUEUE_TIMEOUT_SECONDS", 120)
_selenium_slots = threading.BoundedSemaphore(SELENIUM_MAX_CONCURRENT)

TV2_URL = "https://www.netflix.com/tv2"
API_REQUIRED_COOKIE_NAMES = ("NetflixId", "SecureNetflixId")

REQUEST_HEADERS_BASE = {
    "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/26.2 Mobile/15E148 Safari/604.1",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "sec-fetch-site": "same-origin",
    "origin": "https://www.netflix.com",
    "sec-fetch-mode": "navigate",
    "referer": "https://www.netflix.com/tv2",
    "sec-fetch-dest": "document",
    "accept-language": "vi-VN,vi;q=0.9",
    "priority": "u=0, i",
}


class CookieCheckRequest(BaseModel):
    cookies: Optional[Dict[str, str]] = Field(
        default=None,
        description="Direct cookie map. Required keys: NetflixId, SecureNetflixId.",
    )
    proxy: Optional[str] = Field(
        default=None,
        description="Optional proxy string in any format accepted by the checker.",
    )

    include_config_info: bool = Field(
        default=True,
        description="Include config.yml-driven account details in response.",
    )


class LoginCookieRequest(BaseModel):
    cookies: Optional[Dict[str, str]] = Field(
        default=None,
        description="Direct cookie map. Required keys: NetflixId, SecureNetflixId.",
    )
    proxy: Optional[str] = Field(
        default=None,
        description="Optional proxy string in any format accepted by the checker.",
    )

    nftoken_attempts: int = Field(default=1, ge=1, le=10)
    active_device: str = Field(
        default="pc",
        description="Target device type: pc, mobile, tv.",
    )
    TV_code: Optional[str] = Field(
        default=None,
        description="Required when active_device is tv. Must be 8 numeric digits.",
    )

    # Spec 1 additive fields (backward-compatible). If both are set and the
    # freshness window has not elapsed, the checker skips the account-page
    # fetch and returns cache_hit=true.
    min_freshness_seconds: int = Field(
        default=0,
        ge=0,
        le=86400,
        description="Skip inline check_cookie if the caller's cached cookie check is fresher than this.",
    )
    cookie_last_checked_at: Optional[int] = Field(
        default=None,
        description="Unix timestamp of the caller's last cookie check.",
    )


class CookieCheckResponse(BaseModel):
    ok: bool
    valid_cookie: bool
    is_subscribed: bool
    status_code: Optional[int] = None
    reason: Optional[str] = None
    membership_status: Optional[str] = None
    country: Optional[str] = None
    plan_key: Optional[str] = None
    plan_name: Optional[str] = None
    cookies: Optional[Dict[str, str]] = None
    info_fields: Optional[Dict[str, str]] = None
    applied_txt_fields: Optional[Dict[str, bool]] = None
    proxy_source: Optional[str] = None
    proxy_used: Optional[str] = None
    proxies_tried: Optional[int] = None

    # Spec 2 additive field. `status` is always populated going forward.
    # Literal["LIVE","DIE","EXPIRED","LOCKED","UNKNOWN"] — kept as `str` so
    # this file stays Pydantic-v1-friendly for anyone pinning the older stack.
    status: str = Field(
        default="UNKNOWN",
        description="Canonical alive-check verdict derived per Spec 2.",
    )


class LoginLinkResponse(BaseModel):
    ok: bool
    valid_cookie: bool
    status_code: Optional[int] = None
    reason: Optional[str] = None
    cookie_header: Optional[str] = None
    cookies: Optional[Dict[str, str]] = None
    info_fields: Optional[Dict[str, str]] = None
    active_device: Optional[str] = None
    # Spec 3 deep-link contract: for active_device='mobile', this URL is the
    # https://netflix.com/?nftoken=... form (SAME as PC). On iOS Safari redeems
    # the session and Netflix serves the "better with the app" page whose
    # "Open app" button hands login into the native app; on Android the FE/BE
    # re-wrap the nftoken into the /app?...oauth_2_via_browser handoff and an
    # intent:// (com.netflix.mediaclient). NOTE: the older /unsupported?nftoken=
    # form was a dead end (302s to /login, never opens the app) — do not restore
    # it. Callers should PREFER short-token wrapping via BE (see
    # /api/active-code/redirect) so the raw NFToken never lands in the user's
    # clipboard or browser history — see NGK-005.
    login_link: Optional[str] = None
    tv_activation_ok: Optional[bool] = None
    nftoken_expires_at_utc: Optional[str] = None
    retry_login_TV: Optional[bool] = None

    # Spec 1 additive fields. `checked_at` is always populated going forward.
    checked_at: Optional[int] = Field(
        default=None,
        description="Unix ts of the cookie check that produced this response.",
    )
    cache_hit: bool = Field(
        default=False,
        description="True when the checker honored the caller's freshness contract and skipped check_cookie.",
    )
    nftoken_expires_at_unix: Optional[int] = Field(
        default=None,
        description="Unix-ts twin of nftoken_expires_at_utc for machine consumers.",
    )

    # Spec 2 additive fields. `status` is always populated; `tv_activation`
    # is set only on the active_device == "tv" branch.
    status: str = Field(
        default="UNKNOWN",
        description="Canonical alive-check verdict derived per Spec 2.",
    )
    tv_activation: Optional[Dict[str, Any]] = Field(
        default=None,
        description=(
            "TV activation surface for the FE. Shape: "
            "{ok: bool, code: str | None, code_expires_at_unix: int | None}."
        ),
    )


app = FastAPI(
    title="Netflix Cookie Checker Service",
    version="1.0.0",
    description="API wrapper for cookie validation and NFToken generation.",
)


@app.on_event("startup")
async def _on_startup() -> None:
    """Wire OTel, start the ProxyScrape refresh scheduler, kick a boot fetch."""
    global _proxy_scheduler
    _init_otel()

    if AsyncIOScheduler is None:
        logger.warning("apscheduler missing; proxy pool will stay empty")
        return

    _proxy_scheduler = AsyncIOScheduler()
    _proxy_scheduler.add_job(
        _refresh_proxy_pool,
        "interval",
        seconds=settings.PROXYSCRAPE_REFRESH_SEC,
        next_run_time=datetime.utcnow(),  # kick one refresh at boot
        id="proxyscrape_refresh",
        replace_existing=True,
    )
    _proxy_scheduler.start()


@app.on_event("shutdown")
async def _on_shutdown() -> None:
    """Aclose the shared httpx client and stop the scheduler cleanly."""
    global _httpx_client, _proxy_scheduler
    if _proxy_scheduler is not None:
        try:
            _proxy_scheduler.shutdown(wait=False)
        except Exception as exc:  # pragma: no cover - shutdown best effort
            logger.warning("scheduler shutdown failed: %s", exc)
        _proxy_scheduler = None
    if _httpx_client is not None:
        try:
            await _httpx_client.aclose()
        except Exception as exc:  # pragma: no cover
            logger.warning("httpx aclose failed: %s", exc)
        _httpx_client = None


def _get_expected_api_token() -> str:
    env_token = (os.getenv("API_TOKEN") or "").strip()
    if env_token:
        return env_token

    config, _ = checker.load_config()
    service_cfg = config.get("service_api") if isinstance(config, dict) else None
    if isinstance(service_cfg, dict):
        config_token = str(service_cfg.get("token") or "").strip()
        if config_token:
            return config_token

    return ""


def _extract_request_token(authorization: Optional[str]) -> str:
    if authorization:
        auth = authorization.strip()
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        return auth
    return ""


def require_api_token(
    authorization: Optional[str] = Header(default=None),
) -> None:
    # return 
    expected_token = _get_expected_api_token()
    if not expected_token:
        raise HTTPException(
            status_code=500,
            detail="API token is not configured. Set API_TOKEN env or service_api.token in config.yml",
        )

    provided_token = _extract_request_token(authorization)
    if not provided_token or provided_token != expected_token:
        raise HTTPException(status_code=401, detail="Invalid or missing Bearer token")


def _extract_cookie_dict(cookies: Optional[Dict[str, str]]) -> Dict[str, str]:
    if cookies:
        return {str(k): str(v) for k, v in cookies.items() if v is not None}

    return {}


def _validate_required_cookies(cookie_dict: Dict[str, str]) -> None:
    missing = [name for name in API_REQUIRED_COOKIE_NAMES if not cookie_dict.get(name)]
    if missing:
        raise HTTPException(
            status_code=400,
            detail=f"Missing required cookies: {', '.join(missing)}",
        )


def _resolve_proxy(proxy_line: Optional[str]) -> Optional[Dict[str, str]]:
    if not proxy_line:
        return None

    parsed = checker._parse_proxy_line(proxy_line)
    if not parsed:
        raise HTTPException(status_code=400, detail="Invalid proxy format")
    return parsed


def _dedupe_proxies(proxies: List[Dict[str, str]]) -> List[Dict[str, str]]:
    deduped = []
    seen = set()
    for proxy in proxies:
        if not proxy:
            continue
        key = proxy.get("https") or proxy.get("http")
        if not key or key in seen:
            continue
        seen.add(key)
        deduped.append(proxy)
    return deduped


def _fetch_fallback_proxies() -> List[Dict[str, str]]:
    try:
        response = requests.get(FALLBACK_PROXY_LIST_URL, timeout=20)
        if response.status_code != 200 or not response.text:
            return []
    except requests.exceptions.RequestException:
        return []

    parsed = []
    for line in response.text.splitlines():
        proxy = checker._parse_proxy_line(line)
        if proxy:
            parsed.append(proxy)
    return _dedupe_proxies(parsed)


def _build_initial_proxy_pool(explicit_proxy: Optional[Dict[str, str]]) -> Tuple[List[Dict[str, str]], str]:
    if explicit_proxy:
        return [explicit_proxy], "request"

    local_proxies = _dedupe_proxies(checker.load_proxies())
    if local_proxies:
        return local_proxies, "local"

    fallback = _fetch_fallback_proxies()
    if fallback:
        return fallback, "fallback"
    return [], "none"


def _run_account_request_with_proxy_pool(
    session: requests.Session,
    proxies: List[Dict[str, str]],
) -> Tuple[Optional[str], Optional[int], Optional[Dict[str, str]], Optional[str], Optional[str], int]:
    response_text = None
    status_code = None
    extracted_info = None
    last_reason = None
    last_proxy_url = None
    tried = 0

    for proxy in proxies:
        tried += 1
        last_proxy_url = proxy.get("https") or proxy.get("http")
        try:
            response_text, status_code, extracted_info = checker.get_account_page(session, proxy)
        except requests.exceptions.Timeout:
            last_reason = "timeout"
            continue
        except requests.exceptions.ProxyError:
            last_reason = "proxy error"
            continue
        except requests.exceptions.RequestException:
            last_reason = "request error"
            continue

        if status_code == 200 and response_text:
            return response_text, status_code, extracted_info, None, last_proxy_url, tried

        if status_code in RETRYABLE_STATUS_CODES:
            last_reason = checker.describe_http_error(status_code)
            continue

        return response_text, status_code, extracted_info, checker.describe_http_error(status_code), last_proxy_url, tried

    return None, status_code, None, last_reason, last_proxy_url, tried


def _build_cookie_header(cookie_dict: Dict[str, str]) -> str:
    ordered_names = checker.REQUIRED_NETFLIX_COOKIES + checker.OPTIONAL_NETFLIX_COOKIES
    seen = set()
    parts = []

    for name in ordered_names:
        value = cookie_dict.get(name)
        if value:
            parts.append(f"{name}={value}")
            seen.add(name)

    for name, value in cookie_dict.items():
        if value and name not in seen:
            parts.append(f"{name}={value}")

    return "; ".join(parts)


def _normalize_active_device(value: str) -> str:
    normalized = (value or "pc").strip().lower()
    if normalized not in {"pc", "mobile", "tv"}:
        raise HTTPException(status_code=400, detail="active_device must be one of: pc, mobile, tv")
    return normalized

DEBUG_DIR = "debug"
DEBUG_PREVIEW_CHARS = 1500

def ensure_debug_dir():
    if not os.path.exists(DEBUG_DIR):
        os.makedirs(DEBUG_DIR)


def _debug_timestamp() -> str:
    return time.strftime("%Y%m%d_%H%M%S") + f"_{time.time_ns() % 1_000_000_000:09d}"


def _safe_debug_tag(tag: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_.-]+", "_", str(tag or "debug")).strip("_") or "debug"


def _redact_debug_text(text: str) -> str:
    redacted = str(text or "")
    redacted = re.sub(r"(NetflixId=)[^;\s\"']+", r"\1[REDACTED]", redacted)
    redacted = re.sub(r"(SecureNetflixId=)[^;\s\"']+", r"\1[REDACTED]", redacted)
    redacted = re.sub(r'("(?:NetflixId|SecureNetflixId)"\s*:\s*")[^"]+', r"\1[REDACTED]", redacted)
    return redacted


def _write_debug_file(filename: str, content: str) -> str:
    ensure_debug_dir()
    filepath = os.path.join(DEBUG_DIR, filename)
    with open(filepath, "w", encoding="utf-8") as f:
        f.write(content)
    return filepath

def dump_debug(driver, tag="debug"):
    ensure_debug_dir()

    ts = time.strftime("%Y%m%d_%H%M%S")
    base = f"{tag}_{ts}"

    # screenshot
    img_path = os.path.join(DEBUG_DIR, base + ".png")
    driver.save_screenshot(img_path)

    # html
    html_path = os.path.join(DEBUG_DIR, base + ".html")
    with open(html_path, "w", encoding="utf-8") as f:
        f.write(driver.page_source)

    # log thêm info
    print(f"[DEBUG] saved:")
    print(f"   📸 {img_path}")
    print(f"   📄 {html_path}")
    print(f"   🌐 URL: {driver.current_url}")

def _dump_debug_html(html: str, tag="debug") -> str:
    timestamp = _debug_timestamp()
    safe_tag = _safe_debug_tag(tag)
    filepath = _write_debug_file(f"{safe_tag}_{timestamp}.html", _redact_debug_text(html))

    print(f"[DEBUG] Saved HTML to: {filepath}")
    return filepath


def _summarize_response(response: requests.Response, extra: Optional[Dict[str, object]] = None) -> Dict[str, object]:
    history = [
        {
            "status_code": item.status_code,
            "url": item.url,
            "location": item.headers.get("location"),
        }
        for item in response.history
    ]
    headers = {
        key: response.headers.get(key)
        for key in ("content-type", "content-length", "location", "server", "x-originating-url")
        if response.headers.get(key) is not None
    }
    body = _redact_debug_text(response.text or "")
    payload = {
        "status_code": response.status_code,
        "reason": response.reason,
        "url": response.url,
        "history": history,
        "headers": headers,
        "body_length": len(response.text or ""),
        "body_preview": body[:DEBUG_PREVIEW_CHARS],
    }
    if extra:
        payload["extra"] = extra
    return payload


def _dump_debug_response(
    response: requests.Response,
    tag: str,
    extra: Optional[Dict[str, object]] = None,
) -> Tuple[str, str]:
    timestamp = _debug_timestamp()
    safe_tag = _safe_debug_tag(tag)
    html_path = _write_debug_file(f"{safe_tag}_{timestamp}.html", _redact_debug_text(response.text or ""))
    meta_path = _write_debug_file(
        f"{safe_tag}_{timestamp}.json",
        json.dumps(_summarize_response(response, extra), ensure_ascii=False, indent=2),
    )
    print(f"[DEBUG] {safe_tag}: status={response.status_code} url={response.url}")
    print(f"[DEBUG] Saved response HTML: {html_path}")
    print(f"[DEBUG] Saved response metadata: {meta_path}")
    return html_path, meta_path

def _build_proxies(proxy_url: Optional[str]) -> Optional[Dict[str, str]]:
    if not proxy_url:
        return None
    return {"http": proxy_url, "https": proxy_url}

_JS_HEX_ESCAPE = re.compile(r"\\x([0-9a-fA-F]{2})")


def _js_str(value: str) -> str:
    """Decode Netflix's inline-JSON escapes: \\/ -> / and every \\xNN -> its byte.

    The authURL Netflix embeds in /tv2 JSON escapes bytes as \\xNN (e.g. base64
    padding '==' becomes '\\x3D\\x3D', '/' becomes '\\x2F'). If we POST the raw
    escaped string, Netflix silently rejects the CSRF token: HTTP 200 with a
    fresh /tv2 page and no error, which callers misread as "wrong TV code".
    Decoding here is what makes the pure-HTTP TV login work without Chrome.
    """
    text = str(value or "")
    if not text:
        return ""
    text = text.replace(r"\/", "/")
    return _JS_HEX_ESCAPE.sub(lambda m: chr(int(m.group(1), 16)), text)


def _fetch_auth_url(cookie_header: str, proxies: Optional[Dict[str, str]], timeout: int = 15) -> str:
    """GET trang /tv2 để lấy authURL động từ HTML."""
    headers = {**REQUEST_HEADERS_BASE, "Cookie": cookie_header}
    response = requests.get(TV2_URL, headers=headers, proxies=proxies, timeout=timeout, allow_redirects=True)
    try:
        response.raise_for_status()
    except requests.HTTPError:
        _dump_debug_response(response, "tv2_get_auth_http_error", {"stage": "fetch_auth_url"})
        raise

    # authURL nằm trong JSON inline hoặc form input
    match = re.search(
        r'"authURL"\s*:\s*"([^"]+)"'
        r'|authURL=([^&"\'\\s]+)'
        r'|name=["\']authURL["\'][^>]*value=["\']([^"\']+)["\']'
        r'|value=["\']([^"\']+)["\'][^>]*name=["\']authURL["\']',
        response.text,
    )
    if match:
        auth_url = _js_str(next(g for g in match.groups() if g is not None))
        print(
            "[DEBUG] tv2 GET authURL found "
            f"status={response.status_code} url={response.url} html_len={len(response.text or '')}"
        )
        return auth_url

    _dump_debug_response(
        response,
        "tv2_get_auth_missing",
        {
            "stage": "fetch_auth_url",
            "hint": "GET /tv2 succeeded, but authURL was not found by regex.",
        },
    )
    raise ValueError("Không tìm thấy authURL trong trang Netflix TV. Cookie có thể đã hết hạn.")

def login_netflix_tv(tv_code: str, cookie_header: str, proxy_url: Optional[str] = None) -> Tuple[bool, str, bool]:
    """Đăng nhập Netflix TV bằng mã TV code và cookie account.

    Args:
        tv_code:     Mã TV hiển thị trên màn hình Netflix (ví dụ: "ABCD1234").
        cookie_header: Header cookie Netflix đã được xây dựng.
        proxy_url:   (Tuỳ chọn) URL proxy dạng http://user:pass@host:port.

    Returns:
        (True, "OK")        nếu đăng nhập thành công.
        (False, "lý do")    nếu thất bại.
        isRetry:            True nếu lỗi có thể do cookie hết hạn và nên thử lại với cookie mới.oke
    """
    # 1. Validate và parse cookie
    # is_valid, error_msg = validate_netflix_cookie(cookie_text)
    # if not is_valid:
    #     return False, error_msg, True

    # cookie_dict = extract_cookie_dict(cookie_text.strip())
    # cookie_header = build_cookie_header(cookie_dict)
    tv_code = str(tv_code or "").strip()
    if not re.fullmatch(r"\d{8}", tv_code):
        return False, "TV_code must be exactly 8 numeric digits", False

    proxies = _build_proxies(proxy_url)

    # 2. Lấy authURL động từ trang /tv2
    try:
        auth_url = _fetch_auth_url(cookie_header, proxies)
    except Exception as exc:
        return False, f"Netflix error: {exc}", True

    payload = {
        "flow": "websiteSignUp",
        "authURL": auth_url,
        "flowMode": "enterTvLoginRendezvousCode",
        "withFields": "tvLoginRendezvousCode,isTvUrl2",
        "code": tv_code,
        "tvLoginRendezvousCode": tv_code,
        "isTvUrl2": "true",
        "action": "nextAction",
    }
    headers = {**REQUEST_HEADERS_BASE, "Cookie": cookie_header}

    try:
        response = requests.post(
            TV2_URL, data=payload, headers=headers,
            proxies=proxies, timeout=15, allow_redirects=True,
        )
        response.raise_for_status()
    except requests.HTTPError as exc:
        print("HTTP error during TV code submission:", exc)
        if exc.response is not None:
            _dump_debug_response(exc.response, "tv2_post_submit_http_error", {"stage": "submit_tv_code"})
        status_code = exc.response.status_code if exc.response is not None else "unknown"
        return False, f"HTTP {status_code}", True
    except Exception as exc:
        print("Error during TV code submission:", exc)
        return False, str(exc), True

    try:
        response.encoding = response.apparent_encoding or "utf-8"
        html = response.text
        if not html:
            html = response.content.decode("utf-8", errors="ignore")
        soup = BeautifulSoup(html, "html.parser")
        active_mode = _tv_active_mode(html)

        if _is_tv_success_path(response.url) or active_mode == "tvLoginSuccess" or _is_login_success(soup):
            print("TV login successful")
            return True, "Login TV SUCCESS", False

        validate_message = _netflix_validate_tv_code_message(soup)
        if validate_message:
            print("Netflix validation message:", validate_message)
            return False, validate_message, False

        # Still on the code-entry page => the 8-digit TV code was wrong/expired.
        if active_mode == "enterTvLoginRendezvousCode":
            return False, "Mã TV sai hoặc đã hết hạn. Lấy mã MỚI trên TV rồi thử lại.", False

        print("TV login failed, extracting reason...")
        html_path, meta_path = _dump_debug_response(
            response,
            "tv2_post_submit_unmatched",
            {
                "stage": "parse_tv_response",
                "hint": "POST /tv2 returned HTTP success, but neither success nor validation selectors matched.",
                "tv_code_length": len(tv_code),
                "tv_code_is_8_digits": bool(re.fullmatch(r"\d{8}", tv_code)),
            },
        )
        reason = _detect_tv_code_form_reason(soup) or _extract_error_reason(html, response_debug_path=meta_path)
        if reason == "Unknown error.":
            reason = f"Unknown error. Debug: {meta_path}"
        return False, reason, True
    except Exception as exc:
        return False, f"Failed to parse Netflix response: {exc}", True

   

def _is_login_success(soup: BeautifulSoup):
    # """True nếu HTML cho thấy đăng nhập TV thành công."""
    # success_signals = [
    #     "tvLoginSuccess",
    #     "successIcon",
    #     "tv-login-success",
    #     "Your TV is now signed in",
    #     "TV của bạn đã đăng nhập",
    #     '"status":"success"',
    # ]
    # lower = html.lower()
    # return any(s.lower() in lower for s in success_signals)
    success_selectors = (
        ".tvsuccess-title",
        "[data-uia='rendezvousCodeSuccess']",
        "[data-uia='tv-login-success']",
        "[data-uia='success']",
    )
    if any(soup.select_one(selector) for selector in success_selectors):
        return True

    success_phrases = (
        "your tv is now signed in",
        "tv login successful",
        "successfully connected",
        "you're all set",
        "you’re all set",
    )
    for element in soup.select("h1, h2, [role='heading']"):
        text = element.get_text(" ", strip=True).lower()
        if any(phrase in text for phrase in success_phrases):
            return True
    return False


def _is_tv_login_success_url(url: str) -> bool:
    parsed = urlparse(str(url or ""))
    hostname = (parsed.hostname or "").lower()
    if hostname != "netflix.com" and not hostname.endswith(".netflix.com"):
        return False

    path = re.sub(r"/+", "/", parsed.path or "/").rstrip("/").lower()
    return path == "/loginlinksuccess" or path.endswith("/loginlinksuccess")


def _tv_active_mode(html: str) -> str:
    """Current flow mode from the /tv2 tracking JSON.

    After a POST: 'tvLoginSuccess' => the TV is signed in; still
    'enterTvLoginRendezvousCode' => Netflix re-rendered the code page, i.e. the
    8-digit code was wrong or expired. Verified against real captures in
    tool-login-tv-http.
    """
    match = re.search(
        r'"trackingInfo"\s*:\s*\{\s*"flow"\s*:\s*"[^"]*"\s*,\s*"mode"\s*:\s*"([^"]+)"',
        html or "",
    )
    return match.group(1) if match else ""


def _is_tv_success_path(url: str) -> bool:
    path = re.sub(r"/+", "/", (urlparse(str(url or "")).path or "")).lower()
    return any(seg in path for seg in ("/tv/out/success", "/tv/in/success", "/loginlinksuccess"))


def _netflix_validate_tv_code_message(soup: BeautifulSoup) -> Optional[str]:
    selectors = (
        ".nf-message-contents",
        ".error-box",
        "[data-uia='witcher-code-input-error']",
        "[data-hcw-form-control-error]",
        "[data-hcw-form-control-validation='true']",
        "[data-uia*='error']",
        "[role='alert']",
    )
    for selector in selectors:
        for element in soup.select(selector):
            text = element.get_text(" ", strip=True)
            if text:
                return text
    return None


def _detect_tv_code_form_reason(soup: BeautifulSoup) -> Optional[str]:
    old_form = soup.select_one("form[data-uia='witcher-code-form']")
    new_form = soup.select_one("[data-uia='rendezvousCodeEntry']")
    new_code_input = soup.select_one("input[name='rendezvousCode']")
    new_pin_container = soup.select_one("[data-hcw-input-pin-code-chars='true']")
    new_pin_placeholders = soup.select(
        "[data-hcw-input-pin-code-chars-placeholder='true']"
        ":not([data-hcw-input-pin-code-chars-separator='true'])"
    )
    new_pin_chars = soup.select(
        "[data-hcw-input-pin-code-chars-char='true']"
        ":not([data-hcw-input-pin-code-chars-separator='true'])"
    )

    if not any(
        (
            old_form,
            new_form,
            new_code_input,
            new_pin_container,
            new_pin_placeholders,
            new_pin_chars,
        )
    ):
        return None

    title = soup.select_one(
        "[data-uia='witcher-code-title'], "
        "[data-uia='rendezvousCodeEntry'] [data-uia='header'], "
        "[data-uia='rendezvousCodeEntry'] h1"
    )
    button = soup.select_one(
        "[data-uia='witcher-code-submit'], [data-uia='continue-button']"
    )
    old_code_input = (
        old_form.select_one("input[name='tvLoginRendezvousCode']")
        if old_form
        else None
    )
    code_input = old_code_input or new_code_input
    validation_regex = None

    context_text = str(soup)
    match = re.search(r'"tvLoginRendezvousCode"\s*:\s*\{[^}]*"validationRegex"\s*:\s*"([^"]+)"', context_text)
    if match:
        validation_regex = _decode_debug_message(match.group(1))

    error_text = _netflix_validate_tv_code_message(soup) or ""
    if error_text:
        return error_text

    title_text = title.get_text(" ", strip=True).lower() if title else ""
    is_code_form = bool(
        old_form
        or new_form
        or new_code_input
        or new_pin_container
        or new_pin_placeholders
        or new_pin_chars
    )
    if is_code_form and (not title_text or "code" in title_text):
        details = []
        if button and (
            button.has_attr("disabled")
            or str(button.get("aria-disabled", "")).lower() == "true"
        ):
            details.append("submit button is disabled")
        if code_input and not code_input.get("value"):
            details.append(f"{code_input.get('name', 'TV code')} came back empty")
        if new_pin_placeholders:
            details.append(f"{len(new_pin_placeholders)} empty PIN placeholders remain")
        if validation_regex:
            details.append(f"Netflix expects TV code regex {validation_regex}")

        suffix = f" ({'; '.join(details)})" if details else ""
        return (
            "Netflix returned the TV code entry form again after submission; "
            "the activation request did not advance"
            f"{suffix}"
        )

    return None


def _decode_debug_message(value: str) -> str:
    cleaned = str(value or "").strip()
    if "\\" in cleaned:
        try:
            cleaned = bytes(cleaned, "utf-8").decode("unicode_escape")
        except Exception:
            pass
    cleaned = html_lib.unescape(cleaned)
    cleaned = cleaned.replace("\\/", "/").replace('\\"', '"')
    if "<" in cleaned and ">" in cleaned:
        cleaned = BeautifulSoup(cleaned, "html.parser").get_text(" ", strip=True)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _contains_unresolved_template_placeholder(value: str) -> bool:
    return bool(
        re.search(
            r"(?:\{\{[^{}]+\}\}|\$\{[^{}]+\}|\{[A-Za-z_][^{}]*\})",
            str(value or ""),
        )
    )


def _looks_like_error_message(value: str) -> bool:
    lowered = str(value or "").lower()
    keywords = (
        "error",
        "invalid",
        "sorry",
        "problem",
        "try again",
        "expired",
        "incorrect",
        "not found",
        "unable",
        "unavailable",
        "mã",
        "không",
        "loi",
        "lỗi",
        "sai",
        "hết hạn",
    )
    return any(keyword in lowered for keyword in keywords)


def _collect_error_candidates(html: str) -> List[str]:
    candidates = []
    seen = set()

    def add_candidate(value: str) -> None:
        message = _decode_debug_message(value)
        if len(message) < 4 or len(message) > 500:
            return
        if _contains_unresolved_template_placeholder(message):
            return
        key = message.lower()
        if key in seen:
            return
        seen.add(key)
        candidates.append(message)

    soup = BeautifulSoup(html or "", "html.parser")

    selector_groups = (
        ".nf-message-contents",
        ".ui-message-contents",
        ".message",
        ".error",
        ".alert",
        "[role='alert']",
        "[data-hcw-form-control-validation='true']",
        "[data-uia*='error']",
        "[class*='error']",
        "[class*='alert']",
    )
    for selector in selector_groups:
        for element in soup.select(selector):
            add_candidate(element.get_text(" ", strip=True))

    for element in soup.find_all(["title", "h1", "h2", "h3", "p", "span", "div", "button"]):
        text = element.get_text(" ", strip=True)
        if _looks_like_error_message(text):
            add_candidate(text)

    variants = [html or "", html_lib.unescape(html or "")]
    for source in variants:
        for pattern in (
            r'"(?:message|errorMessage|userMessage|localizedMessage|text|body)"\s*:\s*"((?:\\.|[^"\\]){4,500})"',
            r'"(?:error|errors|errorCode)"\s*:\s*"((?:\\.|[^"\\]){4,500})"',
            r"class=[\"'][^\"']*(?:error|alert)[^\"']*[\"'][^>]*>([^<]{4,500})<",
        ):
            for match in re.finditer(pattern, source, re.IGNORECASE):
                add_candidate(match.group(1))

    prioritized = [item for item in candidates if _looks_like_error_message(item)]
    fallback = [item for item in candidates if item not in prioritized]
    return prioritized + fallback


def _extract_error_reason(html: str, response_debug_path: Optional[str] = None) -> str:
    """Tìm thông báo lỗi trong HTML response."""
    html_path = _dump_debug_html(html, tag="tv2_parse_raw")
    candidates = _collect_error_candidates(html)
    parse_debug = {
        "stage": "extract_error_reason",
        "response_debug_path": response_debug_path,
        "html_debug_path": html_path,
        "candidate_count": len(candidates),
        "candidates": candidates[:20],
    }
    parse_debug_path = _write_debug_file(
        f"tv2_parse_candidates_{_debug_timestamp()}.json",
        json.dumps(parse_debug, ensure_ascii=False, indent=2),
    )
    print(f"[DEBUG] Saved parse candidates: {parse_debug_path}")

    if candidates:
        return candidates[0]

    return "Unknown error."


def _parse_proxy_for_selenium(proxy_url: Optional[str]) -> Optional[Dict[str, object]]:
    if not proxy_url:
        return None

    normalized = str(proxy_url).strip()
    if not normalized:
        return None
    if "://" not in normalized:
        normalized = f"http://{normalized}"

    parsed = urlparse(normalized)
    if not parsed.hostname or not parsed.port:
        return None

    scheme = (parsed.scheme or "http").lower()
    return {
        "scheme": scheme,
        "host": parsed.hostname,
        "port": parsed.port,
        "username": parsed.username,
        "password": parsed.password,
        "server": f"{scheme}://{parsed.hostname}:{parsed.port}",
        "has_auth": bool(parsed.username or parsed.password),
    }


def _create_chrome_proxy_extension(proxy_info: Dict[str, object]) -> Optional[str]:
    if not proxy_info or not proxy_info.get("has_auth"):
        return None

    manifest_json = """
{
  "version": "1.0.0",
  "manifest_version": 3,
  "name": "Chrome Proxy Auth",
  "permissions": [
    "proxy",
    "storage",
    "webRequest",
    "webRequestAuthProvider"
  ],
  "host_permissions": ["<all_urls>"],
  "background": {
    "service_worker": "background.js"
  }
}
"""
    proxy_scheme = json.dumps(str(proxy_info["scheme"]))
    proxy_host = json.dumps(str(proxy_info["host"]))
    proxy_username = json.dumps(str(proxy_info.get("username") or ""))
    proxy_password = json.dumps(str(proxy_info.get("password") or ""))
    proxy_port = int(proxy_info["port"])

    background_js = f"""
var config = {{
  mode: "fixed_servers",
  rules: {{
    singleProxy: {{
      scheme: {proxy_scheme},
      host: {proxy_host},
      port: {proxy_port}
    }},
    bypassList: ["localhost", "127.0.0.1"]
  }}
}};

chrome.proxy.settings.set({{value: config, scope: "regular"}}, function() {{}});

function callbackFn(details, callback) {{
  callback({{
    authCredentials: {{
      username: {proxy_username},
      password: {proxy_password}
    }}
  }});
}}

chrome.webRequest.onAuthRequired.addListener(
  callbackFn,
  {{urls: ["<all_urls>"]}},
  ["asyncBlocking"]
);
"""
    extension_file = tempfile.NamedTemporaryFile(prefix="chrome_proxy_", suffix=".zip", delete=False)
    extension_path = extension_file.name
    extension_file.close()
    with zipfile.ZipFile(extension_path, "w") as zip_file:
        zip_file.writestr("manifest.json", manifest_json)
        zip_file.writestr("background.js", background_js)
    return extension_path


def _chrome_binary_path() -> Optional[str]:
    candidates = [
        os.getenv("CHROME_BINARY"),
        "/root/chromium/chrome-linux/chrome",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        "/usr/bin/google-chrome",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    ]
    return next((path for path in candidates if path and os.path.exists(path)), None)


def _chromedriver_service():
    from selenium.webdriver.chrome.service import Service

    candidates = [
        os.getenv("CHROMEDRIVER_PATH"),
        "/root/chromedriver/chromedriver_linux64/chromedriver",
        "/usr/bin/chromedriver",
    ]
    driver_path = next((path for path in candidates if path and os.path.exists(path)), None)
    return Service(driver_path) if driver_path else Service()


def _try_dump_selenium_debug(driver, tag: str) -> None:
    try:
        dump_debug(driver, tag)
    except Exception as exc:
        print(f"Failed to save Selenium debug output for {tag}: {exc}")


def _activate_tv_code_with_selenium(
    login_link: str,
    tv_code: str,
    proxy_url: Optional[str] = None,
) -> Tuple[bool, str, bool]:
    """
    Activate Netflix TV code using the original NFToken browser flow.
    Returns the same shape as login_netflix_tv: (success, reason, retry).
    """
    try:
        from selenium import webdriver
        from selenium.common.exceptions import TimeoutException, WebDriverException
        from selenium.webdriver.chrome.options import Options
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support.ui import WebDriverWait
    except ImportError:
        return False, "selenium not installed", True

    if not login_link:
        return False, "missing login_link", True

    tv_code = str(tv_code or "").strip()
    if not re.fullmatch(r"\d{8}", tv_code):
        return False, "TV_code must be exactly 8 numeric digits", False

    driver = None
    driver_service = None
    proxy_extension_path = None
    proxy_info = None
    acquired_slot = _selenium_slots.acquire(timeout=SELENIUM_QUEUE_TIMEOUT_SECONDS)
    if not acquired_slot:
        return False, "TV login queue timeout; please retry", True

    try:
        proxy_info = _parse_proxy_for_selenium(proxy_url)
        if proxy_url and proxy_info is None:
            return False, "Invalid proxy format for Selenium", True

        options = Options()
        options.page_load_strategy = "eager"
        options.add_argument("--headless=new")
        options.add_argument("--disable-gpu")
        options.add_argument("--no-sandbox")
        options.add_argument("--disable-dev-shm-usage")
        options.add_argument("--window-size=1280,720")
        options.add_argument("--disable-background-networking")
        options.add_argument("--disable-sync")
        options.add_argument("--disable-plugins")

        chrome_binary = _chrome_binary_path()
        if chrome_binary:
            options.binary_location = chrome_binary

        if proxy_info:
            print(f"[DEBUG] Selenium using proxy: {proxy_info['server']} auth={proxy_info['has_auth']}")
            options.add_argument(f"--proxy-server={proxy_info['server']}")
            proxy_extension_path = _create_chrome_proxy_extension(proxy_info)
            if proxy_extension_path:
                options.add_extension(proxy_extension_path)

        driver_service = _chromedriver_service()
        driver = webdriver.Chrome(service=driver_service, options=options)
        driver.set_page_load_timeout(SELENIUM_PAGE_LOAD_TIMEOUT_SECONDS)
        driver.set_script_timeout(SELENIUM_PAGE_LOAD_TIMEOUT_SECONDS)
        wait = WebDriverWait(driver, 20)

        print("Opening NFToken login link with Selenium...")
        driver.get(login_link)
        wait.until(lambda item: item.find_elements(By.CSS_SELECTOR, "body"))
        time.sleep(1)
        print("Current URL after NFToken login:", driver.current_url)

        print("Opening TV activation page with Selenium...")
        driver.get(TV2_URL)
        wait.until(lambda item: item.find_elements(By.CSS_SELECTOR, "body"))
        time.sleep(1)

        pin_inputs = [
            item
            for item in driver.find_elements(
                By.CSS_SELECTOR,
                ".pin-number-input, input[data-uia^='pin-number-']",
            )
            if item.is_displayed() and item.is_enabled()
        ]

        if len(pin_inputs) >= len(tv_code):
            print(f"Found {len(pin_inputs)} TV code inputs")
            for index, char in enumerate(tv_code):
                pin_inputs[index].click()
                pin_inputs[index].send_keys(char)
                time.sleep(0.2)
        else:
            code_input = None
            input_selectors = (
                "input[name='rendezvousCode']",
                "input[name='code']",
                "input[name='tvLoginRendezvousCode']",
                "input[id*='code']",
                "input[type='tel']",
                "input[type='text']",
            )
            for selector in input_selectors:
                for element in driver.find_elements(By.CSS_SELECTOR, selector):
                    if element.is_displayed() and element.is_enabled():
                        code_input = element
                        break
                if code_input:
                    break

            if code_input is None:
                _try_dump_selenium_debug(driver, "tv_activation_fail")
                return False, "TV code input not found", True

            print("Found TV code input")
            code_input.click()
            code_input.clear()
            for char in tv_code:
                code_input.send_keys(char)
                time.sleep(0.25)

        time.sleep(1)

        activate_candidates = (
            "[data-uia='continue-button']",
            "[data-uia='witcher-code-submit']",
            "button[type='submit']",
            "input[type='submit']",
        )
        activate_button = None
        for selector in activate_candidates:
            for element in driver.find_elements(By.CSS_SELECTOR, selector):
                if element.is_displayed() and element.is_enabled():
                    activate_button = element
                    break
            if activate_button:
                break

        if activate_button is None:
            xpath = (
                "//button[contains(translate(normalize-space(.), "
                "'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), 'activate') "
                "or contains(translate(normalize-space(.), "
                "'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), 'continue')]"
            )
            for element in driver.find_elements(By.XPATH, xpath):
                if element.is_displayed() and element.is_enabled():
                    activate_button = element
                    break

        if activate_button is None:
            _try_dump_selenium_debug(driver, "tv_activation_fail")
            return False, "activate button not found", True

        print("Found activate button, clicking...")
        url_before_submit = driver.current_url
        activate_button.click()

        try:
            WebDriverWait(driver, 10).until(
                lambda item: (
                    _is_tv_login_success_url(item.current_url)
                    or item.current_url != url_before_submit
                    or item.find_elements(
                        By.CSS_SELECTOR,
                        ".tvsuccess-title, [data-uia='rendezvousCodeSuccess'], "
                        "[data-uia='tv-login-success'], [data-uia='success']",
                    )
                    or any(
                        element.text.strip()
                        for element in item.find_elements(
                            By.CSS_SELECTOR,
                            ".nf-message-contents, .error-box, "
                            "[data-uia='witcher-code-input-error'], "
                            "[data-hcw-form-control-error], "
                            "[data-hcw-form-control-validation='true'], "
                            "[data-uia*='error'], [role='alert']",
                        )
                    )
                    or not item.find_elements(
                        By.CSS_SELECTOR,
                        "form[data-uia='witcher-code-form'], "
                        "[data-uia='rendezvousCodeEntry']",
                    )
                )
            )
        except TimeoutException:
            pass
        time.sleep(1)

        if _is_tv_login_success_url(driver.current_url):
            print(f"TV login successful: {driver.current_url}")
            return True, "Login TV SUCCESS", False

        html = driver.page_source or ""
        soup = BeautifulSoup(html, "html.parser")

        validate_message = _netflix_validate_tv_code_message(soup)
        if validate_message:
            print("Netflix validation message:", validate_message)
            _try_dump_selenium_debug(driver, "tv_activation_fail")
            return False, validate_message, False

        for selector in (
            ".error-box",
            "[data-uia='witcher-code-input-error']",
            "[data-hcw-form-control-error]",
            "[data-hcw-form-control-validation='true']",
            "[data-uia*='error']",
            "[role='alert']",
        ):
            element = soup.select_one(selector)
            error_text = element.get_text(" ", strip=True) if element else ""
            if error_text:
                print("Netflix validation message:", error_text)
                _try_dump_selenium_debug(driver, "tv_activation_fail")
                return False, error_text, False

        if _is_login_success(soup):
            print("TV login successful")
            return True, "Login TV SUCCESS", False

        _try_dump_selenium_debug(driver, "tv_activation_fail")
        reason = _detect_tv_code_form_reason(soup) or _extract_error_reason(html)
        if reason == "Unknown error.":
            reason = "activation failed (no success message)"
        return False, reason, True
    except TimeoutException as exc:
        print("Selenium timed out during TV activation:", exc)
        if driver is not None:
            _try_dump_selenium_debug(driver, "tv_activation_timeout")
        return False, "Netflix error: Selenium timed out", True
    except WebDriverException as exc:
        message = (getattr(exc, "msg", None) or str(exc) or exc.__class__.__name__).strip()
        print("Selenium WebDriver error:", message)
        if proxy_info:
            return False, f"selenium/proxy connection error: {message}", True
        return False, f"selenium driver error: {message}", True
    except Exception as exc:
        print("Unexpected Selenium TV activation exception:", exc)
        if driver is not None:
            _try_dump_selenium_debug(driver, "tv_activation_fail")
        return False, f"tv activation failed: {exc}", True
    finally:
        if driver is not None:
            try:
                driver.quit()
            except Exception:
                pass
        if driver_service is not None:
            try:
                driver_service.stop()
            except Exception:
                pass
        if proxy_extension_path:
            try:
                os.unlink(proxy_extension_path)
            except Exception:
                pass
        _selenium_slots.release()


def _normalize_info_key(label: str) -> str:
    normalized = re.sub(r"\(.*?\)", "", label).strip().lower()
    normalized = re.sub(r"[^a-z0-9]+", "_", normalized).strip("_")
    return normalized or "field"


def _build_info_payload(
    config: Dict[str, object],
    info: Dict[str, str],
    is_subscribed: bool,
) -> Tuple[List[str], Dict[str, str]]:
    lines = checker.build_account_detail_lines(config, info, is_subscribed)
    fields = {}

    for line in lines:
        if ":" not in line:
            continue
        label, value = line.split(":", 1)
        fields[_normalize_info_key(label)] = value.strip()

    return lines, fields


@app.get("/health")
def health(_: None = Depends(require_api_token)) -> Dict[str, str]:
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# Spec 2: canonical alive-check verdict.
#
# The FE consumes this single string instead of stitching together
# valid_cookie/is_subscribed/hold_status/next_billing itself. Rule mirrors
# CROSS_SPEC exactly; see class LoginLinkResponse docstring for the contract.
# ---------------------------------------------------------------------------
_TRANSPORT_REASON_SIGNALS = (
    "timeout",
    "proxy",
    "transport",
    "no proxy available",
    "request error",
    "request failed",
    "httpx unavailable",
    "no fallback proxies",
)


def _derive_status(
    cookie_check: Optional[CookieCheckResponse],
    tv_result: Any = None,
    info_fields: Optional[Dict[str, str]] = None,
    exception: Optional[BaseException] = None,
) -> str:
    """Derive the Spec-2 canonical status string.

    Precedence (first hit wins):
      1. caller caught a transport-layer exception       -> UNKNOWN
      2. cookie_check is None                            -> UNKNOWN
      3. valid_cookie == False:
           - if reason names a transport/proxy failure   -> UNKNOWN
           - else                                        -> DIE
      4. info_fields.hold_status == "Yes"                -> LOCKED
      5. is_subscribed == False                          -> DIE
      6. is_subscribed and next_billing parses to past   -> EXPIRED
      7. is_subscribed                                   -> LIVE

    `tv_result` is accepted for future extension (Spec 2 keeps LIVE/DIE/... on
    the cookie itself; TV activation surfaces via tv_activation, not status).
    """
    if exception is not None:
        return "UNKNOWN"
    if cookie_check is None:
        return "UNKNOWN"
    if not cookie_check.valid_cookie:
        reason = (cookie_check.reason or "").lower()
        if any(sig in reason for sig in _TRANSPORT_REASON_SIGNALS):
            return "UNKNOWN"
        return "DIE"
    fields = info_fields if info_fields is not None else (cookie_check.info_fields or {})
    if fields and fields.get("hold_status") == "Yes":
        return "LOCKED"
    if not cookie_check.is_subscribed:
        return "DIE"
    if fields:
        raw_next = fields.get("next_billing")
        if raw_next and raw_next not in {"UNKNOWN", "N/A", ""}:
            try:
                parsed = checker.parse_localized_date(raw_next)
            except Exception:
                parsed = None
            if parsed is not None:
                try:
                    if parsed.timestamp() < time.time():
                        return "EXPIRED"
                except Exception:
                    pass
    return "LIVE"


def _build_tv_activation(
    active_device: Optional[str],
    tv_activation_ok: Optional[bool],
    tv_code: Optional[str],
) -> Optional[Dict[str, Any]]:
    """Shape the tv_activation payload per Spec 2. Returns None off the TV
    branch so old (non-TV) callers keep their historical shape."""
    if active_device != "tv":
        return None
    return {
        "ok": bool(tv_activation_ok),
        "code": tv_code,
        "code_expires_at_unix": None,
    }


def _check_cookie_sync(payload: CookieCheckRequest) -> CookieCheckResponse:
    """Original sync cookie-check body. Kept intact for CHECKER_ASYNC_MODE=false
    and for the sync /login-link dispatcher below."""
    print("Start processing cookie check request...")
    cookie_dict = _extract_cookie_dict(payload.cookies)
    cookie_header = _build_cookie_header(cookie_dict)
    _validate_required_cookies(cookie_dict)

    explicit_proxy = _resolve_proxy(payload.proxy)

    session = requests.Session()
    session.cookies.update(cookie_dict)

    proxy_pool, proxy_source = _build_initial_proxy_pool(explicit_proxy)
    fetched_fallback_after_failure = False

    response_text = None
    status_code = None
    extracted_info = None
    request_reason = None
    last_proxy_url = None
    proxies_tried = 0

    if proxy_pool:
        (
            response_text,
            status_code,
            extracted_info,
            request_reason,
            last_proxy_url,
            proxies_tried,
        ) = _run_account_request_with_proxy_pool(session, proxy_pool)

        # If local/request proxies fail due proxy/network/retryable errors,
        # fetch fresh fallback proxies. Sync path only — the async path uses
        # the background-refreshed _proxy_pool instead.
        if (
            not response_text
            and (status_code in RETRYABLE_STATUS_CODES or request_reason in {"timeout", "proxy error", "request error", None})
            and proxy_source in {"local", "request"}
        ):
            fallback_pool = _fetch_fallback_proxies()
            if fallback_pool:
                fetched_fallback_after_failure = True
                (
                    response_text,
                    status_code,
                    extracted_info,
                    request_reason,
                    last_proxy_url,
                    fallback_tried,
                ) = _run_account_request_with_proxy_pool(session, fallback_pool)
                proxies_tried += fallback_tried
                proxy_source = "fallback"
    else:
        request_reason = "no proxy available"

    if status_code != 200 or not response_text:
        reason = request_reason or (checker.describe_http_error(status_code) if status_code else "request failed")
        if reason == "request failed" and not proxy_pool:
            reason = "no proxy available"
        _sync_fail_resp = CookieCheckResponse(
            ok=True,
            valid_cookie=False,
            is_subscribed=False,
            status_code=status_code,
            reason=reason,
            cookie_header=cookie_header,
            cookies=cookie_dict,
            proxy_source="fallback" if fetched_fallback_after_failure else proxy_source,
            proxy_used=last_proxy_url,
            proxies_tried=proxies_tried,
        )
        _sync_fail_resp.status = _derive_status(_sync_fail_resp)
        return _sync_fail_resp

    info = extracted_info or checker.extract_info(response_text)
    if not info or not info.get("countryOfSignup"):
        _sync_incomplete_resp = CookieCheckResponse(
            ok=True,
            valid_cookie=False,
            is_subscribed=False,
            status_code=status_code,
            reason="incomplete account page",
            cookie_header=cookie_header,
            cookies=cookie_dict,
            proxy_source="fallback" if fetched_fallback_after_failure else proxy_source,
            proxy_used=last_proxy_url,
            proxies_tried=proxies_tried,
        )
        _sync_incomplete_resp.status = _derive_status(_sync_incomplete_resp)
        return _sync_incomplete_resp

    membership_status = checker.decode_netflix_value(info.get("membershipStatus"))
    is_subscribed = membership_status == "CURRENT_MEMBER"
    plan_key, plan_name = checker.derive_plan_info(info, is_subscribed)
    config, _ = checker.load_config()

    info_lines = None
    info_fields = None
    applied_txt_fields = None
    if payload.include_config_info:
        info_lines, info_fields = _build_info_payload(config, info, is_subscribed)
        applied_txt_fields = {
            key: bool(value)
            for key, value in (config.get("txt_fields") or {}).items()
        }

    _sync_ok_resp = CookieCheckResponse(
        ok=True,
        valid_cookie=True,
        is_subscribed=is_subscribed,
        status_code=status_code,
        membership_status=membership_status,
        country=checker.decode_netflix_value(info.get("countryOfSignup")),
        plan_key=plan_key,
        plan_name=plan_name,
        cookie_header=cookie_header,
        cookies=cookie_dict,
        info_fields=info_fields,
        applied_txt_fields=applied_txt_fields,
        proxy_source="fallback" if fetched_fallback_after_failure else proxy_source,
        proxy_used=last_proxy_url,
        proxies_tried=proxies_tried,
    )
    _sync_ok_resp.status = _derive_status(_sync_ok_resp)
    return _sync_ok_resp


# ---------------------------------------------------------------------------
# Async cookie-check path (CHECKER_ASYNC_MODE=true). Uses the shared httpx
# client and the background-refreshed ProxyScrape pool — no inline 20s fetch.
# ---------------------------------------------------------------------------
async def _run_account_request_with_proxy_pool_async(
    cookie_dict: Dict[str, str],
    proxies: List[Dict[str, str]],
) -> Tuple[Optional[str], Optional[int], Optional[Dict[str, str]], Optional[str], Optional[str], int]:
    if httpx is None:
        return None, None, None, "httpx unavailable", None, 0

    client = await get_httpx()
    response_text: Optional[str] = None
    status_code: Optional[int] = None
    extracted_info: Optional[Dict[str, str]] = None
    last_reason: Optional[str] = None
    last_proxy_url: Optional[str] = None
    tried = 0

    for proxy in proxies:
        tried += 1
        last_proxy_url = proxy.get("https") or proxy.get("http")
        try:
            response_text, status_code, extracted_info = await checker.get_account_page_async(
                client,
                cookie_dict,
                proxy=proxy,
            )
        except httpx.TimeoutException:
            last_reason = "timeout"
            continue
        except httpx.ProxyError:
            last_reason = "proxy error"
            continue
        except httpx.HTTPError:
            last_reason = "request error"
            continue
        except Exception as exc:
            # Broad catch: proxy/transport-layer errors that aren't httpx-typed
            # (socksio.ProtocolError, ValueError from unknown scheme, etc.).
            # A bad free proxy must NEVER surface as 500 to the caller.
            last_reason = f"proxy transport error: {type(exc).__name__}"
            logger.warning("proxy %s transport error: %s", last_proxy_url, exc)
            continue

        if status_code == 200 and response_text:
            return response_text, status_code, extracted_info, None, last_proxy_url, tried

        if status_code in RETRYABLE_STATUS_CODES:
            last_reason = checker.describe_http_error(status_code)
            continue

        return response_text, status_code, extracted_info, checker.describe_http_error(status_code), last_proxy_url, tried

    return None, status_code, None, last_reason, last_proxy_url, tried


async def check_cookie_async(payload: CookieCheckRequest) -> CookieCheckResponse:
    """Async httpx port of the /check-cookie handler body.

    Behavior mirrors _check_cookie_sync but never issues an inline ProxyScrape
    fetch — instead it snapshots the background-refreshed _proxy_pool as the
    "fallback" tier when no explicit proxy and no local proxies exist.
    """
    with _span("check_cookie_async") as span:
        print("Start processing cookie check request (async)...")
        cookie_dict = _extract_cookie_dict(payload.cookies)
        cookie_header = _build_cookie_header(cookie_dict)
        _validate_required_cookies(cookie_dict)

        explicit_proxy = _resolve_proxy(payload.proxy)

        # Tier 1: request-supplied proxy. Tier 2: local proxy file. Tier 3:
        # background ProxyScrape pool.
        if explicit_proxy:
            proxy_pool, proxy_source = [explicit_proxy], "request"
        else:
            local_proxies = _dedupe_proxies(checker.load_proxies())
            if local_proxies:
                proxy_pool, proxy_source = local_proxies, "local"
            else:
                proxy_pool = await _snapshot_proxy_pool()
                proxy_source = "fallback" if proxy_pool else "none"

        fetched_fallback_after_failure = False
        response_text = None
        status_code = None
        extracted_info = None
        request_reason = None
        last_proxy_url = None
        proxies_tried = 0

        if proxy_pool:
            (
                response_text,
                status_code,
                extracted_info,
                request_reason,
                last_proxy_url,
                proxies_tried,
            ) = await _run_account_request_with_proxy_pool_async(cookie_dict, proxy_pool)

            if (
                not response_text
                and (
                    status_code in RETRYABLE_STATUS_CODES
                    or request_reason in {"timeout", "proxy error", "request error", None}
                )
                and proxy_source in {"local", "request"}
            ):
                fallback_pool = await _snapshot_proxy_pool()
                if fallback_pool:
                    fetched_fallback_after_failure = True
                    (
                        response_text,
                        status_code,
                        extracted_info,
                        request_reason,
                        last_proxy_url,
                        fallback_tried,
                    ) = await _run_account_request_with_proxy_pool_async(cookie_dict, fallback_pool)
                    proxies_tried += fallback_tried
                    proxy_source = "fallback"
        else:
            request_reason = "no proxy available"

        final_proxy_source = "fallback" if fetched_fallback_after_failure else proxy_source
        span.set_attribute("http.status_code", status_code or 0)
        span.set_attribute("proxy.source", final_proxy_source)
        span.set_attribute("attempt", proxies_tried)

        if status_code != 200 or not response_text:
            reason = request_reason or (
                checker.describe_http_error(status_code) if status_code else "request failed"
            )
            if reason == "request failed" and not proxy_pool:
                reason = "no proxy available"
            span.set_attribute("valid_cookie", False)
            _async_fail_resp = CookieCheckResponse(
                ok=True,
                valid_cookie=False,
                is_subscribed=False,
                status_code=status_code,
                reason=reason,
                cookie_header=cookie_header,
                cookies=cookie_dict,
                proxy_source=final_proxy_source,
                proxy_used=last_proxy_url,
                proxies_tried=proxies_tried,
            )
            _async_fail_resp.status = _derive_status(_async_fail_resp)
            return _async_fail_resp

        info = extracted_info or checker.extract_info(response_text)
        if not info or not info.get("countryOfSignup"):
            span.set_attribute("valid_cookie", False)
            _async_incomplete_resp = CookieCheckResponse(
                ok=True,
                valid_cookie=False,
                is_subscribed=False,
                status_code=status_code,
                reason="incomplete account page",
                cookie_header=cookie_header,
                cookies=cookie_dict,
                proxy_source=final_proxy_source,
                proxy_used=last_proxy_url,
                proxies_tried=proxies_tried,
            )
            _async_incomplete_resp.status = _derive_status(_async_incomplete_resp)
            return _async_incomplete_resp

        membership_status = checker.decode_netflix_value(info.get("membershipStatus"))
        is_subscribed = membership_status == "CURRENT_MEMBER"
        plan_key, plan_name = checker.derive_plan_info(info, is_subscribed)
        config, _ = checker.load_config()

        info_fields = None
        applied_txt_fields = None
        if payload.include_config_info:
            _info_lines, info_fields = _build_info_payload(config, info, is_subscribed)
            applied_txt_fields = {
                key: bool(value)
                for key, value in (config.get("txt_fields") or {}).items()
            }

        span.set_attribute("valid_cookie", True)
        _async_ok_resp = CookieCheckResponse(
            ok=True,
            valid_cookie=True,
            is_subscribed=is_subscribed,
            status_code=status_code,
            membership_status=membership_status,
            country=checker.decode_netflix_value(info.get("countryOfSignup")),
            plan_key=plan_key,
            plan_name=plan_name,
            cookie_header=cookie_header,
            cookies=cookie_dict,
            info_fields=info_fields,
            applied_txt_fields=applied_txt_fields,
            proxy_source=final_proxy_source,
            proxy_used=last_proxy_url,
            proxies_tried=proxies_tried,
        )
        _async_ok_resp.status = _derive_status(_async_ok_resp)
        return _async_ok_resp


@app.post("/check-cookie", response_model=CookieCheckResponse)
async def check_cookie(
    payload: CookieCheckRequest, _: None = Depends(require_api_token)
) -> CookieCheckResponse:
    """Async dispatcher. Falls through to the sync implementation when the
    CHECKER_ASYNC_MODE flag is off or httpx is not installed."""
    if settings.CHECKER_ASYNC_MODE and httpx is not None:
        return await check_cookie_async(payload)
    # Legacy sync path — run in the default executor so we don't block the loop.
    return await _to_thread(_check_cookie_sync, payload)


# ---------------------------------------------------------------------------
# TV activation — async pure-HTTP port of login_netflix_tv (TV_HTTP_MODE=true).
# ---------------------------------------------------------------------------
async def _fetch_auth_url_async(
    client: "httpx.AsyncClient",
    cookie_header: str,
    proxy_url: Optional[str],
    timeout: float = 15.0,
) -> str:
    headers = {**REQUEST_HEADERS_BASE, "Cookie": cookie_header}
    if proxy_url:
        async with httpx.AsyncClient(
            proxy=proxy_url,
            verify=settings.CHECKER_HTTPS_VERIFY,
            http2=settings.CHECKER_HTTP2,
            follow_redirects=True,
            timeout=timeout,
            trust_env=False,
        ) as proxied:
            response = await proxied.get(TV2_URL, headers=headers)
    else:
        response = await client.get(
            TV2_URL,
            headers=headers,
            follow_redirects=True,
            timeout=timeout,
        )
    if response.status_code >= 400:
        raise httpx.HTTPStatusError(
            f"HTTP {response.status_code} fetching auth URL",
            request=response.request,
            response=response,
        )
    match = re.search(
        r'"authURL"\s*:\s*"([^"]+)"'
        r'|authURL=([^&"\'\\s]+)'
        r'|name=["\']authURL["\'][^>]*value=["\']([^"\']+)["\']'
        r'|value=["\']([^"\']+)["\'][^>]*name=["\']authURL["\']',
        response.text,
    )
    if match:
        return _js_str(next(g for g in match.groups() if g is not None))
    raise ValueError("Không tìm thấy authURL trong trang Netflix TV. Cookie có thể đã hết hạn.")


async def login_netflix_tv_async(
    tv_code: str,
    cookie_header: str,
    proxy_url: Optional[str] = None,
) -> Tuple[bool, str, bool]:
    """Async httpx port of login_netflix_tv. Same return contract:
    (success, reason, retry-with-fresh-cookie).
    """
    if httpx is None:
        return False, "httpx unavailable", True

    tv_code = str(tv_code or "").strip()
    if not re.fullmatch(r"\d{8}", tv_code):
        return False, "TV_code must be exactly 8 numeric digits", False

    client = await get_httpx()
    try:
        auth_url = await _fetch_auth_url_async(client, cookie_header, proxy_url)
    except Exception as exc:
        return False, f"Netflix error: {exc}", True

    payload = {
        "flow": "websiteSignUp",
        "authURL": auth_url,
        "flowMode": "enterTvLoginRendezvousCode",
        "withFields": "tvLoginRendezvousCode,isTvUrl2",
        "code": tv_code,
        "tvLoginRendezvousCode": tv_code,
        "isTvUrl2": "true",
        "action": "nextAction",
    }
    headers = {**REQUEST_HEADERS_BASE, "Cookie": cookie_header}

    try:
        if proxy_url:
            async with httpx.AsyncClient(
                proxy=proxy_url,
                verify=settings.CHECKER_HTTPS_VERIFY,
                http2=settings.CHECKER_HTTP2,
                follow_redirects=True,
                timeout=15.0,
                trust_env=False,
            ) as proxied:
                response = await proxied.post(TV2_URL, data=payload, headers=headers)
        else:
            response = await client.post(
                TV2_URL,
                data=payload,
                headers=headers,
                follow_redirects=True,
                timeout=15.0,
            )
        if response.status_code >= 400:
            return False, f"HTTP {response.status_code}", True
    except httpx.HTTPError as exc:
        return False, str(exc), True

    try:
        html = response.text or ""
        soup = BeautifulSoup(html, "html.parser")
        active_mode = _tv_active_mode(html)

        if _is_tv_success_path(str(response.url)) or active_mode == "tvLoginSuccess" or _is_login_success(soup):
            return True, "Login TV SUCCESS", False

        validate_message = _netflix_validate_tv_code_message(soup)
        if validate_message:
            return False, validate_message, False

        # Still on the code-entry page => the 8-digit TV code was wrong/expired.
        if active_mode == "enterTvLoginRendezvousCode":
            return False, "Mã TV sai hoặc đã hết hạn. Lấy mã MỚI trên TV rồi thử lại.", False

        reason = _detect_tv_code_form_reason(soup) or _extract_error_reason(html)
        return False, reason, True
    except Exception as exc:
        return False, f"Failed to parse Netflix response: {exc}", True


# ---------------------------------------------------------------------------
# Login-link handler — sync legacy path and async spec path.
# ---------------------------------------------------------------------------
def _get_login_link_sync(payload: LoginCookieRequest) -> LoginLinkResponse:
    """Original sync /login-link body. Retained for CHECKER_ASYNC_MODE=false."""
    print("Start processing login link request...")
    active_device = _normalize_active_device(payload.active_device)
    cookie_dict = _extract_cookie_dict(payload.cookies)
    cookie_header = _build_cookie_header(cookie_dict)
    _validate_required_cookies(cookie_dict)

    if active_device == "tv" and not payload.TV_code:
        return LoginLinkResponse(
            ok=True,
            valid_cookie=True,
            status_code=400,
            reason="TV_code is required for active_device tv",
            active_device=active_device,
            tv_activation_ok=False,
            retry_login_TV=False,
            status="UNKNOWN",
            tv_activation=_build_tv_activation(active_device, False, payload.TV_code),
        )

    cookie_check = _check_cookie_sync(
        CookieCheckRequest(
            cookies=cookie_dict,
            proxy=payload.proxy,
            include_config_info=True,
        )
    )
    if not cookie_check.valid_cookie:
        return LoginLinkResponse(
            ok=True,
            valid_cookie=False,
            status_code=cookie_check.status_code,
            reason=cookie_check.reason or "invalid cookie",
            cookie_header=cookie_header,
            cookies=cookie_dict,
            active_device=active_device,
            status=_derive_status(cookie_check),
            tv_activation=_build_tv_activation(active_device, False, payload.TV_code),
        )

    print('Cookie is valid, account info:', cookie_check.info_fields)
    if cookie_check.info_fields and cookie_check.info_fields.get('hold_status') == 'Yes':
        return LoginLinkResponse(
            ok=True,
            valid_cookie=False,
            status_code=403,
            reason="Account is on hold",
            cookie_header=cookie_header,
            cookies=cookie_dict,
            active_device=active_device,
            info_fields=cookie_check.info_fields,
            status="LOCKED",
            tv_activation=_build_tv_activation(active_device, False, payload.TV_code),
        )

    if active_device != 'tv':
        nftoken_data, nftoken_error = checker.create_nftoken(
            cookie_dict,
            attempts=payload.nftoken_attempts,
            proxy=cookie_check.proxy_used,
        )
        _log_or_print_token("NFToken", (nftoken_data or {}).get("token"))
        if nftoken_error:
            print('NFToken error:', nftoken_error)
            return LoginLinkResponse(
                ok=True,
                valid_cookie=False,
                status_code=401,
                reason=nftoken_error,
                cookie_header=cookie_header,
                cookies=cookie_dict,
                active_device=active_device,
                # Cookie itself was fine — surface the underlying alive-check
                # verdict so the FE knows to show the status card and skip the
                # "account died" banner. Downstream sees loginLink=null.
                status=_derive_status(cookie_check),
            )
        has_nftoken = checker.has_usable_nftoken(nftoken_data)
        token_value = (nftoken_data or {}).get("token") if has_nftoken else None
        # mobile and pc both build /?nftoken= (see build_nftoken_links). The
        # /unsupported form was dropped — it 302s to /login on iOS and never
        # reaches the "Open app" interstitial that hands login into the app.
        link_pairs = checker.build_nftoken_links(
            token_value,
            mode="mobile" if active_device == "mobile" else "pc",
        )
        login_link = link_pairs[0][1] if link_pairs else None
        _log_or_print_token("login_link", login_link)
        if not login_link:
            return LoginLinkResponse(
                ok=True,
                valid_cookie=False,
                status_code=401,
                reason="Failed to generate login link",
                cookie_header=cookie_header,
                cookies=cookie_dict,
                active_device=active_device,
                status=_derive_status(cookie_check),
            )
        expires_utc = (nftoken_data or {}).get("expires_at_utc") if has_nftoken else None
        return LoginLinkResponse(
            ok=True,
            valid_cookie=True,
            status_code=200,
            cookie_header=cookie_header,
            cookies=cookie_dict,
            info_fields=cookie_check.info_fields,
            active_device=active_device,
            login_link=login_link,
            nftoken_expires_at_utc=expires_utc,
            nftoken_expires_at_unix=checker.get_nftoken_expiry_unix(expires_utc) if expires_utc else None,
            checked_at=int(time.time()),
            cache_hit=False,
            status=_derive_status(cookie_check),
        )
    else:
        tv_activation_ok = None
        tv_activation_reason = None
        is_retry_login_TV = False
        nftoken_data, nftoken_error = checker.create_nftoken(
            cookie_dict,
            attempts=payload.nftoken_attempts,
            proxy=cookie_check.proxy_used,
        )
        has_nftoken = checker.has_usable_nftoken(nftoken_data)
        token_value = (nftoken_data or {}).get("token") if has_nftoken else None
        # Selenium fallback is a PC (browser) flow, so use pc mode.
        pc_links = checker.build_nftoken_links(token_value, mode="pc")
        login_link = pc_links[0][1] if pc_links else None

        if nftoken_error or not login_link:
            tv_activation_ok = False
            tv_activation_reason = nftoken_error or "Failed to generate login link"
            is_retry_login_TV = True
        elif settings.TV_HTTP_MODE:
            print("Start login TV over pure HTTP ...")
            tv_activation_ok, tv_activation_reason, is_retry_login_TV = login_netflix_tv(
                tv_code=payload.TV_code,
                cookie_header=cookie_header,
                proxy_url=cookie_check.proxy_used,
            )
        else:
            print("Start login TV with Selenium ...")
            tv_activation_ok, tv_activation_reason, is_retry_login_TV = _activate_tv_code_with_selenium(
                login_link=login_link,
                tv_code=payload.TV_code,
                proxy_url=cookie_check.proxy_used,
            )

        _log_or_print_token("TV login_link", login_link)
        print(
            f"TV activation result: ok={tv_activation_ok}, "
            f"reason={tv_activation_reason}, is_retry={is_retry_login_TV}"
        )

        expires_utc = (nftoken_data or {}).get("expires_at_utc") if has_nftoken else None
        return LoginLinkResponse(
            ok=True,
            valid_cookie=True,
            status_code=200,
            cookie_header=cookie_header,
            reason=tv_activation_reason,
            cookies=cookie_dict,
            info_fields=cookie_check.info_fields,
            active_device=active_device,
            tv_activation_ok=tv_activation_ok,
            retry_login_TV=is_retry_login_TV,
            nftoken_expires_at_utc=expires_utc,
            nftoken_expires_at_unix=checker.get_nftoken_expiry_unix(expires_utc) if expires_utc else None,
            checked_at=int(time.time()),
            cache_hit=False,
            status=_derive_status(cookie_check),
            tv_activation=_build_tv_activation(active_device, tv_activation_ok, payload.TV_code),
        )


async def _get_login_link_async(payload: LoginCookieRequest) -> LoginLinkResponse:
    """Async /login-link body honoring FRESHNESS_CONTRACT_ENABLED and
    TV_HTTP_MODE. Populates the new checked_at / cache_hit /
    nftoken_expires_at_unix response fields."""
    print("Start processing login link request (async)...")
    active_device = _normalize_active_device(payload.active_device)
    cookie_dict = _extract_cookie_dict(payload.cookies)
    cookie_header = _build_cookie_header(cookie_dict)
    _validate_required_cookies(cookie_dict)

    if active_device == "tv" and not payload.TV_code:
        return LoginLinkResponse(
            ok=True,
            valid_cookie=True,
            status_code=400,
            reason="TV_code is required for active_device tv",
            active_device=active_device,
            tv_activation_ok=False,
            retry_login_TV=False,
            checked_at=int(time.time()),
            cache_hit=False,
            status="UNKNOWN",
            tv_activation=_build_tv_activation(active_device, False, payload.TV_code),
        )

    now = int(time.time())
    should_skip_check = (
        settings.FRESHNESS_CONTRACT_ENABLED
        and payload.min_freshness_seconds > 0
        and payload.cookie_last_checked_at is not None
        and (now - payload.cookie_last_checked_at) <= payload.min_freshness_seconds
    )

    if should_skip_check:
        cookie_check = CookieCheckResponse(
            ok=True,
            valid_cookie=True,
            is_subscribed=True,
            status_code=200,
            reason=None,
            cookie_header=cookie_header,
            cookies=cookie_dict,
            proxy_source="cache",
            proxy_used=None,
            proxies_tried=0,
            # Freshness contract: caller asserted cookie is fresh AND valid,
            # so LIVE is the correct short-circuit verdict per Spec 2.
            status="LIVE",
        )
        checked_at = int(payload.cookie_last_checked_at)
        cache_hit = True
    else:
        cookie_check = await check_cookie_async(
            CookieCheckRequest(
                cookies=cookie_dict,
                proxy=payload.proxy,
                include_config_info=True,
            )
        )
        checked_at = int(time.time())
        cache_hit = False

    if not cookie_check.valid_cookie:
        return LoginLinkResponse(
            ok=True,
            valid_cookie=False,
            status_code=cookie_check.status_code,
            reason=cookie_check.reason or "invalid cookie",
            cookie_header=cookie_header,
            cookies=cookie_dict,
            active_device=active_device,
            checked_at=checked_at,
            cache_hit=cache_hit,
            status=_derive_status(cookie_check),
            tv_activation=_build_tv_activation(active_device, False, payload.TV_code),
        )

    if cookie_check.info_fields and cookie_check.info_fields.get("hold_status") == "Yes":
        return LoginLinkResponse(
            ok=True,
            valid_cookie=False,
            status_code=403,
            reason="Account is on hold",
            cookie_header=cookie_header,
            cookies=cookie_dict,
            active_device=active_device,
            info_fields=cookie_check.info_fields,
            checked_at=checked_at,
            cache_hit=cache_hit,
            status="LOCKED",
            tv_activation=_build_tv_activation(active_device, False, payload.TV_code),
        )

    if active_device != "tv":
        with _span("create_nftoken_async") as span:
            client = await get_httpx()
            nftoken_data, nftoken_error = await checker.create_nftoken_async(
                client,
                cookie_dict,
                attempts=payload.nftoken_attempts,
                proxy=cookie_check.proxy_used,
            )
            span.set_attribute("cache.hit", cache_hit)
            span.set_attribute("attempt", payload.nftoken_attempts)
            span.set_attribute("valid_cookie", True)

        _log_or_print_token("NFToken", (nftoken_data or {}).get("token"))
        if nftoken_error:
            return LoginLinkResponse(
                ok=True,
                valid_cookie=False,
                status_code=401,
                reason=nftoken_error,
                cookie_header=cookie_header,
                cookies=cookie_dict,
                active_device=active_device,
                checked_at=checked_at,
                cache_hit=cache_hit,
                # Cookie itself was fine — surface underlying alive-check verdict.
                status=_derive_status(cookie_check),
            )
        has_nftoken = checker.has_usable_nftoken(nftoken_data)
        token_value = (nftoken_data or {}).get("token") if has_nftoken else None
        # mobile and pc both build /?nftoken= now — see build_nftoken_links for
        # why /unsupported was dropped (it never reached the iOS "Open app" page).
        link_pairs = checker.build_nftoken_links(
            token_value,
            mode="mobile" if active_device == "mobile" else "pc",
        )
        login_link = link_pairs[0][1] if link_pairs else None
        _log_or_print_token("login_link", login_link)
        if not login_link:
            return LoginLinkResponse(
                ok=True,
                valid_cookie=False,
                status_code=401,
                reason="Failed to generate login link",
                cookie_header=cookie_header,
                cookies=cookie_dict,
                active_device=active_device,
                checked_at=checked_at,
                cache_hit=cache_hit,
                status=_derive_status(cookie_check),
            )
        expires_utc = (nftoken_data or {}).get("expires_at_utc") if has_nftoken else None
        return LoginLinkResponse(
            ok=True,
            valid_cookie=True,
            status_code=200,
            cookie_header=cookie_header,
            cookies=cookie_dict,
            info_fields=cookie_check.info_fields,
            active_device=active_device,
            login_link=login_link,
            nftoken_expires_at_utc=expires_utc,
            nftoken_expires_at_unix=checker.get_nftoken_expiry_unix(expires_utc) if expires_utc else None,
            checked_at=checked_at,
            cache_hit=cache_hit,
            status=_derive_status(cookie_check),
        )

    # active_device == "tv"
    with _span("create_nftoken_async") as span:
        client = await get_httpx()
        nftoken_data, nftoken_error = await checker.create_nftoken_async(
            client,
            cookie_dict,
            attempts=payload.nftoken_attempts,
            proxy=cookie_check.proxy_used,
        )
        span.set_attribute("cache.hit", cache_hit)
        span.set_attribute("attempt", payload.nftoken_attempts)

    has_nftoken = checker.has_usable_nftoken(nftoken_data)
    token_value = (nftoken_data or {}).get("token") if has_nftoken else None
    pc_links = checker.build_nftoken_links(token_value, mode="pc")
    login_link = pc_links[0][1] if pc_links else None

    tv_activation_ok: Optional[bool] = None
    tv_activation_reason: Optional[str] = None
    is_retry_login_TV = False

    if nftoken_error or not login_link:
        tv_activation_ok = False
        tv_activation_reason = nftoken_error or "Failed to generate login link"
        is_retry_login_TV = True
    else:
        if settings.TV_HTTP_MODE:
            tv_activation_ok, tv_activation_reason, is_retry_login_TV = await login_netflix_tv_async(
                tv_code=payload.TV_code,
                cookie_header=cookie_header,
                proxy_url=cookie_check.proxy_used,
            )
        else:
            tv_activation_ok, tv_activation_reason, is_retry_login_TV = await _to_thread(
                _activate_tv_code_with_selenium,
                login_link,
                payload.TV_code,
                cookie_check.proxy_used,
            )

    _log_or_print_token("TV login_link", login_link)
    print(
        f"TV activation result: ok={tv_activation_ok}, "
        f"reason={tv_activation_reason}, is_retry={is_retry_login_TV}"
    )
    expires_utc = (nftoken_data or {}).get("expires_at_utc") if has_nftoken else None
    return LoginLinkResponse(
        ok=True,
        valid_cookie=True,
        status_code=200,
        cookie_header=cookie_header,
        reason=tv_activation_reason,
        cookies=cookie_dict,
        info_fields=cookie_check.info_fields,
        active_device=active_device,
        tv_activation_ok=tv_activation_ok,
        retry_login_TV=is_retry_login_TV,
        nftoken_expires_at_utc=expires_utc,
        nftoken_expires_at_unix=checker.get_nftoken_expiry_unix(expires_utc) if expires_utc else None,
        checked_at=checked_at,
        cache_hit=cache_hit,
        status=_derive_status(cookie_check),
        tv_activation=_build_tv_activation(active_device, tv_activation_ok, payload.TV_code),
    )


@app.post("/login-link", response_model=LoginLinkResponse)
async def get_login_link(
    payload: LoginCookieRequest, _: None = Depends(require_api_token)
) -> LoginLinkResponse:
    """Async dispatcher — sync fallback runs in a worker thread so the loop
    stays responsive when CHECKER_ASYNC_MODE=false."""
    if settings.CHECKER_ASYNC_MODE and httpx is not None:
        return await _get_login_link_async(payload)
    return await _to_thread(_get_login_link_sync, payload)
