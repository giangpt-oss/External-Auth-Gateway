from unittest.mock import MagicMock, patch
import xmlrpc.client

import httpx
import pytest
import respx

from app.odoo.client import (
    OdooAccessError,
    OdooAuthError,
    OdooClient,
    OdooNetworkError,
    OdooRateLimitError,
)


def test_read_429_obeys_retry_after_then_succeeds(monkeypatch):
    client = OdooClient('https://test.odoo.com', 'test_db')
    proxy = MagicMock()
    proxy.execute_kw.side_effect = [
        xmlrpc.client.ProtocolError('https://test.odoo.com/xmlrpc/2/object', 429, 'Too Many Requests', {'Retry-After': '2'}),
        [{'id': 7}],
    ]
    monkeypatch.setattr(client, '_get_proxy', lambda _: proxy)
    sleeps = []
    monkeypatch.setattr('app.odoo.client.time.sleep', sleeps.append)
    assert client.execute(7, 'secret', 'res.users', 'read', [[7]]) == [{'id': 7}]
    assert sleeps == [2.0]
    assert proxy.execute_kw.call_count == 2
    client.close()


def test_429_never_retries_write_or_waits_beyond_budget(monkeypatch):
    client = OdooClient('https://test.odoo.com', 'test_db')
    proxy = MagicMock()
    proxy.execute_kw.side_effect = xmlrpc.client.ProtocolError(
        'https://test.odoo.com/xmlrpc/2/object', 429, 'Too Many Requests', {'Retry-After': '30'})
    monkeypatch.setattr(client, '_get_proxy', lambda _: proxy)
    sleep = MagicMock()
    monkeypatch.setattr('app.odoo.client.time.sleep', sleep)
    for method in ('create', 'read'):
        with pytest.raises(OdooRateLimitError) as error:
            client.execute(7, 'secret', 'sale.order', method, [[]])
        assert error.value.retry_after == 30
    assert proxy.execute_kw.call_count == 2
    sleep.assert_not_called()
    client.close()


def test_read_429_without_header_has_bounded_backoff(monkeypatch):
    client = OdooClient('https://test.odoo.com', 'test_db')
    proxy = MagicMock()
    proxy.execute_kw.side_effect = xmlrpc.client.ProtocolError(
        'https://test.odoo.com/xmlrpc/2/object', 429, 'Too Many Requests', {})
    monkeypatch.setattr(client, '_get_proxy', lambda _: proxy)
    monkeypatch.setattr('app.odoo.client.random.uniform', lambda _start, _end: 0)
    sleeps = []
    monkeypatch.setattr('app.odoo.client.time.sleep', sleeps.append)
    with pytest.raises(OdooRateLimitError):
        client.execute(7, 'secret', 'res.users', 'read', [[7]])
    assert sleeps == [0.5, 1.0]
    assert proxy.execute_kw.call_count == 3
    client.close()


def test_non_429_protocol_error_includes_http_status(monkeypatch):
    client = OdooClient('https://test.odoo.com', 'test_db')
    proxy = MagicMock()
    proxy.execute_kw.side_effect = xmlrpc.client.ProtocolError(
        'https://test.odoo.com/xmlrpc/2/object', 303, 'See Other', {})
    monkeypatch.setattr(client, '_get_proxy', lambda _: proxy)
    with pytest.raises(OdooNetworkError) as error:
        client.execute(7, 'secret', 'res.users', 'read', [[7]])
    assert 'HTTP 303' in str(error.value)
    assert proxy.execute_kw.call_count == 1
    client.close()


def test_account_rate_limit_is_not_bad_credentials():
    from app.internal.dependencies import _verify_odoo_account
    from fastapi import HTTPException
    service = MagicMock()
    service.validate_user_account.side_effect = OdooRateLimitError(8)
    with pytest.raises(HTTPException) as error:
        _verify_odoo_account(service, 7, 'secret')
    assert error.value.status_code == 429
    assert error.value.detail['code'] == 'ODOO_RATE_LIMIT'
    assert error.value.headers == {'Retry-After': '8'}
    assert 'secret' not in error.value.detail['message']


