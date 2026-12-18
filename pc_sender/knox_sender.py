"""Knox 포털 메일 쓰기를 삼성 인터넷(원격 제어 포트)으로 자동화해 메일을 발송한다.

비밀번호는 코드·파일에 두지 않는다. 로그인은 브라우저에 저장된 자동 채움을 이용하고,
채움이 없거나 로그인이 막히면 발송하지 않고 실패(종료코드 2)로 알린다.

사용 예(점검): py -3 knox_sender.py --subject "테스트" --html ../preview/preview.html --to 받는사람@samsung.com
  - 기본은 입력만 하고 발신은 누르지 않는다(--send 를 줘야 실제 발송).
"""
import argparse
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from bs4 import BeautifulSoup
from playwright.sync_api import Page, sync_playwright

BROWSER = r"C:\Program Files\Samsung\Internet\Application\samsunginternet.exe"
PROFILE = Path(__file__).parent / "profile" / "samsung_cdp"
PORT = 9222
HOME = "http://kor3.samsung.net/portalapp/home"


def port_open() -> bool:
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{PORT}/json/version", timeout=2)
        return True
    except Exception:
        return False


def ensure_browser() -> None:
    """삼성 인터넷이 포트 열린 상태로 떠 있지 않으면 같은 전용 프로필로 실행한다."""
    if port_open():
        return
    PROFILE.mkdir(parents=True, exist_ok=True)
    subprocess.Popen([BROWSER, f"--remote-debugging-port={PORT}", f"--user-data-dir={PROFILE}", "--no-first-run", HOME])
    for _ in range(30):
        if port_open():
            return
        time.sleep(1)
    raise RuntimeError("삼성 인터넷을 원격 제어 포트로 실행하지 못했습니다.")


def inline_css(html: str) -> str:
    """메일 편집기가 <style>을 지울 수 있어, 단순 선택자 규칙을 각 요소의 style 속성으로 옮긴다."""
    soup = BeautifulSoup(html, "html.parser")
    rules: list[tuple[str, str]] = []
    for st in soup.find_all("style"):
        css = st.string or ""
        for sel, decl in (r.split("{", 1) for r in css.split("}") if "{" in r):
            for s in sel.split(","):
                rules.append((s.strip(), decl.strip().rstrip(";")))
        st.decompose()
    for sel, decl in rules:
        try:
            for el in soup.select(sel):
                el["style"] = decl + ";" + el.get("style", "")  # 기존 인라인 스타일(배지 색 등)이 우선
        except Exception:
            continue
    body = soup.body or soup
    return "".join(str(c) for c in body.contents)


def ensure_logged_in(page: Page) -> None:
    page.goto(HOME)
    page.wait_for_timeout(2500)
    # 자동 로그아웃 시 "사용자 세션이 만료되었습니다. 브라우저를 종료하고 다시 로그인" 알림이 뜬다.
    # 알림의 '확인'만 눌러서는 같은 알림이 반복되므로 호출한 쪽에서 브라우저를 재시작하게 알린다.
    if page.get_by_text("세션이 만료").count() > 0:
        page.get_by_role("button", name="확인", exact=True).first.click()
        page.wait_for_timeout(1000)
        if "loginapp" not in page.url:
            raise SessionExpired()  # 아직 로그인 화면이 아니면 브라우저 재시작이 필요
    if "loginapp" not in page.url:
        return
    # 로그인 화면: Windows 자격 증명 관리자(set_credentials.py 로 저장)의 값으로 채운다.
    # 값은 로그에 출력하지 않는다. 저장된 값이 없으면 발송을 보류한다.
    import keyring

    uid = keyring.get_password("knox-portal-mailer", "__user__")
    pw = keyring.get_password("knox-portal-mailer", uid) if uid else None
    if not (uid and pw):
        raise PermissionError("로그인 화면이며 저장된 로그인 정보가 없습니다. set_credentials.py 를 실행하거나 직접 로그인해 주세요.")
    page.locator("#id").fill(uid)
    page.locator("#password").fill(pw)
    page.get_by_role("button", name="로그인", exact=True).click()
    # 최대 20초: "기존 로그인정보가 존재합니다…" 확인창이 뜨면 '확인'을 누르고 계속, 로그인 화면을 벗어나면 성공
    for _ in range(20):
        page.wait_for_timeout(1000)
        if "loginapp" not in page.url:
            return
        if page.get_by_text("기존 로그인정보가 존재").count() > 0:
            page.get_by_role("button", name="확인", exact=True).first.click()
    raise PermissionError("자동 로그인에 실패했습니다. 직접 로그인해 주세요.")


