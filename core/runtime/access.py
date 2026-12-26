"""Server-owned account boundary. No chat text, model output or client-selected IDs."""
from dataclasses import dataclass

from fastapi import HTTPException

from .auth import Identity, authenticate
from .sessions import digest


# Preserve legacy tenant hints (ignored by tenant routing). Target overrides
# are never parsed as credentials, even when they equal the caller's name.
_TARGETS = frozenset({
    "account", "accountid", "owner", "ownerid", "subject", "role", "principal",
    "customerid", "target", "targetid", "targetuserid", "targetaccount",
    "targetaccountid", "sourceconversation", "sourceconvid", "history", "context",
    "impersonate", "permissions", "userid",
})


def check_target_fields(request, body=None):
    fields = list(request.query_params)
    fields.extend((body.model_extra or {}) if body is not None else ())
    fields.extend(key[2:] for key in request.headers if key.lower().startswith("x-"))
    if any(key.lower().replace("_", "").replace("-", "") in _TARGETS for key in fields):
        raise HTTPException(403, "不能指定账户或更换查询身份")


@dataclass(frozen=True)
class AccountAccess:
    principal: Identity
    conversation: str = ""

    @classmethod
    def require(cls, request, *, body=None, conversation=""):
        check_target_fields(request, body)
        who = authenticate(request)
        if (who.role != "customer" or who.account_id is None
                or (not who.account_id and not request.app.state.offline)):
            raise HTTPException(403, "当前身份没有个人账户访问权限")
        return cls(who, conversation)

    def bind(self, request, store, conversation):
        # The bearer itself must never be persisted or returned.
        header = request.headers.get("authorization", "")
        scheme, _, token = header.partition(" ")
        if scheme.lower() != "bearer" or not token or not store.bind_chat_session(
            conversation, self.principal.subject, digest("conversation:" + token)
        ):
            raise HTTPException(403, "该会话不属于当前登录，请新建会话")

    def verify(self, request, *, refresh=False):
        # Re-resolve the bearer and registry after long-running orchestration.
        # A revoked session or rebound account cannot commit its stale result.
        if refresh:
            request.state.identity = None
        current = authenticate(request)
        if current != self.principal or current.role != "customer" or current.account_id is None:
            raise HTTPException(403, "账户授权已变更")
        if self.conversation:
            store = request.app.state.tenants[current.tenant].runtime
            self.bind(request, store, self.conversation)
