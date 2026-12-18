"""
DART 중대재해 발생사실 공시 모니터링 & 메일 발송

- OpenDART 공시검색 API로 최근 N일 전 기업 공시 목록을 조회
- 보고서명에 키워드(기본: 중대재해)가 포함된 공시만 필터
- 공시 원본(document.xml)을 받아 표(사고내용/피해규모/원인/대책 등)를 추출
- 신규 건이 있으면 HTML 메일 발송, 발송 이력은 state/sent.json 에 저장(중복 방지)

필요 환경변수
  DART_API_KEY   OpenDART 인증키
  SMTP_HOST      기본 smtp.gmail.com
  SMTP_PORT      기본 587
  SMTP_USER      발신 계정 (Gmail 주소)
  SMTP_PASS      Gmail 앱 비밀번호
  MAIL_TO        수신자 (쉼표 구분)
  MAIL_FROM      발신자 표기 (기본 SMTP_USER)
선택
  KEYWORDS       보고서명 필터 키워드, 쉼표 구분 (기본 "중대재해")
  LOOKBACK_DAYS  조회 기간(일), 기본 3 (주말/지연 대비)
  DRY_RUN        "1"이면 메일을 보내지 않고 결과만 출력
  STATE_FILE     기본 state/sent.json
"""

from __future__ import annotations

import html
import io
import json
import os
import re
import smtplib
import sys
import time
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

import requests
from bs4 import BeautifulSoup

KST = timezone(timedelta(hours=9))
LIST_URL = "https://opendart.fss.or.kr/api/list.json"
DOC_URL = "https://opendart.fss.or.kr/api/document.xml"
VIEWER_URL = "https://dart.fss.or.kr/dsaf001/main.do?rcpNo={rcept_no}"

# 제11-3-16조(중대재해 발생사실) 서식 항목. (표시명, 표 라벨 셀에 포함되는 문자열들)
# 실제 공시 표 구조: 1. 중대재해내용 > 발생 장소 / 발생 재해 내용 / 사망자 수 / 부상자 수,
# 2. 중대재해 발생일자, 3. 고용노동부 보고일자, 4. 조치사항 및 향후대책, 5. 기타 투자판단과 관련한 중요사항
SUMMARY_FIELDS = [
    ("종속회사명", ["종속회사명", "자회사명"]),
    ("정정사유", ["정정사유"]),
    ("발생 장소", ["발생 장소", "발생장소", "사고장소"]),
    ("발생 재해 내용", ["발생 재해 내용", "발생재해내용", "사고내용", "사고 내용", "재해 내용"]),
    ("사망자 수", ["사망자 수", "사망자수"]),
    ("부상자 수", ["부상자 수", "부상자수"]),
    ("발생일자", ["발생일자", "발생 일자", "발생일시", "발생 일시"]),
    ("고용노동부 보고일자", ["고용노동부 보고일자", "보고일자"]),
    ("조치사항 및 향후대책", ["조치사항 및 향후대책", "향후대책", "향후 대책", "조치사항"]),
    ("기타 중요사항", ["기타 투자판단", "기타 중요사항"]),
    # 중대재해 관련 형사처벌 사실확인 서식
    ("사건의 명칭", ["사건의 명칭", "사건의명칭"]),
    ("사건번호", ["사건번호"]),
    ("피고인과 회사와의 관계", ["피고인과 회사와의 관계", "피고인과 회사의 관계"]),
    ("판결내용", ["판결내용", "판결 내용"]),
    ("판결일자", ["판결일자", "판결 일자"]),
    ("확인일자", ["확인일자", "확인 일자"]),
]

CORP_CLS = {"Y": "유가", "K": "코스닥", "N": "코넥스", "E": "기타"}

# 정정 공시에서 '미해당·종결'로 볼 표현
CLOSED_WORDS = ("미해당", "미대상", "해당하지 않", "대상이 아니", "대상이 아닌", "종결")


@dataclass
class Disclosure:
    rcept_no: str
    rcept_dt: str
    corp_name: str
    corp_cls: str
    stock_code: str
    report_nm: str
    flr_nm: str
    summary: dict = field(default_factory=dict)
    tables: list = field(default_factory=list)  # list[list[list[str]]]
    error: str | None = None
    also_filed: list = field(default_factory=list)  # 같은 사고를 공시한 다른 회사(모회사 등)
    en: dict = field(default_factory=dict)  # 영문 번역 {"corp_name","report_nm","fields":{한글라벨: 영문값}}
    kind: str = "발생"  # 발생 | 형사 | 기타
    correction: bool = False  # 정정 공시 여부
    closed: bool = False  # 조사 결과 미해당·종결 여부
    rows: list = field(default_factory=list)  # 메일 카드에 보여줄 [(라벨, 값)]
    key_basis: str = ""  # 같은 사고 판별용 키 재료

    @property
    def url(self) -> str:
        return VIEWER_URL.format(rcept_no=self.rcept_no)

    @property
    def is_parent_filing(self) -> bool:
        """모회사가 자회사·종속회사 사고를 대신 공시한 건인지."""
        return any(k in self.report_nm for k in ("종속회사", "자회사"))

    @property
    def is_correction(self) -> bool:
        return "정정" in self.report_nm

    def content_key(self) -> str | None:
        """같은 사고(또는 같은 판결)를 식별하는 키. 재료가 부족하면 None(중복 판단 안 함).
        발생 공시의 키 형식은 기존과 같고, 형사·기타는 앞에 K·X를 붙여 구분한다."""
        if not self.key_basis:
            return None
        prefix = {"발생": "", "형사": "K", "기타": "X"}.get(self.kind, "") + ("C" if self.correction else "O")
        return f"{prefix}|{self.key_basis}"

    @property
    def badge_labels(self) -> list[str]:
        """카드·제목에 붙이는 유형 배지."""
        if self.kind == "형사":
            return ["형사처벌"] + (["정정"] if self.correction else [])
        if self.correction:
            return ["정정"] + (["종결"] if self.closed else [])
        if self.kind == "발생":
            return ["발생"]
        return ["종결"] if self.closed else ["기타"]

    @property
    def subject_label(self) -> str:
        labels = self.badge_labels
        return "정정종결" if labels == ["정정", "종결"] else " ".join(labels)


