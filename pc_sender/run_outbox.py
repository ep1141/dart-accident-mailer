"""발송 대기열(outbox/)을 가져와 Knox 포털로 발송하는 PC 실행기. 작업 스케줄러에서 주기적으로 실행한다.

동작: git pull → 아직 안 보낸 outbox/*.json 확인 → 없으면 종료(브라우저 안 띄움)
      → 있으면 Knox 메일 쓰기로 한 통씩 발송 → 성공한 것만 sent_outbox.json 에 기록(실패하면 다음 실행에서 재시도).
설정: pc_sender/.env — SELF_TO=본인 주소(바로 발신), MAIL_TO=기존 수신처(임시 보관만). 비밀번호는 쓰지 않는다.
옵션: --init  현재 대기열 전체를 '이미 보냄'으로 기록(처음 한 번, 과거 메일 재발송 방지)
종료코드: 0 정상, 2 로그인 필요, 1 그 밖의 오류
"""
import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from knox_sender import send_mail

HERE = Path(__file__).parent
REPO = HERE.parent
OUTBOX = REPO / "outbox"
DONE = HERE / "sent_outbox.json"
LOCK = HERE / "run.lock"
LOG = HERE / "run.log"


def log(msg: str) -> None:
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def load_env() -> None:
    env_file = HERE / ".env"
    if env_file.exists():
        for ln in env_file.read_text(encoding="utf-8").splitlines():
            if "=" in ln and not ln.lstrip().startswith("#"):
                k, v = ln.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


def done_ids() -> set[str]:
    if DONE.exists():
        return set(json.loads(DONE.read_text(encoding="utf-8")))
    return set()


def save_done(ids: set[str]) -> None:
    DONE.write_text(json.dumps(sorted(ids)[-2000:], ensure_ascii=False, indent=1), encoding="utf-8")


def pull() -> None:
    r = subprocess.run(["git", "-C", str(REPO), "pull", "--rebase", "--autostash", "-q"], capture_output=True, text=True)
    if r.returncode != 0:
        log(f"git pull 실패(기존 파일로 계속): {r.stderr.strip()[:200]}")


DELIVERED = REPO / "state" / "delivered.json"  # GitHub 쪽 지연 감시(alert_backlog.py)가 읽는 '전달 완료' 기록


def git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(REPO), *args], capture_output=True, text=True)


def ack_delivered(ids: set[str]) -> None:
    """PC가 끝까지 처리한 대기열 id를 state/delivered.json 에 기록하고 저장소에 올린다.
    올리기에 실패해도 발송에는 영향 없고, 다음 실행에서 다시 시도한다."""
    current = set(json.loads(DELIVERED.read_text(encoding="utf-8"))) if DELIVERED.exists() else set()
    if ids <= current:
        return
    DELIVERED.parent.mkdir(parents=True, exist_ok=True)
    DELIVERED.write_text(json.dumps(sorted(current | ids)[-2000:], ensure_ascii=False, indent=1), encoding="utf-8")
    git("add", "state/delivered.json")
    r = git("commit", "-q", "-m", "chore: PC 전달 완료 기록")
    if r.returncode != 0:
        log(f"전달 기록 커밋 실패: {r.stderr.strip()[:150]}")
        return
    git("pull", "--rebase", "--autostash", "-q")
    r = git("push", "-q")
    if r.returncode != 0:
        log(f"전달 기록 푸시 실패(다음 실행에서 재시도): {r.stderr.strip()[:150]}")


def main() -> int:
    load_env()
    if "--init" in sys.argv:
        pull()
        ids = {p.stem for p in OUTBOX.glob("*.json")} | done_ids()
        save_done(ids)
        ack_delivered({p.stem for p in OUTBOX.glob("*.json")})
        log(f"초기화: 기존 대기열 {len(ids)}건을 보낸 것으로 기록")
        return 0

    # 동시 실행 방지(이전 실행이 1시간 넘게 남아 있으면 무시)
    if LOCK.exists() and time.time() - LOCK.stat().st_mtime < 3600:
        return 0
    LOCK.write_text(str(os.getpid()))
    try:
        pull()
        done = done_ids()
        pending = [p for p in sorted(OUTBOX.glob("*.json")) if p.stem not in done]
        # 이미 끝낸 대기열 중 전달 기록이 아직 안 올라간 것(이전 푸시 실패 등)도 함께 올린다
        ack_delivered({p.stem for p in OUTBOX.glob("*.json") if p.stem in done})
        if not pending:
            return 0
        self_to = os.environ.get("SELF_TO", "").strip()  # 박에녹 본인: 바로 발신
        draft_to = os.environ.get("MAIL_TO", "").strip()  # 기존 수신처: 임시 보관만(직접 확인 후 발신)
        if not self_to and not draft_to:
            log("SELF_TO / MAIL_TO 가 없습니다. pc_sender/.env 에 설정하세요.")
            return 1
        for p in pending:
            mail = json.loads(p.read_text(encoding="utf-8"))
            # 단계별로 기록해, 한 단계만 성공하고 중단돼도 성공한 단계는 다시 하지 않는다
            for step, to, action in (("self", self_to, "send"), ("draft", draft_to, "draft")):
                key = f"{p.stem}:{step}"
                if not to or key in done:
                    continue
                try:
                    removed = send_mail(mail["subject"], mail["html"], to, action)
                    if removed:
                        log(f"찾을 수 없어 제외한 수신인({key}): {', '.join(removed)}")
                except PermissionError as e:
                    log(f"로그인 필요 — 보류({key}): {e}")
                    return 2
                except Exception as e:
                    log(f"실패({key}): {str(e)[:200]}")
                    return 1
                done.add(key)
                save_done(done)
                log(f"{'발신' if action == 'send' else '임시 보관'} 완료: {mail['subject']}")
            done.add(p.stem)  # 모든 단계 완료
            save_done(done)
            ack_delivered({p.stem})
        return 0
    finally:
        LOCK.unlink(missing_ok=True)


if __name__ == "__main__":
    sys.exit(main())
