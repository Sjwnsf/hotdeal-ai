from concurrent.futures import ThreadPoolExecutor
import http.client
import json
import re
import time
import unicodedata
import urllib.error
import urllib.request
from decimal import Decimal, InvalidOperation
from urllib.parse import unquote, urlencode

import config
from nutrition_db import (
    LocalNutritionDB,
    normalize_food_key,
    score_candidate_item,
)


DEFAULT_URL = (
    "https://apis.data.go.kr/1471000/"
    "FoodNtrCpntDbInfo03/getFoodNtrCpntDbInq03"
)
PAGE_SIZE = 100
MAX_PARALLEL_PAGES = 3
MAX_PARALLEL_TOTAL = 300
REQUEST_TIMEOUT = 14
MAX_RETRIES = 2
RETRY_BACKOFFS = (0.8, 1.8)
MAX_CACHE_ENTRIES = 256

PACK = re.compile(
    r"\d+(?:\.\d+)?\s*(?:kg|mg|g|ml|l)(?![a-z])"
    r"(?:\s*[x×*+]\s*\d+\s*(?:개입|개|캔|병|팩|봉|박스|포|통|입|미)?)?"
    r"|\d+\s*(?:개입|개|캔|병|팩|봉|박스|포|통|입|미|번들|종)(?![가-힣])",
    re.IGNORECASE,
)

GENERIC_SUFFIXES = (
    "에너지음료", "탄산음료", "과채음료", "혼합음료", "기능성음료", "제로음료",
    "아이스크림", "오리지널", "오리지날", "비스킷", "크래커", "초콜릿", "초콜렛",
    "드링크", "통조림", "튜브형", "골라담기", "모음전", "기획팩", "대용량", "소용량",
    "음료", "젤리", "과자", "스낵", "쿠키", "케이크", "케익", "디저트",
    "세트", "기획", "단품", "정품", "국내산", "국산",
)

GENERIC_STOP_TOKENS = set(GENERIC_SUFFIXES) | {
    "제로", "저당", "무설탕", "무가당", "라이트", "플러스", "진한", "맛있는", "순수",
    "신상", "인기", "추천", "특가", "할인", "무료배송", "냉동", "냉장", "실온",
    "딸기맛", "초코맛", "바나나맛", "밀크맛", "사과맛", "포도맛", "복숭아맛", "오렌지맛",
    "딸기", "초코", "바나나", "치즈", "바닐라", "파인애플", "망고", "사과", "복숭아", "포도",
}

COMMON_BRANDS = (
    "농심", "오뚜기", "오리온", "해태제과", "해태", "롯데웰푸드", "롯데제과", "롯데칠성", "롯데",
    "크라운제과", "크라운", "빙그레", "동원F&B", "동원", "동서식품", "동서", "매일유업", "매일",
    "남양유업", "남양", "서울우유", "CJ제일제당", "CJ", "씨제이", "대상", "청정원", "풀무원",
    "삼양식품", "삼양", "팔도", "하림", "사조", "샘표", "백설", "비비고", "고메", "코카콜라",
    "펩시", "칠성", "웅진", "광동", "이금기", "신세계푸드", "더미식", "하리보", "크래프트",
)

ATTACHED_PREFIX_RE = re.compile(
    r"^(빅|미니|점보|슈퍼|대왕|더|뉴|리얼|프리미엄)(?=[가-힣]{2,})"
)
ATTACHED_ATTR_RE = re.compile(
    r"(?<=[가-힣])(?=제로|저당|무설탕|라이트|오리지널|오리지날)"
)

FIELDS = (
    ("열량", "AMT_NUM1", "kcal"),
    ("탄수화물", "AMT_NUM6", "g"),
    ("단백질", "AMT_NUM3", "g"),
    ("지방", "AMT_NUM4", "g"),
    ("당류", "AMT_NUM7", "g"),
    ("나트륨", "AMT_NUM13", "mg"),
)

FATAL_API_CODES = {
    "20": "식약처 API 서비스 접근 거부 (활용신청 상태 확인 필요)",
    "22": "식약처 API 일일 트래픽 제한을 초과했습니다",
    "30": "식약처 API 키가 등록되지 않았습니다",
    "31": "식약처 API 키 사용 기한이 만료되었습니다",
}
RETRYABLE_API_CODES = {"01", "04", "05", "10", "11"}
RETRYABLE_HTTP_CODES = {408, 429, 500, 502, 503, 504}

_PAGE_CACHE: dict[tuple[str, str, int], tuple[list[dict], int | None]] = {}


