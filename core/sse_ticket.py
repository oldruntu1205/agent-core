"""控制台远程访问安全（R2-SEC-02）：长期 token 不得出现在 URL，SSE 用一次性票据。

历史实现：`/api/events?token=<长期 CONSOLE_TOKEN>`（EventSource 不能加请求头）。
后果：长期凭证进入浏览器历史、反代访问日志、启动日志、可能的备份/截图。

现在的做法（三者取一的最简可行版）：**一次性、短期、作用域受限的 SSE Ticket**
- `POST /api/events/ticket`（带 Authorization 头）→ 返回 ticket（默认 30s 有效、单次使用）
- `GET /api/events?ticket=...`：只认 ticket；`?token=` 一律拒绝（即使 token 正确）
- ticket 用进程内随机密钥 HMAC 签名，绑定过期时间；用后立即作废
"""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import time


class TicketError(PermissionError):
    code = "SSE_TICKET_INVALID"


class TicketIssuer:
    """进程内一次性票据签发器（不落盘、不写日志）。"""

    def __init__(self, ttl: int = 30):
        self.ttl = int(ttl)
        self._secret = secrets.token_bytes(32)
        self._used: set[str] = set()

    def _sign(self, body: str) -> str:
        return hmac.new(self._secret, body.encode(), hashlib.sha256).hexdigest()[:32]

    def issue(self, scope: str = "sse") -> dict:
        exp = int(time.time()) + self.ttl
        nonce = secrets.token_urlsafe(12)
        body = f"{scope}:{exp}:{nonce}"
        return {"ticket": f"{body}:{self._sign(body)}", "expires_in": self.ttl,
                "scope": scope}

    def consume(self, ticket: str, scope: str = "sse") -> None:
        """校验并**立即作废**；任何一项不符都抛 TicketError。"""
        raw = str(ticket or "")
        parts = raw.split(":")
        if len(parts) != 4:
            raise TicketError("票据格式非法")
        got_scope, exp_s, nonce, sig = parts
        body = f"{got_scope}:{exp_s}:{nonce}"
        if not hmac.compare_digest(sig, self._sign(body)):
            raise TicketError("票据签名不匹配")
        if got_scope != scope:
            raise TicketError(f"票据作用域不符：{got_scope} != {scope}")
        try:
            exp = int(exp_s)
        except ValueError:
            raise TicketError("票据过期时间非法")
        if time.time() > exp:
            raise TicketError("票据已过期")
        if nonce in self._used:
            raise TicketError("票据已使用（一次性）")
        self._used.add(nonce)
        if len(self._used) > 10000:                 # 简单防膨胀
            self._used = set(list(self._used)[-5000:])


def check_auth_header(header: str, token: str) -> bool:
    if not token:
        return True
    got = header[7:].strip() if header.startswith("Bearer ") else header.strip()
    return hmac.compare_digest(got.encode(), token.encode())


__all__ = ["TicketIssuer", "TicketError", "check_auth_header"]
