#!/usr/bin/env python3
"""한입 정보 — 자동 글감 수집기 (Docker / Cron 겸용)

- 5개 카테고리별 한국어 공개 RSS(Google News Korea RSS)를 수집·중복 제거합니다.
  ※ 참고: 대한민국 정책브리핑 직접 RSS는 2026-07-01부로 제공이 중단되어
    site:korea.kr 등 공식 도메인 검색이 포함된 Google News Korea RSS를 사용합니다.
- GEMINI_API_KEY가 있으면 Gemini API로 대시보드 JSON 스키마에 맞게 구조화합니다.
- API 키가 없거나 API 호출이 실패하면 규칙 기반 폴백으로 유효한 items.json을 생성합니다.
- 수집 실패 또는 0건 수집 시 기존 items.json을 절대 덮어쓰지 않고 보존합니다.
- 파일 교체는 동일 디렉터리 내 임시 파일 작성 후 os.replace로 원자적으로 처리합니다.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus
from zoneinfo import ZoneInfo

import feedparser
import requests
from dateutil import parser as date_parser

# ---------------------------------------------------------------------------
# 로깅 설정
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("hanip-collector")

# ---------------------------------------------------------------------------
# 환경 변수 & 상수
# ---------------------------------------------------------------------------
TZ = ZoneInfo(os.getenv("TZ", "Asia/Seoul"))
OUTPUT_FILE = Path(os.getenv("OUTPUT_FILE", "/data/items.json"))
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip() or "gemini-2.5-flash"
SCHEDULE_HOUR = int(os.getenv("SCHEDULE_HOUR", "7"))
SCHEDULE_MINUTE = int(os.getenv("SCHEDULE_MINUTE", "0"))
RUN_ON_START = os.getenv("RUN_ON_START", "true").strip().lower() in ("1", "true", "yes", "y")
MAX_ITEMS_PER_CATEGORY = max(1, int(os.getenv("MAX_ITEMS_PER_CATEGORY", "3")))
REQUEST_TIMEOUT = 15

USER_AGENT = "HanipInfoCollector/1.0 (+https://news.google.com/)"

# 공식 출처로 간주할 도메인 힌트 (verification 판별용)
OFFICIAL_DOMAIN_HINTS = (
    ".go.kr",
    ".or.kr",
    "정책브리핑",
    "대한민국 정책브리핑",
    "국세청",
    "금융위원회",
    "금융감독원",
    "고용노동부",
    "보건복지부",
    "과학기술정보통신부",
    "국토교통부",
    "재정경제부",
    "기획재정부",
    "행정안전부",
    "한국소비자원",
    "한국에너지공단",
    "여신금융협회",
)

# 5개 카테고리별 Google News Korea RSS 쿼리 (공식 발표 우선 + 일반 생활 뉴스 보조)
CATEGORY_FEEDS: dict[str, dict[str, Any]] = {
    "세금·연말정산": {
        "prefix": "tax",
        "defaultAudience": "직장인·납세자",
        "queries": [
            "site:korea.kr OR site:nts.go.kr 연말정산 OR 세제개편 OR 소득공제 OR 세액공제",
            "연말정산 간소화 세액공제 국세청",
        ],
    },
    "금융·절약": {
        "prefix": "fin",
        "defaultAudience": "청년·직장인",
        "queries": [
            "site:korea.kr OR site:fsc.go.kr 청년미래적금 OR 실손보험 OR 예금자보호 OR ISA",
            "청년 적금 실손보험 카드포인트 금융위원회",
        ],
    },
    "지원금·정책": {
        "prefix": "pol",
        "defaultAudience": "1인가구·근로자",
        "queries": [
            "site:korea.kr OR site:moel.go.kr 최저임금 OR 기준 중위소득 OR 에너지바우처 OR 지원금",
            "정부 지원금 복지 급여 최저임금 신청",
        ],
    },
    "IT·앱·AI": {
        "prefix": "it",
        "defaultAudience": "IT·스마트폰 이용자",
        "queries": [
            "site:korea.kr 최적요금제 OR 인공지능기본법 OR 대포폰 OR 디지털 보안",
            "통신비 최적요금제 AI 서비스 보안 업데이트",
        ],
    },
    "생활꿀팁·소비": {
        "prefix": "life",
        "defaultAudience": "전체",
        "queries": [
            "site:korea.kr K-패스 OR 운전면허 갱신 OR 도시가스 캐시백 OR 소비자",
            "도시가스 절약 캐시백 K-패스 생활비 절약",
        ],
    },
}


def build_google_news_rss_url(query: str) -> str:
    encoded = quote_plus(query)
    return f"https://news.google.com/rss/search?q={encoded}&hl=ko&gl=KR&ceid=KR:ko"


def strip_html(text: str) -> str:
    if not text:
        return ""
    cleaned = html.unescape(text)
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def clean_news_title(title: str) -> tuple[str, str]:
    """Google News 제목 끝의 ' - 언론사명'을 분리해 (제목, 출처명) 반환."""
    t = strip_html(title)
    if " - " in t:
        parts = t.rsplit(" - ", 1)
        if len(parts[1]) <= 30:
            return parts[0].strip(), parts[1].strip()
    return t, "뉴스 검색"


def normalize_key(text: str) -> str:
    return re.sub(r"[^가-힣a-z0-9]", "", text.lower())


def parse_pub_date(entry: Any) -> str:
    raw = entry.get("published") or entry.get("updated") or ""
    if not raw:
        return ""
    try:
        dt = date_parser.parse(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=TZ)
        else:
            dt = dt.astimezone(TZ)
        return dt.strftime("%Y-%m-%d")
    except Exception:
        return ""


def fetch_rss_entries(query: str) -> list[dict[str, str]]:
    url = build_google_news_rss_url(query)
    try:
        resp = requests.get(
            url,
            headers={"User-Agent": USER_AGENT},
            timeout=REQUEST_TIMEOUT,
        )
        resp.raise_for_status()
        parsed = feedparser.parse(resp.content)
        results: list[dict[str, str]] = []
        for entry in parsed.entries[:15]:
            link = (entry.get("link") or "").strip()
            if not link.startswith(("http://", "https://")):
                continue
            raw_title = entry.get("title") or ""
            title, source_name = clean_news_title(raw_title)
            if not title:
                continue
            source_obj = entry.get("source")
            if isinstance(source_obj, dict) and source_obj.get("title"):
                source_name = str(source_obj["title"]).strip()
            summary = strip_html(entry.get("summary") or entry.get("description") or "")
            # Google News 기본 요약이 제목 반복일 때 과한 중복 방지
            if summary and normalize_key(summary).startswith(normalize_key(title)[:15]):
                summary = summary[:220]
            results.append(
                {
                    "title": title,
                    "source_name": source_name,
                    "url": link,
                    "summary": summary[:260],
                    "pub_date": parse_pub_date(entry),
                }
            )
        return results
    except Exception as exc:
        logger.warning("RSS 수집 실패 (query=%s): %s", query, exc)
        return []


def infer_urgency(title: str, summary: str) -> str:
    combined = f"{title} {summary}"
    if any(k in combined for k in ("마감", "종료", "임박", "12월 31일", "이달 말", "마지막")):
        return "마감임박"
    if any(k in combined for k in ("2027", "2026", "연말정산", "1월", "1분기", "동절기", "겨울", "시행", "개편")):
        return "시즌형"
    return "상시형"


def infer_verification(source_name: str, url: str) -> str:
    hay = f"{source_name} {url}".lower()
    if any(hint.lower() in hay for hint in OFFICIAL_DOMAIN_HINTS):
        return "공식 확인"
    return "교차 확인 필요"


def extract_keywords_and_tags(title: str, category: str) -> tuple[str, list[str], list[str]]:
    stop_words = {
        "오늘", "내일", "올해", "내년", "대한", "위해", "통해", "따라", "관련",
        "확인", "안내", "발표", "예정", "진행", "시행", "기준", "방법", "정리",
        "총정리", "있다", "없다", "하는", "되는", "있는", "없는", "및", "등",
    }
    words = re.findall(r"[가-힣A-Za-z0-9]{2,12}", title)
    uniq: list[str] = []
    for w in words:
        if w in stop_words or w.isdigit():
            continue
        if w not in uniq:
            uniq.append(w)
    main_kw = " ".join(uniq[:2]) if len(uniq) >= 2 else (uniq[0] if uniq else category)
    related = uniq[2:5] if len(uniq) >= 3 else [category]
    tags = [w for w in uniq[:5]]
    if category.replace("·", "") not in tags:
        tags.append(category.replace("·", ""))
    return main_kw, related, tags[:5]


def make_item_id(prefix: str, url: str, title: str) -> str:
    digest = hashlib.sha1(f"{url}|{title}".encode("utf-8")).hexdigest()[:8]
    return f"{prefix}-{digest}"


def build_fallback_item(category: str, entry: dict[str, str]) -> dict[str, Any]:
    meta = CATEGORY_FEEDS[category]
    title = entry["title"]
    summary_raw = entry["summary"]
    pub_date = entry["pub_date"]
    urgency = infer_urgency(title, summary_raw)
    verification = infer_verification(entry["source_name"], entry["url"])
    main_kw, related_kws, tags = extract_keywords_and_tags(title, category)

    summary = (
        summary_raw[:150] + ("…" if len(summary_raw) > 150 else "")
        if summary_raw
        else "세부 요약은 공식 원문 링크에서 확인해 주세요."
    )
    date_match = re.search(r"(202[6-9]-[01]\d-[0-3]\d)", f"{title} {summary_raw}")
    deadline = date_match.group(1) if date_match else (pub_date if pub_date else "확인 불가")

    key_facts = [
        f"보도/게시일: {pub_date or '확인 불가'}",
        f"출처: {entry['source_name']}",
        "세부 수치·조건: 확인 불가 (원문 확인 필요)",
    ]

    return {
        "id": make_item_id(meta["prefix"], entry["url"], title),
        "title": title,
        "category": category,
        "audience": meta["defaultAudience"],
        "urgency": urgency,
        "deadline": deadline,
        "summary": summary,
        "keyFacts": key_facts,
        "sources": [{"name": entry["source_name"], "url": entry["url"]}],
        "verification": verification,
        "mainKeyword": main_kw,
        "relatedKeywords": related_kws,
        "tags": tags,
        "publishStatus": "대기",
    }


def structure_with_gemini(category: str, entry: dict[str, str]) -> dict[str, Any] | None:
    """GEMINI_API_KEY가 설정된 경우 RSS 원문 정보를 스키마에 맞춰 정형 요약합니다."""
    if not GEMINI_API_KEY:
        return None

    fallback = build_fallback_item(category, entry)
    prompt = f"""다음 뉴스/보도 RSS 항목을 블로그 '한입 정보' 대시보드용 JSON 객체 1개로 정형 요약해 주세요.