def dedupe_same_incident(items: list[Disclosure], sent_keys: set[str]) -> list[Disclosure]:
    """자회사와 모회사가 같은 사고를 각각 공시한 경우 하나만 남긴다.
    자회사 직접 공시를 우선하고, 나머지 공시 회사는 also_filed에 기록.
    같은 회사가 같은 사고로 정정을 여러 번 낸 경우는 병합하지 않고 각각 보낸다.
    이미 보낸 사고를 모회사가 뒤늦게 공시한 경우에만 제외한다."""
    groups: dict[str, list[Disclosure]] = {}
    kept: list[Disclosure] = []
    for d in items:
        key = d.content_key()
        if key is None:
            kept.append(d)
        elif key in sent_keys and d.is_parent_filing:
            print(f"    (중복 제외: 이미 발송한 사고의 모회사 공시) {d.corp_name} | {d.report_nm}")
        else:
            groups.setdefault(key, []).append(d)
    for ds in groups.values():
        ds.sort(key=lambda x: (x.is_parent_filing, x.rcept_no))
        primary = ds[0]
        kept.append(primary)
        for other in ds[1:]:
            if other.corp_name == primary.corp_name:
                kept.append(other)  # 같은 회사의 별도 공시는 그대로 유지
                continue
            primary.also_filed.append(other)
            print(f"    (중복 병합) {other.corp_name} | {other.report_nm} -> {primary.corp_name}")
    kept.sort(key=lambda x: (x.rcept_dt, x.rcept_no))
    return kept


def env(name: str, default: str | None = None, required: bool = False) -> str:
    v = os.environ.get(name, default)
    if required and not v:
        sys.exit(f"환경변수 {name} 가 설정되지 않았습니다.")
    return v or ""


# ---------------------------------------------------------------- DART API


def dart_get(url: str, params: dict, read_timeout: int = 60, attempts: int = 5) -> requests.Response:
    """DART는 해외 클라우드(GitHub 러너)에서 접속이 느리거나 끊기는 경우가 있어 재시도한다."""
    last: Exception | None = None
    for i in range(1, attempts + 1):
        try:
            r = requests.get(url, params=params, timeout=(20, read_timeout))
            if r.status_code >= 500:
                raise requests.HTTPError(f"HTTP {r.status_code}")
            return r
        except (requests.ConnectionError, requests.Timeout, requests.HTTPError) as e:
            last = e
            wait = min(60, 5 * 2 ** (i - 1))
            print(f"    DART 접속 재시도 {i}/{attempts} ({type(e).__name__}) - {wait}초 후")
            if i < attempts:
                time.sleep(wait)
    raise last  # type: ignore[misc]


def fetch_list(api_key: str, bgn_de: str, end_de: str) -> list[dict]:
    """기간 내 전체 공시 목록(전 기업, 전 유형)을 페이지 순회하며 수집."""
    items: list[dict] = []
    page = 1
    while True:
        params = {
            "crtfc_key": api_key,
            "bgn_de": bgn_de,
            "end_de": end_de,
            "page_no": page,
            "page_count": 100,
        }
        r = dart_get(LIST_URL, params)
        r.raise_for_status()
        data = r.json()
        status = data.get("status")
        if status == "013":  # 조회된 데이터가 없습니다
            break
        if status != "000":
            raise RuntimeError(f"DART list API 오류 {status}: {data.get('message')}")
        items.extend(data.get("list", []))
        total_page = int(data.get("total_page", 1))
        if page >= total_page:
            break
        page += 1
    return items


