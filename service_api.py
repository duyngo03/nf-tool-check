import html as html_lib
import json
import re
import os
import tempfile
import threading
from typing import Dict, List, Optional, Tuple
import time
import zipfile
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


if load_dotenv:
    load_dotenv()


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

class LoginLinkResponse(BaseModel):
    ok: bool
    valid_cookie: bool
    status_code: Optional[int] = None
    reason: Optional[str] = None
    cookie_header: Optional[str] = None
    cookies: Optional[Dict[str, str]] = None
    info_fields: Optional[Dict[str, str]] = None
    active_device: Optional[str] = None
    login_link: Optional[str] = None
    tv_activation_ok: Optional[bool] = None
    nftoken_expires_at_utc: Optional[str] = None
    retry_login_TV: Optional[bool] = None


app = FastAPI(
    title="Netflix Cookie Checker Service",
    version="1.0.0",
    description="API wrapper for cookie validation and NFToken generation.",
)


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
        auth_url = next(g for g in match.groups() if g is not None)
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
        validate_message = _netflix_validate_tv_code_message(soup)
        if validate_message:
            print("Netflix validation message:", validate_message)
            return False, validate_message, False

        if _is_login_success(soup):
            print("TV login successful")
            return True, "Login TV SUCCESS", False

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


@app.post("/check-cookie", response_model=CookieCheckResponse)
def check_cookie(payload: CookieCheckRequest, _: None = Depends(require_api_token)) -> CookieCheckResponse:
    # print('Start cookie check with payload:', payload)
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

        # If local/request proxies fail due proxy/network/retryable errors, fetch fresh fallback proxies.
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
        return CookieCheckResponse(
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

    info = extracted_info or checker.extract_info(response_text)
    if not info or not info.get("countryOfSignup"):
        return CookieCheckResponse(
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

    return CookieCheckResponse(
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


@app.post("/login-link", response_model=LoginLinkResponse)
def get_login_link(payload: LoginCookieRequest, _: None = Depends(require_api_token)) -> LoginLinkResponse:
    # print('Received login link request with payload:', payload)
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
            retry_login_TV=False
        )

    cookie_check = check_cookie(
        CookieCheckRequest(
            cookies=cookie_dict,
            proxy=payload.proxy,
            include_config_info=True,
        ),
        None,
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
        )

    if active_device != 'tv': 
        nftoken_data, nftoken_error = checker.create_nftoken(
            cookie_dict,
            attempts=payload.nftoken_attempts,
            proxy=cookie_check.proxy_used,
        )
        print('NFToken data:', nftoken_data)
        print('NFToken error:', nftoken_error)
        if (nftoken_error):
            return LoginLinkResponse(
                ok=True,
                valid_cookie=False,
                status_code=401,
                reason=nftoken_error,
                cookie_header=cookie_header,
                cookies=cookie_dict,
                active_device=active_device,
            )
        has_nftoken = checker.has_usable_nftoken(nftoken_data)
        token_value = (nftoken_data or {}).get("token") if has_nftoken else None
        netflix_link_prefix = f"https://netflix.com/?nftoken=" 
        login_link = f"{netflix_link_prefix}{token_value}" if token_value else None
        print('Generated login link:', login_link)
        if not login_link:
            return LoginLinkResponse(
                ok=True,
                valid_cookie=False,
                status_code=401,
                reason="Failed to generate login link",
                cookie_header=cookie_header,
                cookies=cookie_dict,
                active_device=active_device,
            )
        return LoginLinkResponse(
            ok=True,
            valid_cookie=True,
            status_code=200,
            cookie_header=cookie_header,
            cookies=cookie_dict,
            info_fields=cookie_check.info_fields,
            active_device=active_device,
            login_link=login_link,
            nftoken_expires_at_utc=(nftoken_data or {}).get("expires_at_utc") if has_nftoken else None,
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
        login_link = f"https://netflix.com/?nftoken={token_value}" if token_value else None

        if nftoken_error or not login_link:
            tv_activation_ok = False
            tv_activation_reason = nftoken_error or "Failed to generate login link"
            is_retry_login_TV = True
        else:
            print("Start login TV with Selenium ...")
            tv_activation_ok, tv_activation_reason, is_retry_login_TV = _activate_tv_code_with_selenium(
                login_link=login_link,
                tv_code=payload.TV_code,
                proxy_url=cookie_check.proxy_used,
            )

        print(f"TV activation result: ok={tv_activation_ok}, reason={tv_activation_reason}, is_retry={is_retry_login_TV}")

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
        )
