import re
import time
from urllib.parse import urljoin, urlparse
from bs4 import BeautifulSoup
from curl_cffi import requests as cffi_requests
from config import ARCA_BASE_URL, ARCA_HOTDEAL_URL

IGNORE_POST_IDS = {"2", "6457546", "189371842"}
ALLOWED_CRAWL_HOSTS = {"arca.live"}
REDIRECT_STATUS_CODES = {301, 302, 303, 307, 308}


def _validate_arca_url(url: str) -> str:
    """SSRF 방지를 위해 https + arca.live/b/hotdeal 경로만 허용."""
    parsed = urlparse((url or "").strip())
    hostname = (parsed.hostname or "").lower()
    if (
        parsed.scheme != "https"
        or hostname not in ALLOWED_CRAWL_HOSTS
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port not in (None, 443)
        or not parsed.path.startswith("/b/hotdeal")
    ):
        raise ValueError("허용되지 않은 크롤링 대상 URL입니다.")
    return parsed.geturl()


def _safe_arca_get(url: str, *, params: dict | None = None, max_redirects: int = 3):
    """외부 도메인·내부망 리다이렉트를 차단하며 안전하게 arca.live 페이지를 조회."""
    current_url = _validate_arca_url(url)
    current_params = params

    for _ in range(max_redirects + 1):
        resp = cffi_requests.get(
            current_url,
            params=current_params,
            impersonate="chrome",
            timeout=15,
            allow_redirects=False,
        )
        if resp.status_code in REDIRECT_STATUS_CODES:
            location = resp.headers.get("location") or resp.headers.get("Location")
            if not location:
                raise ValueError("리다이렉트 위치가 비어 있습니다.")
            next_url = urljoin(current_url, location.strip())
            current_url = _validate_arca_url(next_url)
            current_params = None
            continue

        resp.raise_for_status()
        return resp

    raise ValueError("크롤링 리다이렉트 횟수 제한을 초과했습니다.")


ENDED_TITLE_RE = re.compile(r"[\[\(]\s*(?:종료|마감|품절|딜종료|끝)\s*[\]\)]")


def _is_ended_row(row, row_classes: list[str], badges: list[str], title_str: str) -> int:
    if any("deal-close" in c.lower() for c in row_classes):
        return 1
    if row.select_one(".deal-close"):
        return 1
    if any(b in ("종료", "마감", "품절", "딜종료") for b in badges):
        return 1
    if ENDED_TITLE_RE.search(title_str or ""):
        return 1
    return 0


def _clean_external_url(raw_href: str) -> str:
    for prefix in ("https://unsafelink.com/", "http://unsafelink.com/"):
        if raw_href.startswith(prefix):
            return raw_href[len(prefix):]
    return raw_href


def extract_price_from_text(text: str) -> int | None:
    """배송비·적립금 표현을 제외한 뒤 첫 번째 유효 상품 가격을 추출"""
    if not text:
        return None

    # '배송비 3,000원', '택배비 2,500원', '3,000원 배송' 등 배송비 금액 노이즈 선제 제거
    cleaned = re.sub(r"(?:배송비|택배비|배달비|배송료)\s*[\d,]+\s*원", " ", text)
    cleaned = re.sub(r"[\d,]+\s*원\s*(?:배송|택배)", " ", cleaned)

    matches = re.findall(r"([\d,]{3,})\s*원", cleaned)
    for num_str in matches:
        digits = num_str.replace(",", "")
        if digits.isdigit():
            val = int(digits)
            if 100 <= val <= 10_000_000:
                return val
    return None


