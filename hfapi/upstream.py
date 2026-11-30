"""上游客户端：fnf-api-gw /jobs/v2/magi_2 的创建与查询（多账号版）。

计费红线：`create()` 是唯一会花钱的调用，只有 `ALLOW_BILLING=1` 且显式 dry_run=False 时才会走到这里。
`get_job()` 只读，但**要 JWT**：`GET /jobs?ids=<job_set_id>` 匿名是 401，
`GET /jobs/{id}` 压根不存在（恒 404，2026-11-30 用真实任务验证）。所以轮询同样依赖会话刷新。

**重试边界**（号池最关键的一条）：
  可重试 = 上游明确拒绝了这次请求，任务肯定没建 —— 401（会话失效）、429（限流）、
  403 Cloudflare 拦截。换一个号重发是安全的。
  不可重试 = 400/422（参数问题，换号也没用）、5xx（可能已受理）、网络异常（请求可能已到达）。
  后两类重发就是第二个计费任务，宁可报错让调用方自己决定。
"""
from __future__ import annotations

import time
from functools import lru_cache
from typing import Any

from .config import settings
from .convert import UPSTREAM_JOB_TYPE, task_from_job
from .errors import (
    CODE_AUTH,
    CODE_INTERNAL,
    CODE_INVALID,
    CODE_PLAN,
    CODE_QUOTA,
    CODE_RATE_LIMIT,
    CODE_UNAVAILABLE,
    ApiError,
    is_free_quota_exhausted,
    is_upstream_401,
)
from .pool import AccountPool, pool as default_pool
from .session import Session

def _retriable(exc: ApiError) -> bool:
    """上游明确没受理 ⇒ 换号重发不会多花钱。

    401 判的是 `upstream.http`，不是我们的 `http_status`：网关侧凭据失效对外是 502，
    因为「调用方自己的 token 错了」和「我们池子里的 cookie 过期了」是两回事。
    """
    if is_upstream_401(exc):
        return True
    if exc.code == CODE_QUOTA:
        # 免费额度耗尽不当限流：换号重试只会把每个号的免费额度都撞一遍，
        # 而真正的解法是降级到付费额度（由 create 内层处理）。
        return False
    if exc.code == CODE_PLAN:
        # 账号级门槛，但上游确实没受理 —— 换一个买了套餐的号就能成，重发安全。
        return True
    if exc.http_status == 429:
        return True
    return exc.code == CODE_UNAVAILABLE and exc.http_status == 503


@lru_cache(maxsize=1)
def _anonymous() -> Session:
    """查询用的匿名会话：`GET /jobs/{id}` 不需要登录，号池为空时也能查任务。"""
    return Session({})


def _with_free(body: dict[str, Any], use_free: bool) -> dict[str, Any]:
    """上游缺省 use_free_gens=false，所以「不用免费」= 直接不带这个键。"""
    out = dict(body)
    if use_free:
        out["use_free_gens"] = True
    else:
        out.pop("use_free_gens", None)
    return out