def fetch_document_text(api_key: str, rcept_no: str) -> str:
    """공시 원본 zip을 받아 XML/HTML 본문 문자열로 반환."""
    r = dart_get(DOC_URL, {"crtfc_key": api_key, "rcept_no": rcept_no})
    r.raise_for_status()
    ctype = r.headers.get("Content-Type", "")
    if "json" in ctype or r.content[:1] == b"{":
        data = r.json()
        raise RuntimeError(f"DART document API 오류 {data.get('status')}: {data.get('message')}")
    zf = zipfile.ZipFile(io.BytesIO(r.content))
    names = [n for n in zf.namelist() if n.lower().endswith((".xml", ".html", ".htm"))]
    if not names:
        raise RuntimeError("원본 zip 안에 문서 파일이 없습니다.")
    # 파일이 여러 개면 가장 큰 본문 사용
    name = max(names, key=lambda n: zf.getinfo(n).file_size)
    raw = zf.read(name)
    for enc in ("utf-8", "euc-kr", "cp949"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


# ---------------------------------------------------------------- 파싱


def _cell_text(tag) -> str:
    text = tag.get_text(" ", strip=True)
    return re.sub(r"\s+", " ", text).strip()


def parse_tables(doc: str) -> list[list[list[str]]]:
    """DART XML(TABLE/TR/TD/TE/TH) 또는 HTML 표를 2차원 문자열 리스트로 변환."""
    soup = BeautifulSoup(doc, "html.parser")
    tables = []
    for t in soup.find_all(re.compile(r"^table$", re.I)):
        rows = []
        for tr in t.find_all(re.compile(r"^tr$", re.I)):
            cells = [
                _cell_text(td)
                for td in tr.find_all(re.compile(r"^(td|te|th|tu)$", re.I))
            ]
            cells = [c for c in cells if c != ""]
            if cells:
                rows.append(cells)
        if rows:
            tables.append(rows)
    return tables


def summarize(tables: list[list[list[str]]]) -> dict:
    """표의 라벨 셀을 기준으로 주요 항목을 추출."""
    summary: dict[str, str] = {}
    for rows in tables:
        for row in rows:
            if len(row) < 2:
                continue
            # 라벨 셀 바로 오른쪽 셀을 값으로 사용
            # 예) ["1. 중대재해내용", "발생 장소", "온산제련소 2공장"] -> 발생 장소 = 온산제련소 2공장
            #     ["종속회사명", "한화솔루션㈜", "영문", "HANWHA ..."] -> 종속회사명 = 한화솔루션㈜
            for i, cell in enumerate(row[:-1]):
                for key, aliases in SUMMARY_FIELDS:
                    if key in summary:
                        continue
                    if any(a in cell for a in aliases):
                        value = row[i + 1]
                        if value and value != cell:
                            summary[key] = value
                        break
    return summary


# ---------------------------------------------------------------- 유형 분류와 카드 구성


def _is_blank(v: str | None) -> bool:
    return not v or v.strip() in ("-", "－", "–", "—")


def _clip(text: str, n: int) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


_ADDR_RE = re.compile(
    r"^(?:[가-힣]+(?:특별자치도|특별자치시|특별시|광역시|도|시)\s+)?(?:[가-힣]+(?:시|군|구)\s+)*"
    r"[가-힣0-9]+(?:대로|로|길)(?:\d+번길)?\s*\d+(?:-\d+)?(?:,|\s)*"
)


def _strip_address(text: str) -> str:
    """문장 맨 앞의 도로명 주소를 제거한다(사업장명만 남김)."""
    text = re.sub(r"\s+", " ", text or "").strip()
    return _ADDR_RE.sub("", text, count=1).strip() or text


def _brief(text: str, n: int) -> str:
    """n자 이내로 요약하되 문장 중간에서 끊지 않는다. 문장 단위로 담고, 첫 문장이 길면 절 단위로 자른다."""
    text = re.sub(r"\s+", " ", text or "").strip()
    if len(text) <= n:
        return text
    sents = re.findall(r".+?(?:[.!?]|다\.?)(?=\s|$)", text) or [text]
    out = ""
    for s in sents:
        if len(out) + len(s) + (1 if out else 0) > n:
            break
        out = f"{out} {s}".strip()
    if out:
        return out
    # 첫 문장이 한도보다 길면 쉼표·연결어미 위치에서 끊고 마침표로 마무리
    head = text[:n]
    cut = max(head.rfind(", "), head.rfind("하며 "), head.rfind("하여 "), head.rfind("하고 "), head.rfind("한 상태에서 "))
    if cut < n // 3:
        cut = head.rfind(" ")
    return head[:cut].rstrip(" ,") + " 등으로 사고가 발생함."


def classify(report_nm: str) -> tuple[str, bool]:
    """보고서명으로 유형(발생·형사·기타)과 정정 여부를 판별."""
    name = re.sub(r"^\[[^\]]*\]", "", report_nm.strip()).strip()
    if "형사처벌" in name:
        kind = "형사"
    elif name.replace(" ", "").startswith("중대재해발생"):
        kind = "발생"
    else:
        kind = "기타"
    return kind, "정정" in report_nm


def _clean_item_label(label: str) -> str:
    """'1. 중대재해내용 - 발생 장소' -> '발생 장소', '4. 조치사항 및 향후대책' -> '조치사항 및 향후대책'."""
    s = re.sub(r"^\s*\d+\s*[.)]\s*", "", label)
    return re.split(r"\s*[-－–]\s*", s)[-1].strip()


def parse_correction(tables: list) -> dict:
    """정정 공시의 '정정항목 / 정정전 / 정정후' 표를 분석해 사유·원 공시일·변경 항목을 돌려준다."""
    info: dict = {"reason": "", "orig_date": "", "changes": [], "idx": None}
    for ti, rows in enumerate(tables):
        hdr = next(
            (ri for ri, row in enumerate(rows) if [c.replace(" ", "") for c in row[:3]] == ["정정항목", "정정전", "정정후"]),
            None,
        )
        if hdr is None:
            continue
        info["idx"] = ti
        for row in rows[:hdr]:
            label = row[0].replace(" ", "")
            if len(row) >= 2 and "정정사유" in label:
                info["reason"] = row[1]
            elif len(row) >= 2 and "공시서류제출일" in label:
                info["orig_date"] = row[1]
        for row in rows[hdr + 1:]:
            if len(row) == 3:
                item, before, after = row
            elif len(row) == 2:  # 정정 전 칸이 비어 있어 셀이 합쳐진 경우
                item, before, after = row[0], "", row[1]
            else:
                continue
            info["changes"].append((_clean_item_label(item), before, after))
        break
    return info


def parse_verdict(text: str) -> dict:
    """판결내용 칸을 주문·선고형·판결 요지로 나눈다. ①②③ 번호 기준이며 나누지 못하면 전체를 요지로 둔다."""
    text = (text or "").strip()
    if _is_blank(text):
        return {}
    circled = "①②③④⑤⑥⑦⑧⑨⑩"
    out: dict[str, str] = {}
    extra: list[str] = []
    for seg in (x.strip() for x in re.split(f"(?=[{circled}])", text) if x.strip()):
        body = re.sub(f"^[{circled}]\\s*", "", seg)
        if re.match(r"판결\s*요지", body):
            out["판결 요지"] = re.sub(r"^판결\s*요지\s*", "", body).strip()
        elif "선고형" in body[:30]:
            body = re.sub(r"^.*?선고형\s*", "", body, count=1)
            out["선고형"] = re.sub(r"\s*[·•ㆍ․・]\s*", " / ", body).strip(" /")
        elif "주문" in body[:20]:
            out["주문"] = re.sub(r"^.*?주문\s*", "", body, count=1).strip(" “”\"")
        else:
            extra.append(body)
    if extra:
        out["판결 요지"] = " ".join(x for x in (out.get("판결 요지", ""), *extra) if x).strip()
    # ①②③ 번호가 없는 경우: '○ 처벌 내용 … ○ 판결 요지 …' 형태면 선고형·요지로 나눈다
    m = re.search(r"○\s*처벌\s*내용\s*(.*?)\s*○\s*판결\s*요지\s*[-:]?\s*(.*)", text, re.S)
    if m and "선고형" not in out:
        out = {k: v for k, v in out.items() if k == "주문"}
        out["선고형"] = m.group(1).strip()
        out["판결 요지"] = m.group(2).strip()
    if not out:
        out["판결 요지"] = text
    if out.get("선고형"):  # 이름 마스킹(○○)·회사명 바로 뒤에 붙은 형량 앞에 공백 삽입
        out["선고형"] = re.sub(r"([○O]{2}|주식회사)(?=[가-힣])", r"\1 ", out["선고형"])
    limits = {"주문": 220, "선고형": 320, "판결 요지": 320}
    return {k: _clip(v, limits[k]) for k, v in out.items() if v}


def _prior_text(o: dict) -> str:
    """정정 전 사고 내용을 한 줄로 요약."""
    parts = [x for x in (o.get("발생일자"), o.get("발생 장소")) if x]
    if o.get("발생 재해 내용"):
        parts.append(_brief(o["발생 재해 내용"], 130))
    if o.get("사망자 수"):
        n = o["사망자 수"]
        parts.append(f"사망 {n}명" if n.isdigit() else f"사망 {n}")
    return " · ".join(parts)


def build_view(d: Disclosure) -> None:
    """공시 유형을 판별하고 유형별로 메일 카드에 보여줄 행(d.rows)을 구성한다.
    발생: 서식 항목 그대로(값이 '-'인 행 숨김) / 정정: 한 줄 요약·원 사고·변경 항목 /
    형사처벌: 사건·주문·요지·판결일 / 기타(자율공시): 핵심 내용."""
    kind, correction = classify(d.report_nm)
    corr = parse_correction(d.tables) if correction else None
    body = d.tables
    if corr and corr["idx"] is not None:
        body = [t for i, t in enumerate(d.tables) if i != corr["idx"]]  # 비교표는 따로 쓰므로 본문에서 제외
    s = summarize(body)
    d.summary, d.kind, d.correction = s, kind, correction

    def val(key: str) -> str:
        v = s.get(key, "")
        return "" if _is_blank(v) else v

    changes = corr["changes"] if corr and corr["idx"] is not None else []
    # 정정 항목명은 '중대재해 발생일자'처럼 표기가 달라 본문 항목명으로 맞춘다
    before = {("발생일자" if "발생일자" in item else item): b for item, b, _ in changes if not _is_blank(b)}
    orig = {k: before.get(k) or val(k) for k in ("발생일자", "발생 장소", "발생 재해 내용", "사망자 수", "부상자 수")}

    # 같은 사고 판별 키 재료: 발생·기타는 '발생일+사고 내용', 형사는 '사건번호+판결일'
    if kind == "형사":
        case_no = re.sub(r"\W", "", val("사건번호"))
        judged = re.sub(r"\D", "", val("판결일자"))
        d.key_basis = f"{case_no}|{judged}" if case_no and len(judged) >= 8 else ""
    else:
        norm = re.sub(r"[\s\W_]+", "", orig["발생 재해 내용"])[:80]
        date = re.sub(r"\D", "", orig["발생일자"])
        # 내용이 짧거나 날짜가 없으면 서로 다른 사고가 같은 키로 묶일 수 있어 병합하지 않는다
        d.key_basis = f"{date}|{norm}" if len(norm) >= 10 and len(date) >= 8 else ""

    rows: list[tuple[str, str]] = []
    corp = val("종속회사명")

    # 1) 정정 공시 머리말: 한 줄 요약, 정정 사유, 원 공시일
    skip_items: set[str] = set()
    if correction:
        reason = corr["reason"] if corr else ""
        pool = " ".join([reason] + [a for _, _, a in changes])
        d.closed = any(w in pool for w in CLOSED_WORDS)
        after_action = next((a for it, _, a in changes if "조치사항" in it and not _is_blank(a)), "")
        if d.closed:
            line = after_action or reason
            if after_action:
                skip_items.add(next(it for it, _, a in changes if "조치사항" in it and not _is_blank(a)))
        else:
            names = ", ".join(dict.fromkeys(it for it, _, _ in changes))
            line = f"정정 항목: {names}" if names else (reason or "정정 공시입니다. 변경 내용은 원문을 확인하세요.")
        if corp:
            rows.append(("종속회사명", corp))
        rows.append(("한 줄 요약", _clip(re.sub(r"^[-·•]\s*", "", line), 200)))
        if reason:
            rows.append(("정정 사유", _clip(reason, 160)))
        if corr and not _is_blank(corr["orig_date"]):
            rows.append(("정정 대상 공시일", corr["orig_date"]))
    elif kind == "기타":
        d.closed = any(w in d.report_nm for w in ("제외", "종결"))

    # 2) 유형별 본문
    if kind == "형사":
        if corp and not correction:
            rows.append(("종속회사명", corp))
        case = " · ".join(x for x in (val("사건의 명칭"), val("사건번호")) if x)
        if case:
            rows.append(("사건", _clip(case, 160)))
        if val("피고인과 회사와의 관계"):
            rows.append(("피고인과 회사와의 관계", _clip(val("피고인과 회사와의 관계"), 200)))
        verdict = parse_verdict(val("판결내용"))
        rows += [(k, verdict[k]) for k in ("주문", "선고형", "판결 요지") if k in verdict]
        rows += [(k, val(k)) for k in ("판결일자", "확인일자") if val(k)]
        if val("발생일자"):
            rows.append(("사고일", val("발생일자")))
        place = _strip_address(val("발생 장소"))
        content = _strip_address(val("발생 재해 내용"))
        squeeze = lambda t: re.sub(r"\s", "", t)
        # 장소 문구가 본문에 이미 들어 있으면 중복이라 생략
        if place and squeeze(place.split("(")[0]) in squeeze(content):
            place = ""
        overview = " · ".join(x for x in (place, _brief(content, 230)) if x)
        if overview:
            rows.append(("사고 개요", overview))
    elif kind == "발생" and not correction:
        order = ["종속회사명", "발생 장소", "발생 재해 내용", "사망자 수", "부상자 수", "발생일자",
                 "고용노동부 보고일자", "조치사항 및 향후대책", "기타 중요사항"]
        # 부상자 수가 0이면 생략(사망자 수는 0이라도 유지)
        rows += [(k, s[k]) for k in order if val(k) and not (k == "부상자 수" and val(k).strip() in ("0", "0명"))]
    elif kind == "발생":
        prior = _prior_text(orig)
        if prior:
            rows.append(("원 사고 개요", prior))
    elif not correction:  # 기타 공시: 알려진 항목이 있으면 그것을, 없으면 긴 문장 두 개를 핵심 내용으로 보여준다
        if val("발생 재해 내용"):
            rows += [(k, s[k]) for k in ("발생일자", "발생 장소", "발생 재해 내용", "조치사항 및 향후대책") if val(k)]
        else:
            cells = list(dict.fromkeys(c for t in body for r in t for c in r if len(c) >= 25))
            rows += [(lab, _clip(c, 220)) for lab, c in zip(("핵심 내용", "추가 내용"), cells[:2])]

    # 3) 정정 변경 항목: 정정 후가 '-'로 비워진 사고 정보는 '원 사고 개요'에 담겼으므로 생략
    covered = {"발생 장소", "발생 재해 내용", "발생일자"} if kind == "발생" else set()
    for item, b, a in changes:
        if item in skip_items or (item in covered and _is_blank(a)) or b.strip() == a.strip():
            continue
        if d.closed and not re.search(r"사망|부상", item):
            continue  # 종결 건은 인명 피해 변경만 남긴다
        rows.append((
            f"변경 | {item}",
            f"정정 전: {_clip(b, 150) if not _is_blank(b) else '(없음)'} / "
            f"정정 후: {_clip(a, 150) if not _is_blank(a) else '(삭제)'}",
        ))

    d.rows = rows


def enrich(api_key: str, d: Disclosure) -> None:
    try:
        doc = fetch_document_text(api_key, d.rcept_no)
        d.tables = parse_tables(doc)
        build_view(d)
        if not d.tables:
            d.error = "표를 찾지 못했습니다. 원문 링크를 확인하세요."
    except Exception as e:  # noqa: BLE001
        d.error = f"원문 추출 실패: {e}"


# ---------------------------------------------------------------- 영문 번역

EN_LABELS = {
    "종속회사명": "Subsidiary",
    "정정사유": "Reason for correction",
    "발생 장소": "Location",
    "발생 재해 내용": "Description of accident",
    "사망자 수": "Fatalities",
    "부상자 수": "Injuries",
    "발생일자": "Date of occurrence",
    "고용노동부 보고일자": "Reported to Ministry of Employment and Labor",
    "조치사항 및 향후대책": "Actions taken and future measures",
    "기타 중요사항": "Other important matters",
    "한 줄 요약": "Summary",
    "정정 사유": "Reason for correction",
    "정정 대상 공시일": "Date of original filing",
    "원 사고 개요": "Original accident",
    "사건": "Case",
    "피고인과 회사와의 관계": "Defendants' relationship to the company",
    "주문": "Judgment",
    "선고형": "Sentences",
    "판결 요지": "Summary of judgment",
    "판결일자": "Judgment date",
    "확인일자": "Date of confirmation",
    "사고일": "Accident date",
    "사고 개요": "Accident summary",
    "핵심 내용": "Key points",
    "추가 내용": "Additional details",
}
EN_BADGES = {"발생": "Accident", "정정": "Correction", "종결": "Closed", "형사처벌": "Criminal penalty", "기타": "Other"}
# 번역 한도를 아끼기 위해 번역하지 않는 행
NO_TRANSLATE = {"피고인과 회사와의 관계"}


def en_label(label: str) -> str:
    """행 라벨의 영문. '변경 | 사망자 수' 형태는 'Changed | Fatalities'로 옮긴다."""
    if label.startswith("변경 | "):
        item = label.split(" | ", 1)[1]
        return "Changed | " + EN_LABELS.get(item, item)
    return EN_LABELS.get(label, label)

# 번역 방식(위에서부터 사용 가능한 것을 순서대로 시도, 모두 실패하면 한글만 발송)
#  1) Anthropic API    : ANTHROPIC_API_KEY 가 있을 때만 (유료, 선택)
#  2) GitHub Models    : Actions의 GITHUB_TOKEN 으로 무료 사용 (워크플로우 permissions: models: read)
#  3) Google 무료 엔드포인트 : 키 불필요, 비공식이라 최후 수단
GH_MODELS_URL = "https://models.github.ai/inference/chat/completions"
GH_MODEL = "openai/gpt-4o-mini"
ANTHROPIC_MODEL = "claude-haiku-4-5-20251001"


def _llm_prompt(payload: dict) -> str:
    return (
        "Translate the values of this Korean corporate disclosure about a serious industrial accident "
        "into clear, neutral English. Keep keys unchanged, keep numbers and dates as-is, "
        "romanize or use the official English name for company names, and do not add or omit facts. "
        "Return only the JSON object.\n\n" + json.dumps(payload, ensure_ascii=False)
    )


def _parse_json_object(text: str) -> dict:
    text = (text or "").strip()
    if not text:
        raise ValueError("번역 응답이 비어 있음")
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)  # 코드블록 표기 제거
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ValueError(f"번역 응답에서 JSON을 찾지 못함: {text[:120]!r}")
    return json.loads(m.group(0))


