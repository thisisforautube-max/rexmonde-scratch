#!/usr/bin/env python3
"""렉스몬드(구 오케이몰) 흠집특가 상품 수집 → PWA용 data.json 생성.

동작
----
1. 목록 페이지(전체 페이지 순회):
   https://www.rexmonde.com/products/list?item_type=SCRATCH&sort=NEW&page={N}
   → 상품번호, 브랜드, 시즌, 상품명, 정가, 흠집특가, 할인율, 성별, 대표 이미지
2. 상세 페이지(상품별 병렬 수집):
   https://www.rexmonde.com/products/view?no={no}&item_type=SCRATCH
   → 구매 가능한 옵션(색상·사이즈·실측 사이즈) = 재고 있는 사이즈, 카테고리 경로
   → 구매 가능 옵션이 0개인 상품은 품절로 보고 목록에서 제외
3. 전일 최종 스냅샷(prev_day_snapshot.json)과 비교해 *특이사항 계산:
   신규 / 가격 인하 / 가격 인상 / 품절(목록에서 내려감) 참고
4. data.json 저장.
   - 13:00 KST 실행: data.json만 갱신 (prev_day_snapshot.json은 그대로 = 어제 19:00 최종본)
   - 19:00 KST 실행: --finalize-day 를 붙여 data.json 갱신 + prev_day_snapshot.json을
     오늘 19:00 수집본으로 갱신 (다음 날 비교 기준).

사용
----
    python3 scrape.py                # 13:00 KST 용 (비최종)
    python3 scrape.py --finalize-day # 19:00 KST 용 (전일 최종 스냅샷 갱신)
"""
from __future__ import annotations

import argparse
import io
import json
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from html import unescape
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup
from PIL import Image

# ---------------------------------------------------------------------------
# 상수
# ---------------------------------------------------------------------------
SITE = "https://www.rexmonde.com"
LIST_URL = SITE + "/products/list?item_type=SCRATCH&sort=NEW&page={page}"
DETAIL_URL = SITE + "/products/view?no={no}&item_type=SCRATCH"
PRODUCT_URL = SITE + "/products/view?no={no}"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.6",
    "Referer": SITE + "/",
}

KST = ZoneInfo("Asia/Seoul")
MAX_PAGES = 40
DETAIL_WORKERS = 6
THUMB_WORKERS = 4
THUMB_SIZE = 160
THUMB_QUALITY = 74

GROUP_ORDER = ["남성", "공용", "여성"]
WEEKDAY_KR = "월화수목금토일"

# 공용(액세서리) 분류 규칙 — 기존 13:00 보드 빌드 스크립트와 동일하게 유지
ACC_KEYS = (">가방", ">배낭", ">액세서리", ">모자", ">쥬얼리", "의류소품")
ACC_NAME_RE = re.compile(
    r"(\bbag\b|bumbag|carryall|tote\b|backpack|pouch\b|글러브|장갑|가방|크루아상 백)",
    re.I,
)

_tls = threading.local()


# ---------------------------------------------------------------------------
# 네트워크 유틸
# ---------------------------------------------------------------------------
def get_session() -> requests.Session:
    s = getattr(_tls, "session", None)
    if s is None:
        s = requests.Session()
        s.headers.update(HEADERS)
        _tls.session = s
    return s


def fetch_text(url: str, retries: int = 4, timeout: int = 45, min_len: int = 1000) -> Optional[str]:
    """URL을 가져와 UTF-8 텍스트로 반환. 실패 시 None."""
    last_err = ""
    for attempt in range(retries):
        try:
            r = get_session().get(url, timeout=timeout)
            if r.status_code == 200:
                if not r.encoding or r.encoding.lower() in ("iso-8859-1", "ascii"):
                    r.encoding = "utf-8"
                text = r.text
                if len(text) >= min_len:
                    return text
                last_err = f"too short ({len(text)})"
            else:
                last_err = f"HTTP {r.status_code}"
        except Exception as e:  # noqa: BLE001
            last_err = repr(e)[:140]
        if attempt < retries - 1:
            time.sleep(1.5 + attempt * 2.0)
    print(f"  [fetch fail] {url} ({last_err})", file=sys.stderr, flush=True)
    return None


def fetch_bytes(url: str, retries: int = 3, timeout: int = 30) -> Optional[bytes]:
    last_err = ""
    for attempt in range(retries):
        try:
            r = get_session().get(url, timeout=timeout)
            if r.status_code == 200 and len(r.content) > 300:
                return r.content
            last_err = f"HTTP {r.status_code}"
        except Exception as e:  # noqa: BLE001
            last_err = repr(e)[:120]
        if attempt < retries - 1:
            time.sleep(1.0 + attempt * 1.5)
    print(f"  [img fail] {url} ({last_err})", file=sys.stderr, flush=True)
    return None


