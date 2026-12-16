import asyncio
from collections import OrderedDict, deque
from datetime import datetime
import logging
import math
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Annotated
from urllib.parse import quote, urlparse

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Path as FastAPIPath, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, StringConstraints, field_validator

from analyzer import DealAnalyzer
from config import (
    ALLOWED_ORIGINS,
    APP_ENV,
    DAILY_AI_LIMIT,
    FOOD_NUTRITION_API_KEY,
    GEMINI_API_KEY,
    HOST,
    PORT,
    ROOT_PATH,
)
from crawler import fetch_food_post_list, fetch_post_detail
from database import DatabaseManager, detect_mall_name
from nutrition import fetch_nutrition_summary

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("hotdealai.web")

BASE_DIR = Path(__file__).resolve().parent
WEB_DIR = BASE_DIR / "web"
STATIC_DIR = WEB_DIR / "static"

IS_DEV = APP_ENV == "development"

POST_ID_RE = re.compile(r"^\d{1,15}$")
PostIdStr = Annotated[str, StringConstraints(pattern=r"^\d{1,15}$")]
PostIdPath = Annotated[str, FastAPIPath(pattern=r"^\d{1,15}$")]
JobIdPath = Annotated[str, FastAPIPath(pattern=r"^[0-9a-f]{12}$")]

ANALYZE_COOLDOWN_SECONDS = 600  # 10분
COMMENT_COOLDOWN_SECONDS = 300  # 5분
SEARCH_CACHE_TTL_SECONDS = 300  # 5분
SEARCH_CACHE_MAX_SIZE = 100

CSP_POLICY = (
    "default-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "frame-ancestors 'none'"
)

app = FastAPI(
    title="HotdealAI Web",
    description="AI 기반 식품 핫딜 분석 및 영양성분 비교 웹 서비스",
    root_path=ROOT_PATH,
    docs_url="/docs" if IS_DEV else None,
    redoc_url="/redoc" if IS_DEV else None,
    openapi_url="/openapi.json" if IS_DEV else None,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type"],
)

if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

db = DatabaseManager()

_state_lock = threading.Lock()
_analyze_jobs: dict[str, dict] = {}
_in_flight_posts: set[str] = set()
_in_flight_comments: set[str] = set()
_analyze_cooldowns: dict[str, float] = {}
_comment_cooldowns: dict[str, float] = {}
_search_cache: OrderedDict[tuple[str, bool, int], tuple[float, dict]] = OrderedDict()
_db_revision: int = 0


def _bump_db_revision():
    global _db_revision
    with _state_lock:
        _db_revision += 1
        _search_cache.clear()


def _get_db_revision() -> int:
    with _state_lock:
        return _db_revision


class DailyQuotaTracker:
    """서버 전체 일일 Gemini AI 호출 총합 제한기 (자정 기준 자동 리셋)."""

    def __init__(self, limit: int):
        self._lock = threading.Lock()
        self.limit = max(0, limit)
        self._day = self._today()
        self._count = 0

    @staticmethod
    def _today() -> str:
        return datetime.now().strftime("%Y-%m-%d")

    def _reset_if_needed(self):
        today = self._today()
        if today != self._day:
            self._day = today
            self._count = 0

    def remaining(self) -> int:
        with self._lock:
            self._reset_if_needed()
            return max(0, self.limit - self._count)

    def consume(self, cost: int = 1) -> tuple[bool, int]:
        with self._lock:
            self._reset_if_needed()
            if self._count + cost > self.limit:
                return False, max(0, self.limit - self._count)
            self._count += cost
            return True, max(0, self.limit - self._count)


daily_ai_quota = DailyQuotaTracker(DAILY_AI_LIMIT)


def _enforce_daily_ai_quota(consume: bool = True):
    if consume:
        allowed, _ = daily_ai_quota.consume(1)
    else:
        allowed = daily_ai_quota.remaining() > 0
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail=f"오늘의 서버 AI 호출 한도({daily_ai_quota.limit}회)를 모두 사용했습니다. 내일 다시 이용해 주세요.",
        )