def _request_with_retry(method: str, url: str, attempts: int = 3, **kwargs) -> requests.Response:
    """429(호출 제한)·5xx·빈 응답이면 대기 후 재시도. 성공 응답을 반환, 끝내 실패하면 예외."""
    last = ""
    for i in range(1, attempts + 1):
        try:
            r = requests.request(method, url, **kwargs)
            if r.status_code == 429 or r.status_code >= 500:
                retry_after = r.headers.get("Retry-After", "")
                wait = int(retry_after) if retry_after.isdigit() else 5 * 3 ** (i - 1)
                last = f"HTTP {r.status_code} {r.text[:100]!r}"
                print(f"      번역 호출 재시도 {i}/{attempts} ({last}) - {min(wait, 60)}초 후")
                if i < attempts:
                    time.sleep(min(wait, 60))
                continue
            if r.status_code >= 400:
                raise RuntimeError(f"HTTP {r.status_code} {r.text[:200]!r}")
            if not r.text.strip():
                raise ValueError(f"빈 응답(HTTP {r.status_code}, {r.headers.get('Content-Type', '')})")
            return r
        except (requests.ConnectionError, requests.Timeout) as e:
            last = type(e).__name__
            if i < attempts:
                time.sleep(5)
    raise RuntimeError(f"재시도 후에도 실패: {last}")