# ---------------------------------------------------------------------------
# 파싱 유틸
# ---------------------------------------------------------------------------
def clean(s: Any) -> str:
    if s is None:
        return ""
    return re.sub(r"\s+", " ", unescape(str(s))).strip()


def to_int(s: Any) -> int:
    if isinstance(s, (int, float)):
        return int(s)
    m = re.search(r"[\d,]+", str(s or ""))
    return int(m.group(0).replace(",", "")) if m else 0


def to_float(s: Any) -> float:
    m = re.search(r"[\d.]+", str(s or ""))
    try:
        return float(m.group(0)) if m else 0.0
    except ValueError:
        return 0.0


def normalize_image_url(url: str) -> str:
    url = unescape((url or "").strip())
    if url.startswith("//"):
        url = "https:" + url
    elif url.startswith("/"):
        url = SITE + url
    return url


def parse_list_page(html: str) -> List[Dict[str, Any]]:
    """흠집상품 목록 페이지 1장에서 상품 기본 정보를 추출한다."""
    soup = BeautifulSoup(html, "html.parser")
    area = soup.find(id="ProductListArea") or soup
    boxes = area.select("div.item_box.item_scratch")
    if not boxes:
        boxes = [
            b for b in area.find_all(attrs={"data-productno": True})
            if "item_box" in (b.get("class") or [])
        ]

    out: List[Dict[str, Any]] = []
    seen = set()
    for blk in boxes:
        no = (blk.get("data-productno") or blk.get("data-ProductNo") or "").strip()
        if not no or no in seen:
            continue
        seen.add(no)

        b = blk.select_one(".prName_Brand")
        brand = clean(b.get_text(" ")) if b else ""
        s_el = blk.select_one(".prName_Season")
        season = clean(s_el.get_text(" ")) if s_el else ""
        n_el = blk.select_one(".prName_PrName")
        name = clean(n_el.get_text(" ")) if n_el else ""

        o_el = blk.select_one(".orgin_price")
        original = to_int(o_el.get_text(" ")) if o_el else 0
        p_el = blk.select_one(".okmall_price")
        price = 0
        if p_el is not None:
            val = (p_el.get("val") or "").strip()
            price = to_int(val) if val else to_int(p_el.get_text(" "))
        if original and price and original < price:
            original = 0

        d_el = blk.select_one(".ic_coupon .icon")
        discount = to_float(d_el.get_text(" ")) if d_el else 0.0
        if discount <= 0 and original > price > 0:
            discount = round((1 - price / original) * 100, 1)

        img_url = ""
        img_el = blk.find(attrs={"data-original": True})
        if img_el is not None:
            img_url = img_el.get("data-original") or ""
        if not img_url:
            im = blk.find("img", attrs={"name": "ProductImage"}) or blk.find("img", class_="pImg")
            if im is not None:
                for attr in ("data-original", "data-src", "src", "img2"):
                    v = im.get(attr) or ""
                    if v and "/Common/Icons/" not in v:
                        img_url = v
                        break
        if not img_url:
            m = re.search(r'img2="([^"]+)"', str(blk))
            if m:
                img_url = m.group(1)
        img_url = normalize_image_url(img_url)
        if "/Common/Icons/" in img_url:
            img_url = ""

        ic_wrap = blk.select_one(".lst_ic_wrap")
        cls = ""
        gender_text = ""
        if ic_wrap is not None:
            cls = " ".join(" ".join(em.get("class") or []) for em in ic_wrap.find_all("em"))
            gender_text = clean(ic_wrap.get_text(" "))
        if "ic_man" in cls and "ic_woman" in cls:
            gender = "남녀공용"
        elif "ic_man" in cls:
            gender = "남성"
        elif "ic_woman" in cls:
            gender = "여성"
        elif "남성" in gender_text and "여성" in gender_text:
            gender = "남녀공용"
        elif "남성" in gender_text:
            gender = "남성"
        elif "여성" in gender_text:
            gender = "여성"
        else:
            gender = "남녀공용"

        cate = ""
        uni = ""
        for a in blk.find_all("a", href=True):
            href = unescape(a["href"])
            if "/products/view" in href and f"no={no}" in href:
                q = parse_qs(urlparse(href).query)
                cate = (q.get("cate") or [""])[0]
                uni = (q.get("uni") or [""])[0]
                break

        out.append({
            "no": no,
            "brand": brand,
            "season": season,
            "name": name,
            "original": original,
            "price": price,
            "discount": discount,
            "image": img_url,
            "gender": gender,
            "cate": cate,
            "uni": uni,
            "url": PRODUCT_URL.format(no=no),
        })
    return out


