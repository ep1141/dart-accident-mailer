"""발송 대기열(outbox/)을 가져와 Knox 포털로 발송하는 PC 실행기. 작업 스케줄러에서 주기적으로 실행한다.

동작: git pull → 아직 안 보낸 outbox/*.json 확인 → 없으면 종료(브라우저 안 띄움)
      → 있으면 Knox 메일 쓰기로 한 통씩 발송 → 성공한 것만 sent_outbox.json 에 기록(실패하면 다음 실행에서 재시도).
대상 저장소: DART 중대재해(이 저장소) + 산안법령 개정 메일러(law-amendment-mailer, 같은 부모 폴더에 있을 때만).
            한 브라우저·한 스케줄러로 둘을 차례로 처리한다(동시에 Knox 창을 두 개 조종하지 않도록).
설정: pc_sender/.env
      SELF_TO=본인 주소(바로 발신), MAIL_TO=기존 수신처(임시 보관만)            — DART
      LAW_SELF_TO(없으면 SELF_TO), LAW_MAIL_TO(없으면 임시 보관 안 함)           — 법령 개정
      LAW_REPO=법령 저장소 경로(기본: 이 저장소와 같은 부모 폴더의 law-amendment-mailer)
      비밀번호는 쓰지 않는다.
옵션: --init [dart|law|all]  현재 대기열 전체를 '이미 보냄'으로 기록(처음 한 번, 과거 메일 재발송 방지). 기본 dart
종료코드: 0 정상, 2 로그인 필요, 1 그 밖의 오류
"""
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from knox_sender import send_mail

HERE = Path(__file__).parent
REPO = HERE.parent
DONE = HERE / "sent_outbox.json"
LOCK = HERE / "run.lock"
LOG = HERE / "run.log"


@dataclass
class Source:
    key: str            # --init 에 쓰는 이름
    name: str           # 로그 표시용
    repo: Path
    prefix: str         # sent_outbox.json 키 접두어(DART는 ''로 기존 기록과 호환)
    self_envs: tuple    # 바로 발신할 주소를 찾을 환경변수(앞에서부터)
    draft_envs: tuple   # 임시 보관할 주소를 찾을 환경변수

    @property
    def outbox(self) -> Path:
        return self.repo / "outbox"

    @property
    def delivered(self) -> Path:  # GitHub 쪽 지연 감시(alert_backlog.py)가 읽는 '전달 완료' 기록
        return self.repo / "state" / "delivered.json"

    @property
    def tag(self) -> str:
        return f"[{self.name}] " if self.prefix else ""


def sources() -> dict[str, Source]:
    found = {"dart": Source("dart", "DART", REPO, "", ("SELF_TO",), ("MAIL_TO",))}
    law_repo = Path(os.environ.get("LAW_REPO") or REPO.parent / "law-amendment-mailer")
    if (law_repo / ".git").exists():
        found["law"] = Source("law", "법령", law_repo, "law:", ("LAW_SELF_TO", "SELF_TO"), ("LAW_MAIL_TO",))
    return found


def first_env(names: tuple) -> str:
    return next((v for v in (os.environ.get(n, "").strip() for n in names) if v), "")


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


def git(src: Source, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(src.repo), *args], capture_output=True, text=True)


def pull(src: Source) -> None:
    r = git(src, "pull", "--rebase", "--autostash", "-q")
    if r.returncode != 0:
        log(f"{src.tag}git pull 실패(기존 파일로 계속): {r.stderr.strip()[:200]}")


def ack_delivered(src: Source, ids: set[str]) -> None:
    """PC가 끝까지 처리한 대기열 id를 state/delivered.json 에 기록하고 저장소에 올린다.
    올리기에 실패해도 발송에는 영향 없고, 다음 실행에서 다시 시도한다."""
    current = set(json.loads(src.delivered.read_text(encoding="utf-8"))) if src.delivered.exists() else set()
    if ids <= current:
        return
    src.delivered.parent.mkdir(parents=True, exist_ok=True)
    src.delivered.write_text(json.dumps(sorted(current | ids)[-2000:], ensure_ascii=False, indent=1), encoding="utf-8")
    git(src, "add", "state/delivered.json")
    r = git(src, "commit", "-q", "-m", "chore: PC 전달 완료 기록")
    if r.returncode != 0:
        log(f"{src.tag}전달 기록 커밋 실패: {r.stderr.strip()[:150]}")
        return
    git(src, "pull", "--rebase", "--autostash", "-q")
    r = git(src, "push", "-q")
    if r.returncode != 0:
        log(f"{src.tag}전달 기록 푸시 실패(다음 실행에서 재시도): {r.stderr.strip()[:150]}")


