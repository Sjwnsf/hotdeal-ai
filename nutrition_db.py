from contextlib import contextmanager
import csv
import io
import os
import re
import sqlite3
import sys
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path
from typing import Callable

DB_FILENAME = "nutrition.db"

# 영문/한글 혼용 표기를 통일해 'The미식' <-> '더미식', 'ZERO' <-> '제로' 등을 자동 매칭
EN_KO_REPLACEMENTS: tuple[tuple[str, str], ...] = (
    ("sugarfree", "무설탕"),
    ("caffeinefree", "무카페인"),
    ("original", "오리지널"),
    ("zero", "제로"),
    ("light", "라이트"),
    ("lite", "라이트"),
    ("plus", "플러스"),
    ("choco", "초코"),
    ("chocolate", "초콜릿"),
    ("milky", "밀키"),
    ("milk", "밀크"),
    ("apple", "사과"),
    ("strawberry", "딸기"),
    ("banana", "바나나"),
    ("vanilla", "바닐라"),
    ("cheese", "치즈"),
    ("cream", "크림"),
    ("black", "블랙"),
    ("green", "그린"),
    ("sweet", "스위트"),
    ("rich", "리치"),
    ("big", "빅"),
    ("mini", "미니"),
    ("the", "더"),
)

# 공공데이터포털 표준데이터(한글) + 식약처 OpenAPI(영문) 컬럼 별칭 매핑
COLUMN_ALIASES: dict[str, tuple[str, ...]] = {
    "food_nm_kr": ("식품명", "FOOD_NM_KR", "DESC_KOR", "제품명", "품목명"),
    "maker_nm": ("제조사명", "업체명", "MAKER_NM", "제조원", "유통전문판매원명", "SELLER_MANUFAC_NM", "BRAND_NM"),
    "db_class_nm": ("데이터구분명", "DB_CLASS_NM", "DB군", "DB_GRP_NM", "식품유형명"),
    "food_cat1_nm": ("식품대분류명", "FOOD_CAT1_NM", "대표식품명", "FOOD_REF_NM"),
    "food_cat3_nm": ("식품소분류명", "식품중분류명", "FOOD_CAT3_NM", "FOOD_CAT2_NM"),
    "serving_size": ("영양성분함량기준량", "SERVING_SIZE", "영양성분 제공단위량", "1회제공량", "기준량"),
    "kcal": ("에너지(kcal)", "열량(kcal)", "AMT_NUM1", "NUTR_CONT1", "에너지"),
    "carb": ("탄수화물(g)", "AMT_NUM6", "NUTR_CONT2", "탄수화물"),
    "protein": ("단백질(g)", "AMT_NUM3", "NUTR_CONT3", "단백질"),
    "fat": ("지방(g)", "AMT_NUM4", "NUTR_CONT4", "지방"),
    "sugar": ("당류(g)", "AMT_NUM7", "NUTR_CONT5", "당류"),
    "sodium": ("나트륨(mg)", "AMT_NUM13", "NUTR_CONT6", "나트륨"),
    "update_date": ("데이터기준일자", "UPDATE_DATE", "DATA_CRTR_YMD", "수정일자", "RESEARCH_YMD", "생성일자"),
}

_CELL_COL_RE = re.compile(r"^([A-Za-z]+)")
_PACK_RE = re.compile(
    r"\d+(?:\.\d+)?\s*(?:kg|mg|g|ml|l)(?![a-z])"
    r"(?:\s*[x×*+]\s*\d+\s*(?:개입|개|캔|병|팩|봉|박스|포|통|입|미)?)?"
    r"|\d+\s*(?:개입|개|캔|병|팩|봉|박스|포|통|입|미|번들|종)(?![가-힣])",
    re.IGNORECASE,
)


def get_nutrition_db_path() -> str:
    if getattr(sys, "frozen", False):
        base = os.path.dirname(sys.executable)
    else:
        base = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, DB_FILENAME)


def normalize_food_key(text: str) -> str:
    """공백·특수문자 제거 + 영한 표기 통일 정규화 키 생성"""
    if not text:
        return ""
    norm = unicodedata.normalize("NFKC", text).casefold()
    norm = _PACK_RE.sub(" ", norm)
    key = "".join(ch for ch in norm if ch.isalnum())
    for eng, kor in EN_KO_REPLACEMENTS:
        if eng in key:
            key = key.replace(eng, kor)
    if key == "코카콜라오리지널":
        return "코카콜라"
    return key