def parse_breadcrumb_path(soup: BeautifulSoup, html: str) -> str:
    """상세 페이지 JSON-LD BreadcrumbList → 'MEN>의류>티셔츠>맨투맨' 형태 경로."""
    for sc in soup.find_all("script", attrs={"type": "application/ld+json"}):
        raw = sc.string or sc.get_text() or ""
        if not raw.strip():
            continue
        try:
            data = json.loads(raw)
        except Exception:  # noqa: BLE001
            continue
        objs = data if isinstance(data, list) else [data]
        for obj in objs:
            if not isinstance(obj, dict):
                continue
            if obj.get("@type") == "BreadcrumbList":
                names = []
                for el in obj.get("itemListElement") or []:
                    if isinstance(el, dict):
                        nm = clean(el.get("name"))
                        if nm:
                            names.append(nm)
                if names:
                    return ">".join(names)
    # BreadcrumbList가 없는 상품: JSON-LD description 맨 앞의 카테고리 경로 사용
    m = re.search(r'"description"\s*:\s*"((?:[^"\\]|\\.)*)"', html)
    if m:
        desc = m.group(1)
        # JSON 문자열 안에 \uXXXX 로 이스케이프된 한글이 있으면 풀어준다
        if "\\u" in desc:
            desc = re.sub(
                r"\\u([0-9a-fA-F]{4})", lambda mm: chr(int(mm.group(1), 16)), desc
            )
        desc = unescape(desc.replace('\\"', '"'))
        mm = re.match(r"\s*([^\[\]]+?)\s*\[", desc)
        if mm and ">" in mm.group(1):
            return clean(mm.group(1))
    return ""


def parse_detail_page(html: str) -> Dict[str, Any]:
    """상세 페이지에서 구매 가능 옵션(사이즈)과 카테고리 경로를 추출한다."""
    soup = BeautifulSoup(html, "html.parser")
    rows: List[Dict[str, Any]] = []
    for tr in soup.find_all("tr", attrs={"name": "selectOption"}):
        tds = tr.find_all("td")
        cells = [clean(td.get_text(" ")) for td in tds]
        if len(cells) < 2:
            continue
        cls = " ".join(tr.get("class") or []).lower()
        style = str(tr.get("style") or "").lower()
        soldout = (
            any(k in cls for k in ("soldout", "sold_out", "disabled"))
            or tr.get("disabled") is not None
            or "line-through" in style
            or any("품절" in c for c in cells)
        )
        rows.append({
            "color": cells[0],
            "size": cells[1],
            "measured": cells[2] if len(cells) >= 3 else "",
            "soldout": bool(soldout),
        })
    return {"options": rows, "path": parse_breadcrumb_path(soup, html)}


def size_labels(rows: Iterable[Dict[str, Any]]) -> List[str]:
    """구매 가능 옵션 행 → 표시용 사이즈 라벨 목록 (중복 제거)."""
    avail = [r for r in rows if not r.get("soldout")]
    if not avail:
        return []
    colors = {
        r.get("color", "")
        for r in avail
        if r.get("color") and r.get("color") not in ("Free", "단일사이즈")
    }
    out: List[str] = []
    for r in avail:
        s = r.get("size") or ""
        m = r.get("measured") or ""
        label = s if s else m
        if m and s and m != s and m != "-" and m not in s:
            label = f"{s} ({m})"
        if len(colors) > 1 and r.get("color"):
            label = f"{r['color']} {label}"
        label = clean(label)
        if label and label not in out:
            out.append(label)
    return out


def category_leaf(path: str) -> str:
    segs = path.split(">") if path else []
    leaf = segs[-1] if segs else ""
    if leaf and ("리터" in leaf or leaf == "용품") and len(segs) > 1:
        leaf = segs[-2]
    return leaf


def is_accessory(path: str, name: str) -> bool:
    if path and any(k in path for k in ACC_KEYS):
        return True
    return bool(ACC_NAME_RE.search(name or ""))


def classify_group(gender: str, path: str, name: str) -> str:
    """표시 그룹: 남성 / 공용 / 여성. 액세서리·가방 등은 공용으로 분류."""
    if is_accessory(path, name):
        return "공용"
    if gender == "남성":
        return "남성"
    if gender == "여성":
        return "여성"
    return "공용"