def compose(ctx, subject: str, html: str, to: str, action: str) -> list[str]:
    """action: fill(입력만) / send(발신) / draft(임시 보관). to 는 쉼표로 여러 명 가능."""
    home = next(p for p in ctx.pages if "portalapp" in p.url)
    with ctx.expect_page() as info:
        home.get_by_text("메일 쓰기", exact=True).first.click()
    pg = info.value
    pg.wait_for_load_state()
    pg.wait_for_selector("#subject", timeout=20000)
    pg.locator("#subject").fill(subject)

    removed = add_recipients(pg, to)
    if action == "draft":
        # 받는 사람이 여럿이어도 서로 보이지 않게 개별 메일로 보낸다(임시 보관본에 체크 상태로 저장)
        cb = pg.locator("#individual")
        if cb.count() and not cb.is_checked():
            pg.get_by_text("개인별 발신", exact=True).first.click()
            pg.wait_for_timeout(500)
            if not cb.is_checked():
                raise RuntimeError("'개인별 발신' 체크에 실패했습니다.")

    # 본문: 편집기 iframe(about:blank)의 body 전체를 교체(기본 인사말·서명 템플릿 제거)
    editor = next(f for f in pg.frames if f.url == "about:blank" and f.query_selector("body#cafe-note-contents"))
    editor.evaluate("h => { document.body.innerHTML = h; document.body.dispatchEvent(new Event('input', {bubbles: true})); }", html)
    pg.wait_for_timeout(1000)

    if action == "fill":
        print("입력 완료(발신 미클릭). 작성 탭에서 내용을 확인하세요.")
        return removed
    if action == "draft":
        # 저장 시점에 "○○님을 찾을 수 없습니다" 알림이 뜨면 확인 → 그 수신인 삭제 → 다시 저장 (최대 5회)
        for _ in range(5):
            pg.get_by_role("button", name="임시 보관", exact=True).first.click()
            pg.wait_for_timeout(3000)
            if pg.is_closed() or pg.get_by_role("button", name="확인", exact=True).count() == 0:
                break
            msg = dismiss_dialog(pg)
            removed += drop_bad_recipients(pg, msg)
        print("임시 보관 클릭 완료. 작성 탭 닫힘:", pg.is_closed())
        if not pg.is_closed():
            pg.close(run_before_unload=False)  # 저장 후 열려 있는 작성 탭 정리
        return removed
    # '발신' 버튼이 화면에 두 개 잡히므로 상단 헤더(첫 번째)를 누른다
    pg.get_by_role("button", name="발신", exact=True).first.click()
    # "발신하시겠습니까?" 확인창의 '예'
    pg.get_by_role("button", name="예", exact=True).click(timeout=10000)
    # 발송이 처리되면 작성 탭이 스스로 닫힌다. 닫히지 않으면 발송 실패로 본다.
    try:
        pg.wait_for_event("close", timeout=20000)
    except Exception:
        if not pg.is_closed():
            raise RuntimeError("발신 후에도 작성 탭이 닫히지 않았습니다. 발송 여부를 확인해 주세요.")
    print("발신 완료(작성 탭 닫힘).")
    return removed


def dismiss_dialog(pg: Page) -> str:
    """떠 있는 알림창의 문구를 읽고 '확인'을 눌러 닫는다. 문구(주소 포함 가능)를 돌려준다."""
    text = pg.evaluate("document.body.innerText")
    m = re.search(r"[^\n]*(?:찾을 수 없|유효하지|존재하지)[^\n]*", text)
    pg.get_by_role("button", name="확인", exact=True).first.click()
    pg.wait_for_timeout(500)
    return m.group(0).strip() if m else ""