class SlidingWindowRateLimiter:
    """IP + 엔드포인트 버킷별 슬라이딩 윈도우 요청 제한기."""

    def __init__(self):
        self._lock = threading.Lock()
        self._buckets: dict[tuple[str, str], deque[float]] = {}
        self._last_gc = time.monotonic()

    def check(self, bucket: str, client_ip: str, limit: int, window_seconds: int) -> tuple[bool, int]:
        now = time.monotonic()
        cutoff = now - window_seconds
        key = (bucket, client_ip)
        with self._lock:
            if now - self._last_gc > 300:
                stale_keys = [
                    k for k, dq in self._buckets.items()
                    if not dq or dq[-1] < now - 3600
                ]
                for k in stale_keys:
                    self._buckets.pop(k, None)
                self._last_gc = now

            dq = self._buckets.setdefault(key, deque())
            while dq and dq[0] <= cutoff:
                dq.popleft()

            if len(dq) >= limit:
                retry_after = max(1, math.ceil(dq[0] + window_seconds - now))
                return False, retry_after

            dq.append(now)
            return True, 0


rate_limiter = SlidingWindowRateLimiter()


def _is_trusted_proxy(request: Request) -> bool:
    peer = request.client.host if request.client else ""
    return peer in ("127.0.0.1", "::1")


def _get_client_ip(request: Request) -> str:
    peer = request.client.host if request.client else "unknown"
    if _is_trusted_proxy(request):
        real_ip = (request.headers.get("x-real-ip") or "").strip()
        if real_ip and len(real_ip) <= 64:
            return real_ip
    return peer


def _is_https_request(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    if _is_trusted_proxy(request):
        proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
        return proto == "https"
    return False


def _enforce_rate_limit(request: Request, bucket: str, limit: int, window_seconds: int):
    client_ip = _get_client_ip(request)
    allowed, retry_after = rate_limiter.check(bucket, client_ip, limit, window_seconds)
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail=f"요청이 너무 많습니다. {retry_after}초 후 다시 시도해 주세요.",
            headers={"Retry-After": str(retry_after)},
        )


def require_local_only(request: Request):
    """DB 삭제 API는 서버 로컬(127.0.0.1/::1) 직접 호출만 허용하고 외부 IP 및 프록시 경유 요청은 403 차단."""
    peer = request.client.host if request.client else ""
    if peer not in ("127.0.0.1", "::1"):
        raise HTTPException(status_code=403, detail="DB 삭제 API는 서버 로컬에서만 호출할 수 있습니다.")

    x_real_ip = (request.headers.get("x-real-ip") or "").strip()
    if x_real_ip and x_real_ip not in ("127.0.0.1", "::1"):
        raise HTTPException(status_code=403, detail="DB 삭제 API는 외부에서 호출할 수 없습니다.")

    x_fwd_for = (request.headers.get("x-forwarded-for") or "").strip()
    if x_fwd_for:
        hops = [h.strip() for h in x_fwd_for.split(",") if h.strip()]
        if any(hop not in ("127.0.0.1", "::1") for hop in hops):
            raise HTTPException(status_code=403, detail="DB 삭제 API는 외부에서 호출할 수 없습니다.")


def _normalize_origin(raw_url: str) -> str:
    parsed = urlparse((raw_url or "").strip())
    if parsed.scheme in ("http", "https") and parsed.netloc:
        return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
    return ""


def _allowed_origin_set(request: Request) -> set[str]:
    allowed = {o.lower().rstrip("/") for o in ALLOWED_ORIGINS}
    host = (request.headers.get("host") or "").strip().lower()
    if host:
        scheme = "https" if _is_https_request(request) else "http"
        allowed.add(f"{scheme}://{host}")
    return allowed


@app.middleware("http")
async def security_headers_and_origin_middleware(request: Request, call_next):
    if request.method in ("POST", "PATCH", "DELETE"):
        raw_origin = request.headers.get("origin")
        raw_referer = request.headers.get("referer")
        candidate = _normalize_origin(raw_origin) if raw_origin else _normalize_origin(raw_referer or "")
        if raw_origin or raw_referer:
            if not candidate or candidate not in _allowed_origin_set(request):
                return JSONResponse(
                    status_code=403,
                    content={"detail": "허용되지 않은 출처(Origin)의 요청입니다."},
                )

    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    if not (IS_DEV and request.url.path.startswith(("/docs", "/redoc"))):
        response.headers.setdefault("Content-Security-Policy", CSP_POLICY)
    return response


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    logger.error("Unhandled server error on %s %s: %s", request.method, request.url.path, _sanitize_error(exc))
    return JSONResponse(
        status_code=500,
        content={"detail": "서버 내부 오류가 발생했습니다. 잠시 후 다시 시도해 주세요."},
    )


class CrawlRequest(BaseModel):
    limit: int = Field(default=50, ge=10, le=150)


