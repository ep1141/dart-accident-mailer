# DART 중대재해 발생사실 공시 모니터링

평일 09시~18시(KST) 매시 정각에 OpenDART API로 전 기업 공시를 확인하여, 보고서명에 "중대재해"가 포함된
신규 공시가 있으면 사고내역(발생 장소·발생 재해 내용·사망자 수·부상자 수·발생일자·고용노동부 보고일자·
조치사항 및 향후대책)을 추출해 HTML 메일로 즉시 발송합니다. 신규 건이 없으면 메일을 보내지 않습니다.

## 동작 방식

1. `list.json`(공시검색)으로 최근 3일 공시 목록을 전부 조회 (주말·연휴·지연 대비)
2. 보고서명 키워드 필터 → `state/sent.json`에 없는 건만 신규로 판단
3. `document.xml`(원본파일)로 공시 원문을 받아 표를 파싱, 제11-3-16조 서식 항목을 요약 추출
4. **같은 사고 중복 병합**: 자회사와 모회사가 같은 사고를 각각 공시한 경우(재해 내용·발생일자 동일)
   자회사 직접 공시 한 건만 남기고, 모회사 공시는 카드 상단에 "같은 사고 공시" 링크로 표기.
   이미 발송한 사고의 모회사 공시가 뒤늦게 올라와도 다시 보내지 않음
5. Gmail SMTP로 발송 후 발송 이력(공시번호·사고 키)을 저장소에 커밋

### 실행 시간대

- cron은 `0 0-9 * * 1-5`(UTC) = 평일 09~18시 KST 매시 정각
- GitHub cron이 지연되어 그 외 시간에 시작되더라도, 첫 단계에서 KST 기준 요일·시각을 확인해
  평일 09~18시가 아니면 아무것도 하지 않고 종료
- 18시 이후·주말에 올라온 공시는 다음 영업일 09시 실행에서 발송
- 한국 공휴일은 구분하지 않음 (평일 공휴일에도 실행)

### 메일 형식

- 제목: `[CSO 중대재해 공유] 12/17 태영건설 정정종결, 청보 형사처벌` (기업명 + 유형, 120자 초과 시 말줄임)
- 유형별 카드(배지: 발생 / 정정 / 종결 / 형사처벌 / 기타):
  - 발생: 장소·재해 내용·사망/부상자·조치사항 등 (값이 "-"인 행은 숨김)
  - 정정: 한 줄 요약 + 정정 사유 + 원 사고 개요 + 변경 항목(정정 전/후)
  - 형사처벌: 사건, 주문, 선고형, 판결 요지, 판결일자, 확인일자
  - 기타(자율공시 제외판정 등): 핵심 내용만
- 영문 번역은 위 카드 행 중 핵심 항목만 대상 (피고인 관계 등 일부 제외)
- 같은 회사의 후속 정정 공시는 서로 합치지 않고 각각 발송 (모·자회사 중복만 제거)
- 드라이런 시 `preview/tables_debug.json`에 원문 표 구조를 함께 저장 (파서 점검용)
- 본문: 기업별 카드 → 공시명·제출인·DART 원문 링크 → 요약 표
- 한글 카드 아래에 **영문 번역본**을 병기 (발생 장소·재해 내용·사망/부상자 수·조치사항 등 요약 항목).
  **추가 키·비용 없이** 동작하며, 아래 순서로 가능한 방식을 시도하고 모두 실패하면 영문 부분만 생략(한글 메일은 정상 발송)
  1. Anthropic API: `ANTHROPIC_API_KEY` 시크릿을 등록한 경우에만 (선택, 유료)
  2. Google 무료 번역 엔드포인트: 키 불필요, 비공식이라 차단될 수 있음
  3. MyMemory 무료 번역: 키 불필요, 일 약 5,000자 한도
  - GitHub Models는 `OK`만 반환하는 문제가 확인되어 기본 비활성 (`GH_MODELS=1`로만 켬)
  - 공시 제목은 번역기 대신 고정 규칙으로 영문화 (예: `Correction: Serious Accident Occurred (Subsidiary)`)
  - 본문 번역의 "serious disaster/industrial accident" 등은 "serious accident"로, 정정 표기는 "Correction:"으로 통일
- 공시 원문 표는 요약 추출에 실패한 경우에만 대신 표시
- 정정공시(`[기재정정]`)와 중대재해 관련 형사처벌 확인 공시도 포함

## 메일 발송 방식: GitHub → 대기열 → 사내 PC → Knox 포털

Gmail은 외부 계정이라 사내 보안·스팸 문제가 있어, 발송은 사내 PC가 Knox 포털로 한다.

1. **GitHub Actions** (`MAIL_MODE=outbox`, 기본값): 조회·요약·번역까지 하고, 메일을 보내는 대신 `outbox/<시각>.json`(제목·본문)에 올린다.
   (`MAIL_MODE=smtp`로 바꾸면 예전처럼 Gmail로 직접 발송 — Variables에 `MAIL_MODE` 추가)
