#!/usr/bin/env python3
"""Strict, source-responsive HTTP client shared by source collectors.

The request ledger and circuit breaker live outside the repository so separate
scripts and panel restarts share pacing and real source-failure state.  The
ledger is telemetry, not a locally invented daily access ceiling.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import email.message
import fcntl
import http.client
import json
import os
import pathlib
import random
import ssl
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from typing import Callable, Iterable

from source_policy import local_state_root, require_local_collector
from request_telemetry import record_http_request

_STDLIB_URLOPEN = urllib.request.urlopen
_MAX_REDIRECT_HOPS = 5


class _NoAutoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _open_url_single_hop(
    request: urllib.request.Request,
    *,
    timeout: float,
    context: ssl.SSLContext,
):
    if urllib.request.urlopen is not _STDLIB_URLOPEN:
        return urllib.request.urlopen(request, timeout=timeout, context=context)
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=context),
        _NoAutoRedirectHandler(),
    )
    return opener.open(request, timeout=timeout)


def _origin_tuple(url: str) -> tuple[str, str, int | None]:
    parsed = urllib.parse.urlparse(url)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port
    if port is None:
        port = 443 if scheme == "https" else 80 if scheme == "http" else None
    return (scheme, host, port)


def _clone_redirect_request(
    req: urllib.request.Request,
    location: str,
    status_code: int,
) -> urllib.request.Request:
    target = urllib.parse.urljoin(req.full_url, location)
    method = req.get_method().upper()
    same_origin = _origin_tuple(req.full_url) == _origin_tuple(target)
    # Never copy unredirected_hdrs (which carries urllib's auto-generated Host
    # header for the previous origin). Always strip Host so urllib regenerates
    # it from the target URL, and drop sensitive headers across origins.
    headers: dict[str, str] = {}
    for k, v in req.headers.items():
        lk = k.lower()
        if lk == "host":
            continue
        if not same_origin and lk in {"authorization", "proxy-authorization", "cookie"}:
            continue
        headers[k] = v
    data = req.data
    if status_code in {301, 302, 303} and method != "HEAD":
        method = "GET"
        data = None
        headers = {k: v for k, v in headers.items() if k.lower() not in {"content-length", "content-type"}}
    return urllib.request.Request(target, data=data, headers=headers, method=method)


_BLOCKED_BEFORE_SEND = 0


def blocked_before_send_count() -> int:
    return _BLOCKED_BEFORE_SEND


def reset_blocked_before_send_count() -> None:
    global _BLOCKED_BEFORE_SEND
    _BLOCKED_BEFORE_SEND = 0


def _check_circuit_open(provider: str) -> None:
    """Fail-fast if circuit breaker is open BEFORE consuming shared budget (R31)."""
    now = time.time()
    with _locked_ledger() as (_path, ledger):
        state = ledger.get("providers", {}).get(provider, {})
        open_until = float(state.get("circuitOpenUntil") or 0)
        if open_until > now:
            remaining = int(open_until - now)
            raise SourceHTTPError(
                "SOURCE_CIRCUIT_OPEN",
                f"{provider} 连续失败后已熔断，请在约 {remaining} 秒后重试。",
            )


def _finalize_shared_budget_outcome(sent: bool) -> None:
    """Transition a reserved shared-budget slot to ``sent`` or leave frozen (R31)."""
    budget_file = os.environ.get("CHINA_CHESS_BUDGET_FILE", "").strip()
    if not budget_file:
        return
    path = pathlib.Path(budget_file)
    if not path.exists():
        return
    lock_path = path.parent / f".{path.name}.lock"
    with lock_path.open("a+") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            reserved = int(data.get("reserved") or 0)
            if sent:
                data["sent"] = int(data.get("sent") or 0) + 1
                if reserved > 0:
                    data["reserved"] = reserved - 1
            data["updatedAt"] = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()
            _atomic_json(path, data)
        except Exception:
            pass
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def _reserve_shared_budget(provider: str, url: str, method: str) -> bool:
    """Cross-entrypoint locked budget guard (fail-closed for validation/experiment runs, R31).

    Returns ``True`` when a shared budget slot was reserved. Tracks ``used``,
    ``reserved`` (frozen if crashed before send), ``sent``, and
    ``blockedBeforeSend``.
    """
    global _BLOCKED_BEFORE_SEND
    run_class = os.environ.get("CHINA_CHESS_RUN_CLASS", "").strip().lower()
    require_budget = (
        run_class in {"validation", "experiment"}
        or os.environ.get("CHINA_CHESS_REQUIRE_BUDGET", "").strip() == "1"
    )
    budget_file = os.environ.get("CHINA_CHESS_BUDGET_FILE", "").strip()
    max_raw = os.environ.get("CHINA_CHESS_BUDGET_MAX", "").strip()
    if not budget_file:
        if require_budget:
            _BLOCKED_BEFORE_SEND += 1
            raise SourceHTTPError(
                "BUDGET_CONFIG_REQUIRED",
                f"{run_class or 'bounded'} 运行缺少 CHINA_CHESS_BUDGET_FILE，已阻止发送：{provider} {method}",
            )
        return False
    if require_budget and (not max_raw or not max_raw.isdigit() or int(max_raw) <= 0):
        _BLOCKED_BEFORE_SEND += 1
        raise SourceHTTPError(
            "BUDGET_CONFIG_REQUIRED",
            f"{run_class or 'bounded'} 运行缺少有效的 CHINA_CHESS_BUDGET_MAX，已阻止发送：{provider} {method}",
        )
    path = pathlib.Path(budget_file)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.parent / f".{path.name}.lock"
    with lock_path.open("a+") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            if path.exists():
                data = json.loads(path.read_text(encoding="utf-8"))
            else:
                if not max_raw:
                    return False
                data = {
                    "schemaVersion": 1,
                    "campaign": run_class or "shared-budget",
                    "maxRequests": int(max_raw),
                    "used": 0,
                    "reserved": 0,
                    "sent": 0,
                    "blockedBeforeSend": 0,
                    "createdAt": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat(),
                }
            cap = int(data.get("maxRequests") or max_raw or 0)
            used = int(data.get("used") or 0)
            if max_raw and cap > int(max_raw):
                cap = int(max_raw)
            if cap > 0 and used >= cap:
                _BLOCKED_BEFORE_SEND += 1
                data["blockedBeforeSend"] = int(data.get("blockedBeforeSend") or 0) + 1
                data["updatedAt"] = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()
                _atomic_json(path, data)
                raise SourceHTTPError(
                    "VISIT_BUDGET_EXHAUSTED",
                    f"共享验证预算已耗尽 ({used}/{cap})：{provider} {method}",
                )
            data["used"] = used + 1
            data["reserved"] = int(data.get("reserved") or 0) + 1
            data["updatedAt"] = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()
            _atomic_json(path, data)
            return True
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


@dataclass(frozen=True)
class ProviderPolicy:
    name: str
    daily_budget: int | None
    min_interval: float
    circuit_failures: int = 3
    circuit_seconds: int = 300


POLICIES = {
    # Source access is paced, and real failures open a short circuit.  Do not
    # impose a made-up request total: an operator may continue whenever the
    # source is responding normally.
    "chess-results": ProviderPolicy("chess-results", None, 1.0),
    "fide": ProviderPolicy("fide", None, 2.0),
    "lichess": ProviderPolicy("lichess", None, 0.2),
    "other": ProviderPolicy("other", None, 0.5),
}


class SourceHTTPError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code


def provider_for_url(url: str) -> str:
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if host == "chess-results.com" or host.endswith(".chess-results.com"):
        return "chess-results"
    if host == "ratings.fide.com" or host.endswith(".fide.com"):
        return "fide"
    if host == "lichess.org" or host.endswith(".lichess.org"):
        return "lichess"
    return "other"


def tls_context() -> ssl.SSLContext:
    try:
        import certifi  # type: ignore[import-not-found]

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def _atomic_json(path: pathlib.Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    os.chmod(path, 0o600)


@contextlib.contextmanager
def _locked_ledger() -> Iterable[tuple[pathlib.Path, dict]]:
    root = local_state_root() / "network"
    root.mkdir(parents=True, exist_ok=True)
    os.chmod(local_state_root(), 0o700)
    os.chmod(root, 0o700)
    lock_path = root / "quota.lock"
    ledger_path = root / "quota.json"
    with lock_path.open("a+") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            try:
                ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                ledger = {"schemaVersion": 1, "providers": {}}
            yield ledger_path, ledger
            _atomic_json(ledger_path, ledger)
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _reserve_request(provider: str) -> None:
    policy = POLICIES[provider]
    today = dt.date.today().isoformat()
    now = time.time()
    wait = 0.0
    with _locked_ledger() as (_path, ledger):
        providers = ledger.setdefault("providers", {})
        state = providers.setdefault(provider, {})
        if state.get("date") != today:
            state.clear()
            state.update(date=today, requests=0, consecutiveFailures=0, lastRequestAt=0.0, circuitOpenUntil=0.0)
        if float(state.get("circuitOpenUntil") or 0) > now:
            remaining = int(float(state["circuitOpenUntil"]) - now)
            raise SourceHTTPError(
                "SOURCE_CIRCUIT_OPEN",
                f"{provider} 连续失败后已熔断，请在约 {remaining} 秒后重试。",
            )
        requests = int(state.get("requests") or 0)
        if policy.daily_budget is not None and requests >= policy.daily_budget:
            raise SourceHTTPError(
                "VISIT_BUDGET_EXHAUSTED",
                f"{provider} 今日访问预算 {policy.daily_budget} 已用完。",
            )
        # Reserve the next provider-specific slot while locked, then release
        # the shared ledger before sleeping. A slow FIDE interval must not
        # block an unrelated Lichess/Chess-Results process on the same flock.
        reserved_at = max(now, float(state.get("lastRequestAt") or 0) + policy.min_interval)
        wait = max(0.0, reserved_at - now)
        state["requests"] = requests + 1
        state["lastRequestAt"] = reserved_at
    if wait > 0:
        time.sleep(wait)


def _record_result(provider: str, success: bool, *, force_circuit: bool = False) -> None:
    policy = POLICIES[provider]
    with _locked_ledger() as (_path, ledger):
        state = ledger.setdefault("providers", {}).setdefault(provider, {})
        if success:
            state["consecutiveFailures"] = 0
            state["lastSuccessAt"] = time.time()
        else:
            failures = int(state.get("consecutiveFailures") or 0) + 1
            if force_circuit:
                failures = max(failures, policy.circuit_failures)
            state["consecutiveFailures"] = failures
            state["lastFailureAt"] = time.time()
            if failures >= policy.circuit_failures:
                state["circuitOpenUntil"] = time.time() + policy.circuit_seconds


def _should_force_circuit(error: Exception | None) -> bool:
    """Open immediately only for an explicit block/rate-limit response.

    A logical page request has its own retry loop.  Counting every internal
    retry as an independent outage meant one transient failure exhausted all
    three circuit slots and stopped the entire batch.  Timeouts and temporary
    transport errors now consume one slot only after that request is exhausted.
    """
    if isinstance(error, SourceHTTPError):
        return error.code == "SOURCE_BLOCKED_OR_RATE_LIMITED"
    return isinstance(error, urllib.error.HTTPError) and error.code in {403, 429}


def reserve_provider_request(provider: str) -> None:
    """Public streaming hook for collectors with source-specific validators."""
    if provider not in POLICIES:
        provider = "other"
    require_local_collector(provider)
    _reserve_request(provider)


def record_provider_result(provider: str, success: bool) -> None:
    if provider not in POLICIES:
        provider = "other"
    _record_result(provider, success)


class _ManagedResponse:
    """Proxy a streaming response and account for its complete lifecycle."""

    def __init__(self, response, provider: str):
        self._response = response
        self._provider = provider
        self._finalized = False

    def _finish(self, success: bool) -> None:
        if not self._finalized:
            self._finalized = True
            _record_result(self._provider, success)

    def __getattr__(self, name: str):
        return getattr(self._response, name)

    def __enter__(self):
        self._response.__enter__()
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        success = exc_type is None
        try:
            return self._response.__exit__(exc_type, exc_value, traceback)
        except BaseException:
            success = False
            raise
        finally:
            self._finish(success)

    def read(self, *args, **kwargs):
        try:
            return self._response.read(*args, **kwargs)
        except BaseException:
            self._finish(False)
            raise

    def close(self) -> None:
        try:
            self._response.close()
        except BaseException:
            self._finish(False)
            raise
        else:
            self._finish(True)


def _content_type(headers: email.message.Message) -> str:
    return (headers.get_content_type() or "").lower()


def _looks_blocked(body: bytes) -> bool:
    sample = body[:20000].lower()
    markers = (
        b"access denied",
        b"too many requests",
        b"temporarily blocked",
        b"request has been blocked",
        b"captcha",
        b"cloudflare ray id",
    )
    return any(marker in sample for marker in markers)


def _emit_telemetry(**kwargs) -> None:
    if urllib.request.urlopen is not _STDLIB_URLOPEN:
        return
    record_http_request(**kwargs)


def fetch_bytes(
    request_or_url: urllib.request.Request | str,
    *,
    timeout: float = 60,
    retries: int = 2,
    expected_types: tuple[str, ...] = (),
    validator: Callable[[bytes, email.message.Message], None] | None = None,
) -> tuple[bytes, str, email.message.Message]:
    request = request_or_url if isinstance(request_or_url, urllib.request.Request) else urllib.request.Request(request_or_url)
    url = request.full_url
    provider = provider_for_url(url)
    require_local_collector(provider)
    logical_id = uuid.uuid4().hex[:16]
    last_error: Exception | None = None
    for attempt in range(retries + 1):
        current_req = request
        current_provider = provider
        hop_index = 0
        visited_urls = {current_req.full_url}
        try:
            while True:
                hop_started = time.monotonic()
                status_code: int | None = None
                byte_count = 0
                try:
                    # R31: Check circuit breaker BEFORE reserving shared budget so
                    # an open breaker never burns validation/experiment quota.
                    _check_circuit_open(current_provider)
                    reserved_shared = _reserve_shared_budget(current_provider, current_req.full_url, current_req.get_method())
                    _reserve_request(current_provider)
                    try:
                        with _open_url_single_hop(current_req, timeout=timeout, context=tls_context()) as response:
                            status_code = getattr(response, "status", None) or getattr(response, "code", None)
                            body = response.read()
                            byte_count = len(body)
                            final_url = response.geturl()
                            headers = response.headers
                    finally:
                        if reserved_shared:
                            _finalize_shared_budget_outcome(sent=True)
                except urllib.error.HTTPError as error:
                    status_code = error.code
                    location = error.headers.get("Location", "") if error.headers else ""
                    if (
                        urllib.request.urlopen is _STDLIB_URLOPEN
                        and status_code in {301, 302, 303, 307, 308}
                        and location
                    ):
                        # 302 only records a redirect hop; NEVER reset
                        # consecutiveFailures here — terminal outcome decides.
                        _emit_telemetry(
                            provider=current_provider,
                            url=current_req.full_url,
                            method=current_req.get_method(),
                            status_code=status_code,
                            redirect_hops=0,
                            retry_index=attempt,
                            byte_count=0,
                            elapsed_ms=int((time.monotonic() - hop_started) * 1000),
                            outcome="redirect",
                            logical_id=logical_id,
                            hop_index=hop_index,
                        )
                        if hop_index >= _MAX_REDIRECT_HOPS:
                            raise SourceHTTPError("SOURCE_TOO_MANY_REDIRECTS", f"{current_provider} 重定向超过 {_MAX_REDIRECT_HOPS} 跳：{url}")
                        next_req = _clone_redirect_request(current_req, location, status_code)
                        if next_req.full_url in visited_urls:
                            raise SourceHTTPError("SOURCE_REDIRECT_LOOP", f"{current_provider} 检测到重定向循环：{next_req.full_url}")
                        visited_urls.add(next_req.full_url)
                        next_provider = provider_for_url(next_req.full_url)
                        require_local_collector(next_provider)
                        current_req = next_req
                        current_provider = next_provider
                        hop_index += 1
                        continue
                    err_code = f"HTTP_{status_code}"
                    if status_code in {403, 429}:
                        err_code = "SOURCE_BLOCKED_OR_RATE_LIMITED"
                    _emit_telemetry(
                        provider=current_provider,
                        url=current_req.full_url,
                        method=current_req.get_method(),
                        status_code=status_code,
                        redirect_hops=0,
                        retry_index=attempt,
                        byte_count=byte_count,
                        elapsed_ms=int((time.monotonic() - hop_started) * 1000),
                        outcome="error",
                        error_code=err_code,
                        logical_id=logical_id,
                        hop_index=hop_index,
                    )
                    if status_code in {403, 429}:
                        raise SourceHTTPError("SOURCE_BLOCKED_OR_RATE_LIMITED", f"{current_provider} 返回 HTTP {status_code} 拦截或限流。") from error
                    if status_code in {404, 410}:
                        raise SourceHTTPError(f"SOURCE_HTTP_{status_code}", f"{current_provider} 返回 HTTP {status_code}：{current_req.full_url}") from error
                    raise
                except http.client.IncompleteRead as error:
                    _emit_telemetry(
                        provider=current_provider,
                        url=current_req.full_url,
                        method=current_req.get_method(),
                        status_code=status_code,
                        redirect_hops=0,
                        retry_index=attempt,
                        byte_count=byte_count,
                        elapsed_ms=int((time.monotonic() - hop_started) * 1000),
                        outcome="error",
                        error_code="INCOMPLETE_READ",
                        logical_id=logical_id,
                        hop_index=hop_index,
                    )
                    raise
                except (urllib.error.URLError, TimeoutError, OSError, ssl.SSLError) as error:
                    _emit_telemetry(
                        provider=current_provider,
                        url=current_req.full_url,
                        method=current_req.get_method(),
                        status_code=status_code,
                        redirect_hops=0,
                        retry_index=attempt,
                        byte_count=byte_count,
                        elapsed_ms=int((time.monotonic() - hop_started) * 1000),
                        outcome="error",
                        error_code=type(error).__name__,
                        logical_id=logical_id,
                        hop_index=hop_index,
                    )
                    raise

                # Validate final non-redirect response
                try:
                    if not body:
                        raise SourceHTTPError("SOURCE_EMPTY_RESPONSE", f"{current_provider} 返回空响应：{current_req.full_url}")
                    ctype = _content_type(headers)
                    if expected_types and not any(ctype.startswith(value) for value in expected_types):
                        raise SourceHTTPError(
                            "SOURCE_UNEXPECTED_CONTENT_TYPE",
                            f"{current_provider} 返回 {ctype or 'unknown'}，预期 {expected_types}。",
                        )
                    if _looks_blocked(body):
                        raise SourceHTTPError("SOURCE_BLOCKED_OR_RATE_LIMITED", f"{current_provider} 返回拦截或限流页面。")
                    if validator:
                        validator(body, headers)
                except SourceHTTPError as error:
                    _emit_telemetry(
                        provider=current_provider,
                        url=current_req.full_url,
                        method=current_req.get_method(),
                        status_code=status_code,
                        redirect_hops=0,
                        retry_index=attempt,
                        byte_count=byte_count,
                        elapsed_ms=int((time.monotonic() - hop_started) * 1000),
                        outcome="error",
                        error_code=error.code,
                        logical_id=logical_id,
                        hop_index=hop_index,
                    )
                    raise

                _record_result(current_provider, True)
                _emit_telemetry(
                    provider=current_provider,
                    url=current_req.full_url,
                    method=current_req.get_method(),
                    status_code=status_code,
                    redirect_hops=0,
                    retry_index=attempt,
                    byte_count=byte_count,
                    elapsed_ms=int((time.monotonic() - hop_started) * 1000),
                    outcome="ok",
                    logical_id=logical_id,
                    hop_index=hop_index,
                )
                return body, final_url, headers
        except SourceHTTPError as error:
            last_error = error
            if error.code in {
                "VISIT_BUDGET_EXHAUSTED",
                "SOURCE_CIRCUIT_OPEN",
                "SOURCE_BLOCKED_OR_RATE_LIMITED",
                "SOURCE_HTTP_404",
                "SOURCE_HTTP_410",
                "SOURCE_REDIRECT_LOOP",
                "SOURCE_TOO_MANY_REDIRECTS",
            }:
                if error.code not in {"VISIT_BUDGET_EXHAUSTED", "SOURCE_CIRCUIT_OPEN"}:
                    _record_result(current_provider, False, force_circuit=_should_force_circuit(error))
                raise
        except (http.client.IncompleteRead, urllib.error.URLError, TimeoutError, OSError, ssl.SSLError) as error:
            last_error = error
        if attempt < retries:
            time.sleep(min(12.0, (2**attempt) + random.uniform(0.2, 0.9)))
    _record_result(provider, False, force_circuit=_should_force_circuit(last_error))
    if isinstance(last_error, SourceHTTPError):
        raise last_error
    raise SourceHTTPError("SOURCE_NETWORK_FAILURE", f"{provider} 请求失败：{last_error}") from last_error


def open_response(
    request: urllib.request.Request,
    *,
    timeout: float = 90,
    retries: int = 2,
):
    """Open a streaming response under the shared local quota/circuit policy.

    Legacy collectors that stream directly can use this adapter while still
    sharing the same acknowledgement, TLS, rate limit and breaker state. The
    request is only recorded as successful after the response lifecycle ends.
    Source-specific callers remain responsible for validating the body.
    """
    provider = provider_for_url(request.full_url)
    require_local_collector(provider)
    last_error: Exception | None = None
    for attempt in range(retries + 1):
        try:
            _reserve_request(provider)
            response = urllib.request.urlopen(request, timeout=timeout, context=tls_context())
            return _ManagedResponse(response, provider)
        except SourceHTTPError as error:
            last_error = error
            if error.code in {"VISIT_BUDGET_EXHAUSTED", "SOURCE_CIRCUIT_OPEN"}:
                raise
        except (urllib.error.URLError, TimeoutError, OSError, ssl.SSLError) as error:
            last_error = error
        if attempt < retries:
            time.sleep(min(12.0, (2**attempt) + random.uniform(0.2, 0.9)))
    _record_result(provider, False, force_circuit=_should_force_circuit(last_error))
    if isinstance(last_error, SourceHTTPError):
        raise last_error
    raise SourceHTTPError("SOURCE_NETWORK_FAILURE", f"{provider} 流式请求失败：{last_error}") from last_error


def download_to_path(
    request_or_url: urllib.request.Request | str,
    target: pathlib.Path,
    *,
    timeout: float = 180,
    retries: int = 2,
    expected_size: int = 0,
    minimum_ratio: float = 0.5,
    magic: bytes = b"",
) -> dict[str, int | str]:
    """Stream a large response to a unique temp file and atomically promote it."""
    request = request_or_url if isinstance(request_or_url, urllib.request.Request) else urllib.request.Request(request_or_url)
    provider = provider_for_url(request.full_url)
    require_local_collector(provider)
    target.parent.mkdir(parents=True, exist_ok=True)
    last_error: Exception | None = None
    for attempt in range(retries + 1):
        fd, name = tempfile.mkstemp(prefix=f".{target.name}.download-", dir=target.parent)
        os.close(fd)
        tmp = pathlib.Path(name)
        try:
            _reserve_request(provider)
            with urllib.request.urlopen(request, timeout=timeout, context=tls_context()) as response, tmp.open("wb") as handle:
                content_type = _content_type(response.headers)
                if content_type.startswith("text/html"):
                    raise SourceHTTPError("SOURCE_UNEXPECTED_CONTENT_TYPE", f"{provider} 大文件下载返回 HTML。")
                announced = int(response.headers.get("Content-Length") or 0)
                written = 0
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    handle.write(chunk)
                    written += len(chunk)
            if announced and announced != written:
                raise SourceHTTPError("SOURCE_TRUNCATED_DOWNLOAD", f"下载不完整：{written}/{announced} 字节。")
            if expected_size and written < int(expected_size * minimum_ratio):
                raise SourceHTTPError(
                    "SOURCE_TRUNCATED_DOWNLOAD",
                    f"下载文件相对目录元数据异常小：{written}/{expected_size} 字节。",
                )
            if magic:
                with tmp.open("rb") as handle:
                    if handle.read(len(magic)) != magic:
                        raise SourceHTTPError("SOURCE_FILE_SIGNATURE_INVALID", f"{target.name} 文件签名无效。")
            os.replace(tmp, target)
            _record_result(provider, True)
            return {"bytes": written, "contentType": content_type}
        except SourceHTTPError as error:
            last_error = error
            if error.code in {"VISIT_BUDGET_EXHAUSTED", "SOURCE_CIRCUIT_OPEN"}:
                tmp.unlink(missing_ok=True)
                raise
        except (urllib.error.URLError, TimeoutError, OSError, ssl.SSLError) as error:
            last_error = error
        finally:
            tmp.unlink(missing_ok=True)
        if attempt < retries:
            time.sleep(min(12.0, (2**attempt) + random.uniform(0.2, 0.9)))
    _record_result(provider, False, force_circuit=_should_force_circuit(last_error))
    if isinstance(last_error, SourceHTTPError):
        raise last_error
    raise SourceHTTPError("SOURCE_NETWORK_FAILURE", f"{provider} 大文件下载失败：{last_error}") from last_error