class BatchAnalyzeRequest(BaseModel):
    post_ids: list[PostIdStr] = Field(min_length=1, max_length=50)


class AISearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=200)
    strict_confirmed: bool = False

    @field_validator("query")
    @classmethod
    def validate_query_non_blank(cls, value: str) -> str:
        cleaned = (value or "").strip()
        if not cleaned:
            raise ValueError("검색어를 입력해 주세요.")
        if len(cleaned) > 200:
            raise ValueError("검색어는 200자 이하로 입력해 주세요.")
        return cleaned


class EndedToggleRequest(BaseModel):
    is_ended: bool


class DeleteDealsRequest(BaseModel):
    post_ids: list[PostIdStr] = Field(min_length=1, max_length=200)


_KEY_PARAM_RE = re.compile(
    r"(?i)(serviceKey|api_key|apikey|key|token)=([^&\s'\"]+)"
)
_GOOG_HEADER_RE = re.compile(r"(?i)(x-goog-api-key[:=]\s*)([^\s,'\"]+)")


def _sanitize_error(err: Exception | str) -> str:
    """에러 메시지나 로그에서 API 키가 절대 노출되지 않도록 마스킹."""
    msg = str(err) if err is not None else ""
    for secret in (GEMINI_API_KEY, FOOD_NUTRITION_API_KEY):
        clean_secret = (secret or "").strip()
        if clean_secret:
            msg = msg.replace(clean_secret, "[REDACTED]")
            msg = msg.replace(quote(clean_secret, safe=""), "[REDACTED]")
    msg = _KEY_PARAM_RE.sub(r"\1=[REDACTED]", msg)
    msg = _GOOG_HEADER_RE.sub(r"\1[REDACTED]", msg)
    return msg


def _build_safe_post_url(post_id: str) -> str:
    if not POST_ID_RE.fullmatch(post_id or ""):
        raise ValueError("유효하지 않은 게시글 ID입니다.")
    return f"https://arca.live/b/hotdeal/{post_id}"


def _analyze_single_deal_sync(deal: dict, *, force_refresh: bool = False) -> dict:
    """단일 핫딜 게시글을 크롤링 + Gemini AI 분석 + 식약처 영양정보 조회 후 DB에 저장."""
    analyzer = DealAnalyzer()
    post_id = deal["post_id"]
    post_url = _build_safe_post_url(post_id)
    detail = fetch_post_detail(post_url)

    result = analyzer.analyze(
        deal["raw_title"],
        detail["body_text"],
        detail["comments_text"],
    )

    purchase_url = detail["purchase_urls"][0] if detail["purchase_urls"] else post_url
    mall_name = deal.get("mall_name")
    if not mall_name or mall_name == "기타":
        mall_name = detect_mall_name(deal["raw_title"], purchase_url)
    is_ended = 1 if (deal.get("is_ended") or detail.get("is_ended")) else 0

    prev_nut = deal.get("nutrition_info") or ""
    if prev_nut == "__LOADING__":
        prev_nut = ""

    updated = dict(deal)
    updated.update({
        "post_url": post_url,
        "body_text": detail["body_text"],
        "key_summary": result["key_summary"],
        "comments_text": detail["comments_text"],
        "comment_count": detail["comment_count"],
        "comment_summary": result["comment_summary"],
        "comment_sentiment": result["comment_sentiment"],
        "deal_alert": result["deal_alert"],
        "product_name": result["product_name"],
        "mall_name": mall_name,
        "sale_price": result["sale_price"],
        "shipping_fee": result["shipping_fee"],
        "purchase_condition": result["purchase_condition"],
        "reward_benefit": result["reward_benefit"],
        "discount_rate": result["discount_rate"],
        "discount_text": result["discount_text"],
        "total_amount": result["total_amount"],
        "unit_type": result["unit_type"],
        "unit_price_100": result["unit_price_100"],
        "unit_price_text": result["unit_price_text"],
        "purchase_url": purchase_url,
        "nutrition_info": prev_nut,
        "is_ended": is_ended,
        "is_analyzed": 1,
    })
    db.update_analyzed_deal(updated)

    try:
        nutrition_info = fetch_nutrition_summary(
            result["product_name"],
            result.get("nutrition_keywords"),
            selector_fn=analyzer.select_best_nutrition_item,
            force_refresh=force_refresh,
            unit_type=result.get("unit_type"),
        )
    except Exception as nut_err:
        logger.warning("Nutrition lookup failed for %s: %s", post_id, _sanitize_error(nut_err))
        nutrition_info = "식약처 영양정보 조회 중 일시적인 오류가 발생했습니다."

    updated = {**updated, "nutrition_info": nutrition_info}
    db.update_analyzed_deal(updated)
    return updated


