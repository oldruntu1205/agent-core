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
    """进程内一次性票据签发器（不落盘、不写日志）。

    `_used` 记录 nonce → 过期时间。清理**只删已过期**的条目；若有效条目已达上限，
    签发直接失败（fail-closed）——绝不能为了腾空间丢掉"仍在有效期内"的已用记录，
    否则被移除的 nonce 对应票据就可重放（L1 反例）。
    """

    def __init__(self, ttl: int = 30, max_used: int = 10000, clock=None):
        self.ttl = int(ttl)
        self.max_used = max(1, int(max_used))
        self._clock = clock or time.time          # 可注入（测试用固定时钟）
        self._secret = secrets.token_bytes(32)
        self._used: dict[str, float] = {}       # nonce -> 过期时间戳

    def _sign(self, body: str) -> str:
        return hmac.new(self._secret, body.encode(), hashlib.sha256).hexdigest()[:32]

    def _purge_expired(self, now: float) -> None:
        expired = [n for n, exp in self._used.items() if exp <= now]
        for n in expired:
            self._used.pop(n, None)

    def issue(self, scope: str = "sse") -> dict:
        now = self._clock()
        self._purge_expired(now)
        if len(self._used) >= self.max_used:
            # 有效期内的已用票据太多：拒绝签发，而不是删记录腾位置
            raise TicketError("票据签发过于频繁（已用票据池满），请稍后重试")
        exp = int(now) + self.ttl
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
        now = self._clock()
        if now >= exp:
            raise TicketError("票据已过期")
        self._purge_expired(now)
        if nonce in self._used:
            raise TicketError("票据已使用（一次性）")
        # 兑换侧也守容量：预签发多张后逐张兑换，不能让池子超过上限（fail-closed）
        if len(self._used) >= self.max_used:
            raise TicketError("票据池已满，拒绝兑换（请稍后重试）")
        self._used[nonce] = float(exp)


def check_auth_header(header: str, token: str) -> bool:
    if not token:
        return True
    got = header[7:].strip() if header.startswith("Bearer ") else header.strip()
    return hmac.compare_digest(got.encode(), token.encode())


__all__ = ["TicketIssuer", "TicketError", "check_auth_header"]