class NutritionLookupError(Exception):
    def __init__(self, message: str, *, retryable: bool = False, fatal: bool = False):
        super().__init__(message)
        self.retryable = retryable
        self.fatal = fatal


def clear_nutrition_cache():
    _PAGE_CACHE.clear()


def _product_name(text: str) -> str:
    # 포장 수량과 가격을 걷어내고 괄호 안의 맛이나 제품 구분은 보존한다.
    text = unicodedata.normalize("NFKC", text)
    text = PACK.sub(" ", text)
    text = re.sub(r"\d[\d,]*(?:\.\d+)?\s*(?:만\s*)?원", " ", text)
    text = re.sub(r"[()\[\],]", " ", text)
    return " ".join(text.split()).strip(" ,·×*/-")


def _name_key(text: str) -> str:
    return normalize_food_key(text)


def _strip_generic_suffixes(name: str) -> str:
    tokens = name.split()
    changed = True
    while changed and len(tokens) > 1:
        changed = False
        if tokens[-1] in GENERIC_SUFFIXES:
            tokens.pop()
            changed = True
    return " ".join(tokens).strip()


def _strip_leading_brand(name: str) -> str:
    tokens = name.split()
    if len(tokens) >= 2 and tokens[0] in COMMON_BRANDS:
        return " ".join(tokens[1:]).strip()
    for brand in COMMON_BRANDS:
        if name.startswith(brand) and len(name) > len(brand) + 1:
            rest = name[len(brand):].strip()
            if len(_name_key(rest)) >= 2:
                return rest
    return name


def _extract_brand_hints(raw_name: str) -> list[str]:
    norm = unicodedata.normalize("NFKC", raw_name or "")
    hints = []
    for brand in COMMON_BRANDS:
        if brand in norm:
            hints.append(_name_key(brand))
    for tok in norm.split():
        clean = _name_key(tok)
        if len(clean) >= 2 and clean not in hints:
            hints.append(clean)
    return hints[:6]


def _extract_match_tokens(name: str) -> list[str]:
    """로컬/온라인 후보 스코어링용 핵심 단어 토큰 목록 (접두어 분리·정규화 포함)"""
    brandless = _strip_leading_brand(name)
    spaced = ATTACHED_PREFIX_RE.sub(r"\1 ", brandless)
    spaced = ATTACHED_ATTR_RE.sub(" ", spaced)

    tokens: list[str] = []
    for raw_tok in spaced.split():
        if raw_tok in GENERIC_SUFFIXES:
            continue
        k = _name_key(raw_tok)
        if len(k) >= 2 and k not in tokens:
            tokens.append(k)
    return tokens


def _extract_distinctive_tokens(name: str, ai_primary: str, already_seen: set[str]) -> list[str]:
    """
    표기 변형·띄어쓰기 차이를 일반화해 돌파하기 위한 '핵심 고유명사 1단어' 추출.
    예: '팔도 빅뽀로로 제로 딸기맛' -> ['뽀로로']
        '오리온 진한 디저트 케익 오뜨 치즈' -> ['오뜨']
        '동원 쿨피스 파인애플' -> ['쿨피스']
    """
    brandless = _strip_leading_brand(name)
    spaced = ATTACHED_PREFIX_RE.sub(r"\1 ", brandless)
    spaced = ATTACHED_ATTR_RE.sub(" ", spaced)

    brand_keys = {_name_key(b) for b in COMMON_BRANDS}
    stop_keys = {_name_key(w) for w in GENERIC_STOP_TOKENS}

    scored: list[tuple[int, str]] = []
    for raw_tok in (spaced.split() + (ai_primary.split() if ai_primary else [])):
        tok = raw_tok.strip()
        # 접두어가 붙어 있으면 떼어낸 본체도 후보로 고려
        core_tok = ATTACHED_PREFIX_RE.sub("", tok).strip() or tok
        for cand in dict.fromkeys((core_tok, tok)):
            k = _name_key(cand)
            if len(k) < 2 or cand in already_seen or k in stop_keys or k in brand_keys:
                continue
            # 2~5글자 고유 제품명이 검색 정확도와 범위가 가장 이상적
            priority = 3 if 2 <= len(k) <= 5 else 1
            scored.append((priority, cand))

    result: list[str] = []
    seen: set[str] = set()
    for _, cand in sorted(scored, key=lambda x: (-x[0], len(x[1]))):
        if cand not in seen and cand not in already_seen:
            seen.add(cand)
            result.append(cand)
            if len(result) >= 2:
                break
    return result