def remove_chip(pg: Page, li) -> str:
    """받는 사람 칩 하나의 '삭제' 버튼을 눌러 지우고, 그 칩의 주소를 돌려준다."""
    addr = li.get_attribute("data-rbd-draggable-id") or li.inner_text().split("\n")[-1].strip()
    li.hover()
    li.locator("button.btn-del").click()  # li 자체가 role=button 이라 역할 기반 선택자로는 안 잡힌다
    pg.wait_for_timeout(500)
    return addr


def drop_bad_recipients(pg: Page, msg: str = "") -> list[str]:
    """빨간 칩(user-outsider: 찾을 수 없는 주소)과 알림 문구에 나온 주소의 칩을 삭제한다."""
    dropped: list[str] = []
    lis = pg.locator("div.receiver-list.recipient li")
    mentioned = re.findall(r"[\w.+-]+@[\w.-]+", msg)
    for i in reversed(range(lis.count())):
        li = lis.nth(i)
        bad = li.locator("div.reception-name.user-outsider").count() > 0
        named = any(a.lower() in (li.get_attribute("data-rbd-draggable-id") or "").lower() for a in mentioned)
        if bad or named:
            dropped.append(remove_chip(pg, li))
    return dropped


def add_recipients(pg: Page, to: str) -> list[str]:
    """쉼표로 구분된 주소를 한 명씩 입력. 찾을 수 없는 주소는 알림 '확인' → 입력 지움/칩 삭제 후 다음 사람으로 넘어간다.
    삭제한 주소 목록을 돌려준다(로그용)."""
    removed: list[str] = []
    box = pg.locator("input[placeholder*=수신인]").first
    for addr in (a.strip() for a in to.split(",") if a.strip()):
        box.click()
        box.type(addr, delay=20)
        box.press("Enter")
        pg.wait_for_timeout(1500)
        if pg.get_by_role("button", name="확인", exact=True).count() > 0:
            msg = dismiss_dialog(pg)
            box.fill("")  # 입력칸에 남은 주소 지움
            dropped = drop_bad_recipients(pg, msg)
            removed.append(addr)
            removed += [d for d in dropped if d != addr]
            continue
        # 알림 없이 빨간 칩(찾을 수 없는 주소)으로 들어간 경우도 삭제
        removed += drop_bad_recipients(pg)
    return removed


class SessionExpired(Exception):
    """Knox 세션 만료: 브라우저를 종료했다가 다시 띄워야 로그인 화면이 나온다."""


def close_browser() -> None:
    """원격 제어 포트로 연결된 전용 삼성 인터넷만 종료한다(평소 쓰는 브라우저는 영향 없음)."""
    if not port_open():
        return
    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{PORT}")
        try:
            browser.new_browser_cdp_session().send("Browser.close")
        except Exception:
            pass  # 종료되며 연결이 끊기는 것은 정상
    for _ in range(15):
        if not port_open():
            return
        time.sleep(1)
    raise RuntimeError("전용 삼성 인터넷을 종료하지 못했습니다.")


def send_mail(subject: str, html: str, to: str, action: str) -> list[str]:
    """처리 중 삭제한(찾을 수 없는) 수신 주소 목록을 돌려준다."""
    ensure_browser()
    for attempt in (1, 2):
        try:
            with sync_playwright() as p:
                browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{PORT}")
                ctx = browser.contexts[0]
                ensure_logged_in(ctx.pages[0])
                return compose(ctx, subject, inline_css(html), to, action)
        except SessionExpired:
            if attempt == 2:
                raise PermissionError("세션 만료가 반복됩니다. 직접 로그인해 주세요.")
            close_browser()
            ensure_browser()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--subject", required=True)
    ap.add_argument("--html", required=True)
    ap.add_argument("--to", required=True)
    ap.add_argument("--action", choices=["fill", "send", "draft"], default="fill", help="send 만 실제 발송")
    a = ap.parse_args()
    try:
        send_mail(a.subject, Path(a.html).read_text(encoding="utf-8"), a.to, a.action)
    except PermissionError as e:
        print("로그인 필요:", e)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
