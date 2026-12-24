import email.utils
import enum
import http.client
import random
import ssl
import threading
import time
import xmlrpc.client
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

import httpx

from app.workspace.network_slots import outbound_slot, outbound_user_id


class OdooErrorCode(str, enum.Enum):
    AUTH_FAILED = "AUTH_FAILED"
    ACCESS_DENIED = "ACCESS_DENIED"
    INACTIVE_USER = "INACTIVE_USER"
    EXTERNAL_USER = "EXTERNAL_USER"
    INVALID_PARAMS = "INVALID_PARAMS"
    NETWORK_ERROR = "NETWORK_ERROR"
    CONFLICT = "CONFLICT"
    UNKNOWN_RESULT = "UNKNOWN_RESULT"


class OdooError(Exception):
    """Base exception for Odoo errors."""
    def __init__(self, message: str, error_code: OdooErrorCode = OdooErrorCode.UNKNOWN_RESULT, raw_error: Any | None = None):
        super().__init__(message)
        self.message = message
        self.error_code = error_code
        self.raw_error = raw_error


class OdooApiError(OdooError):
    pass


class OdooAuthError(OdooError):
    """Raised when authentication fails."""
    def __init__(self, message: str, raw_error: Any | None = None):
        super().__init__(message, error_code=OdooErrorCode.AUTH_FAILED, raw_error=raw_error)


class OdooAccessError(OdooError):
    """Raised when access is denied / permission error."""
    def __init__(self, message: str, error_code: OdooErrorCode = OdooErrorCode.ACCESS_DENIED, raw_error: Any | None = None):
        super().__init__(message, error_code=error_code, raw_error=raw_error)


class OdooNetworkError(OdooError):
    """Raised on connection timeout or network failure."""
    def __init__(self, message: str, raw_error: Any | None = None):
        super().__init__(message, error_code=OdooErrorCode.NETWORK_ERROR, raw_error=raw_error)


class OdooRateLimitError(OdooNetworkError):
    def __init__(self, retry_after: float | None = None):
        super().__init__("Odoo đang giới hạn truy vấn. Vui lòng thử lại sau.")
        self.retry_after = retry_after