# ---------------------------------------------------------------------------
# 수집
# ---------------------------------------------------------------------------
def scrape_list_pages() -> List[Dict[str, Any]]:
    """목록 전체 페이지를 순회해 상품 기본 정보를 모은다."""
    items: List[Dict[str, Any]] = []
    seen = set()
    for page in range(1, MAX_PAGES + 1):
        url = LIST_URL.format(page=page)
        html = fetch_text(url, timeout=60)
        if html is None:
            if page == 1:
                raise RuntimeError("목록 1페이지를 가져오지 못했습니다.")
            print(f"  page {page}: 요청 실패 → 여기까지 수집 ({len(items)}개)", flush=True)
            break
        page_items = parse_list_page(html)
        new_items = [it for it in page_items if it["no"] not in seen]
        print(f"  page {page}: {len(page_items)}개 (새 상품 {len(new_items)}개)", flush=True)
        if not new_items:
            break
        for it in new_items:
            seen.add(it["no"])
            items.append(it)
        if page < MAX_PAGES:
            time.sleep(0.6)
    return items


def scrape_details(items: List[Dict[str, Any]]) -> Tuple[List[str], Dict[str, str]]:
    """상세 페이지를 병렬로 가져와 각 item에 path/sizes를 채운다.
    반환: (상세 실패 상품번호 목록, 상세 실패 사유 dict)
    """
    failed: List[str] = []
    fail_reason: Dict[str, str] = {}

    def work(it: Dict[str, Any]) -> Tuple[str, Optional[str]]:
        html = fetch_text(DETAIL_URL.format(no=it["no"]), timeout=40, min_len=5000)
        return it["no"], html

    total = len(items)
    with ThreadPoolExecutor(max_workers=DETAIL_WORKERS) as ex:
        futures = {ex.submit(work, it): it for it in items}
        done = 0
        for fut in as_completed(futures):
            it = futures[fut]
            no = it["no"]
            try:
                _, html = fut.result()
            except Exception as e:  # noqa: BLE001
                html = None
                fail_reason[no] = repr(e)[:100]
            if html is None:
                failed.append(no)
                fail_reason.setdefault(no, "fetch failed")
                it["sizes"] = []
                it["path"] = ""
                it["_detail_ok"] = False
            else:
                parsed = parse_detail_page(html)
                it["sizes"] = parsed["options"]
                it["path"] = parsed["path"]
                it["_detail_ok"] = True
            done += 1
            if done % 50 == 0 or done == total:
                print(f"  상세 {done}/{total} (실패 {len(failed)})", flush=True)
    return failed, fail_reason


def apply_detail_fallback(
    items: List[Dict[str, Any]],
    failed_nos: List[str],
    old_data: Optional[Dict[str, Any]],
) -> None:
    """상세 수집에 실패한 상품은 목록에서 사라진 것으로 오인하지 않도록
    직전 data.json의 사이즈 정보로 보완한다."""
    if not failed_nos:
        return
    old_map: Dict[str, Any] = {}
    if old_data and isinstance(old_data.get("products"), list):
        for p in old_data["products"]:
            if isinstance(p, dict) and p.get("no"):
                old_map[str(p["no"])] = p
    failed = set(failed_nos)
    for it in items:
        if it["no"] not in failed:
            continue
        old = old_map.get(it["no"])
        if old:
            it["path"] = old.get("path") or ""
            labels = old.get("sizes") or []
            it["sizes"] = [
                {"color": "", "size": str(lbl), "measured": "", "soldout": False}
                for lbl in labels
            ] or [{"color": "", "size": "", "measured": "", "soldout": False}]
        else:
            it["sizes"] = [{"color": "", "size": "", "measured": "", "soldout": False}]


# ---------------------------------------------------------------------------
# 썸네일
# ---------------------------------------------------------------------------
def make_thumb_bytes(raw: bytes) -> Optional[bytes]:
    try:
        im = Image.open(io.BytesIO(raw)).convert("RGB")
        w, h = im.size
        s = min(w, h)
        left = (w - s) // 2
        top = (h - s) // 2
        im = im.crop((left, top, left + s, top + s)).resize(
            (THUMB_SIZE, THUMB_SIZE), Image.LANCZOS
        )
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=THUMB_QUALITY, optimize=True)
        return buf.getvalue()
    except Exception as e:  # noqa: BLE001
        print(f"  [thumb build fail] {e}", file=sys.stderr, flush=True)
        return None


