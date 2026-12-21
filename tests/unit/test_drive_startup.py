import asyncio
from unittest.mock import MagicMock

import pytest

from app.workspace import drive_parse_pool as pool_module
from app.workspace.service import WorkspaceError


async def test_timeout_during_startup_does_not_kill_supervisor(monkeypatch):
    monkeypatch.setattr(pool_module, "_start", lambda *_: (MagicMock(), MagicMock()))
    monkeypatch.setattr(pool_module, "_stop", lambda *_: None)
    def receive(*_):
        raise TimeoutError("worker failed to signal readiness")
    monkeypatch.setattr(pool_module, "_receive", receive)
    pool = pool_module.ParsePool(processes=1, timeout=1)
    try:
        with pytest.raises(WorkspaceError) as exc:
            await asyncio.wait_for(pool.parse("text/plain", b"test"), timeout=3)
        assert exc.value.code == "PARSER_UNAVAILABLE"
        monkeypatch.setattr(pool_module, "_receive", lambda *_: None)
        monkeypatch.setattr(pool_module, "_exchange", lambda *_: (None, ["next"]))
        assert await asyncio.wait_for(pool.parse("text/plain", b"next"), timeout=3) == ["next"]
    finally:
        await pool.close()


async def test_p13_parse_timeout_recycles_worker_and_processes_next_file(monkeypatch):
    """P1.3: a parser timeout on one file fails with PARSE_TIMEOUT and recovers to parse the next file cleanly."""
    import time

    stopped = []
    monkeypatch.setattr(pool_module, "_start", lambda *_: (MagicMock(), MagicMock()))
    monkeypatch.setattr(pool_module, "_stop", lambda proc, grace: stopped.append(proc))
    monkeypatch.setattr(pool_module, "_receive", lambda *_: None)

    call_count = [0]

    def exchange(_chan, _sent, _mime, content):
        call_count[0] += 1
        if content == b"slow-file":
            time.sleep(0.6)
            return (None, ["too-late"])
        return (None, ["ok-next-file"])

    monkeypatch.setattr(pool_module, "_exchange", exchange)
    pool = pool_module.ParsePool(processes=1, timeout=0.15, terminate_grace=0.1)
    try:
        with pytest.raises(WorkspaceError) as exc:
            await asyncio.wait_for(pool.parse("text/plain", b"slow-file"), timeout=3)
        assert exc.value.code == "PARSE_TIMEOUT"
        assert await asyncio.wait_for(pool.parse("text/plain", b"good-file"), timeout=3) == ["ok-next-file"]
        assert len(stopped) == 1
    finally:
        await pool.close()