def _clean_cell_val(val) -> str:
    if val is None:
        return ""
    s = str(val).strip()
    if s in ("-", "N/A", "n/a", "해당없음", "없음", "None", "null"):
        return ""
    return s


def _col_letters_to_index(letters: str) -> int:
    idx = 0
    for ch in letters.upper():
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def _match_header_indices(headers: list[str]) -> dict[str, int]:
    norm_headers = [
        unicodedata.normalize("NFKC", h or "").strip().replace("\ufeff", "")
        for h in headers
    ]
    compact_headers = [re.sub(r"\s+", "", h).casefold() for h in norm_headers]

    mapping: dict[str, int] = {}
    for field, aliases in COLUMN_ALIASES.items():
        found = -1
        for alias in aliases:
            target = re.sub(r"\s+", "", alias).casefold()
            for idx, ch in enumerate(compact_headers):
                if ch == target:
                    found = idx
                    break
            if found >= 0:
                break
        if found < 0:
            # 괄호 단위 표기가 약간 달라도 핵심 접두어 일치 시 매칭 (예: '에너지(㎉)')
            for alias in aliases:
                base = re.sub(r"\([^)]*\)", "", alias).strip().casefold()
                if len(base) < 2:
                    continue
                for idx, ch in enumerate(compact_headers):
                    if ch.startswith(base):
                        found = idx
                        break
                if found >= 0:
                    break
        if found >= 0:
            mapping[field] = found
    return mapping


def _iter_csv_rows(raw_stream: io.BufferedIOBase, delimiter: str | None = None):
    raw_bytes = raw_stream.read()
    text = None
    for enc in ("utf-8-sig", "cp949", "euc-kr", "utf-8"):
        try:
            text = raw_bytes.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        text = raw_bytes.decode("utf-8", errors="replace")

    if delimiter is None:
        first_line = text.splitlines()[0] if text else ""
        delimiter = "\t" if first_line.count("\t") > first_line.count(",") else ","

    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    for row in reader:
        if any(cell.strip() for cell in row):
            yield row


def _iter_xlsx_rows(xlsx_stream: io.BufferedIOBase):
    """외부 의존성(openpyxl) 없이 대형 XLSX 파일을 스트리밍으로 파싱"""
    with zipfile.ZipFile(xlsx_stream) as zf:
        names = zf.namelist()

        # 1) sharedStrings.xml 로드
        shared_strings: list[str] = []
        ss_name = next((n for n in names if n.lower().endswith("sharedstrings.xml")), None)
        if ss_name:
            with zf.open(ss_name) as f:
                for event, elem in ET.iterparse(f, events=("end",)):
                    if elem.tag.endswith("}si") or elem.tag == "si":
                        parts = [
                            t.text or ""
                            for t in elem.iter()
                            if t.tag.endswith("}t") or t.tag == "t"
                        ]
                        shared_strings.append("".join(parts))
                        elem.clear()

        # 2) 첫 번째 워크시트 선택
        sheet_candidates = sorted(
            n for n in names if re.match(r"^xl/worksheets/sheet\d+\.xml$", n, re.IGNORECASE)
        )
        if not sheet_candidates:
            raise ValueError("XLSX 파일에서 워크시트(sheet1.xml)를 찾지 못했습니다.")

        with zf.open(sheet_candidates[0]) as f:
            for event, elem in ET.iterparse(f, events=("end",)):
                if elem.tag.endswith("}row") or elem.tag == "row":
                    cells: dict[int, str] = {}
                    max_col = -1
                    seq_col = 0
                    for c in elem:
                        if not (c.tag.endswith("}c") or c.tag == "c"):
                            continue
                        ref = c.attrib.get("r", "")
                        m = _CELL_COL_RE.match(ref)
                        col_idx = _col_letters_to_index(m.group(1)) if m else seq_col
                        seq_col = col_idx + 1
                        if col_idx > max_col:
                            max_col = col_idx

                        cell_type = c.attrib.get("t", "")
                        val_text = ""
                        if cell_type == "inlineStr":
                            val_text = "".join(
                                t.text or ""
                                for t in c.iter()
                                if t.tag.endswith("}t") or t.tag == "t"
                            )
                        else:
                            v_el = next((ch for ch in c if ch.tag.endswith("}v") or ch.tag == "v"), None)
                            if v_el is not None and v_el.text is not None:
                                if cell_type == "s":
                                    try:
                                        val_text = shared_strings[int(v_el.text)]
                                    except (ValueError, IndexError):
                                        val_text = v_el.text
                                else:
                                    val_text = v_el.text
                        cells[col_idx] = val_text

                    if max_col >= 0:
                        row = [cells.get(i, "") for i in range(max_col + 1)]
                        if any(cell.strip() for cell in row):
                            yield row
                    elem.clear()


