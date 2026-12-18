"""PC가 전달하지 못한 대기열이 오래 쌓이면 알림 메일을 보낸다(GitHub Actions 매시 실행 중 호출).

- outbox/<YYYYMMDD-HHMMSS>.json (KST) 중 state/delivered.json 에 없고 BACKLOG_HOURS(기본 2시간) 넘은 건이 대상
- 같은 대기열 id 로는 한 번만 알린다(state/alerted.json) → 매시간 반복 발송 방지
- 받는 주소는 ALERT_TO, 보내는 계정은 기존 SMTP_USER/SMTP_PASS (dart_monitor.send_mail 사용)
"""
import json
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

from dart_monitor import KST, send_mail

OUTBOX = Path("outbox")
DELIVERED = Path("state/delivered.json")
ALERTED = Path("state/alerted.json")


def load(path: Path) -> set[str]:
    return set(json.loads(path.read_text(encoding="utf-8"))) if path.exists() else set()


def main() -> int:
    limit = timedelta(hours=float(os.environ.get("BACKLOG_HOURS", "2")))
    now = datetime.now(KST)
    delivered, alerted = load(DELIVERED), load(ALERTED)
    stale = []
    for p in sorted(OUTBOX.glob("*.json")):
        if p.stem in delivered or p.stem in alerted:
            continue
        try:
            made = datetime.strptime(p.stem, "%Y%m%d-%H%M%S").replace(tzinfo=KST)
        except ValueError:
            continue
        if now - made >= limit:
            stale.append((p.stem, json.loads(p.read_text(encoding="utf-8")).get("subject", "")))
    if not stale:
        print("전달 지연 없음")
        return 0

    lines = "".join(f"<li>{i} — {s}</li>" for i, s in stale)
    html = (
        "<p>사내 PC가 아래 메일을 Knox 포털로 전달하지 못했습니다. "
        "PC가 꺼져 있거나 Knox 로그인에 실패했을 수 있습니다.</p>"
        f"<ul>{lines}</ul>"
        "<p>PC를 켜고 로그인하면 다음 실행(매시 10분)에 자동으로 이어서 발송됩니다. "
        "<code>pc_sender/run.log</code>에서 원인을 확인할 수 있습니다.</p>"
    )
    send_mail(f"[CSO 중대재해 공유] 전달 지연 {len(stale)}건 - 사내 PC 확인 필요", html, "PC 전달 지연: " + ", ".join(i for i, _ in stale))
    alerted |= {i for i, _ in stale}
    ALERTED.parent.mkdir(parents=True, exist_ok=True)
    ALERTED.write_text(json.dumps(sorted(alerted)[-2000:], ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"전달 지연 알림 발송: {len(stale)}건")
    return 0


if __name__ == "__main__":
    sys.exit(main())