def fetch_food_post_list(limit: int = 50) -> list[dict]:
    posts = []
    seen_ids = set()
    max_pages = max(2, (limit // 20) + 2)

    for page_num in range(1, max_pages + 1):
        resp = _safe_arca_get(
            ARCA_HOTDEAL_URL,
            params={"category": "food", "p": page_num},
        )
        soup = BeautifulSoup(resp.text, "html.parser")

        for sidebar in soup.select(".sidebar, .right-sidebar, aside"):
            sidebar.decompose()

        board_area = soup.select_one(".list-table, .article-list") or soup
        rows = board_area.select(".vrow")
        if not rows:
            break

        for row in rows:
            row_classes = row.get("class") or []
            row_class_str = " ".join(row_classes)
            if any(skip in row_class_str for skip in ("notice", "head", "vrow-preview", "ad")):
                continue

            if row.name == "a" and row.get("href"):
                link_el = row
            else:
                link_el = row.find("a", href=re.compile(r"/b/hotdeal/\d+"))

            if not link_el:
                continue

            match = re.search(r"/b/hotdeal/(\d+)", link_el.get("href", ""))
            if not match:
                continue

            post_id = match.group(1)
            if post_id in seen_ids or post_id in IGNORE_POST_IDS:
                continue

            row_text = re.sub(r"\s+", " ", row.get_text(" ", strip=True)).strip()
            badges = [b.get_text(strip=True) for b in row.select(".badge, .category")]

            if any(b in ("광고", "공지", "AD") for b in badges):
                continue

            seen_ids.add(post_id)

            title_el = row.select_one(".title, .hybrid-title")
            title_str = re.sub(r"\s+", " ", title_el.get_text(" ", strip=True)) if title_el else row_text

            store_el = row.select_one(".deal-store")
            store_hint = store_el.get_text(" ", strip=True) if store_el else ""

            is_ended = _is_ended_row(row, row_classes, badges, title_str)

            price_el = row.select_one(".deal-price, .price, .vcol.col-price")
            price_badge_text = price_el.get_text(" ", strip=True) if price_el else ""
            if price_badge_text and price_badge_text not in title_str:
                title_str = f"{title_str} ({price_badge_text})"

            # 별도 가격 배지 -> 제목 내 명시 금액 순으로 추출
            preview_price = (
                extract_price_from_text(price_badge_text)
                or extract_price_from_text(title_str)
            )

            posts.append({
                "post_id": post_id,
                "raw_title": title_str[:140],
                "post_url": f"{ARCA_BASE_URL}/b/hotdeal/{post_id}",
                "preview_price": preview_price,
                "store_hint": store_hint,
                "is_ended": is_ended,
            })

            if len(posts) >= limit:
                return posts

        time.sleep(0.4)

    return posts


def _extract_comments(soup: BeautifulSoup) -> tuple[str, int]:
    comment_area = soup.select_one("#comment, .article-comment")
    if not comment_area:
        return "", 0

    items = comment_area.select(".comment-item")
    formatted_lines = []

    if items:
        for item in items:
            is_reply = item.find_parent(class_="comment-wrapper") is not None and (
                item.find_parent(class_="comment-wrapper").find_parent(class_="comment-wrapper") is not None
            )
            prefix = "  ↳ " if is_reply else ""

            author_el = item.select_one(".user-info")
            time_el = item.select_one("time, .date")
            msg_el = item.select_one(".message")

            author = author_el.get_text(strip=True) if author_el else "익명"
            timestamp = time_el.get_text(strip=True) if time_el else ""
            if msg_el:
                msg = msg_el.get_text(" ", strip=True)
                if not msg and msg_el.select_one("img, video"):
                    msg = "[이미지/아카콘]"
            else:
                msg = ""

            if msg:
                header = f"{prefix}[{author}] ({timestamp})" if timestamp else f"{prefix}[{author}]"
                formatted_lines.append(f"{header}\n{prefix}{msg}")

        return "\n\n".join(formatted_lines), len(formatted_lines)

    raw_lines = [
        line.strip()
        for line in comment_area.get_text("\n", strip=True).splitlines()
        if line.strip() and line.strip() not in ("Unfold ▼", "Reply", "신고", "댓글", "등록")
    ]
    return "\n".join(raw_lines), len(raw_lines) // 3


def fetch_post_detail(post_url: str) -> dict:
    resp = _safe_arca_get(post_url)
    soup = BeautifulSoup(resp.text, "html.parser")

    head_el = soup.select_one(".article-head")
    head_badges = [b.get_text(strip=True) for b in head_el.select(".badge, .category")] if head_el else []
    head_title = head_el.get_text(" ", strip=True) if head_el else ""
    is_ended = 1 if (
        (head_el and head_el.select_one(".deal-close"))
        or soup.select_one(".article-wrapper .deal-close")
        or any(b in ("종료", "마감", "품절", "딜종료") for b in head_badges)
        or ENDED_TITLE_RE.search(head_title)
    ) else 0

    comments_text, comment_count = _extract_comments(soup)
    for c_area in soup.select("#comment, .article-comment"):
        c_area.decompose()

    content_el = soup.select_one(".article-wrapper") or soup.select_one(".article-body")
    purchase_urls = []

    if content_el:
        for a_tag in content_el.select("a[href]"):
            href = a_tag.get("href", "").strip()
            if href.startswith("http") and "arca.live" not in href and "namu.wiki" not in href:
                clean_url = _clean_external_url(href)
                if clean_url not in purchase_urls:
                    purchase_urls.append(clean_url)

        for noise in content_el.select(".article-info, .article-menu, .vote-area, .article-footer"):
            noise.decompose()

        body_text = content_el.get_text("\n", strip=True)
    else:
        body_text = ""

    return {
        "body_text": body_text[:2500],
        "purchase_urls": purchase_urls,
        "comments_text": comments_text,
        "comment_count": comment_count,
        "is_ended": is_ended,
    }