def _translate_anthropic(payload: dict) -> dict:
    r = requests.post(
        "https://api.anthropic.com/v1/messages",
        headers={
            "x-api-key": env("ANTHROPIC_API_KEY"),
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        },
        json={
            "model": env("TRANSLATE_MODEL", ANTHROPIC_MODEL),
            "max_tokens": 2000,
            "messages": [{"role": "user", "content": _llm_prompt(payload)}],
        },
        timeout=60,
    )
    r.raise_for_status()
    return _parse_json_object("".join(b.get("text", "") for b in r.json().get("content", [])))


def _translate_github_models(payload: dict) -> dict:
    r = _request_with_retry(
        "POST",
        GH_MODELS_URL,
        headers={
            "Authorization": f"Bearer {env('GITHUB_TOKEN')}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
        },
        json={
            "model": env("GH_MODEL", GH_MODEL),
            "messages": [{"role": "user", "content": _llm_prompt(payload)}],
            "temperature": 0,
            "response_format": {"type": "json_object"},
        },
        timeout=90,
    )
    try:
        content = r.json()["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError) as e:
        raise ValueError(f"응답 형식 이상(HTTP {r.status_code}): {r.text[:150]!r}") from e
    return _parse_json_object(content)


GTX_URL = "https://translate.googleapis.com/translate_a/single"
GTX_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124 Safari/537.36"}


def _gtx(text: str) -> str:
    """Google 무료 번역 엔드포인트(키 불필요). 긴 글은 1,500자 단위로 나눠 호출, 429면 대기 후 재시도."""
    # 줄바꿈은 항목 경계이므로 그대로 보존하고, 한 줄이 너무 길 때만 문장 단위로 쪼갠다.
    pieces: list[str] = []
    for line in text.split("\n"):
        if len(line) <= 1500:
            pieces.append(line)
        else:
            pieces.extend(p for p in re.split(r"(?<=[.!?])\s+", line) if p)
    chunks, cur = [], ""
    for p in pieces:
        if cur and len(cur) + len(p) + 1 > 1500:
            chunks.append(cur)
            cur = p
        else:
            cur = f"{cur}\n{p}" if cur else p
    if cur:
        chunks.append(cur)
    out = []
    for c in chunks:
        r = _request_with_retry(
            "GET",
            GTX_URL,
            params={"client": "gtx", "sl": "ko", "tl": "en", "dt": "t", "q": c},
            headers=GTX_HEADERS,
            timeout=30,
            attempts=4,
        )
        out.append("".join(seg[0] for seg in r.json()[0] if seg and seg[0]).strip("\n"))
        time.sleep(1)
    return "\n".join(out).strip()


def _translate_google(payload: dict) -> dict:
    """호출 수를 줄이려고 한글이 있는 값을 한 번에 묶어 번역하고, 줄 수가 어긋나면 개별 호출로 대체."""
    keys = ["corp_name", "report_nm"] + [f"f:{k}" for k in payload["fields"]]
    values = [payload["corp_name"], payload["report_nm"]] + list(payload["fields"].values())
    idx = [i for i, v in enumerate(values) if re.search(r"[가-힣]", v or "")]
    translated = list(values)
    if idx:
        joined = "\n".join(re.sub(r"\s*\n\s*", " ", values[i]) for i in idx)
        lines = _gtx(joined).split("\n")
        if len(lines) == len(idx):
            for i, line in zip(idx, lines):
                translated[i] = line.strip()
        else:
            print(f"      묶음 번역 줄 수 불일치({len(lines)}≠{len(idx)}) → 항목별 번역으로 전환")
            for i in idx:
                translated[i] = _gtx(values[i])
    result = dict(zip(keys, translated))
    return {
        "corp_name": result["corp_name"],
        "report_nm": result["report_nm"],
        "fields": {k: result[f"f:{k}"] for k in payload["fields"]},
    }


def report_name_en(report_nm: str) -> str | None:
    """공시 보고서명은 번역기 대신 고정 규칙으로 영문화해 표현을 통일한다. 규칙에 안 맞으면 None."""
    name = report_nm.strip()
    prefix = "Correction: " if name.startswith("[기재정정]") else ""
    name = re.sub(r"^\[[^\]]*\]", "", name).strip()
    m = re.fullmatch(r"중대재해발생(?:\((.+?)\))?", name)
    if m:
        tail = {None: "", "종속회사의주요경영사항": " (Subsidiary)", "종속회사의 주요경영사항": " (Subsidiary)",
                "자회사의 주요경영사항": " (Subsidiary)", "자회사의주요경영사항": " (Subsidiary)"}.get(m.group(1), "?")
        if tail != "?":
            return f"{prefix}Serious Accident Occurred{tail}"
    if re.fullmatch(r"중대재해관련형사처벌사실확인(?:\(.+\))?", name):
        return f"{prefix}Confirmation of Criminal Penalty Related to Serious Accident"
    return None


def _normalize_terms(text: str) -> str:
    """번역기마다 달라지는 핵심 용어를 통일."""
    def accident(m: re.Match) -> str:
        word = "Serious" if m.group(1) == "S" else "serious"
        return f"{word} accident{'s' if m.group(2) else ''}"

    text = re.sub(
        r"\b([Ss])erious (?:disaster|industrial accident|accident|calamity|calamities)(s?)\b", accident, text
    )
    text = re.sub(r"\[Correction (?:of entry|to account|of the entry|of report)\]\s*", "Correction: ", text)
    text = re.sub(r"\[?(?:Corrected|Revised|Amended)\]?\s+", "Correction: ", text)
    return text


def _split_for_mymemory(text: str, limit: int = 450) -> list[str]:
    """MyMemory는 요청당 500바이트 제한이라 문장 단위로 450자 이하로 쪼갠다."""
    out: list[str] = []
    for sent in re.split(r"(?<=[.!?])\s+|\n", text):
        sent = sent.strip()
        while len(sent) > limit:
            cut = sent.rfind(" ", 0, limit)
            cut = cut if cut > 0 else limit
            out.append(sent[:cut])
            sent = sent[cut:].strip()
        if sent:
            out.append(sent)
    return out


def _mymemory(text: str) -> str:
    parts = []
    for chunk in _split_for_mymemory(text):
        r = _request_with_retry(
            "GET",
            "https://api.mymemory.translated.net/get",
            params={"q": chunk, "langpair": "ko|en"},
            timeout=30,
        )
        data = r.json()
        out = (data.get("responseData") or {}).get("translatedText") or ""
        if "MYMEMORY WARNING" in out.upper() or data.get("quotaFinished"):
            raise RuntimeError("MyMemory 일일 무료 한도 소진")
        parts.append(out)
        time.sleep(0.5)
    return " ".join(parts).strip()


def _translate_mymemory(payload: dict) -> dict:
    def tr(v: str) -> str:
        return _mymemory(v) if re.search(r"[가-힣]", v or "") else v

    return {
        "corp_name": tr(payload["corp_name"]),
        "report_nm": tr(payload["report_nm"]),
        "fields": {k: tr(v) for k, v in payload["fields"].items()},
    }


def translate_disclosure(d: Disclosure) -> None:
    """공시 요약을 영문으로 번역해 d.en에 저장. 모두 실패하면 건너뛴다(한글 메일만 발송)."""
    if not d.rows:
        return
    fixed_report = report_name_en(d.report_nm)  # 보고서명은 고정 규칙 우선(번역기 호출 절약 + 표현 통일)
    payload = {
        "corp_name": d.corp_name,
        "report_nm": "" if fixed_report else d.report_nm,
        "fields": {k: v for k, v in d.rows if k not in NO_TRANSLATE},
    }
    providers = []
    if env("ANTHROPIC_API_KEY"):
        providers.append(("Anthropic", _translate_anthropic))
    # GitHub Models는 'OK'만 반환하는 문제가 확인되어 기본 비활성. 필요하면 환경변수 GH_MODELS=1 로 켠다.
    if env("GITHUB_TOKEN") and env("GH_MODELS") == "1":
        providers.append(("GitHub Models", _translate_github_models))
    providers.append(("Google 무료", _translate_google))
    providers.append(("MyMemory 무료", _translate_mymemory))
    for name, fn in providers:
        try:
            data = fn(payload)
            if isinstance(data.get("fields"), dict) and data["fields"]:
                data["report_nm"] = fixed_report or _normalize_terms(data.get("report_nm", "")) or d.report_nm
                data["fields"] = {k: _normalize_terms(str(v)) for k, v in data["fields"].items()}
                d.en = data
                print(f"    영문 번역 완료({name}): {d.corp_name}")
                return
        except Exception as e:  # noqa: BLE001
            print(f"    ! 영문 번역 실패({name}, {d.corp_name}): {e}")


# ---------------------------------------------------------------- 메일


def esc(s: str) -> str:
    return html.escape(s or "")


BADGE_COLORS = {  # 배지: (글자색, 배경색). 메일 클라이언트가 <style>을 지워도 보이도록 인라인으로 적용한다
    "발생": ("#b42318", "#fde8e6"),
    "정정": ("#b45309", "#fdf0dc"),
    "종결": ("#0a7f5f", "#e4f7f0"),
    "형사처벌": ("#4b3fb4", "#eceafd"),
    "기타": ("#555555", "#eeeeee"),
}


def badges_html(labels: list[str], english: bool = False) -> str:
    out = []
    for lab in labels:
        fg, bg = BADGE_COLORS.get(lab, BADGE_COLORS["기타"])
        text = EN_BADGES.get(lab, lab) if english else lab
        out.append(
            f"<span style='display:inline-block;background-color:{bg};color:{fg};border-radius:3px;"
            f"padding:1px 7px;font-size:12px;font-weight:bold;margin-right:6px'>{esc(text)}</span>"
        )
    return "".join(out)


def render_html(items: list[Disclosure], run_time: datetime) -> str:
    css = """
    body{font-family:'Malgun Gothic',Apple SD Gothic Neo,sans-serif;font-size:14px;color:#222}
    h2{margin:0 0 6px}
    .meta{color:#666;margin-bottom:18px}
    .card{border:1px solid #ddd;border-radius:6px;padding:14px 16px;margin-bottom:20px}
    .card h3{margin:0 0 8px;font-size:16px}
    .tag{display:inline-block;background:#eef;color:#335;border-radius:3px;padding:1px 6px;font-size:12px;margin-right:6px}
    table{border-collapse:collapse;width:100%;margin-top:8px}
    td,th{border:1px solid #ddd;padding:6px 8px;vertical-align:top;font-size:13px}
    th{background:#f5f5f5;text-align:left;width:22%}
    .err{color:#a00}
    .sub{color:#666;font-size:12px;margin-top:14px}
    .also{color:#666;font-size:12px;margin-top:4px}
    table.raw td{color:#555;font-size:12px}
    """
    parts = [f"<html><head><meta charset='utf-8'><style>{css}</style></head><body>"]
    parts.append("<h2>DART 중대재해 발생사실 공시 알림</h2>")
    parts.append(
        f"<div class='meta'>확인 시각: {run_time:%Y-%m-%d %H:%M} KST · 신규 {len(items)}건</div>"
    )
    for d in items:
        parts.append("<div class='card'>")
        parts.append(
            f"<h3>{badges_html(d.badge_labels)}{esc(d.corp_name)} "
            f"<span class='tag'>{esc(CORP_CLS.get(d.corp_cls, d.corp_cls))}</span>"
            f"<span class='tag'>{esc(d.rcept_dt)}</span></h3>"
        )
        parts.append(
            f"<div>{esc(d.report_nm)} · 제출인 {esc(d.flr_nm)} · "
            f"<a href='{d.url}'>DART 원문 보기</a></div>"
        )
        if d.also_filed:
            links = " · ".join(
                f"<a href='{o.url}'>{esc(o.corp_name)}</a> ({esc(o.report_nm)})" for o in d.also_filed
            )
            parts.append(f"<div class='also'>같은 사고 공시: {links}</div>")
        if d.error:
            parts.append(f"<div class='err'>{esc(d.error)}</div>")
        if d.rows:
            parts.append("<table>")
            for key, value in d.rows:
                label = key.replace("변경 | ", "변경 · ")
                parts.append(f"<tr><th>{esc(label)}</th><td>{esc(value)}</td></tr>")
            parts.append("</table>")
        # 요약 표를 뽑지 못한 경우에만 원문 표를 대신 보여준다
        if d.tables and not d.rows:
            parts.append("<div class='sub'>요약 추출 실패 · 공시 원문 표</div>")
            for rows in d.tables:
                parts.append("<table class='raw'>")
                for row in rows:
                    parts.append("<tr>" + "".join(f"<td>{esc(c)}</td>" for c in row) + "</tr>")
                parts.append("</table>")
        parts.append("</div>")
    parts.append("<div class='meta'>본 메일은 OpenDART API 기반 자동 발송입니다.</div>")

    # 영문 번역본 (번역에 성공한 건만)
    en_items = [d for d in items if d.en]
    if en_items:
        parts.append("<hr style='border:0;border-top:2px solid #999;margin:28px 0 18px'>")
        parts.append("<h2>Serious Accident Disclosure Alert (English)</h2>")
        parts.append("<div class='meta'>Machine-translated from the Korean disclosure. "
                     "Please refer to the original DART filing for accuracy.</div>")
        for d in en_items:
            parts.append("<div class='card'>")
            parts.append(
                f"<h3>{badges_html(d.badge_labels, english=True)}{esc(d.en.get('corp_name') or d.corp_name)} "
                f"<span class='tag'>{esc(d.rcept_dt)}</span></h3>"
            )
            parts.append(
                f"<div>{esc(d.en.get('report_nm') or d.report_nm)} · "
                f"<a href='{d.url}'>View original on DART</a></div>"
            )
            parts.append("<table>")
            for key, _ in d.rows:
                if key in d.en["fields"]:
                    parts.append(
                        f"<tr><th>{esc(en_label(key))}</th><td>{esc(str(d.en['fields'][key]))}</td></tr>"
                    )
            parts.append("</table></div>")
    en_failed = [d for d in items if d.rows and not d.en and env("TRANSLATE", "1") != "0"]
    if en_failed:
        names = ", ".join(d.corp_name for d in en_failed)
        parts.append(
            f"<div class='meta'>※ English translation unavailable for: {esc(names)}. "
            "Please refer to the original DART filing (영문 번역을 생성하지 못했습니다).</div>"
        )
    parts.append("</body></html>")
    return "".join(parts)


def render_text(items: list[Disclosure]) -> str:
    lines = ["DART 중대재해 발생사실 공시 알림", ""]
    for d in items:
        lines.append(f"[{d.rcept_dt}] [{d.subject_label}] {d.corp_name} - {d.report_nm}")
        if d.also_filed:
            lines.append("  같은 사고 공시: " + ", ".join(o.corp_name for o in d.also_filed))
        for key, value in d.rows:
            lines.append(f"  {key.replace('변경 | ', '변경 · ')}: {value}")
        lines.append(f"  {d.url}")
        lines.append("")
    en_items = [d for d in items if d.en]
    if en_items:
        lines += ["-" * 40, "Serious Accident Disclosure Alert (English, machine-translated)", ""]
        for d in en_items:
            lines.append(f"[{d.rcept_dt}] {d.en.get('corp_name') or d.corp_name} - {d.en.get('report_nm') or d.report_nm}")
            for key, _ in d.rows:
                if key in d.en["fields"]:
                    lines.append(f"  {en_label(key)}: {d.en['fields'][key]}")
            lines.append(f"  {d.url}")
            lines.append("")
    return "\n".join(lines)


def send_mail(subject: str, html_body: str, text_body: str) -> None:
    host = env("SMTP_HOST", "smtp.gmail.com")
    port = int(env("SMTP_PORT", "587"))
    user = env("SMTP_USER", required=True)
    password = env("SMTP_PASS", required=True)
    sender = env("MAIL_FROM", user)
    recipients = [x.strip() for x in env("MAIL_TO", required=True).split(",") if x.strip()]

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = ", ".join(recipients)
    msg.attach(MIMEText(text_body, "plain", "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    with smtplib.SMTP(host, port, timeout=60) as s:
        s.ehlo()
        s.starttls()
        s.login(user, password)
        s.sendmail(sender, recipients, msg.as_string())


def write_outbox(subject: str, html_body: str, now: datetime) -> Path:
    """MAIL_MODE=outbox: 메일을 보내지 않고 outbox/ 에 제목·본문을 저장한다(워크플로우가 커밋)."""
    out = Path("outbox")
    out.mkdir(exist_ok=True)
    mail_id = f"{now:%Y%m%d-%H%M%S}"
    path = out / f"{mail_id}.json"
    path.write_text(
        json.dumps({"id": mail_id, "subject": subject, "html": html_body}, ensure_ascii=False, indent=1),
        encoding="utf-8",
    )
    return path


# ---------------------------------------------------------------- 상태


def load_state(path: Path) -> tuple[set[str], set[str]]:
    """(발송한 공시번호, 발송한 사고 키) 반환."""
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return set(data.get("sent", [])), set(data.get("keys", []))
        except json.JSONDecodeError:
            pass
    return set(), set()


def save_state(path: Path, sent: set[str], keys: set[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # 최근 2000건만 유지
    data = {"sent": sorted(sent)[-2000:], "keys": sorted(keys)[-2000:]}
    path.write_text(json.dumps(data, ensure_ascii=False, indent=0), encoding="utf-8")


# ---------------------------------------------------------------- main


def main() -> int:
    api_key = env("DART_API_KEY", required=True)
    keywords = [k.strip() for k in env("KEYWORDS", "중대재해").split(",") if k.strip()]
    lookback = int(env("LOOKBACK_DAYS", "3"))
    dry_run = env("DRY_RUN", "0") == "1"
    state_path = Path(env("STATE_FILE", "state/sent.json"))

    now = datetime.now(KST)
    end_de = now.strftime("%Y%m%d")
    bgn_de = (now - timedelta(days=lookback)).strftime("%Y%m%d")

    print(f"[{now:%Y-%m-%d %H:%M}] 공시 조회 {bgn_de}~{end_de}, 키워드 {keywords}")
    try:
        all_items = fetch_list(api_key, bgn_de, end_de)
    except (requests.ConnectionError, requests.Timeout) as e:
        # 예약 실행은 매시간 반복되므로, DART 접속 불가 시 실패 알림을 남발하지 않고 다음 실행에서 재시도한다.
        print(f"DART 접속 실패: {e}")
        if env("GITHUB_EVENT_NAME") == "schedule":
            print("예약 실행이므로 정상 종료하고 다음 실행에서 재시도합니다.")
            return 0
        return 1
    print(f"전체 공시 {len(all_items)}건")

    matched = [
        it for it in all_items if any(k in (it.get("report_nm") or "") for k in keywords)
    ]
    print(f"키워드 일치 {len(matched)}건")

    sent, sent_keys = load_state(state_path)
    if dry_run:
        # 테스트 모드: 발송 이력을 무시하고 조회된 전체를 미리보기로 만든다(이력은 저장하지 않음)
        sent, sent_keys = set(), set()
        print("DRY_RUN: 발송 이력을 무시하고 조회된 전체 건으로 미리보기를 만듭니다.")
    new_items = [it for it in matched if it["rcept_no"] not in sent]
    print(f"신규(미발송) {len(new_items)}건")

    if not new_items:
        print("신규 건 없음. 메일을 보내지 않습니다.")
        return 0

    disclosures: list[Disclosure] = []
    for it in sorted(new_items, key=lambda x: (x["rcept_dt"], x["rcept_no"])):
        d = Disclosure(
            rcept_no=it["rcept_no"],
            rcept_dt=it.get("rcept_dt", ""),
            corp_name=it.get("corp_name", ""),
            corp_cls=it.get("corp_cls", ""),
            stock_code=it.get("stock_code", ""),
            report_nm=(it.get("report_nm") or "").strip(),
            flr_nm=it.get("flr_nm", ""),
        )
        enrich(api_key, d)
        disclosures.append(d)
        print(f"  - {d.rcept_dt} {d.corp_name} | {d.report_nm} | {d.url}")
        if d.error:
            print(f"    ! {d.error}")

    all_fetched = list(disclosures)
    disclosures = dedupe_same_incident(disclosures, sent_keys)
    print(f"중복 병합 후 {len(disclosures)}건")
    if not disclosures:
        print("발송할 신규 사고 없음(모두 기발송 사고의 중복 공시). 이력만 갱신합니다.")
        if not dry_run:
            sent.update(d.rcept_no for d in all_fetched)
            save_state(state_path, sent, sent_keys)
        return 0

    subject = f"[CSO 중대재해 공유] {now:%m/%d} " + ", ".join(
        dict.fromkeys(f"{d.corp_name} {d.subject_label}" for d in disclosures)
    )
    if len(subject) > 120:
        subject = subject[:117] + "..."

    for d in disclosures:
        translate_disclosure(d)

    html_body = render_html(disclosures, now)
    text_body = render_text(disclosures)

    if dry_run:
        out = Path("out")
        out.mkdir(exist_ok=True)
        (out / "preview.html").write_text(html_body, encoding="utf-8")
        # 파서 점검용: 유형 판별 결과와 원문 표 구조를 함께 저장
        debug = [
            {"rcept_no": d.rcept_no, "corp": d.corp_name, "report_nm": d.report_nm, "kind": d.kind,
             "badges": d.badge_labels, "rows": d.rows, "tables": d.tables}
            for d in all_fetched
        ]
        (out / "tables.json").write_text(json.dumps(debug, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"DRY_RUN: 메일 미발송. 미리보기 out/preview.html 저장. 제목: {subject}")
    else:
        if env("MAIL_MODE", "smtp") == "outbox":
            write_outbox(subject, html_body, now)  # 사내 PC가 가져가 Knox 포털로 발송
            print(f"메일 발송 완료(대기열 등록): {subject}")
        else:
            send_mail(subject, html_body, text_body)
            print(f"메일 발송 완료: {subject}")
        sent.update(d.rcept_no for d in all_fetched)
        sent_keys.update(k for k in (d.content_key() for d in disclosures) if k)
        save_state(state_path, sent, sent_keys)
    return 0


if __name__ == "__main__":
    sys.exit(main())