class Upstream:
    def __init__(self, pool: AccountPool | None = None) -> None:
        self.pool = pool or default_pool

    # ------------------------------------------------------------------ 创建
    def create(
        self,
        body: dict[str, Any],
        *,
        dry_run: bool = True,
        exclude: frozenset[str] = frozenset(),
    ) -> tuple[dict[str, Any], str | None, dict[str, Any]]:
        """返回 `(上游响应, 使用的账号 id, 计费元信息)`。

        元信息：`{"billing": "free"|"paid", "degraded": bool}`。
        `degraded=True` = 本来想用免费额度，上游明确说用完了，已自动切到付费额度重发。

        免费额度不是硬约束：额度用完还硬带 `use_free_gens=true` 会让整条链路恒 422
        （2026-11-30 线上就是这样：counter 归零后所有建任务全部 400）。
        422 表示上游**没有受理**，所以摘掉标志重发不会变成两个计费任务。

        失败时会自动换号重试，但只对「上游明确没受理」的情况——见模块文档。
        """
        url = f"{settings.gateway}/jobs/v2/{UPSTREAM_JOB_TYPE}"
        wanted_free = bool(body.get("use_free_gens"))
        if dry_run:
            return (
                {"dry_run": True, "url": url, "body": body},
                None,
                {"billing": "free" if wanted_free else "paid", "degraded": False},
            )

        tried = set(exclude)
        last: ApiError | None = None
        attempts = max(1, settings.pool_retry)

        for _ in range(attempts):
            try:
                acc = self.pool.acquire(frozenset(tried))
            except ApiError:
                if last is not None:      # 已经试过至少一个号，报更具体的那个错
                    break
                raise

            # 该号该型号刚撞过免费额度 → 直接走付费，省掉一次 422 往返
            use_free = wanted_free and not self.pool.free_dead(acc.id, UPSTREAM_JOB_TYPE)
            degraded = False

            while True:
                payload = _with_free(body, use_free)
                try:
                    r = acc.session.request("POST", url, json_body=payload)
                except Exception as exc:  # noqa: BLE001 网络层
                    err = ApiError(
                        CODE_INTERNAL,
                        f"上游网络异常，任务可能已提交，**不要自动重试**：{type(exc).__name__}: {exc}",
                        502,
                        upstream={"stage": "create", "unknown_outcome": True},
                    )
                    self.pool.release(acc, ok=False, exc=err)
                    raise err from exc

                try:
                    data = self._parse(r, stage="create")
                except ApiError as exc:
                    if use_free and is_free_quota_exhausted(exc):
                        # 同号降级，不换号：换号只是把别的号的免费额度再赌一遍，
                        # 而计费归属会漂到另一个号上。422 未受理，重发安全。
                        self.pool.mark_free_dead(acc.id, UPSTREAM_JOB_TYPE)
                        use_free = False
                        degraded = True
                        continue

                    self.pool.release(acc, ok=False, exc=exc)
                    if not _retriable(exc):
                        raise
                    tried.add(acc.id)
                    last = exc
                    break

                self.pool.release(acc, ok=True)
                return data, acc.id, {
                    "billing": "free" if use_free else "paid",
                    "degraded": degraded,
                }

        raise last or ApiError(CODE_UNAVAILABLE, "号池里没有可用账号", 503)

    def _parse(self, r: Any, *, stage: str) -> dict[str, Any]:
        text = (r.text or "")[:800]
        ctype = r.headers.get("content-type", "")

        if r.status_code == 403:
            if "job_minimum_basic_plan_required" in text:
                raise ApiError(
                    CODE_PLAN,
                    "该账号没有 Basic 及以上套餐（job_minimum_basic_plan_required）："
                    "免费额度用完后，付费额度也需要 Basic 订阅才能打开。换一个有额度的号，或升级套餐。",
                    403,
                    upstream={"stage": stage, "http": 403, "body": text[:400]},
                )
            if "html" in ctype:
                raise ApiError(
                    CODE_UNAVAILABLE,
                    "被 Cloudflare 拦截（需要 cf_clearance，或指纹不匹配）。重新导出 cookie，"
                    "并确认 HF_IMPERSONATE=chrome",
                    503,
                    upstream={"stage": stage, "http": 403, "body": text[:200]},
                )
        if r.status_code == 401:
            # 对外是 502：调用方的 token 没错，是我们池子里的 cookie 过期了
            raise ApiError(
                CODE_AUTH,
                "上游 401：cookie / Clerk 会话已失效，重新导入 cookie",
                502,
                upstream={"stage": stage, "http": 401, "body": text[:200]},
            )
        if r.status_code == 429:
            raise ApiError(
                CODE_RATE_LIMIT, "上游限流", 429,
                upstream={"stage": stage, "http": 429, "body": text[:200]},
            )
        if r.status_code in (400, 422):
            # 免费额度耗尽是「余额」问题，不是「参数」问题。混成 400 InvalidParameter
            # 会让调用方去改 prompt —— 改什么都没有用。
            if "free_generation_not_available" in text or "No free generations left" in text:
                raise ApiError(
                    CODE_QUOTA,
                    f"免费额度已用尽：{text[:200]}",
                    429,
                    upstream={"stage": stage, "http": r.status_code, "body": text[:400]},
                )
            raise ApiError(
                CODE_INVALID,
                f"上游拒绝参数：{text}",
                400,
                upstream={"stage": stage, "http": r.status_code, "body": text[:400]},
            )
        if r.status_code >= 500:
            raise ApiError(
                CODE_INTERNAL, f"上游 {r.status_code}", 502,
                upstream={"stage": stage, "http": r.status_code, "body": text[:200]},
            )
        if r.status_code != 200:
            raise ApiError(
                CODE_INTERNAL, f"上游意外状态 {r.status_code}", 502,
                upstream={"stage": stage, "http": r.status_code, "body": text[:200]},
            )

        try:
            data = r.json()
        except Exception as exc:
            raise ApiError(CODE_INTERNAL, f"上游返回非 JSON：{text[:200]}", 502) from exc
        if not isinstance(data, dict):
            raise ApiError(CODE_INTERNAL, "上游返回结构不是对象", 502)
        return data

    # ------------------------------------------------------------------ 查询
    def _session_for(self, account_id: str | None) -> Session:
        """优先用建任务的那个号（任务归属最稳），否则挑一个可用号，再不行匿名。"""
        acc = self.pool.pick(account_id)
        return acc.session if acc else _anonymous()

    def get_job(self, job_id: str, account_id: str | None = None) -> dict[str, Any]:
        """单任务查询。

        实测（2026-11-30，真实 job_set）：
          - `GET /jobs/{id}` **恒 404**，job id 和 job_set id 都一样 —— 这条路径根本不存在；
          - `GET /jobs?ids={job_set_id}` 正确，**必须带 JWT**，返回 `{"jobs":[{status, results}]}`；
          - `GET /job-sets/{id}` 也要 JWT（匿名 401），作为兜底。
        所以调用方必须传的是 **job_set_id**，且查询同样依赖会话刷新。
        """
        sess = self._session_for(account_id)
        r = sess.request("GET", f"{settings.gateway}/jobs?ids={job_id}", authed=True)
        if r.status_code == 200:
            try:
                data = r.json()
            except Exception as exc:
                raise ApiError(CODE_INTERNAL, "上游返回非 JSON", 502) from exc
            if isinstance(data, dict) and isinstance(data.get("jobs"), list) and data["jobs"]:
                return data
            raise ApiError("NotFound", f"上游查不到任务 {job_id}", 404)

        r2 = sess.request("GET", f"{settings.gateway}/job-sets/{job_id}", authed=True)
        if r2.status_code == 200:
            try:
                return r2.json()
            except Exception as exc:
                raise ApiError(CODE_INTERNAL, "上游返回非 JSON", 502) from exc
        raise ApiError("NotFound", f"上游查不到任务 {job_id}", 404)


def snapshot(upstream: Upstream, job_id: str, *, model_echo: str, submitted_at: int,
             account_id: str | None = None) -> dict[str, Any]:
    job = upstream.get_job(job_id, account_id)
    return task_from_job(job_id, job, model_echo=model_echo, submitted_at=submitted_at,
                         now=int(time.time()))