def ensure_thumbs(items: List[Dict[str, Any]], out_dir: Path) -> None:
    """thumbs/{no}.jpg 가 없는 상품만 이미지를 내려받아 160x160 JPEG로 저장."""
    thumb_dir = out_dir / "thumbs"
    thumb_dir.mkdir(parents=True, exist_ok=True)
    need = []
    for it in items:
        dst = thumb_dir / f"{it['no']}.jpg"
        if dst.exists() and dst.stat().st_size > 500:
            continue
        if it.get("image"):
            need.append(it)
    if not need:
        print("  썸네일: 새로 받을 것 없음", flush=True)
        return
    print(f"  썸네일: {len(need)}개 내려받는 중…", flush=True)

    def work(it: Dict[str, Any]) -> Tuple[str, bool]:
        no = it["no"]
        dst = thumb_dir / f"{no}.jpg"
        raw = fetch_bytes(it["image"])
        if raw is None:
            return no, False
        thumb = make_thumb_bytes(raw)
        if thumb is None:
            return no, False
        dst.write_bytes(thumb)
        return no, True

    ok = 0
    with ThreadPoolExecutor(max_workers=THUMB_WORKERS) as ex:
        for fut in as_completed([ex.submit(work, it) for it in need]):
            try:
                _, good = fut.result()
                ok += 1 if good else 0
            except Exception:  # noqa: BLE001
                pass
    print(f"  썸네일: {ok}/{len(need)}개 저장", flush=True)


def extract_og_image(html: str) -> str:
    """상세 페이지의 og:image URL을 추출한다 (품절 상품 썸네일 보완용)."""
    m = re.search(
        r'<meta[^>]+(?:property|name)=["\'](?:og:image|twitter:image)["\'][^>]*content=["\']([^"\']+)["\']',
        html,
        re.I,
    )
    if not m:
        m = re.search(
            r'<meta[^>]+content=["\']([^"\']+)["\'][^>]*(?:property|name)=["\'](?:og:image|twitter:image)["\']',
            html,
            re.I,
        )
    return normalize_image_url(m.group(1)) if m else ""


def fill_gone_thumbs(gone: List[Dict[str, Any]], out_dir: Path) -> None:
    """품절 참고(gone) 항목에 썸네일/이미지 정보를 채운다.
    - 전일 스냅샷에 image/thumb가 있으면 그대로 사용
    - 없으면 상세 페이지 og:image를 조회해 thumbs/{no}.jpg 생성
    없는 이미지는 지어내지 않으며, 실패하면 빈 문자열로 둔다(UI에서 대체 아이콘).
    """
    if not gone:
        return
    thumb_dir = out_dir / "thumbs"
    thumb_dir.mkdir(parents=True, exist_ok=True)

    def work(g: Dict[str, Any]) -> None:
        no = str(g.get("no") or "")
        if not no:
            return
        dst = thumb_dir / f"{no}.jpg"
        image = normalize_image_url(str(g.get("image") or ""))
        if not image:
            html = fetch_text(DETAIL_URL.format(no=no), retries=2, timeout=30, min_len=1000)
            if html:
                image = extract_og_image(html)
        if image:
            g["image"] = image
            if not (dst.exists() and dst.stat().st_size > 500):
                raw = fetch_bytes(image, retries=2)
                if raw:
                    thumb = make_thumb_bytes(raw)
                    if thumb:
                        dst.write_bytes(thumb)
        if dst.exists() and dst.stat().st_size > 500:
            g["thumb"] = f"thumbs/{no}.jpg"
        else:
            g["thumb"] = ""

    with ThreadPoolExecutor(max_workers=THUMB_WORKERS) as ex:
        list(ex.map(work, gone))


def prune_thumbs(
    items: List[Dict[str, Any]], out_dir: Path, extra_keep: Iterable[str] = ()
) -> None:
    """현재 목록과 품절 참고(gone)에 없는 오래된 썸네일 파일 정리."""
    thumb_dir = out_dir / "thumbs"
    if not thumb_dir.is_dir():
        return
    keep = {it["no"] for it in items} | {str(n) for n in extra_keep}
    removed = 0
    for f in thumb_dir.iterdir():
        if f.suffix.lower() == ".jpg" and f.stem.isdigit() and f.stem not in keep:
            try:
                f.unlink()
                removed += 1
            except OSError:
                pass
    if removed:
        print(f"  썸네일 정리: {removed}개 삭제", flush=True)


# ---------------------------------------------------------------------------
# data.json 페이로드 생성
# ---------------------------------------------------------------------------
def snapshot_products(snapshot: Optional[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    if not snapshot:
        return {}
    prods = snapshot.get("products")
    if isinstance(prods, dict):
        return prods
    if isinstance(prods, list):
        return {str(p["no"]): p for p in prods if isinstance(p, dict) and p.get("no")}
    return {}


def prev_label_from_snapshot(snapshot: Optional[Dict[str, Any]]) -> str:
    if not snapshot:
        return "전일 최종(기준 없음)"
    s = str(snapshot.get("captured_at") or "")
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})[ T](\d{1,2}):(\d{2})", s)
    if not m:
        return "전일 최종"
    return f"전일 최종({m.group(2)}/{m.group(3)} {int(m.group(4)):02d}:{m.group(5)})"