def _generate_relaxed_queries(
    brandless_full: str,
    stripped: str,
    ai_primary: str,
    already_seen: set[str],
) -> list[str]:
    """
    1단계 구체 쿼리에서 찾지 못했을 때, 식약처 DB의 띄어쓰기/접두어 표기 차이를 극복하기 위한
    변형 쿼리 생성 (예: '빅뽀로로 제로 딸기맛' -> '빅 뽀로로 제로 딸기맛', '뽀로로 제로 딸기맛').
    """
    candidates: list[str] = []
    bases = [b for b in dict.fromkeys((brandless_full, stripped, ai_primary)) if b]

    for base in bases:
        spaced_prefix = ATTACHED_PREFIX_RE.sub(r"\1 ", base)
        spaced_both = ATTACHED_ATTR_RE.sub(" ", spaced_prefix)
        for v in (spaced_prefix, spaced_both):
            v = " ".join(v.split()).strip()
            if v != base:
                candidates.append(v)

        no_prefix = ATTACHED_PREFIX_RE.sub("", base).strip()
        if no_prefix and no_prefix != base:
            candidates.append(no_prefix)
            no_prefix_attr = " ".join(ATTACHED_ATTR_RE.sub(" ", no_prefix).split()).strip()
            if no_prefix_attr != no_prefix:
                candidates.append(no_prefix_attr)

        attr_spaced = " ".join(ATTACHED_ATTR_RE.sub(" ", base).split()).strip()
        if attr_spaced != base:
            candidates.append(attr_spaced)

    for cand in list(candidates) + bases:
        toks = cand.split()
        if len(toks) >= 3:
            short_2 = " ".join(toks[:2])
            if len(_name_key(short_2)) >= 3:
                candidates.append(short_2)

    relaxed: list[str] = []
    seen_text = set(already_seen)
    for q in candidates:
        q = q.strip()
        if len(_name_key(q)) < 2 or q in seen_text:
            continue
        seen_text.add(q)
        relaxed.append(q)
        if len(relaxed) >= 3:
            break
    return relaxed


def _build_query_plan(
    name: str,
    ai_keywords: list[str] | None,
) -> tuple[list[str], list[str], list[str], set[str]]:
    """
    1단계(specific_queries): 구체 제품명 중심 — 정확/유사 상용제품 빠른 적중
    1.5단계(relaxed_queries): 접두어·속성어 띄어쓰기/축약 + 핵심 고유명사 1단어 — 표기 차이 일반화 돌파
    2단계(fallback_queries): 표준 일반 품목명 — 앞 단계 모두 미적중 시 실행
    core_keys: 정확 일치(exact)로 인정할 핵심 제품명 정규화 키 집합
    """
    coca_cola = r"코카[\s·•.\-]*콜라"
    cola_name = re.sub(r"(?<=콜라)(?=제로|오리지널)", " ", name)
    if _name_key(cola_name) == "코카콜라":
        cola_name = "코카콜라"

    stripped = _strip_generic_suffixes(name)
    brandless = _strip_leading_brand(stripped)
    brandless_full = _strip_leading_brand(name)

    ai_clean = []
    for kw in (ai_keywords or []):
        if isinstance(kw, str):
            c = _product_name(kw)
            if len(_name_key(c)) >= 2:
                ai_clean.append(c)

    ai_primary = ai_clean[0] if ai_clean else ""
    ai_fallbacks = ai_clean[1:] if len(ai_clean) > 1 else []

    specific_raw: list[str] = []
    if re.search(coca_cola, cola_name):
        specific_raw.append(re.sub(coca_cola, "코카-콜라", cola_name))

    if ai_primary:
        specific_raw.append(ai_primary)
    if brandless and brandless != name:
        specific_raw.append(brandless)
    if stripped and stripped != name:
        specific_raw.append(stripped)
    if brandless_full and brandless_full != name:
        specific_raw.append(brandless_full)

    specific_raw.append(name)
    if " " in name and len(name.split()) <= 2:
        specific_raw.append(name.replace(" ", ""))

    specific_queries: list[str] = []
    seen_exact_text: set[str] = set()
    seen_keys: set[str] = set()

    for q in specific_raw:
        q = q.strip()
        k = _name_key(q)
        if len(k) < 2 or q in seen_exact_text:
            continue
        if k in seen_keys and not q.startswith("코카-콜라"):
            continue
        seen_exact_text.add(q)
        seen_keys.add(k)
        specific_queries.append(q)
        if len(specific_queries) >= 4:
            break

    # 1.5단계: 띄어쓰기/접두어 분리 변형 + 핵심 고유명사 단일 토큰
    relaxed_queries = _generate_relaxed_queries(
        brandless_full, stripped, ai_primary, seen_exact_text
    )
    seen_exact_text.update(relaxed_queries)

    distinctive = _extract_distinctive_tokens(name, ai_primary, seen_exact_text)
    for dt in distinctive:
        if dt not in seen_exact_text:
            seen_exact_text.add(dt)
            relaxed_queries.append(dt)

    # 2단계 폴백 쿼리 (AI 2~3순위 표준 품목명)
    fallback_queries: list[str] = []
    for q in ai_fallbacks:
        k = _name_key(q)
        if len(k) >= 2 and k not in seen_keys and q not in seen_exact_text:
            seen_exact_text.add(q)
            seen_keys.add(k)
            fallback_queries.append(q)
            if len(fallback_queries) >= 2:
                break

    core_keys = {
        k for k in (
            _name_key(name),
            _name_key(stripped),
            _name_key(brandless),
            _name_key(brandless_full),
        )
        if len(k) >= 2
    }
    if ai_primary:
        pk = _name_key(ai_primary)
        if len(pk) >= 2 and ai_primary not in GENERIC_SUFFIXES:
            core_keys.add(pk)

    return specific_queries, relaxed_queries, fallback_queries, core_keys


