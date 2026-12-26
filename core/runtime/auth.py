"""Authenticated, tenant-bound principals. Never infer tenancy from request parameters."""
import hmac
import json
import os
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from fastapi import HTTPException, Request

from .sessions import digest

API_KEY_HEADER = "X-API-Key"
ROLES = ("customer", "agent", "admin")
ACTIONS = frozenset({"history", "claim", "release", "revise", "accept", "reject"})


@dataclass(frozen=True)
class Identity:
    name: str
    role: str
    tenant: str = "default"
    permissions: frozenset = ACTIONS
    # Empty string is the historical self-only simulation, never a wildcard.
    # Explicit null disables account services even with a valid session.
    account_id: str | None = ""

    @property
    def subject(self):
        prefix = "" if self.tenant == "default" else self.tenant + ":"
        owner = f"{prefix}principal:{self.role}:{self.name}"
        if self.role == "customer" and self.account_id:
            return f"{owner}:account:{self.account_id}"
        return owner

    def binding(self, code_hash):
        return digest(json.dumps([self.tenant, self.name, self.role, sorted(self.permissions), self.account_id, code_hash]))


def identity_file():
    return Path(os.getenv("CREDITLIFE_IDENTITIES_FILE") or
                Path(__file__).resolve().parents[2] / "data/runtime/identities.json")


def load_accounts():
    # Read on each check so replacement, corruption and revocation take
    # effect immediately even for files with identical size and timestamp.
    try:
        content = identity_file().read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    return _validated_accounts(content).copy()


@lru_cache(maxsize=1)
def _validated_accounts(content):
    accounts, seen, grants = {}, set(), set()
    records = json.loads(content)
    if not isinstance(records, dict):
        raise ValueError("无效的工作台身份配置")
    for key, record in records.items():
        name = record.get("name", key)
        tenant = record.get("tenant", "default")
        role = record["role"]
        code_hash = record["digest"]
        permissions = frozenset(record.get("permissions", ACTIONS if role != "customer" else ()))
        if (not re.fullmatch(r"[a-zA-Z0-9_-]{1,32}", name) or name == "service"
                or not re.fullmatch(r"[a-z][a-z0-9_-]{0,30}", tenant)
                or role not in ROLES or not re.fullmatch("[a-f0-9]{64}", code_hash)
                or not permissions <= ACTIONS or ("permissions" in record and role != "agent")
                or (tenant, name) in seen or code_hash in accounts):
            raise ValueError("无效或重复的工作台身份")
        seen.add((tenant, name))
        account_id = record.get("account_id", "")
        if "account_id" in record:
            if role != "customer":
                raise ValueError("只有客户可以绑定个人账户")
            if account_id is not None:
                if (not isinstance(account_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,48}", account_id)
                        or (tenant, account_id) in grants):
                    raise ValueError("无效或重复的账户授权")
                grants.add((tenant, account_id))
        accounts[code_hash] = Identity(name, role, tenant, permissions, account_id)
    return accounts


def service_key():
    return os.getenv("CREDITLIFE_API_KEY", "").strip()


def bindings(accounts):
    key = service_key()
    return _binding_index(tuple(accounts.items()), digest(key) if key else None).copy()


@lru_cache(maxsize=1)
def _binding_index(entries, service_digest):
    result = {who.binding(code): who for code, who in entries}
    if service_digest:
        service = Identity("service", "admin")
        result[service.binding(service_digest)] = service
    return result


def current_accounts():
    # A small, operator-managed registry is atomically replaced on all local workers.
    # Do not keep granting old permissions when its replacement fails validation.
    try:
        return load_accounts()
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        raise HTTPException(503, "账号配置暂不可用") from None


def authenticate(request: Request) -> Identity:
    if getattr(request.state, "identity", None):
        return request.state.identity
    state = request.app.state
    authorization = request.headers.get("authorization", "")
    who = None
    if authorization:
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() == "bearer" and token and getattr(state, "sessions", None):
            binding = state.sessions.lookup(token)
            if binding:
                who = bindings(current_accounts()).get(binding)
                if who and who.tenant not in state.tenants:
                    raise HTTPException(503, "新租户尚未初始化")
                if who and state.tenants[who.tenant].runtime.is_revoked(digest(token)):
                    who = None
                if not who:
                    state.sessions.lookup(token, revoke=True)
    else:
        provided = request.headers.get(API_KEY_HEADER, "")
        expected = service_key()
        if provided and expected and hmac.compare_digest(provided.encode(), expected.encode()):
            who = Identity("service", "admin")
    if not who:
        raise HTTPException(401, "请登录，或重新验证已过期的身份")
    request.state.identity = who
    return who


def require_api_key(request: Request):
    who = authenticate(request)
    if who.role != "admin":
        raise HTTPException(403, "需要管理员权限")
    return who


def require_agent(request: Request):
    who = authenticate(request)
    if who.role == "customer":
        raise HTTPException(403, "需要坐席权限")
    return who


def login(request: Request):
    state = request.app.state
    code = request.headers.get(API_KEY_HEADER, "")
    if not code or request.headers.get("authorization"):
        raise HTTPException(401, "访问码无效")
    who = current_accounts().get(digest(code)) or authenticate(request)
    if who.tenant not in state.tenants:
        raise HTTPException(503, "新租户尚未初始化")
    request.state.identity = who
    token = state.sessions.issue(who.binding(digest(code)))
    return {"token": token, "name": who.name, "role": who.role, "tenant": who.tenant,
            "permissions": sorted(who.permissions), "expires_in": state.sessions.ttl}


def logout(request: Request):
    state = request.app.state
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() == "bearer" and token:
        # A stale replica can retain a deleted key. Fence it in the business DB
        # before acknowledging logout, then remove the short-lived cache entry.
        binding = state.sessions.lookup(token)
        who = bindings(current_accounts()).get(binding)
        if who and who.tenant in state.tenants:
            state.tenants[who.tenant].runtime.revoke_session(digest(token))
            request.state.identity = who
        state.sessions.lookup(token, revoke=True)
    return {"ok": True}