@respx.mock
def test_authenticate_password_uses_odoo_web_login():
    client = OdooClient(url="https://test.odoo.com", db="test_db")
    route = respx.post(
        "https://test.odoo.com/web/session/authenticate",
        json={
            "jsonrpc": "2.0",
            "method": "call",
            "params": {"db": "test_db", "login": "user@example.com", "password": "password"},
        },
    ).respond(json={"result": {"uid": 42}})

    assert client.authenticate_password("user@example.com", "password") == 42
    assert route.called


@pytest.mark.parametrize(
    "body",
    [
        {"error": {"data": {"name": "odoo.exceptions.AccessDenied"}}},
        {"result": {"uid": None}},
    ],
)
@respx.mock
def test_authenticate_password_rejects_unsuccessful_web_login(body):
    client = OdooClient(url="https://test.odoo.com", db="test_db")
    respx.post("https://test.odoo.com/web/session/authenticate").respond(json=body)

    with patch.object(client, "authenticate") as rpc_auth:
        with pytest.raises(OdooAuthError):
            client.authenticate_password("user@example.com", "rejected-secret")
        rpc_auth.assert_not_called()


@respx.mock
def test_authenticate_password_handles_network_error():
    client = OdooClient(url="https://test.odoo.com", db="test_db")
    respx.post("https://test.odoo.com/web/session/authenticate").mock(
        side_effect=httpx.ReadTimeout("timed out")
    )

    with pytest.raises(OdooNetworkError):
        client.authenticate_password("user@example.com", "password")


def test_odoo_client_authenticate_success():
    client = OdooClient(url="https://test.odoo.com", db="test_db", timeout=20)
    with patch("xmlrpc.client.ServerProxy") as mock_proxy:
        mock_common = MagicMock()
        mock_common.authenticate.return_value = 42
        mock_proxy.return_value = mock_common

        uid = client.authenticate(login="user@example.com", secret="valid_key")
        assert uid == 42
        mock_common.authenticate.assert_called_once_with(
            "test_db", "user@example.com", "valid_key", {}
        )


def test_odoo_client_authenticate_failure():
    client = OdooClient(url="https://test.odoo.com", db="test_db")
    with patch("xmlrpc.client.ServerProxy") as mock_proxy:
        mock_common = MagicMock()
        mock_common.authenticate.return_value = False
        mock_proxy.return_value = mock_common

        with pytest.raises(OdooAuthError):
            client.authenticate(login="user@example.com", secret="wrong_key")


def test_odoo_client_execute_success():
    client = OdooClient(url="https://test.odoo.com", db="test_db")
    with patch("xmlrpc.client.ServerProxy") as mock_proxy:
        mock_models = MagicMock()
        mock_models.execute_kw.return_value = [{"id": 1, "name": "Lead 1"}]
        mock_proxy.return_value = mock_models

        result = client.execute(
            uid=42,
            secret="valid_key",
            model="crm.lead",
            method="search_read",
            args=[[("active", "=", True)]],
            kwargs={"fields": ["id", "name"], "limit": 5},
        )
        assert result == [{"id": 1, "name": "Lead 1"}]
        mock_models.execute_kw.assert_called_once_with(
            "test_db",
            42,
            "valid_key",
            "crm.lead",
            "search_read",
            [[("active", "=", True)]],
            {"fields": ["id", "name"], "limit": 5},
        )


def test_odoo_client_access_error():
    client = OdooClient(url="https://test.odoo.com", db="test_db")
    with patch("xmlrpc.client.ServerProxy") as mock_proxy:
        mock_models = MagicMock()
        import xmlrpc.client

        mock_models.execute_kw.side_effect = xmlrpc.client.Fault(
            "odoo.exceptions.AccessError", "Access Denied"
        )
        mock_proxy.return_value = mock_models

        with pytest.raises(OdooAccessError):
            client.execute(
                uid=42,
                secret="valid_key",
                model="crm.lead",
                method="search_read",
                args=[],
            )


def test_odoo_client_network_error():
    client = OdooClient(url="https://test.odoo.com", db="test_db")
    with patch("xmlrpc.client.ServerProxy") as mock_proxy:
        mock_common = MagicMock()
        mock_common.authenticate.side_effect = TimeoutError("timed out")
        mock_proxy.return_value = mock_common

        with pytest.raises(OdooNetworkError):
            client.authenticate(login="user@example.com", secret="any_key")