def _queries(name: str, ai_keywords: list[str] | None) -> list[str]:
    """기존 테스트/외부 호출 호환용: 전체 조회 쿼리 목록 반환"""
    spec, rel, fb, _ = _build_query_plan(name, ai_keywords)
    return spec + rel + fb


def _extract_xml_error_code(raw_text: str) -> str | None:
    m = re.search(r"<returnReasonCode>\s*([0-9A-Za-z]+)\s*</returnReasonCode>", raw_text)
    return m.group(1) if m else None


def _fetch_page_once(url: str, key: str, query: str, page: int) -> tuple[list[dict], int | None]:
    params = urlencode({
        "serviceKey": key,
        "FOOD_NM_KR": query,
        "type": "json",
        "pageNo": page,
        "numOfRows": PAGE_SIZE,
    })
    request = urllib.request.Request(
        f"{url}?{params}",
        headers={
            "Accept": "application/json",
            "User-Agent": "HotdealAI/1.0",
        },
    )

    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
            raw_bytes = response.read()
            raw_text = raw_bytes.decode("utf-8-sig")
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise NutritionLookupError(
                f"식약처 API 인증/권한 오류 (HTTP {exc.code}, 서비스 키 및 활용승인 확인 필요)",
                retryable=False,
                fatal=True,
            ) from None
        raise NutritionLookupError(
            f"식약처 API HTTP {exc.code} 오류",
            retryable=exc.code in RETRYABLE_HTTP_CODES,
        ) from None
    except (TimeoutError, urllib.error.URLError, http.client.HTTPException, OSError):
        raise NutritionLookupError(
            "식약처 API 연결 실패 또는 응답 지연",
            retryable=True,
        ) from None
    except UnicodeError:
        raise NutritionLookupError(
            "식약처 API 응답 인코딩 오류",
            retryable=True,
        ) from None

    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError:
        xml_code = _extract_xml_error_code(raw_text)
        if xml_code in FATAL_API_CODES:
            raise NutritionLookupError(FATAL_API_CODES[xml_code], retryable=False, fatal=True) from None
        if xml_code in RETRYABLE_API_CODES:
            raise NutritionLookupError(f"식약처 API 일시적 서버 오류 (코드 {xml_code})", retryable=True) from None
        raise NutritionLookupError(
            "식약처 API가 JSON 응답을 반환하지 않았습니다",
            retryable=True,
        ) from None

    root = data.get("response", data) if isinstance(data, dict) else None
    header = root.get("header") if isinstance(root, dict) else None
    if not isinstance(header, dict):
        raise NutritionLookupError("식약처 API 응답 형식 확인 필요", retryable=True)

    code = str(header.get("resultCode", "")).strip()
    if code == "03":
        return [], 0
    if code not in {"00", "0"}:
        if code in FATAL_API_CODES:
            raise NutritionLookupError(FATAL_API_CODES[code], retryable=False, fatal=True)
        safe_code = code if re.fullmatch(r"[0-9]{1,3}", code) else "확인 불가"
        raise NutritionLookupError(
            f"식약처 API 응답 오류 (코드 {safe_code})",
            retryable=code in RETRYABLE_API_CODES,
        )

    body = root.get("body")
    if not isinstance(body, dict):
        raise NutritionLookupError("식약처 API 응답 본문 확인 필요", retryable=True)

    items = body.get("items") or []
    if isinstance(items, dict) and "FOOD_NM_KR" not in items:
        items = items.get("item") or []
    if isinstance(items, dict):
        items = [items]
    if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
        raise NutritionLookupError("식약처 API 후보 데이터 형식 확인 필요", retryable=False)

    try:
        total = int(body["totalCount"])
    except (KeyError, TypeError, ValueError):
        total = None

    return items, total