def _retry_after(error: xmlrpc.client.ProtocolError) -> float | None:
    headers = error.headers
    value = headers.get("Retry-After") if hasattr(headers, "get") else None
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        try:
            target = email.utils.parsedate_to_datetime(value)
            if target.tzinfo is None:
                target = target.replace(tzinfo=timezone.utc)
            return max(0.0, (target - datetime.now(timezone.utc)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return None


class OdooAccountInactiveError(OdooAccessError):
    """Raised when Odoo account is inactive (active=False)."""
    def __init__(self, message: str, raw_error: Any | None = None):
        super().__init__(message, error_code=OdooErrorCode.INACTIVE_USER, raw_error=raw_error)


class OdooExternalUserError(OdooAccessError):
    """Raised when Odoo account is an external/portal user (share=True)."""
    def __init__(self, message: str, raw_error: Any | None = None):
        super().__init__(message, error_code=OdooErrorCode.EXTERNAL_USER, raw_error=raw_error)


class TimeoutTransport(xmlrpc.client.SafeTransport):
    """HTTPS XML-RPC transport with configurable timeout, TLS context, and strict no-retry for writes."""

    def __init__(self, timeout: int = 35, context: ssl.SSLContext | None = None, *, allow_retry: bool = False):
        super().__init__(context=context)
        self.timeout = timeout
        self.allow_retry = allow_retry

    def make_connection(self, host: Any):
        conn = super().make_connection(host)
        conn.timeout = self.timeout
        return conn

    def request(self, host, handler, request_body, verbose=False):
        if self.allow_retry:
            return super().request(host, handler, request_body, verbose=verbose)
        # Non-idempotent writes must NEVER be silently retried on RemoteDisconnected.
        return self.single_request(host, handler, request_body, verbose=verbose)


class PlainTimeoutTransport(xmlrpc.client.Transport):
    """HTTP XML-RPC transport with configurable timeout and strict no-retry for writes."""

    def __init__(self, timeout: int = 35, *, allow_retry: bool = False):
        super().__init__()
        self.timeout = timeout
        self.allow_retry = allow_retry

    def make_connection(self, host: Any):
        conn = super().make_connection(host)
        conn.timeout = self.timeout
        return conn

    def request(self, host, handler, request_body, verbose=False):
        if self.allow_retry:
            return super().request(host, handler, request_body, verbose=verbose)
        return self.single_request(host, handler, request_body, verbose=verbose)


class OdooClient:
    def __init__(self, url: str, db: str, timeout: int = 35, max_xmlrpc_threads: int = 8):
        parsed = urlparse(url)
        if parsed.scheme and parsed.netloc:
            self.url = f"{parsed.scheme}://{parsed.netloc}"
        else:
            self.url = url.rstrip("/")
        self.db = db
        self.timeout = timeout
        self.xmlrpc_semaphore = threading.BoundedSemaphore(max_xmlrpc_threads)
        self._http_pool = httpx.Client(
            limits=httpx.Limits(max_keepalive_connections=10, max_connections=30, keepalive_expiry=30.0),
            timeout=httpx.Timeout(timeout=float(timeout), connect=3.0, pool=2.0),
        )

    def close(self):
        """Close connection pool on shutdown."""
        if hasattr(self, "_http_pool") and not self._http_pool.is_closed:
            self._http_pool.close()

    def studio_approval_spec(self, uid, secret, record_id, method, company_id, model='sale.order'):
        """Studio returns integer map keys, unsupported by XML-RPC serialization."""
        allowed = {
            ('sale.order', 'action_confirm'),
            ('sale.order', 'action_quotation_send'),
            ('purchase.order', 'button_confirm'),
        }
        if (model, method) not in allowed:
            raise OdooError('Unsupported Studio approval method.')
        try:
            response = self._http_pool.post(
                self.url + '/jsonrpc',
                json={
                    'jsonrpc': '2.0',
                    'method': 'call',
                    'id': 1,
                    'params': {
                        'service': 'object',
                        'method': 'execute_kw',
                        'args': [
                            self.db, uid, secret, 'studio.approval.rule', 'get_approval_spec',
                            [[{'model': model, 'method': method, 'action_id': False, 'res_id': record_id}]],
                            {'context': {'allowed_company_ids': [company_id], 'force_company': company_id}}
                        ]
                    }
                },
                timeout=self.timeout
            )
            response.raise_for_status()
            body = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise OdooNetworkError('Không đọc được trạng thái phê duyệt từ Odoo.') from exc
        if body.get('error'):
            name = body['error'].get('data', {}).get('name', '')
            if name.endswith(('AccessError', 'AccessDenied')):
                raise OdooAccessError('Không có quyền đọc quy tắc phê duyệt Odoo.')
            raise OdooError('Odoo không cung cấp cấu trúc phê duyệt Studio được hỗ trợ.')
        if not isinstance(body.get('result'), dict):
            raise OdooError('Dữ liệu phê duyệt Studio không hợp lệ.')
        return body['result']

    def _get_proxy(self, service: str) -> xmlrpc.client.ServerProxy:
        endpoint = f"{self.url}/xmlrpc/2/{service}"
        if endpoint.startswith("https://"):
            context = ssl.create_default_context()
            transport = TimeoutTransport(timeout=self.timeout, context=context, allow_retry=False)
            return xmlrpc.client.ServerProxy(endpoint, transport=transport, allow_none=True)
        else:
            transport = PlainTimeoutTransport(timeout=self.timeout, allow_retry=False)
            return xmlrpc.client.ServerProxy(endpoint, transport=transport, allow_none=True)

    def authenticate(self, login: str, secret: str) -> int:
        try:
            common = self._get_proxy("common")
            uid = common.authenticate(self.db, login, secret, {})
            if not uid or not isinstance(uid, int):
                raise OdooAuthError("Invalid Odoo credentials or user not found.")
            return uid
        except (TimeoutError, ConnectionError, OSError) as e:
            raise OdooNetworkError(f"Failed to connect to Odoo server: {e}") from e
        except xmlrpc.client.Fault as e:
            if "AccessDenied" in e.faultString:
                raise OdooAuthError(f"Access Denied: {e.faultString}") from e
            raise OdooError(f"Odoo RPC Fault: {e.faultString}") from e

    def authenticate_password(self, login: str, password: str) -> int:
        """Use Odoo's interactive login, which validates the account password."""
        try:
            response = self._http_pool.post(
                f"{self.url}/web/session/authenticate",
                json={
                    "jsonrpc": "2.0",
                    "method": "call",
                    "params": {"db": self.db, "login": login, "password": password},
                },
                timeout=self.timeout,
            )
            response.raise_for_status()
            body = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise OdooNetworkError("Failed to connect to Odoo web login.") from exc

        if not isinstance(body, dict):
            raise OdooNetworkError("Invalid response from Odoo web login.")
        result = body.get("result")
        uid = result.get("uid") if isinstance(result, dict) else None
        if "error" in body or type(uid) is not int or uid <= 0:
            raise OdooAuthError("Odoo did not complete password authentication.")
        return uid

    def execute(
        self,
        uid: int,
        secret: str,
        model: str,
        method: str,
        args: list[Any],
        kwargs: dict[str, Any] | None = None,
    ) -> Any:
        kwargs = kwargs or {}
        read_methods = {"read", "search", "search_read", "search_count", "fields_get",
                            "read_group", "name_search", "name_get", "check_access_rights",
                            "check_access_rule", "default_get", "has_group"}
        try:
            models = self._get_proxy("object")
            waited = 0.0
            retries = 0
            while True:
                try:
                    with self.xmlrpc_semaphore:
                        with outbound_slot(outbound_user_id.get(), write=method not in read_methods):
                            return models.execute_kw(self.db, uid, secret, model, method, args, kwargs)
                except xmlrpc.client.ProtocolError as exc:
                    if exc.errcode != 429:
                        raise OdooNetworkError(f"Odoo trả lỗi HTTP {exc.errcode} khi xử lý yêu cầu.") from exc
                    retry_after = _retry_after(exc)
                    delay = retry_after if retry_after is not None else 0.5 * (2 ** retries) + random.uniform(0, 0.2)
                    # Only safe reads may be retried; never retry an uncertain write.
                    if method not in read_methods or retries >= 2 or waited + delay > 5.0:
                        raise OdooRateLimitError(retry_after) from exc
                    time.sleep(delay)
                    waited += delay
                    retries += 1
        except (TimeoutError, ConnectionError, OSError, http.client.HTTPException) as e:
            raise OdooNetworkError(f"Network error during Odoo call: {e}") from e
        except xmlrpc.client.Fault as e:
            fault_str = f"{getattr(e, 'faultCode', '')} {getattr(e, 'faultString', '')}"
            if "AccessError" in fault_str or "AccessDenied" in fault_str:
                raise OdooAccessError(f"Odoo Access Denied: {fault_str}") from e
            raise OdooError(f"Odoo RPC Fault: {fault_str}") from e