[절대 규칙]
- 입력에 없는 숫자, 금액, 날짜, URL을 절대 만들어내지 마세요.
- 확인되지 않은 항목(마감일, 세부 수치 등)은 반드시 "확인 불가"로 표기하세요.
- sources[0].url은 아래 입력 URL을 그대로 사용하세요.
- 출력은 순수 JSON 객체만 반환하세요 (코드블록/설명 금지).

[입력 정보]
- 카테고리: {category}
- 제목: {entry['title']}
- 출처명: {entry['source_name']}
- URL: {entry['url']}
- 게시일: {entry['pub_date'] or '확인 불가'}
- 요약: {entry['summary'] or '없음'}

[출력 JSON 키]
{{
  "title": "클릭하고 싶은 한입 정보 스타일 가제",
  "audience": "타깃 독자 (예: 직장인, 청년, 1인가구, 전체 등)",
  "urgency": "마감임박 | 시즌형 | 상시형",
  "deadline": "YYYY-MM-DD 또는 확인 불가",
  "summary": "핵심 요약 2줄",
  "keyFacts": ["확인된 사실 1", "확인된 사실 2"],
  "verification": "공식 확인 | 교차 확인 필요",
  "mainKeyword": "메인 검색 키워드",
  "relatedKeywords": ["연관1", "연관2"],
  "tags": ["태그1", "태그2", "태그3"]
}}"""

    endpoint = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{GEMINI_MODEL}:generateContent"
    )
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.2,
            "responseMimeType": "application/json",
        },
    }

    try:
        resp = requests.post(endpoint, json=payload, headers={"x-goog-api-key": GEMINI_API_KEY, "Content-Type": "application/json"}, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        data = resp.json()
        raw_text = (
            data.get("candidates", [{}])[0]
            .get("content", {})
            .get("parts", [{}])[0]
            .get("text", "")
            .strip()
        )
        if raw_text.startswith("```"):
            raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text, flags=re.S)
        parsed = json.loads(raw_text)
        if not isinstance(parsed, dict):
            return None

        urgency = parsed.get("urgency")
        if urgency not in ("마감임박", "시즌형", "상시형"):
            urgency = fallback["urgency"]

        verification = parsed.get("verification")
        if verification not in ("공식 확인", "교차 확인 필요"):
            verification = fallback["verification"]

        key_facts = parsed.get("keyFacts")
        if not isinstance(key_facts, list) or not key_facts:
            key_facts = fallback["keyFacts"]

        related_kws = parsed.get("relatedKeywords")
        if not isinstance(related_kws, list) or not related_kws:
            related_kws = fallback["relatedKeywords"]

        tags = parsed.get("tags")
        if not isinstance(tags, list) or not tags:
            tags = fallback["tags"]

        return {
            "id": fallback["id"],
            "title": str(parsed.get("title") or fallback["title"]).strip(),
            "category": category,
            "audience": str(parsed.get("audience") or fallback["audience"]).strip(),
            "urgency": urgency,
            "deadline": str(parsed.get("deadline") or fallback["deadline"]).strip(),
            "summary": str(parsed.get("summary") or fallback["summary"]).strip(),
            "keyFacts": [str(x).strip() for x in key_facts[:4] if str(x).strip()],
            # URL은 항상 실제 수집된 원문 URL만 보존
            "sources": fallback["sources"],
            "verification": verification,
            "mainKeyword": str(parsed.get("mainKeyword") or fallback["mainKeyword"]).strip(),
            "relatedKeywords": [str(x).strip() for x in related_kws[:5] if str(x).strip()],
            "tags": [str(x).lstrip("#").strip() for x in tags[:5] if str(x).strip()],
            "publishStatus": "대기",
        }
    except Exception as exc:
        logger.warning("Gemini 구조화 실패 -> 폴백 사용 (%s): %s", entry["title"][:30], exc)
        return None


def collect_all() -> tuple[list[dict[str, Any]], str]:
    seen_urls: set[str] = set()
    seen_titles: set[str] = set()
    collected: list[dict[str, Any]] = []
    used_gemini = False

    for category, cfg in CATEGORY_FEEDS.items():
        cat_candidates: list[dict[str, str]] = []
        for query in cfg["queries"]:
            entries = fetch_rss_entries(query)
            for ent in entries:
                tkey = normalize_key(ent["title"])
                if not tkey or ent["url"] in seen_urls or tkey in seen_titles:
                    continue
                seen_urls.add(ent["url"])
                seen_titles.add(tkey)
                cat_candidates.append(ent)
                if len(cat_candidates) >= MAX_ITEMS_PER_CATEGORY:
                    break
            if len(cat_candidates) >= MAX_ITEMS_PER_CATEGORY:
                break

        logger.info("카테고리 [%s]: %d건 선별", category, len(cat_candidates))

        for ent in cat_candidates:
            item = structure_with_gemini(category, ent) if GEMINI_API_KEY else None
            if item is not None:
                used_gemini = True
            else:
                item = build_fallback_item(category, ent)
            collected.append(item)

    mode = "rss+gemini" if used_gemini else "rss-fallback"
    return collected, mode


def atomic_write_json(target: Path, payload: dict[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f".{target.name}.tmp.{os.getpid()}")
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp_path, target)


def load_previous_items():
    try:
        data = json.loads(OUTPUT_FILE.read_text(encoding="utf-8"))
    except Exception:
        return []
    items = data.get("items") if isinstance(data, dict) else None
    return items if isinstance(items, list) else []


def merge_with_previous(new_items, previous_items):
    merged = list(new_items)
    counts = {}
    seen_ids = set()
    for item in merged:
        category = item.get("category")
        counts[category] = counts.get(category, 0) + 1
        if item.get("id") is not None:
            seen_ids.add(item.get("id"))
    for item in previous_items:
        if not isinstance(item, dict):
            continue
        category = item.get("category")
        if counts.get(category, 0) >= MAX_ITEMS_PER_CATEGORY:
            continue
        if item.get("id") is not None and item.get("id") in seen_ids:
            continue
        merged.append(item)
        counts[category] = counts.get(category, 0) + 1
        if item.get("id") is not None:
            seen_ids.add(item.get("id"))
    return merged


def run_once() -> int:
    now = datetime.now(TZ)
    logger.info("수집 시작 (%s, Gemini=%s)", now.isoformat(), "ON" if GEMINI_API_KEY else "OFF")
    try:
        items, mode = collect_all()
        if not items:
            logger.warning("수집 결과가 0건입니다. 기존 %s 파일을 보존합니다.", OUTPUT_FILE)
            return 1

        previous_items = load_previous_items()
        merged_items = merge_with_previous(items, previous_items)
        supplemented = len(merged_items) - len(items)
        if supplemented:
            logger.info("부분 실패 보충: 이전 항목 %d건 병합 (새 수집 %d건 -> 총 %d건)", supplemented, len(items), len(merged_items))
        items = merged_items

        payload = {
            "lastUpdated": datetime.now(TZ).isoformat(timespec="seconds"),
            "source": "collector",
            "mode": mode,
            "total": len(items),
            "items": items,
        }
        atomic_write_json(OUTPUT_FILE, payload)
        logger.info("원자적 저장 완료: %s (%d건, mode=%s)", OUTPUT_FILE, len(items), mode)
        return 0
    except Exception as exc:
        logger.exception("수집 중 예외 발생 — 기존 %s 파일을 보존합니다: %s", OUTPUT_FILE, exc)
        return 1


def seconds_until_next_run(hour: int, minute: int) -> float:
    now = datetime.now(TZ)
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()


def run_daemon() -> None:
    logger.info(
        "데몬 시작 — 매일 %02d:%02d (%s) 실행 (RUN_ON_START=%s)",
        SCHEDULE_HOUR,
        SCHEDULE_MINUTE,
        TZ,
        RUN_ON_START,
    )
    if RUN_ON_START:
        run_once()

    while True:
        wait_sec = seconds_until_next_run(SCHEDULE_HOUR, SCHEDULE_MINUTE)
        next_dt = datetime.now(TZ) + timedelta(seconds=wait_sec)
        logger.info("다음 실행 예정: %s (약 %.1f분 대기)", next_dt.strftime("%Y-%m-%d %H:%M:%S"), wait_sec / 60)
        time.sleep(wait_sec)
        run_once()


def main() -> int:
    parser = argparse.ArgumentParser(description="한입 정보 자동 글감 수집기")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--once", action="store_true", help="즉시 1회만 수집 후 종료")
    group.add_argument("--daemon", action="store_true", help="매일 지정 시각에 반복 수집")
    args = parser.parse_args()

    if args.once:
        return run_once()
    run_daemon()
    return 0


if __name__ == "__main__":
    sys.exit(main())