def _run_batch_job(job_id: str, target_deals: list[dict]):
    total = len(target_deals)
    for idx, deal in enumerate(target_deals):
        post_id = deal["post_id"]
        with _state_lock:
            job = _analyze_jobs[job_id]
            if job["cancelled"]:
                job["status"] = "cancelled"
                return
            job["current"] = idx + 1
            job["current_title"] = deal.get("raw_title", "")
            if post_id in _in_flight_posts:
                continue
            _in_flight_posts.add(post_id)

        try:
            fresh = db.get_deal_by_id(post_id)
            if not fresh or fresh.get("is_analyzed"):
                continue

            allowed, _ = daily_ai_quota.consume(1)
            if not allowed:
                with _state_lock:
                    _analyze_jobs[job_id]["status"] = "quota_exceeded"
                return

            updated = _analyze_single_deal_sync(fresh, force_refresh=False)
            with _state_lock:
                _analyze_cooldowns[post_id] = time.monotonic()
                _analyze_jobs[job_id]["completed_ids"].append(updated["post_id"])
            _bump_db_revision()
        except Exception as err:
            logger.error("Batch analyze failed for %s: %s", post_id, _sanitize_error(err))
            with _state_lock:
                _analyze_jobs[job_id]["failed"].append({
                    "post_id": post_id,
                    "title": deal.get("raw_title", ""),
                    "error": "분석 처리 중 오류가 발생했습니다.",
                })
        finally:
            with _state_lock:
                _in_flight_posts.discard(post_id)

        if idx < total - 1:
            time.sleep(0.5)

    with _state_lock:
        job = _analyze_jobs[job_id]
        if job["cancelled"]:
            job["status"] = "cancelled"
        elif job["status"] == "running":
            job["status"] = "completed"


@app.get("/")
async def serve_index():
    index_path = WEB_DIR / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=404, detail="index.html not found")
    return FileResponse(str(index_path))


@app.get("/api/health")
async def health_check():
    return {"status": "ok"}


@app.get("/api/deals")
async def list_deals():
    deals = await asyncio.to_thread(db.get_all_deals)
    return {"deals": deals, "count": len(deals)}


@app.get("/api/deals/{post_id}")
async def get_deal(post_id: PostIdPath):
    deal = await asyncio.to_thread(db.get_deal_by_id, post_id)
    if not deal:
        raise HTTPException(status_code=404, detail="게시글을 찾을 수 없습니다.")
    return {"deal": deal}


@app.post("/api/deals/crawl")
async def crawl_deals(req: CrawlRequest, request: Request):
    _enforce_rate_limit(request, "crawl", limit=2, window_seconds=60)

    def _crawl():
        posts = fetch_food_post_list(limit=req.limit)
        new_count = 0
        for post in posts:
            if not db.exists(post["post_id"]):
                new_count += 1
            db.insert_stub_post(post)
        return {"new_count": new_count, "fetched_count": len(posts)}

    try:
        result = await asyncio.to_thread(_crawl)
        _bump_db_revision()
        return result
    except Exception as e:
        logger.error("Crawl failed: %s", _sanitize_error(e))
        raise HTTPException(
            status_code=500,
            detail="최신 핫딜 수집 중 오류가 발생했습니다. 잠시 후 다시 시도해 주세요.",
        )


