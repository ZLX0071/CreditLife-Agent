"""测试公共装配。

离线安装包含 Redis 客户端，ChromaDB 仅完整服务需要。
本地 Windows + Python 3.12 没有 chroma-hnswlib 预编译轮子，
这里在缺失时注入空壳模块，避免为跑单测强装编译链；
CI（ubuntu，安装完整 requirements.txt）不受影响。
"""

from __future__ import annotations

import sys
import types

import pytest


def _stub_module(name: str, **attrs) -> None:
    if name in sys.modules:
        return
    try:
        __import__(name)
        return
    except ImportError:
        pass
    module = types.ModuleType(name)
    for attr, value in attrs.items():
        setattr(module, attr, value)
    sys.modules[name] = module


_stub_module("chromadb", PersistentClient=lambda *a, **k: None)


@pytest.fixture(autouse=True)
def isolated_runtime_settings(monkeypatch, tmp_path):
    """Never load the operator registry or connect tests to a configured Redis endpoint."""
    monkeypatch.setenv("CREDITLIFE_IDENTITIES_FILE", str(tmp_path / "isolated.json"))
    for key in ("CREDITLIFE_SENTINEL_MASTER", "CREDITLIFE_SESSION_NAMESPACE",
                "CREDITLIFE_SENTINEL_USER", "CREDITLIFE_SENTINEL_PASSWORD",
                "CREDITLIFE_SESSION_REDIS_USER", "CREDITLIFE_SESSION_REDIS_PASSWORD",
                "CREDITLIFE_POSTGRES_DSN", "CREDITLIFE_SENTINELS", "CREDITLIFE_API_KEY", "CREDITLIFE_SESSION_REDIS_URL", "CREDITLIFE_SESSION_TTL",
                "CREDITLIFE_STATE_DIR", "CREDITLIFE_RUNTIME_DB"):
        monkeypatch.delenv(key, raising=False)