def _iter_source_streams(file_path: str):
    """단일 CSV/TSV/XLSX 또는 이들을 담은 ZIP 파일에서 (표시명, 확장자, 스트림) 생성"""
    path = Path(file_path)
    ext = path.suffix.lower()

    if ext == ".zip":
        with zipfile.ZipFile(path, "r") as zf:
            members = [
                m for m in zf.namelist()
                if not m.endswith("/") and Path(m).suffix.lower() in (".csv", ".tsv", ".xlsx")
            ]
            if not members:
                raise ValueError("ZIP 파일 안에 지원하는 데이터 파일(.csv, .tsv, .xlsx)이 없습니다.")
            for m in members:
                with zf.open(m) as mf:
                    yield Path(m).name, Path(m).suffix.lower(), io.BytesIO(mf.read())
    elif ext in (".csv", ".tsv", ".xlsx"):
        with open(path, "rb") as f:
            yield path.name, ext, f
    else:
        raise ValueError(f"지원하지 않는 파일 형식입니다: {ext} (.csv, .tsv, .xlsx, .zip 지원)")


class LocalNutritionDB:
    """로컬 식약처 식품영양성분 SQLite + FTS5 trigram 초고정밀 검색 엔진"""

    def __init__(self, db_path: str | None = None):
        self.db_path = db_path or get_nutrition_db_path()

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    def exists_and_ready(self) -> bool:
        if not os.path.exists(self.db_path):
            return False
        try:
            with self._connect() as conn:
                row = conn.execute("SELECT COUNT(*) AS cnt FROM foods").fetchone()
                return bool(row and row["cnt"] > 0)
        except sqlite3.Error:
            return False

    def get_stats(self) -> dict:
        if not os.path.exists(self.db_path):
            return {"ready": False, "count": 0, "updated_at": "", "sources": "", "db_path": self.db_path}
        try:
            with self._connect() as conn:
                cnt = conn.execute("SELECT COUNT(*) AS cnt FROM foods").fetchone()["cnt"]
                meta = {
                    r["key"]: r["value"]
                    for r in conn.execute("SELECT key, value FROM meta").fetchall()
                }
                return {
                    "ready": cnt > 0,
                    "count": cnt,
                    "updated_at": meta.get("updated_at", ""),
                    "sources": meta.get("sources", ""),
                    "db_path": self.db_path,
                }
        except sqlite3.Error:
            return {"ready": False, "count": 0, "updated_at": "", "sources": "", "db_path": self.db_path}

    def _ensure_schema(self, conn: sqlite3.Connection):
        conn.execute("""
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS foods (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                food_nm_kr TEXT NOT NULL,
                name_key TEXT NOT NULL,
                maker_nm TEXT DEFAULT '',
                maker_key TEXT DEFAULT '',
                db_class_nm TEXT DEFAULT '',
                food_cat1_nm TEXT DEFAULT '',
                food_cat3_nm TEXT DEFAULT '',
                serving_size TEXT DEFAULT '',
                kcal TEXT DEFAULT '',
                carb TEXT DEFAULT '',
                protein TEXT DEFAULT '',
                fat TEXT DEFAULT '',
                sugar TEXT DEFAULT '',
                sodium TEXT DEFAULT '',
                update_date TEXT DEFAULT ''
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_foods_name_key ON foods(name_key)")
        conn.execute("""
            CREATE VIRTUAL TABLE IF NOT EXISTS foods_fts USING fts5(
                name_key,
                food_nm_kr,
                maker_nm,
                content='foods',
                content_rowid='id',
                tokenize='trigram'
            )
        """)

    def import_file(
        self,
        file_path: str,
        *,
        append: bool = False,
        progress_cb: Callable[[int, str], None] | None = None,
    ) -> dict:
        """
        공공데이터포털 CSV/TSV/XLSX/ZIP 파일을 로컬 SQLite + FTS5 trigram 인덱스로 구축.
        append=False면 새로 구축, append=True면 기존 DB에 추가 병합(예: 가공식품 + 음식 파일 통합).
        """
        os.makedirs(os.path.dirname(os.path.abspath(self.db_path)), exist_ok=True)
        inserted_total = 0
        imported_names: list[str] = []

        with self._connect() as conn:
            conn.execute("PRAGMA synchronous = OFF")
            conn.execute("PRAGMA journal_mode = WAL")
            self._ensure_schema(conn)

            if not append:
                conn.execute("DELETE FROM foods")
                conn.execute("INSERT INTO foods_fts(foods_fts) VALUES('delete-all')")

            for src_name, ext, stream in _iter_source_streams(file_path):
                if progress_cb:
                    progress_cb(inserted_total, f"파일 읽는 중: {src_name}...")

                row_iter = (
                    _iter_xlsx_rows(stream)
                    if ext == ".xlsx"
                    else _iter_csv_rows(stream, "\t" if ext == ".tsv" else None)
                )

                # 헤더 행 자동 탐색 (상단 1~5행 내에 '식품명' / 'FOOD_NM_KR' 포함 행)
                col_map: dict[str, int] = {}
                for _ in range(5):
                    try:
                        hdr = next(row_iter)
                    except StopIteration:
                        break
                    cand_map = _match_header_indices(hdr)
                    if "food_nm_kr" in cand_map and any(
                        k in cand_map for k in ("kcal", "carb", "protein", "fat", "sugar", "sodium")
                    ):
                        col_map = cand_map
                        break

                if "food_nm_kr" not in col_map:
                    raise ValueError(
                        f"'{src_name}'에서 식약처 식품명/영양성분 컬럼 헤더를 찾지 못했습니다. "
                        "공공데이터포털의 '전국통합식품영양성분정보표준데이터' 파일인지 확인해 주세요."
                    )

                batch: list[tuple] = []
                file_rows = 0

                def _get(row: list[str], field: str) -> str:
                    idx = col_map.get(field, -1)
                    if idx < 0 or idx >= len(row):
                        return ""
                    return _clean_cell_val(row[idx])

                for row in row_iter:
                    food_nm = _get(row, "food_nm_kr")
                    if not food_nm:
                        continue
                    nkey = normalize_food_key(food_nm)
                    if len(nkey) < 2:
                        continue

                    kcal = _get(row, "kcal")
                    carb = _get(row, "carb")
                    protein = _get(row, "protein")
                    fat = _get(row, "fat")
                    sugar = _get(row, "sugar")
                    sodium = _get(row, "sodium")
                    if not any((kcal, carb, protein, fat, sugar, sodium)):
                        continue

                    maker = _get(row, "maker_nm")
                    batch.append((
                        food_nm,
                        nkey,
                        maker,
                        normalize_food_key(maker),
                        _get(row, "db_class_nm") or "가공식품",
                        _get(row, "food_cat1_nm"),
                        _get(row, "food_cat3_nm"),
                        _get(row, "serving_size") or "100g",
                        kcal,
                        carb,
                        protein,
                        fat,
                        sugar,
                        sodium,
                        _get(row, "update_date"),
                    ))
                    file_rows += 1

                    if len(batch) >= 2000:
                        conn.executemany(
                            """
                            INSERT INTO foods (
                                food_nm_kr, name_key, maker_nm, maker_key, db_class_nm,
                                food_cat1_nm, food_cat3_nm, serving_size,
                                kcal, carb, protein, fat, sugar, sodium, update_date
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            batch,
                        )
                        inserted_total += len(batch)
                        batch.clear()
                        if progress_cb:
                            progress_cb(inserted_total, f"가져오는 중 ({src_name}): {inserted_total:,}건...")

                if batch:
                    conn.executemany(
                        """
                        INSERT INTO foods (
                            food_nm_kr, name_key, maker_nm, maker_key, db_class_nm,
                            food_cat1_nm, food_cat3_nm, serving_size,
                            kcal, carb, protein, fat, sugar, sodium, update_date
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        batch,
                    )
                    inserted_total += len(batch)
                    batch.clear()

                if file_rows > 0:
                    imported_names.append(src_name)

            if inserted_total == 0:
                raise ValueError("가져올 수 있는 유효한 영양성분 행이 0건입니다.")

            if progress_cb:
                progress_cb(inserted_total, "초고속 검색 인덱스(FTS5 trigram) 구축 중...")
            conn.execute("INSERT INTO foods_fts(foods_fts) VALUES('rebuild')")

            total_cnt = conn.execute("SELECT COUNT(*) AS cnt FROM foods").fetchone()["cnt"]
            prev_sources = ""
            if append:
                r = conn.execute("SELECT value FROM meta WHERE key = 'sources'").fetchone()
                prev_sources = r["value"] if r else ""

            src_list = [s for s in prev_sources.split(", ") if s] if prev_sources else []
            for nm in imported_names:
                if nm not in src_list:
                    src_list.append(nm)

            now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
            conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('updated_at', ?)", (now_str,))
            conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('sources', ?)", (", ".join(src_list),))
            conn.commit()

        return {
            "inserted": inserted_total,
            "total": total_cnt,
            "sources": ", ".join(src_list),
            "updated_at": now_str,
        }

    def _row_to_api_item(self, row: sqlite3.Row) -> dict:
        """기존 nutrition.py / analyzer.py 파이프라인과 100% 호환되는 표준 딕셔너리 포맷으로 변환"""
        return {
            "FOOD_NM_KR": row["food_nm_kr"],
            "MAKER_NM": row["maker_nm"],
            "DB_CLASS_NM": row["db_class_nm"],
            "FOOD_CAT1_NM": row["food_cat1_nm"],
            "FOOD_CAT3_NM": row["food_cat3_nm"],
            "SERVING_SIZE": row["serving_size"],
            "AMT_NUM1": row["kcal"] or None,
            "AMT_NUM6": row["carb"] or None,
            "AMT_NUM3": row["protein"] or None,
            "AMT_NUM4": row["fat"] or None,
            "AMT_NUM7": row["sugar"] or None,
            "AMT_NUM13": row["sodium"] or None,
            "UPDATE_DATE": row["update_date"],
            "_NAME_KEY": row["name_key"],
            "_MAKER_KEY": row["maker_key"],
        }

    def query_exact(self, keys: set[str]) -> list[dict]:
        clean_keys = [k for k in keys if len(k) >= 2]
        if not clean_keys or not os.path.exists(self.db_path):
            return []
        placeholders = ",".join("?" for _ in clean_keys)
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    f"SELECT * FROM foods WHERE name_key IN ({placeholders}) LIMIT 100",
                    clean_keys,
                ).fetchall()
            return [self._row_to_api_item(r) for r in rows]
        except sqlite3.Error:
            return []

    def query_fuzzy_candidates(
        self,
        *,
        core_keys: set[str],
        tokens: list[str],
        fallback_keys: list[str],
        limit_per_term: int = 120,
    ) -> list[dict]:
        """
        FTS5 trigram + 토큰 교집합으로 공백·어순·특수문자 차이를 완전히 무시하고
        전체 로컬 DB에서 누락 없이 후보군을 수집한다.
        """
        if not os.path.exists(self.db_path):
            return []

        collected: dict[int, sqlite3.Row] = {}
        try:
            with self._connect() as conn:
                def _fts_search(expr: str, lim: int):
                    try:
                        rows = conn.execute(
                            """
                            SELECT f.*
                            FROM foods_fts fts
                            JOIN foods f ON f.id = fts.rowid
                            WHERE foods_fts MATCH ?
                            LIMIT ?
                            """,
                            (expr, lim),
                        ).fetchall()
                        for r in rows:
                            collected[r["id"]] = r
                    except sqlite3.Error:
                        pass

                def _escape_fts(term: str) -> str:
                    return '"' + term.replace('"', "") + '"'

                # 1) 3글자 이상 핵심 키 trigram 부분일치
                for ck in sorted(core_keys, key=len, reverse=True):
                    if len(ck) >= 3:
                        _fts_search(f"name_key : {_escape_fts(ck)}", limit_per_term)
                    elif len(ck) == 2:
                        rows = conn.execute(
                            "SELECT * FROM foods WHERE name_key LIKE ? LIMIT ?",
                            (f"%{ck}%", limit_per_term),
                        ).fetchall()
                        for r in rows:
                            collected[r["id"]] = r

                # 2) 토큰 교집합 검색 (예: '뽀로로' AND '제로' AND '딸기' — 어순 무관!)
                tok3 = [t for t in tokens if len(t) >= 3]
                tok2 = [t for t in tokens if len(t) == 2]

                if len(tok3) >= 2:
                    and_expr = " AND ".join(f"name_key : {_escape_fts(t)}" for t in tok3[:4])
                    _fts_search(and_expr, limit_per_term)
                    # 앞 2개 핵심 토큰 교집합도 시도
                    if len(tok3) >= 3:
                        _fts_search(
                            f"name_key : {_escape_fts(tok3[0])} AND name_key : {_escape_fts(tok3[1])}",
                            limit_per_term,
                        )

                # 3) 개별 핵심 고유명사 토큰 검색 (최대 3개)
                for t in tok3[:3]:
                    if len(collected) >= 400:
                        break
                    _fts_search(f"name_key : {_escape_fts(t)}", limit_per_term)

                # 2글자 핵심 토큰(예: '오뜨', '에이스'의 앞부분 등) 보조 LIKE 검색
                if len(collected) < 30:
                    for t in tok2[:2]:
                        rows = conn.execute(
                            "SELECT * FROM foods WHERE name_key LIKE ? LIMIT ?",
                            (f"%{t}%", 80),
                        ).fetchall()
                        for r in rows:
                            collected[r["id"]] = r

                # 4) 여전히 후보가 부족하면 표준 품목명 폴백 키 검색
                if len(collected) < 20:
                    for fk in fallback_keys[:2]:
                        if len(fk) >= 3:
                            _fts_search(f"name_key : {_escape_fts(fk)}", 80)
                        elif len(fk) == 2:
                            rows = conn.execute(
                                "SELECT * FROM foods WHERE name_key LIKE ? LIMIT 80",
                                (f"%{fk}%",),
                            ).fetchall()
                            for r in rows:
                                collected[r["id"]] = r
        except sqlite3.Error:
            return []

        return [self._row_to_api_item(r) for r in collected.values()]


def score_candidate_item(
    item: dict,
    *,
    target_key: str,
    core_keys: set[str],
    tokens: list[str],
    brand_hints: list[str],
    unit_type: str | None,
) -> tuple[float, str]:
    """로컬/온라인 공통 고정밀 후보 스코어링 (토큰 교집합 + 유사도 + 브랜드 + 단위 + 상용제품 + 최신일)"""
    cand_key = item.get("_NAME_KEY") or normalize_food_key(item.get("FOOD_NM_KR") or "")
    rank_keys = [target_key, *(k for k in core_keys if k != target_key)]

    sim = max((SequenceMatcher(None, rk, cand_key).ratio() for rk in rank_keys), default=0.0)

    # 토큰 매칭 비율 (어순/중간 수식어 무관하게 핵심 단어가 얼마나 포함되는지!)
    if tokens:
        hit_cnt = sum(1 for t in tokens if t in cand_key)
        tok_ratio = hit_cnt / len(tokens)
    else:
        tok_ratio = 0.0

    contain_bonus = 0.25 if any(
        (rk in cand_key or cand_key in rk) and min(len(rk), len(cand_key)) >= 2
        for rk in rank_keys
    ) else 0.0

    maker_key = item.get("_MAKER_KEY") or normalize_food_key(
        str(item.get("MAKER_NM") or "") + " " + str(item.get("SELLER_MANUFAC_NM") or "")
    )
    brand_bonus = 0.20 if (brand_hints and maker_key and any(len(h) >= 2 and h in maker_key for h in brand_hints)) else 0.0

    serv = str(item.get("SERVING_SIZE") or "").strip().lower()
    serv_unit = "ml" if "ml" in serv else ("g" if "g" in serv else "")
    unit_bonus = 0.15 if (unit_type in ("g", "ml") and serv_unit == unit_type) else 0.0

    db_class = str(item.get("DB_CLASS_NM") or "").strip()
    class_bonus = 0.10 if db_class in ("상용제품", "가공식품") else 0.0

    upd = ""
    for f in ("UPDATE_DATE", "DATA_CRTR_YMD", "RESEARCH_YMD"):
        v = str(item.get(f) or "").strip()
        if v:
            upd = v
            break

    total_score = (sim * 0.9) + (tok_ratio * 0.75) + contain_bonus + brand_bonus + unit_bonus + class_bonus
    return total_score, upd