@app.post("/api/deals/{post_id}/analyze")
async def analyze_deal(
    post_id: PostIdPath,
    request: Request,
    force: bool = Query(default=False),
):
    _enforce_rate_limit(request, "analyze_single", limit=10, window_seconds=60)

    target = await asyncio.to_thread(db.get_deal_by_id, post_id)
    if not target:
        raise HTTPException(status_code=404, detail="게시글을 찾을 수 없습니다.")

    if target.get("is_analyzed") and not force:
        return {"deal": target, "cached": True}

    now = time.monotonic()
    with _state_lock:
        if post_id in _in_flight_posts:
            raise HTTPException(status_code=409, detail="이 게시글은 현재 분석이 진행 중입니다.")
        if force:
            last_ts = _analyze_cooldowns.get(post_id)
            if last_ts is not None and (now - last_ts) < ANALYZE_COOLDOWN_SECONDS:
                wait_sec = max(1, math.ceil(ANALYZE_COOLDOWN_SECONDS - (now - last_ts)))
                raise HTTPException(
                    status_code=429,
                    detail=f"동일 게시글 재분석은 10분마다 가능합니다. ({wait_sec}초 후 재시도)",
                    headers={"Retry-After": str(wait_sec)},
                )
        _in_flight_posts.add(post_id)

    try:
        _enforce_daily_ai_quota(consume=True)
        updated = await asyncio.to_thread(_analyze_single_deal_sync, target, force_refresh=force)
        with _state_lock:
            _analyze_cooldowns[post_id] = time.monotonic()
        _bump_db_revision()
        return {"deal": updated, "cached": False}
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Single analyze failed for %s: %s", post_id, _sanitize_error(e))
        raise HTTPException(
            status_code=500,
            detail="AI 분석 중 오류가 발생했습니다. 잠시 후 다시 시도해 주세요.",
        )
    finally:
        with _state_lock:
            _in_flight_posts.discard(post_id)


@app.post("/api/jobs/analyze")
async def start_batch_analyze(req: BatchAnalyzeRequest, request: Request):
    _enforce_rate_limit(request, "batch_analyze", limit=2, window_seconds=600)
    _enforce_daily_ai_quota(consume=False)

    with _state_lock:
        for existing in _analyze_jobs.values():
            if existing["status"] == "running":
                raise HTTPException(status_code=409, detail="이미 일괄 분석 작업이 진행 중입니다.")

    unique_ids = list(dict.fromkeys(req.post_ids))
    deals = await asyncio.to_thread(db.get_all_deals)
    deal_map = {d["post_id"]: d for d in deals}
    targets = [
        deal_map[pid]
        for pid in unique_ids
        if pid in deal_map and not deal_map[pid].get("is_analyzed")
    ]
    if not targets:
        raise HTTPException(status_code=400, detail="분석할 미분석 게시글이 없습니다.")

    job_id = uuid.uuid4().hex[:12]
    with _state_lock:
        if len(_analyze_jobs) > 30:
            done_keys = [k for k, v in _analyze_jobs.items() if v["status"] != "running"]
            for k in done_keys[:15]:
                _analyze_jobs.pop(k, None)

        _analyze_jobs[job_id] = {
            "job_id": job_id,
            "status": "running",
            "cancelled": False,
            "current": 0,
            "total": len(targets),
            "current_title": "",
            "completed_ids": [],
            "failed": [],
        }

    thread = threading.Thread(target=_run_batch_job, args=(job_id, targets), daemon=True)
    thread.start()
    return {"job_id": job_id, "total": len(targets)}


@app.get("/api/jobs/active")
async def get_active_job():
    with _state_lock:
        for job in _analyze_jobs.values():
            if job["status"] == "running":
                return {"job": dict(job)}
        return {"job": None}


@app.get("/api/jobs/{job_id}")
async def get_job_status(job_id: JobIdPath):
    with _state_lock:
        job = _analyze_jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="작업을 찾을 수 없습니다.")
        return dict(job)


@app.post("/api/jobs/{job_id}/cancel")
async def cancel_job(job_id: JobIdPath, request: Request):
    _enforce_rate_limit(request, "write_ops", limit=30, window_seconds=60)
    with _state_lock:
        job = _analyze_jobs.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="작업을 찾을 수 없습니다.")
        job["cancelled"] = True
        return {"status": "cancelling"}


@app.post("/api/deals/search-ai")
async def search_deals_ai(req: AISearchRequest, request: Request):
    _enforce_rate_limit(request, "search_ai", limit=10, window_seconds=60)

    rev = _get_db_revision()
    cache_key = (req.query.lower(), req.strict_confirmed, rev)
    now = time.monotonic()
    with _state_lock:
        cached = _search_cache.get(cache_key)
        if cached and (now - cached[0]) < SEARCH_CACHE_TTL_SECONDS:
            _search_cache.move_to_end(cache_key)
            return {**cached[1], "cached": True}
        elif cached:
            _search_cache.pop(cache_key, None)

    _enforce_daily_ai_quota(consume=True)

    deals = await asyncio.to_thread(db.get_all_deals)
    try:
        analyzer = await asyncio.to_thread(DealAnalyzer)
        res = await asyncio.to_thread(
            analyzer.search_deals, req.query, deals, req.strict_confirmed
        )
        with _state_lock:
            _search_cache[cache_key] = (time.monotonic(), res)
            _search_cache.move_to_end(cache_key)
            while len(_search_cache) > SEARCH_CACHE_MAX_SIZE:
                _search_cache.popitem(last=False)
        return {**res, "cached": False}
    except Exception as e:
        logger.error("AI search failed: %s", _sanitize_error(e))
        raise HTTPException(
            status_code=500,
            detail="AI 검색 중 오류가 발생했습니다. 잠시 후 다시 시도해 주세요.",
        )