2. **사내 PC** (`pc_sender/`): 작업 스케줄러 `DART-Knox-Outbox`가 평일 09:10~18:10 매시 10분에 `run_outbox.py` 실행
   → `git pull` → 새 대기열이 있을 때만 삼성 인터넷(원격 제어 포트, 전용 프로필)으로 Knox 메일 쓰기를 자동화
   - `SELF_TO`(본인): **바로 발신**
   - `MAIL_TO`(기존 수신처): **임시 보관만** (확인 후 직접 발신)
   - 발송 기록은 `pc_sender/sent_outbox.json`(단계별). 실패·로그인 불가 시 기록하지 않아 다음 실행에서 재시도
3. **로그인**: Knox 자동 로그아웃(세션 만료 알림)이면 전용 브라우저를 재시작해 로그인 화면으로 가고,
   Windows 자격 증명 관리자(`set_credentials.py`로 1회 저장)의 값으로 로그인한다. "기존 로그인정보가 존재합니다" 알림은 자동으로 확인.
   비밀번호는 파일·코드·로그에 남기지 않는다.

4. **전달 지연 알림**: PC가 한 통을 끝까지 처리하면 `state/delivered.json`에 기록해 저장소에 올린다.
   GitHub 정기 실행(`alert_backlog.py`)이 "2시간(`BACKLOG_HOURS`) 넘게 전달 기록이 없는 대기열"을 발견하면
   `ALERT_TO`(기본 enok.park@samsung.com)로 알림 메일을 보낸다(발신은 `SMTP_USER` Gmail). 같은 건은 한 번만 알린다(`state/alerted.json`).
   PC가 꺼져 있어도 감지된다. 알림이 필요 없으면 Variables에 `BACKLOG_HOURS`를 크게 설정.

PC 초기 설정: `pc_sender/.env`에 `SELF_TO`, `MAIL_TO` 입력 → `py -3 set_credentials.py` → `py -3 run_outbox.py --init`.
로그: `pc_sender/run.log`. 전용 브라우저 프로필(`pc_sender/profile/`)·`.env`·발송 기록은 GitHub에 올라가지 않는다.

## 설정 (GitHub Actions)

1. 이 폴더를 GitHub 저장소(private 권장)로 푸시
2. **Settings → Secrets and variables → Actions → Secrets** 에 등록
   | 이름 | 값 |
   |---|---|
   | `DART_API_KEY` | OpenDART 인증키 (https://opendart.fss.or.kr 가입 후 발급, 즉시 발급됨) |
   | `SMTP_USER` | 발신 Gmail 주소 |
   | `SMTP_PASS` | Gmail **앱 비밀번호** (Google 계정 → 보안 → 2단계 인증 → 앱 비밀번호) |
   | `MAIL_TO` | 수신자, 쉼표 구분 |
   | `ANTHROPIC_API_KEY` | (선택) 더 높은 번역 품질이 필요할 때만. 없어도 무료 번역으로 동작 |
3. (선택) **Variables** 에 `KEYWORDS` 등록으로 필터 키워드 변경 (예: `중대재해,산업재해`)
4. **Actions** 탭 → "DART 중대재해 공시 모니터링" → **Run workflow**
   - `dry_run` 기본값은 `1`(미발송 테스트). 실제 발송 테스트는 `0`으로 변경
   - `lookback_days`를 늘리면 과거 건도 조회 (90일 조회는 약 30분 소요)
   - `dry_run=1`은 발송 이력을 무시하고 조회 기간의 전체 건으로 미리보기를 만들며, 이력은 저장하지 않음
   - 수동 실행은 시간대 제한 없이 동작
   - 테스트 결과는 `preview/preview.html`로 저장소에 커밋되고 Artifacts에도 업로드됨
5. 이후 매 평일 09~18시 자동 실행

## 로컬 테스트

```bash
pip install -r requirements.txt
copy .env.example .env   # 값 채우기
# PowerShell
Get-Content .env | ForEach-Object { if ($_ -match '^(\w+)=(.*)$') { $env:($matches[1]) = $matches[2] } }
$env:LOOKBACK_DAYS="30"; python dart_monitor.py
```

## 상태 파일 (`state/sent.json`)

- `sent`: 발송(또는 중복 병합)으로 처리한 공시번호 목록
- `keys`: 발송한 사고 키 (`원/정정|발생일자|재해내용 정규화`) — 모회사 후속 공시 중복 방지용
- 최근 2,000건만 유지

## 주의

- GitHub cron은 정각보다 수 분~수십 분(드물게 수 시간) 늦게 실행될 수 있습니다. 시간대 게이트로 근무시간 외 발송은 막습니다.
- OpenDART 인증키는 일 10,000회 호출 제한이 있습니다. 하루 10회 실행 기준 호출은 100~200회 수준입니다.
- 저장소에 60일간 커밋이 없으면 GitHub가 예약 실행을 중지합니다. 발송 때마다 이력이 커밋되므로 두 달간 공시가 전혀 없을 때만 해당하며, Actions 탭에서 다시 켤 수 있습니다.
- Gmail 앱 비밀번호를 삭제하거나 계정 비밀번호를 변경하면 발송이 실패합니다. 새 앱 비밀번호로 `SMTP_PASS`를 갱신하세요.
- 공시 제목에 "중대재해"가 없고 본문에만 언급된 건은 검출되지 않습니다.