def _fetch_page(
    url: str,
    key: str,
    query: str,
    page: int,
    *,
    use_cache: bool = True,
) -> tuple[list[dict], int | None]:
    cache_key = (url, query, page)
    if use_cache and cache_key in _PAGE_CACHE:
        return _PAGE_CACHE[cache_key]

    last_err: NutritionLookupError | None = None
    for attempt in range(MAX_RETRIES + 1):
        try:
            result = _fetch_page_once(url, key, query, page)
            if len(_PAGE_CACHE) >= MAX_CACHE_ENTRIES:
                _PAGE_CACHE.pop(next(iter(_PAGE_CACHE)))
            _PAGE_CACHE[cache_key] = result
            return result
        except NutritionLookupError as exc:
            last_err = exc
            if exc.fatal or not exc.retryable or attempt >= MAX_RETRIES:
                raise
            time.sleep(RETRY_BACKOFFS[min(attempt, len(RETRY_BACKOFFS) - 1)])

    raise last_err  # pragma: no cover


def _fetch_query_items(
    url: str,
    key: str,
    query: str,
    *,
    use_cache: bool = True,
    allow_parallel_expand: bool = True,
) -> list[dict]:
    """
    1페이지(100건)를 조회하고, 전체 결과가 101~300건 이하이면 2~3페이지를 병렬 수집해
    페이지 밖 누락 없이 전수 후보를 확보한다.
    """
    items, total = _fetch_page(url, key, query, 1, use_cache=use_cache)
    if not allow_parallel_expand or not items or total is None:
        return items

    if PAGE_SIZE < total <= MAX_PARALLEL_TOTAL:
        needed_pages = min(MAX_PARALLEL_PAGES, (total + PAGE_SIZE - 1) // PAGE_SIZE)
        extra_pages = list(range(2, needed_pages + 1))
        if extra_pages:
            all_items = list(items)
            with ThreadPoolExecutor(max_workers=len(extra_pages)) as pool:
                futs = [
                    pool.submit(_fetch_page, url, key, query, p, use_cache=use_cache)
                    for p in extra_pages
                ]
                for fut in futs:
                    try:
                        more_items, _ = fut.result()
                        all_items.extend(more_items)
                    except NutritionLookupError:
                        # 추가 페이지 일부 실패 시 1페이지 결과라도 유지
                        pass
            return all_items

    return items


def _number(value) -> Decimal | None:
    if value is None:
        return None
    try:
        number = Decimal(str(value).strip().replace(",", ""))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def _facts(item: dict):
    basis = str(item.get("SERVING_SIZE") or "").strip() or "기준량 미확인"
    values = tuple(_number(item.get(field)) for _, field, _ in FIELDS)
    return basis, values


def _format_result(item: dict, facts) -> str:
    basis, values = facts
    parts = []

    for (label, _, unit), value in zip(FIELDS, values):
        display = "-" if value is None else f"{format(value.normalize(), 'f')}{unit}"
        parts.append(f"{label} {display}")

    return f"[{item['FOOD_NM_KR']} · {basis}] " + " · ".join(parts)


def _serving_unit(item: dict) -> str:
    serv = str(item.get("SERVING_SIZE") or "").strip().lower()
    if "ml" in serv:
        return "ml"
    if "g" in serv:
        return "g"
    return ""


def _is_standard_100(item: dict) -> bool:
    serv = str(item.get("SERVING_SIZE") or "").strip().lower().replace(" ", "")
    return serv in ("100g", "100ml")


def _update_stamp(item: dict) -> str:
    for field in ("UPDATE_DATE", "DATA_CRTR_YMD", "RESEARCH_YMD"):
        val = str(item.get(field) or "").strip()
        if val:
            return val
    return ""


def _brand_matches(item: dict, brand_hints: list[str]) -> bool:
    if not brand_hints:
        return False
    maker_key = _name_key(str(item.get("MAKER_NM") or "") + " " + str(item.get("SELLER_MANUFAC_NM") or ""))
    if not maker_key:
        return False
    return any(len(h) >= 2 and h in maker_key for h in brand_hints)


def _reference_allowed(target: str, candidate: str) -> bool:
    def sugar_label(name: str) -> str:
        zero_labels = ("제로", "무설탕", "무가당", "sugarfree")
        if any(word in name for word in zero_labels):
            return "zero"
        return "low" if "저당" in name else ""

    if sugar_label(target) != sugar_label(candidate):
        return False

    if target.startswith("코카콜라"):
        for flavor in ("체리", "레몬", "라임"):
            if (flavor in target) != (flavor in candidate):
                return False

        caffeine_labels = ("제로제로", "무카페인", "카페인제로", "caffeinefree")
        target_caffeine_free = any(word in target for word in caffeine_labels)
        candidate_caffeine_free = any(word in candidate for word in caffeine_labels)
        if target_caffeine_free != candidate_caffeine_free:
            return False

    return True


def _resolve_exact_matches(
    exact_entries: list[tuple[dict, tuple]],
    *,
    brand_hints: list[str],
    unit_type: str | None,
) -> tuple[dict, tuple] | None:
    """
    동일 제품명 후보가 여러 건일 때 단위(g/mL) -> 제조사 일치 -> 100g/mL 기준 -> 최신 UPDATE_DATE 순으로
    공식 1건을 선택. 서로 완전히 다른 식품군이 섞여 구분 불가능할 때만 None 반환하여 AI 판별로 위임.
    """
    if not exact_entries:
        return None
    if len(exact_entries) == 1:
        return exact_entries[0]

    pool = list(exact_entries)

    if unit_type in ("g", "ml"):
        unit_matched = [e for e in pool if _serving_unit(e[0]) == unit_type]
        if unit_matched:
            pool = unit_matched

    brand_matched = [e for e in pool if _brand_matches(e[0], brand_hints)]
    if brand_matched:
        pool = brand_matched

    std_matched = [e for e in pool if _is_standard_100(e[0])]
    if std_matched:
        pool = std_matched

    units_in_pool = {_serving_unit(e[0]) for e in pool if _serving_unit(e[0])}
    if len(units_in_pool) > 1:
        return None

    def sort_key(entry):
        item, facts = entry
        non_null_cnt = sum(1 for v in facts[1] if v is not None)
        db_cls = str(item.get("DB_CLASS_NM") or "").strip()
        is_commercial = 1 if db_cls in ("상용제품", "가공식품") else 0
        return (
            1 if _brand_matches(item, brand_hints) else 0,
            is_commercial,
            _update_stamp(item),
            non_null_cnt,
        )

    pool.sort(key=sort_key, reverse=True)

    kcals = [float(e[1][1][0]) for e in pool if e[1][1][0] is not None and e[1][1][0] > 0]
    makers = {_name_key(str(e[0].get("MAKER_NM") or "")) for e in pool if e[0].get("MAKER_NM")}
    if len(makers) > 1 and kcals and (max(kcals) / min(kcals) >= 2.0):
        return None

    return pool[0]


def _pick_via_ai(
    name: str,
    target: str,
    core_keys: set[str],
    tokens: list[str],
    brand_hints: list[str],
    unit_type: str | None,
    reference_pool: dict,
    selector_fn,
) -> tuple[str | None, bool]:
    """
    reference_pool에서 토큰 교집합 + 유사도 + 브랜드 + 단위 기준으로 상위 30개를 선별해 AI로 매칭.
    반환: (결과 문자열 또는 None, AI 호출 자체 실패 여부)
    """
    if not reference_pool:
        return None, False

    ranked = sorted(
        reference_pool.values(),
        key=lambda item: score_candidate_item(
            item,
            target_key=target,
            core_keys=core_keys,
            tokens=tokens,
            brand_hints=brand_hints,
            unit_type=unit_type,
        ),
        reverse=True,
    )
    candidates = ranked[:30]

    try:
        if selector_fn is None:
            from analyzer import DealAnalyzer

            selector_fn = DealAnalyzer().select_best_nutrition_item

        ai_candidates = [
            {
                field: "0" if value == 0 else value
                for field, value in item.items()
                if not field.startswith("_")
            }
            for item in candidates
        ]
        picked = selector_fn(name, ai_candidates)
    except Exception:
        return None, True

    if type(picked) is int and 0 <= picked < len(candidates):
        item = candidates[picked]
        cand_key = item.get("_NAME_KEY") or _name_key(_product_name(item.get("FOOD_NM_KR") or ""))
        prefix = "" if cand_key in core_keys else "유사 식품 참고값 · "
        return prefix + _format_result(item, _facts(item)), False

    return None, False


def _search_local_db(
    *,
    name: str,
    target: str,
    core_keys: set[str],
    tokens: list[str],
    fallback_queries: list[str],
    brand_hints: list[str],
    unit_type: str | None,
    selector_fn,
    local_db: LocalNutritionDB,
) -> tuple[str | None, bool]:
    """
    로컬 SQLite(nutrition.db, FTS5 trigram) 초고정밀 검색.
    1) 공백·특수문자 제거 name_key 정확 일치 -> 0.001초 즉시 반환
    2) FTS5 trigram + 토큰 교집합 후보 전수 추출 -> 스코어링 상위 30건 AI 검증
    반환: (결과 문자열 또는 None, AI 호출 실패 여부)
    """
    if not local_db.exists_and_ready():
        return None, False

    # 1) name_key 정확 일치
    exact_items = local_db.query_exact(core_keys)
    exact_entries: list[tuple[dict, tuple]] = []
    reference_pool: dict = {}

    for item in exact_items:
        cand_key = item.get("_NAME_KEY") or _name_key(_product_name(item.get("FOOD_NM_KR") or ""))
        facts = _facts(item)
        if all(v is None for v in facts[1]):
            continue
        db_class = str(item.get("DB_CLASS_NM") or "").strip()
        if db_class != "품목대표" and _reference_allowed(target, cand_key):
            exact_entries.append((item, facts))
        if _reference_allowed(target, cand_key):
            pool_key = (cand_key, item.get("MAKER_NM") or "", facts)
            reference_pool[pool_key] = item

    if exact_entries:
        resolved = _resolve_exact_matches(
            exact_entries, brand_hints=brand_hints, unit_type=unit_type
        )
        if resolved is not None:
            return _format_result(resolved[0], resolved[1]), False

    # 2) FTS5 trigram + 토큰 교집합 전수 후보 검색
    fallback_keys = [_name_key(q) for q in fallback_queries if len(_name_key(q)) >= 2]
    fuzzy_items = local_db.query_fuzzy_candidates(
        core_keys=core_keys,
        tokens=tokens,
        fallback_keys=fallback_keys,
    )
    for item in fuzzy_items:
        cand_key = item.get("_NAME_KEY") or _name_key(_product_name(item.get("FOOD_NM_KR") or ""))
        if not cand_key or not _reference_allowed(target, cand_key):
            continue
        facts = _facts(item)
        if all(v is None for v in facts[1]):
            continue
        pool_key = (cand_key, item.get("MAKER_NM") or "", facts)
        prev = reference_pool.get(pool_key)
        if prev is None or _update_stamp(item) > _update_stamp(prev):
            reference_pool[pool_key] = item

    if not reference_pool:
        return None, False

    return _pick_via_ai(
        name, target, core_keys, tokens, brand_hints, unit_type, reference_pool, selector_fn
    )


def fetch_nutrition_summary(
    product_name: str,
    ai_keywords: list[str] | None = None,
    selector_fn=None,
    *,
    force_refresh: bool = False,
    unit_type: str | None = None,
    local_db: LocalNutritionDB | None = None,
) -> str:
    name = _product_name(product_name or "")
    target = _name_key(name)
    if len(target) < 2:
        return "영양성분 검색어 추출 불가"

    brand_hints = _extract_brand_hints(product_name or "")
    match_tokens = _extract_match_tokens(name)
    specific_queries, relaxed_queries, fallback_queries, core_keys = _build_query_plan(name, ai_keywords)

    # ── 레이어 1: 로컬 식약처 SQLite DB(nutrition.db) 최우선 초고정밀 검색 ──
    db_instance = local_db or LocalNutritionDB()
    local_ai_failed = False
    if db_instance.exists_and_ready():
        local_hit, local_ai_failed = _search_local_db(
            name=name,
            target=target,
            core_keys=core_keys,
            tokens=match_tokens,
            fallback_queries=fallback_queries,
            brand_hints=brand_hints,
            unit_type=unit_type,
            selector_fn=selector_fn,
            local_db=db_instance,
        )
        if local_hit:
            return local_hit

    # ── 레이어 2: 온라인 식약처 API 보조/폴백 조회 (신제품 또는 로컬 DB 미설치 시) ──
    key = getattr(config, "FOOD_NUTRITION_API_KEY", "").strip()
    if not key or "붙여넣기" in key:
        if db_instance.exists_and_ready():
            return "로컬 식약처 DB에서 일치하는 제품을 찾지 못했습니다"
        return "식약처 API 키가 설정되지 않았습니다"

    url = getattr(config, "FOOD_NUTRITION_API_URL", "").strip() or DEFAULT_URL
    key = unquote(key)
    use_cache = not force_refresh

    reference_pool: dict = {}
    found_candidates = False
    found_exact_without_values = False
    lookup_error: str | None = None
    fatal_error: str | None = None
    consecutive_errors = 0

    def run_query_group(queries: list[str], *, allow_parallel: bool = True) -> str | None:
        nonlocal found_candidates, found_exact_without_values, lookup_error, fatal_error, consecutive_errors

        exact_entries: list[tuple[dict, tuple]] = []

        for query in queries:
            if fatal_error or consecutive_errors >= 3:
                break

            try:
                items = _fetch_query_items(
                    url, key, query, use_cache=use_cache, allow_parallel_expand=allow_parallel
                )
                consecutive_errors = 0
            except NutritionLookupError as exc:
                lookup_error = str(exc)
                if exc.fatal:
                    fatal_error = str(exc)
                    return None
                consecutive_errors += 1
                continue

            found_candidates |= bool(items)

            for item in items:
                db_name = item.get("FOOD_NM_KR") or ""
                candidate = _name_key(_product_name(db_name))
                if not candidate:
                    continue

                facts = _facts(item)
                db_class = str(item.get("DB_CLASS_NM") or "").strip()
                is_exact = (
                    candidate in core_keys
                    and db_class != "품목대표"
                    and _reference_allowed(target, candidate)
                )

                if all(value is None for value in facts[1]):
                    found_exact_without_values |= is_exact
                    continue

                if is_exact:
                    exact_entries.append((item, facts))

                if _reference_allowed(target, candidate):
                    maker = item.get("MAKER_NM") or ""
                    pool_key = (candidate, maker, facts)
                    prev = reference_pool.get(pool_key)
                    if prev is None or _update_stamp(item) > _update_stamp(prev):
                        reference_pool[pool_key] = item

            if exact_entries:
                resolved = _resolve_exact_matches(
                    exact_entries,
                    brand_hints=brand_hints,
                    unit_type=unit_type,
                )
                if resolved is not None:
                    return _format_result(resolved[0], resolved[1])

        return None

    # 1단계: 구체 제품명 검색 → 정확 일치 시 즉시 반환
    direct_hit = run_query_group(specific_queries, allow_parallel=True)
    if direct_hit:
        return direct_hit
    if fatal_error:
        return fatal_error

    ai_failed = local_ai_failed
    if reference_pool:
        picked_text, ai_failed_1 = _pick_via_ai(
            name, target, core_keys, match_tokens, brand_hints, unit_type, reference_pool, selector_fn
        )
        ai_failed = ai_failed or ai_failed_1
        if picked_text:
            return picked_text

    # 1.5단계: 표기 변형 + 핵심 고유명사 1단어(최대 300건 병렬 전수 수집)
    if relaxed_queries and not fatal_error:
        relaxed_pool_before = len(reference_pool)
        relaxed_hit = run_query_group(relaxed_queries, allow_parallel=True)
        if relaxed_hit:
            return relaxed_hit
        if fatal_error:
            return fatal_error

        if len(reference_pool) > relaxed_pool_before:
            picked_text, ai_failed_rel = _pick_via_ai(
                name, target, core_keys, match_tokens, brand_hints, unit_type, reference_pool, selector_fn
            )
            ai_failed = ai_failed or ai_failed_rel
            if picked_text:
                return picked_text

    # 2단계: 표준 일반 품목명 폴백 (광범위 카테고리이므로 1페이지만 조회)
    if fallback_queries and not fatal_error:
        fallback_pool_before = len(reference_pool)
        fallback_hit = run_query_group(fallback_queries, allow_parallel=False)
        if fallback_hit:
            return fallback_hit
        if fatal_error:
            return fatal_error

        if len(reference_pool) > fallback_pool_before:
            picked_text, ai_failed_fb = _pick_via_ai(
                name, target, core_keys, match_tokens, brand_hints, unit_type, reference_pool, selector_fn
            )
            ai_failed = ai_failed or ai_failed_fb
            if picked_text:
                return picked_text

    if ai_failed:
        return "식약처 후보를 찾았지만 AI 제품 판별에 실패했습니다 ([재분석]으로 다시 시도해 주세요)"
    if lookup_error and not found_candidates:
        return f"{lookup_error} ([재분석]으로 다시 시도해 주세요)"
    if found_exact_without_values:
        return "제품명이 일치했으나 영양값이 제공되지 않았습니다"
    if found_candidates:
        return "조회 후보에서 일치하는 제품을 찾지 못했습니다"
    if lookup_error:
        return f"{lookup_error} (일부 검색을 완료하지 못했습니다)"
    return "검색어에 해당하는 식약처 조회 결과가 없습니다"