@app.post("/api/deals/{post_id}/comment-summary")
async def resummarize_comments(post_id: PostIdPath, request: Request):
    _enforce_rate_limit(request, "comment_summary", limit=10, window_seconds=60)

    target = await asyncio.to_thread(db.get_deal_by_id, post_id)
    if not target:
        raise HTTPException(status_code=404, detail="게시글을 찾을 수 없습니다.")

    now = time.monotonic()
    with _state_lock:
        if post_id in _in_flight_comments:
            raise HTTPException(status_code=409, detail="이 게시글의 댓글 요약이 진행 중입니다.")
        last_ts = _comment_cooldowns.get(post_id)
        if last_ts is not None and (now - last_ts) < COMMENT_COOLDOWN_SECONDS:
            wait_sec = max(1, math.ceil(COMMENT_COOLDOWN_SECONDS - (now - last_ts)))
            raise HTTPException(
                status_code=429,
                detail=f"댓글 재요약은 5분마다 가능합니다. ({wait_sec}초 후 재시도)",
                headers={"Retry-After": str(wait_sec)},
            )
        _in_flight_comments.add(post_id)

    def _run():
        analyzer = DealAnalyzer()
        prod_name = target.get("product_name") or target.get("raw_title") or ""
        res = analyzer.summarize_comments(prod_name, target.get("comments_text") or "")
        db.update_comment_summary(
            post_id,
            res["comment_summary"],
            res["comment_sentiment"],
            res["deal_alert"],
        )
        return res

    try:
        _enforce_daily_ai_quota(consume=True)
        res = await asyncio.to_thread(_run)
        with _state_lock:
            _comment_cooldowns[post_id] = time.monotonic()
        _bump_db_revision()
        return res
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Comment summary failed for %s: %s", post_id, _sanitize_error(e))
        raise HTTPException(
            status_code=500,
            detail="댓글 요약 중 오류가 발생했습니다. 잠시 후 다시 시도해 주세요.",
        )
    finally:
        with _state_lock:
            _in_flight_comments.discard(post_id)


@app.patch("/api/deals/{post_id}/ended")
async def toggle_deal_ended(post_id: PostIdPath, req: EndedToggleRequest, request: Request):
    _enforce_rate_limit(request, "write_ops", limit=30, window_seconds=60)
    target = await asyncio.to_thread(db.get_deal_by_id, post_id)
    if not target:
        raise HTTPException(status_code=404, detail="게시글을 찾을 수 없습니다.")
    await asyncio.to_thread(db.set_deal_ended, post_id, req.is_ended)
    _bump_db_revision()
    return {"post_id": post_id, "is_ended": 1 if req.is_ended else 0}


@app.delete("/api/deals", dependencies=[Depends(require_local_only)])
@app.post("/api/deals/delete", dependencies=[Depends(require_local_only)])
async def delete_selected_deals(req: DeleteDealsRequest, request: Request):
    _enforce_rate_limit(request, "write_ops", limit=30, window_seconds=60)
    deleted = await asyncio.to_thread(db.delete_deals_by_ids, req.post_ids)
    _bump_db_revision()
    return {"deleted": deleted}


@app.delete("/api/deals/ended", dependencies=[Depends(require_local_only)])
async def delete_ended_deals(request: Request):
    _enforce_rate_limit(request, "write_ops", limit=30, window_seconds=60)
    deleted = await asyncio.to_thread(db.delete_ended_deals)
    _bump_db_revision()
    return {"deleted": deleted}


@app.delete("/api/deals/older-than/{days}", dependencies=[Depends(require_local_only)])
async def delete_older_deals(days: int, request: Request):
    _enforce_rate_limit(request, "write_ops", limit=30, window_seconds=60)
    if days < 1 or days > 365:
        raise HTTPException(status_code=400, detail="일수는 1~365 사이여야 합니다.")
    deleted = await asyncio.to_thread(db.delete_older_than_days, days)
    _bump_db_revision()
    return {"deleted": deleted}


if __name__ == "__main__":
    uvicorn.run("web_server:app", host=HOST, port=PORT, reload=False)