def build_payload(
    items: List[Dict[str, Any]],
    prev_snapshot: Optional[Dict[str, Any]],
    now: datetime,
    *,
    finalized: bool = False,
    detail_errors: Optional[List[str]] = None,
    generated_at_override: Optional[str] = None,
    slot_override: Optional[str] = None,
    old_data: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """수집 결과 + 전일 스냅샷 → data.json 페이로드."""
    prev = snapshot_products(prev_snapshot)
    old_map: Dict[str, Dict[str, Any]] = {}
    if old_data and isinstance(old_data.get("products"), list):
        for p in old_data["products"]:
            if isinstance(p, dict) and p.get("no") is not None:
                old_map[str(p["no"])] = p
    now = now.astimezone(KST)
    date = now.strftime("%Y-%m-%d")
    weekday = WEEKDAY_KR[now.weekday()]
    slot = slot_override or ("13:00" if now.hour < 16 else "19:00")
    generated_at = generated_at_override or f"{now:%Y-%m-%d %H:%M} KST"
    generated_at_iso = now.isoformat(timespec="seconds")
    stamp = now.strftime("%Y-%m-%d %H:%M")

    products: List[Dict[str, Any]] = []
    for it in items:
        rows = it.get("sizes") or []
        avail = [r for r in rows if not r.get("soldout")]
        if not avail:
            # 구매 가능한 옵션 0개 = 품절 → 목록에서 제외 (전일 스냅샷에 있으면 품절 참고로 올라감)
            continue
        no = str(it["no"])
        brand = clean(it.get("brand"))
        name = clean(it.get("name"))
        season = clean(it.get("season"))
        path = clean(it.get("path"))
        group = classify_group(it.get("gender", ""), path, name)
        price = int(it.get("price") or 0)
        original = int(it.get("original") or 0)
        discount = float(it.get("discount") or 0.0)

        o = prev.get(no)
        is_new = o is None
        old_price = int(o.get("price") or 0) if o else None
        old_disc = float(o.get("discount") or 0.0) if o else None
        drop = (old_price - price) if (old_price is not None and price < old_price) else 0
        rise = (price - old_price) if (old_price is not None and price > old_price) else 0

        # 최초 발견(first_seen)·최근 가격 인하(last_drop_at) 시각 — 직전 data.json의 동일 상품 값 유지
        ot = old_map.get(no) or {}
        fs = str(ot.get("first_seen") or stamp)
        ld = str(ot.get("last_drop_at") or "")
        try:
            old_seen_price = int(ot.get("price")) if ot.get("price") is not None else None
        except (TypeError, ValueError):
            old_seen_price = None
        if old_seen_price is not None and price < old_seen_price:
            ld = stamp

        p = {
            "no": no,
            "brand": brand,
            "name": name,
            "season": season,
            "group": group,
            "path": path,
            "category": category_leaf(path),
            "original": original,
            "price": price,
            "discount": discount,
            "sizes": size_labels(rows),
            "image": normalize_image_url(it.get("image", "")),
            "thumb": it.get("thumb") or "",
            "url": PRODUCT_URL.format(no=no),
            "is_new": is_new,
            "old_price": old_price,
            "old_discount": old_disc,
            "drop": drop,
            "rise": rise,
            "first_seen": fs,
            "last_drop_at": ld,
            "sale_date": ld or fs,
        }
        products.append(p)

    products.sort(
        key=lambda p: (
            GROUP_ORDER.index(p["group"]) if p["group"] in GROUP_ORDER else 99,
            -p["price"],
            -p["discount"],
            p["no"],
        )
    )

    cur_nos = {p["no"] for p in products}
    new_items = sorted(
        [p for p in products if p["is_new"]],
        key=lambda p: (-p["discount"], -p["price"], p["no"]),
    )
    drops = sorted(
        [p for p in products if p["drop"] > 0], key=lambda p: (-p["drop"], p["no"])
    )
    rises = sorted(
        [p for p in products if p["rise"] > 0], key=lambda p: (-p["rise"], p["no"])
    )
    disc_only = [
        p for p in products
        if (not p["is_new"]) and p["old_discount"] is not None
        and p["price"] == p["old_price"] and p["discount"] != p["old_discount"]
    ]
    gone = []
    for no, v in prev.items():
        if no in cur_nos:
            continue
        # 내려가기 전 보유했던 사이즈: 전일 스냅샷 우선, 없으면 직전 data.json에서 보완
        sizes = v.get("sizes")
        if not isinstance(sizes, list) or not sizes:
            op = old_map.get(str(no))
            sizes = op.get("sizes") if op and isinstance(op.get("sizes"), list) else []
        gone.append({
            "no": str(no),
            "brand": clean(v.get("brand")),
            "name": clean(v.get("name")),
            "price": int(v.get("price") or 0),
            "discount": float(v.get("discount") or 0.0),
            "sizes": [str(s) for s in (sizes or []) if str(s).strip()],
            "image": normalize_image_url(str(v.get("image") or "")),
            "thumb": str(v.get("thumb") or ""),
        })
    gone.sort(key=lambda x: (-x["price"], x["no"]))

    brands = {p["brand"] for p in products if p["brand"]}
    counts = {
        "total": len(products),
        "brands": len(brands),
        "남성": sum(1 for p in products if p["group"] == "남성"),
        "공용": sum(1 for p in products if p["group"] == "공용"),
        "여성": sum(1 for p in products if p["group"] == "여성"),
        "new": len(new_items),
        "drops": len(drops),
        "rises": len(rises),
        "disc_only": len(disc_only),
        "gone": len(gone),
        "detail_errors": len(detail_errors or []),
        "saleDateKnown": sum(1 for p in products if p.get("sale_date")),
    }

    payload = {
        "schema": 1,
        "generated_at": generated_at,
        "generated_at_iso": generated_at_iso,
        "date": date,
        "weekday": weekday,
        "slot": slot,
        "finalized": bool(finalized),
        "prev_captured_at": (prev_snapshot or {}).get("captured_at", ""),
        "prev_label": prev_label_from_snapshot(prev_snapshot),
        "prev_count": len(prev),
        "specials_updated_at": specials_updated_at_for(
            {"new": new_items, "drops": drops, "rises": rises, "gone": gone},
            old_data, prev_label_from_snapshot(prev_snapshot), now),
        "counts": counts,
        "specials": {
            "new": new_items,
            "drops": drops,
            "rises": rises,
            "gone": gone,
        },
        "products": products,
    }
    return payload


def make_snapshot(payload: Dict[str, Any], now: datetime) -> Dict[str, Any]:
    """prev_day_snapshot.json 형식(전일 최종 기준) 생성."""
    now = now.astimezone(KST)
    products = payload["products"]
    stamp = f"{now:%Y-%m-%d %H:%M}"
    return {
        "captured_at": f"{stamp} (Asia/Seoul)",
        "confirmed_at": f"{stamp} 실행 시 최종 스냅샷으로 확정",
        "source": f"scrape.py 자동 수집 ({stamp}, {len(products)}개)",
        "note": "다음 날 13:00·19:00 실행은 이 스냅샷을 전일 최종 기준으로 사용한다. 19:00 최종 실행(--finalize-day)에서만 갱신된다.",
        "count": len(products),
        "order": [p["no"] for p in products],
        "products": {
            p["no"]: {
                "brand": p["brand"],
                "name": p["name"],
                "price": p["price"],
                "discount": p["discount"],
                "sizes": list(p.get("sizes") or []),
                "image": p.get("image", ""),
                "thumb": p.get("thumb", ""),
            }
            for p in products
        },
    }


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# 특이사항 '추가됨' 시각 (specials_updated_at)
# ---------------------------------------------------------------------------
SPECIAL_ADDED_CATS = ("new", "drops", "ups", "rises", "coupons")


def specials_added_keys(specials: Optional[Dict[str, Any]]) -> set:
    """'추가' 성격의 특이사항(신규·인하·인상·쿠폰) 항목 식별 키 집합. 품절(gone)은 제외."""
    keys = set()
    if not isinstance(specials, dict):
        return keys
    for cat in SPECIAL_ADDED_CATS:
        items = specials.get(cat)
        if not isinstance(items, list):
            continue
        for it in items:
            if not isinstance(it, dict):
                continue
            ident = None
            for f in ("code", "id", "asin", "no", "goodsNo", "name"):
                if it.get(f) not in (None, ""):
                    ident = str(it.get(f))
                    break
            if ident is not None:
                keys.add(f"{cat}:{ident}")
    return keys


def specials_updated_at_for(
    specials: Dict[str, Any],
    old_data: Optional[Dict[str, Any]],
    prev_label_now: str,
    now: datetime,
) -> str:
    """특이사항 상단 '추가됨' 한 줄에 쓸 시각 (KST 'YYYY-MM-DD HH:MM KST').

    - 직전 data.json과 같은 전일 스냅샷 주기(prev_label 동일)에서 추가 특이사항 키가
      새로 생기지 않았으면 직전 specials_updated_at을 유지한다.
    - 새 항목(신규·추가 인하·인상·쿠폰)이 하나라도 새로 생기면 지금 수집 시각으로 갱신한다.
    - 추가 특이사항이 없으면 빈 문자열(화면에서 줄을 그리지 않음).
    """
    cur = specials_added_keys(specials)
    if not cur:
        return ""
    old = old_data if isinstance(old_data, dict) else {}
    same_cycle = str(old.get("prev_label") or "") == str(prev_label_now or "")
    old_keys = specials_added_keys(old.get("specials")) if same_cycle else set()
    prev_stamp = str(old.get("specials_updated_at") or "").strip() if same_cycle else ""
    stamp = now.astimezone(KST).strftime("%Y-%m-%d %H:%M KST")
    if cur - old_keys:
        return stamp
    return prev_stamp or stamp


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="렉스몬드 흠집특가 상품 수집 → data.json")
    ap.add_argument(
        "--finalize-day",
        action="store_true",
        help="19:00 KST 최종 실행용: prev_day_snapshot.json을 이번 수집본으로 갱신",
    )
    ap.add_argument(
        "--out-dir",
        default=str(Path(__file__).resolve().parent),
        help="출력 폴더 (기본: scrape.py가 있는 폴더)",
    )
    args = ap.parse_args(argv)

    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    data_path = out_dir / "data.json"
    prev_path = out_dir / "prev_day_snapshot.json"

    now = datetime.now(KST)
    print(f"[{now:%Y-%m-%d %H:%M:%S} KST] 렉스몬드 흠집상품 수집 시작", flush=True)

    # 1) 목록 전체 페이지
    try:
        items = scrape_list_pages()
    except Exception as e:  # noqa: BLE001
        print(f"목록 수집 실패: {e}", file=sys.stderr, flush=True)
        return 1
    print(f"목록 상품: {len(items)}개", flush=True)
    if not items:
        print("목록에서 상품을 하나도 찾지 못해 중단합니다.", file=sys.stderr, flush=True)
        return 1

    prev_snapshot: Optional[Dict[str, Any]] = None
    if prev_path.exists():
        try:
            prev_snapshot = json.loads(prev_path.read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            print(f"prev_day_snapshot.json 읽기 실패: {e}", file=sys.stderr, flush=True)
    prev_count = len(snapshot_products(prev_snapshot))
    if prev_count >= 100 and len(items) < prev_count * 0.5:
        print(
            f"수집 상품이 비정상적으로 적어 중단합니다 ({len(items)}개 / 전일 {prev_count}개).",
            file=sys.stderr,
            flush=True,
        )
        return 1

    old_data: Optional[Dict[str, Any]] = None
    if data_path.exists():
        try:
            old_data = json.loads(data_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            old_data = None

    # 2) 상세 페이지 (재고 있는 사이즈, 카테고리 경로)
    failed_nos, _ = scrape_details(items)
    apply_detail_fallback(items, failed_nos, old_data)

    # 3) 구매 가능 사이즈가 있는 상품만 남기고 썸네일 확인
    available = [
        it for it in items
        if any(not r.get("soldout") for r in (it.get("sizes") or []))
    ]
    print(
        f"구매 가능 {len(available)}개 / 품절(옵션 0개) {len(items) - len(available)}개",
        flush=True,
    )
    ensure_thumbs(available, out_dir)
    for it in items:
        t = out_dir / "thumbs" / f"{it['no']}.jpg"
        it["thumb"] = f"thumbs/{it['no']}.jpg" if t.exists() else ""

    # 4) data.json 페이로드 생성
    payload = build_payload(
        items,
        prev_snapshot,
        now,
        finalized=args.finalize_day,
        detail_errors=failed_nos,
        old_data=old_data,
    )
    fill_gone_thumbs(payload["specials"]["gone"], out_dir)
    data_path.write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    c = payload["counts"]
    print(
        "data.json 저장: "
        f"전체 {c['total']}개 (남성 {c['남성']} · 공용 {c['공용']} · 여성 {c['여성']}, 브랜드 {c['brands']}) "
        f"| 특이사항 신규 {c['new']} · 인하 {c['drops']} · 인상 {c['rises']} · 품절 {c['gone']}",
        flush=True,
    )

    # 5) 19:00 최종 실행에서만 전일 최종 스냅샷 갱신
    if args.finalize_day:
        snap = make_snapshot(payload, now)
        prev_path.write_text(
            json.dumps(snap, ensure_ascii=False, indent=1), encoding="utf-8"
        )
        print(f"prev_day_snapshot.json 갱신: {snap['captured_at']} ({snap['count']}개)", flush=True)
    else:
        print(
            f"비최종 실행(13:00용): prev_day_snapshot.json 유지 "
            f"({(prev_snapshot or {}).get('captured_at', '없음')})",
            flush=True,
        )

    # 6) 현재 목록에 없는 오래된 썸네일 파일 정리
    if len(payload["products"]) >= 50:
        gone_nos = [str(g.get("no") or "") for g in payload["specials"]["gone"]]
        prune_thumbs(payload["products"], out_dir, extra_keep=gone_nos)

    print("완료.", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