def init(chosen: list[Source]) -> int:
    for src in chosen:
        pull(src)
        stems = {p.stem for p in src.outbox.glob("*.json")}
        ids = {src.prefix + s for s in stems} | done_ids()
        save_done(ids)
        ack_delivered(src, stems)
        log(f"{src.tag}초기화: 기존 대기열 {len(stems)}건을 보낸 것으로 기록")
    return 0


def process(src: Source, done: set[str]) -> int:
    """한 저장소의 미발송 대기열을 처리. 0 정상, 2 로그인 필요, 1 오류."""
    pull(src)
    pid = lambda p: src.prefix + p.stem  # noqa: E731  sent_outbox.json 에 기록하는 키
    pending = [p for p in sorted(src.outbox.glob("*.json")) if pid(p) not in done]
    # 이미 끝낸 대기열 중 전달 기록이 아직 안 올라간 것(이전 푸시 실패 등)도 함께 올린다
    ack_delivered(src, {p.stem for p in src.outbox.glob("*.json") if pid(p) in done})
    if not pending:
        return 0
    self_to = first_env(src.self_envs)    # 박에녹 본인: 바로 발신
    draft_to = first_env(src.draft_envs)  # 기존 수신처: 임시 보관만(직접 확인 후 발신)
    if not self_to and not draft_to:
        log(f"{src.tag}{'/'.join(src.self_envs + src.draft_envs)} 가 없습니다. pc_sender/.env 에 설정하세요.")
        return 1
    for p in pending:
        mail = json.loads(p.read_text(encoding="utf-8"))
        # 단계별로 기록해, 한 단계만 성공하고 중단돼도 성공한 단계는 다시 하지 않는다
        for step, to, action in (("self", self_to, "send"), ("draft", draft_to, "draft")):
            key = f"{pid(p)}:{step}"
            if not to or key in done:
                continue
            try:
                removed = send_mail(mail["subject"], mail["html"], to, action)
                if removed:
                    log(f"{src.tag}찾을 수 없어 제외한 수신인({key}): {', '.join(removed)}")
            except PermissionError as e:
                log(f"{src.tag}로그인 필요 — 보류({key}): {e}")
                return 2
            except Exception as e:
                log(f"{src.tag}실패({key}): {str(e)[:200]}")
                return 1
            done.add(key)
            save_done(done)
            log(f"{src.tag}{'발신' if action == 'send' else '임시 보관'} 완료: {mail['subject']}")
        done.add(pid(p))  # 모든 단계 완료
        save_done(done)
        ack_delivered(src, {p.stem})
    return 0


def main() -> int:
    load_env()
    available = sources()
    if "--init" in sys.argv:
        names = [a for a in sys.argv[1:] if not a.startswith("--")] or ["dart"]
        wanted = list(available) if "all" in names else names
        missing = [n for n in wanted if n not in available]
        if missing:
            log(f"초기화 대상 없음(저장소를 찾지 못함): {', '.join(missing)}")
            return 1
        return init([available[n] for n in wanted])

    # 동시 실행 방지(이전 실행이 1시간 넘게 남아 있으면 무시)
    if LOCK.exists() and time.time() - LOCK.stat().st_mtime < 3600:
        return 0
    LOCK.write_text(str(os.getpid()))
    try:
        done = done_ids()
        worst = 0
        for src in available.values():
            rc = process(src, done)
            if rc == 2:  # Knox 로그인이 안 되면 다른 저장소도 보낼 수 없다
                return 2
            worst = max(worst, rc)
        return worst
    finally:
        LOCK.unlink(missing_ok=True)


if __name__ == "__main__":
    sys.exit(main())
