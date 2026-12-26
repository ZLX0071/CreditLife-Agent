"""core.runtime — 运行时持久层（唯一公开入口）。

集中导出运行时存储、脱敏与身份校验接口。
禁止绕过本包深导入内部模块。
"""

from core.runtime.access import AccountAccess, check_target_fields
from core.runtime.auth import (
    API_KEY_HEADER, authenticate, bindings, identity_file, load_accounts, login, logout,
    require_agent, require_api_key,
)
from core.runtime.sessions import Sessions, sentinel_client
from core.runtime.migration import migrate_sqlite
from core.runtime.postgres import PostgresStore, StorageUnavailable
from core.runtime.masking import mask_pii
from core.runtime.store import (
    RUN_ACTIVE,
    RUN_CANCELLED,
    RUN_COMPLETED,
    RUN_FAILED,
    HANDOFF_ACCEPTED,
    HANDOFF_PENDING,
    HANDOFF_REJECTED,
    RuntimeStore,
)

__all__ = [
    "AccountAccess", "check_target_fields",
    "authenticate", "bindings", "Sessions", "sentinel_client", "identity_file", "load_accounts", "login", "logout", "require_agent",
    "migrate_sqlite", "RuntimeStore", "PostgresStore", "StorageUnavailable",
    "mask_pii",
    "require_api_key",
    "API_KEY_HEADER",
    "RUN_ACTIVE",
    "RUN_COMPLETED",
    "RUN_FAILED",
    "RUN_CANCELLED",
    "HANDOFF_PENDING",
    "HANDOFF_ACCEPTED",
    "HANDOFF_REJECTED",
]
