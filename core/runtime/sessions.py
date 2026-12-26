"""Server-side sessions. Redis holds only token digests and opaque account bindings."""
import hashlib
import os
import secrets
import threading
import time

from fastapi import HTTPException
from redis import Redis, RedisError
from redis.sentinel import Sentinel


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def sentinel_client(factory):
    """Build matching sync or async master clients without URL fallback."""
    nodes = os.environ["CREDITLIFE_SENTINELS"].strip()
    options = dict(socket_connect_timeout=1, socket_timeout=1, decode_responses=True)
    endpoints = []
    for node in nodes.split(","):
        host, _, port = node.strip().rpartition(":")
        if not host or not port.isdigit() or not 0 < int(port) < 65536:
            raise ValueError("Sentinel 地址格式应为 host:port")
        endpoints.append((host.strip("[]"), int(port)))
    sentinel_options = dict(options, password=os.getenv("CREDITLIFE_SENTINEL_PASSWORD"),
                            username=os.getenv("CREDITLIFE_SENTINEL_USER"))
    sentinel = factory(endpoints, sentinel_kwargs=sentinel_options, **options)
    client = sentinel.master_for(
        os.getenv("CREDITLIFE_SENTINEL_MASTER", "creditlife"),
        password=os.getenv("CREDITLIFE_SESSION_REDIS_PASSWORD"),
        username=os.getenv("CREDITLIFE_SESSION_REDIS_USER"),
    )
    return sentinel, client


class Sessions:
    def __init__(self):
        url = os.getenv("CREDITLIFE_SESSION_REDIS_URL")
        nodes = os.getenv("CREDITLIFE_SENTINELS", "").strip()
        self.sentinel = None
        options = dict(socket_connect_timeout=1, socket_timeout=1, decode_responses=True)
        if nodes:
            if url:
                raise ValueError("请只配置一个 Redis 会话后端")
            self.sentinel, self.redis = sentinel_client(Sentinel)
        else:
            self.redis = Redis.from_url(url, **options) if url else None
        self.prefix = "creditlife:session:v1:" + os.getenv("CREDITLIFE_SESSION_NAMESPACE", "local") + ":"
        self.ttl = int(os.getenv("CREDITLIFE_SESSION_TTL", "3600"))
        if not 1 <= self.ttl <= 86400:
            raise ValueError("CREDITLIFE_SESSION_TTL must be 1..86400")
        self._local = {}
        self._lock = threading.Lock()

    def issue(self, binding):
        token = secrets.token_urlsafe(32)
        key = self.prefix + digest(token)
        if self.redis:
            try:
                self.redis.set(key, binding, ex=self.ttl)
            except RedisError:
                raise HTTPException(503, "会话服务暂不可用") from None
        else:
            with self._lock:
                now = time.monotonic()
                self._local = {k: v for k, v in self._local.items() if v[1] > now}
                if len(self._local) >= 1024:
                    raise HTTPException(429, "会话已满，请稍后再试")
                self._local[key] = (binding, now + self.ttl)
        return token

    def lookup(self, token, *, revoke=False):
        key = self.prefix + digest(token)
        if self.redis:
            try:
                return self.redis.getdel(key) if revoke else self.redis.get(key)
            except RedisError:
                raise HTTPException(503, "会话服务暂不可用") from None
        with self._lock:
            entry = self._local.pop(key, None) if revoke else self._local.get(key)
            if entry and time.monotonic() < entry[1]:
                return entry[0]
            self._local.pop(key, None)
            return None

    def close(self):
        self._local.clear()
        if self.redis:
            self.redis.close()
        if self.sentinel:
            for client in self.sentinel.sentinels:
                client.close()
