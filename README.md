# KRX Regulation Search Dashboard (한국거래소 규정 검색 시스템)

이 프로젝트는 한국거래소(KRX)의 규정 및 시행세칙을 효율적으로 관리하고 검색·비교하기 위한 **Python Streamlit 기반의 법규 분석 대시보드**입니다.
**한국거래소 법무포털(`rule.krx.co.kr`) HTML·표·공식 참조 링크·과거 전체 연혁(2005년 제정본~최신본)을 직접 파싱**하거나 기존 HWP/TXT/CSV 파일을 변환하여 클라우드(Supabase) 및 로컬 DB에 구축하고, 웹 인터페이스를 통해 조항별 개정 신구대조표, 통합 검색, 고정밀 상호 인용(역참조·정방향) 분석, 시장 간 규정 병렬 비교 기능을 제공합니다.

## 🌐 웹에서 바로 실행하기 (Live Demo)
복잡한 설치 과정 없이 아래 링크를 클릭하면 웹 브라우저에서 바로 규정 검색 시스템을 사용할 수 있습니다.

👉 **[규정 검색 시스템 바로가기](https://rulesearch-9hkfiouvzz6s9eecftwc7d.streamlit.app/)**

---

## 📌 주요 기능 (Features)

* **🌐 `rule.krx.co.kr` 직접 파싱 & 과거 전체 연혁 자동 수집 (신규)**:
  * HWP 수동 다운로드 없이 KRX 법무포털의 세션/CSRF 인증, 전체 공개 규정 카탈로그(~100개), **2005년 제정본부터 최신 개정본까지의 전체 과거 연혁**, 시맨틱 DOM(편·장·절·조·항·호·목·본칙/부칙), **HTML 원본 표(`<table>` -> JSON/Markdown)**, **공식 법령 참조 링크(`<a class="lawlk">`)**, **원문 SHA-256 해시**를 직접 수집·파싱
  * 사이드바 `(0) rule.krx.co.kr 직접 파싱`, 메뉴 2/4 원클릭 **"과거 연혁 직접 가져오기"**, 메뉴 3 **원문 HTML 구조화 표 보기**, 로컬 수동 동기화 스크립트(`./sync.sh`) 및 용량 안전 가드(Supabase 450MB / GitHub 90MB) 내장
* **클라우드 + 로컬 하이브리드 DB & 보안**: Supabase PostgreSQL(RLS 행 단위 보안 적용) 우선 연결 및 오프라인 시 로컬 SQLite 자동 전환, 원스톱 HWP/TXT/CSV 업로드·동기화 및 로컬 DB VACUUM 최적화
* **1~50항 전 구간 호환 & HWP 깨진 특수문자 자동 복원**: `①`~`㊿` 원문자와 `1`~`50` 아라비아 숫자 항 상호 호환 검색, `pyhwp` 변환 시 깨진 레거시 HNC 기호(`(-1)`, `·`, `⑯`~`㉙` 등) 실시간 자동 복원
* **고속 본칙·부칙 정밀 분리 엔진**: 문서 내 조항 단조 증가 경계(`cutoff_id`)를 인덱스 스캔으로 산출하여 부분 조항 조회 시에도 본칙과 부칙·별지서식을 100% 정확히 분리
* **⚡ 빠른 조항 점프 & URL 링크 공유**: 사이드바 커맨드 바에 `유가 업무 20-2`, `코스닥 상장 28` 등 축약어만 입력하면 즉시 역참조/이력으로 점프하며, 브라우저 URL 쿼리 파라미터(`?menu=7&reg=...&art=...`) 자동 동기화로 분석 화면 링크 공유·북마크 지원
* **1. 규정 목록 확인**: DB 등록 전체 규정/개정본/조항 실시간 통계 및 전문·신구대조·시장 간 비교 바로가기
* **2. 개정 일자 확인 & 두 개정일 간 신구대조표**: 임의의 두 개정일자 간 신설·변경·삭제 조항 자동 신구대조표(인라인 Diff / 좌우 2단 대조), 삭제 흔적(`제X조 삭제`) 정밀 판별, 부칙·연혁부기 필터 및 엑셀 내보내기
* **3. 규정 전체 조회**: 본칙/부칙 구분 필터, **📑 조항 목차 바로가기**, 문서 리더 뷰 / 테이블 뷰 전환, 전문 내 즉석 검색 및 엑셀/텍스트 다운로드
* **4. 조항 히스토리 추적**: `20-2`·`2조22항` 등 축약 입력 정규화, 단순 띄어쓰기·마침표 및 연혁부기(`<개정...>`) 차이 선택 무시, 인라인 Diff 및 **좌우 2단 신구대조 뷰** 전환
* **5. 조항 상세 조회**: 정밀 조항 경계 매칭(`제20조`와 `제20조의2` 정확 분리), 본칙/부칙 카드 분리, 원문 복사 및 이력/역참조 원클릭 연계
* **6. 통합 키워드 검색**: 복합 연산자(공백 `AND`, `|` `OR`, `-` `NOT`), **검색 범위 선택(전체 / 조명만 / 조항번호만)**, 본칙 전용 필터, 규정별 분포 필터 및 엑셀/CSV 다운로드
* **7. 조항 인용(역참조) 및 정방향 분석**: 가지조항/가지호 경계 보호, 연속 열거(`규정 제6조, 제25조`), **대명사 복원(`같은 조 제2항`, `동조 제2항`)**, 조문 범위 인용(`제23조 내지 제25조`), **정방향 인용 인라인 원문 미리보기** 및 다중 시트 엑셀 다운로드
* **8. 시장 간 규정 비교**: 유가증권·코스닥·코넥스·파생상품 등 시장별 주요 규정 프리셋 및 핵심 제도어(`유동성공급`, `공매도` 등)에 대한 **N단 병렬 대조 뷰(Side-by-Side)** 및 병렬 비교표 엑셀 다운로드
* **9. 🛡️ 규정 무결성 정적 검증 (Formal Static Verifier)**:
  * **참조 무결성**: 본칙 텍스트 인용 AST와 `rule.krx.co.kr` 공식 하이퍼링크를 교차 검증해 **삭제 조문·항·호 인용, 미존재 조문 인용, 포털 공식 링크 오연결 및 구버전 `bookid`** 자동 탐지 (문서 내 약칭 심볼 테이블 지원)
  * **규정↔세칙 위임 정합성**: 상위 규정의 `세칙으로 정하는...` 위임 조항 대비 파트너 시행세칙 수임 커버리지(%) 및 미수임·고아 수임 조항 진단
  * **순환 참조 (Tarjan SCC)**: 규정 간 순환 고리, 정의 순환 참조, 다단계 순환 경로 자동 증명
  * **개정 영향도 시뮬레이터**: 특정 조문 삭제·개정 가정 시 1~4차 연쇄 파급 경로(Transitive Reachability) 산출 및 다중 시트 감사 리포트 엑셀 내보내기
  * **Lean 4 형식명세(`.lean`) 자동 생성**: 선택한 규정의 활성/삭제 조문과 내부 참조 엣지를 `by decide` 커널 증명 가능한 Lean 4 코드로 즉시 내보내기
* **10. 🔬 핵심 규칙 형식검증 (신규 · Z3 SMT & Lean 4 커널 증명)**:
  * **호가가격단위·가격제한폭 (규정 제20조·제21조 + 세칙 제31조·제32조 / 코스닥 제18조)**: DB 원문(SHA-256 출처 고정)에서 구간표를 실시간 파싱하여 **4대 불변식(완전성·배타성·양수성·단조성)**과 **KOSPI ≡ KOSDAQ 완전 동치**를 Z3 SMT로 증명하고, 코스닥 2022 vs 2026·ETF 2023 vs 2026·가격제한폭 2014(±15%) vs 2026(±30%) vs 신규상장일(60%~400%) 의미적 신구대조 반례 자동 합성 및 공백/중복 결함 주입 실험실 제공
  * **서킷브레이커 3단계 FSM (규정 제25조 + 세칙 제39조)**: 1·2단계 미경유 종결 불가, 단계 순차 단조 전이, 장종료 40분전 1·2단계 차단 및 3단계 예외 단서, 1% 추가하락 가드 등 **5대 안전성 불변식 증명** 및 2014 구규정(단일 10%) vs 2026 현행(8%·15%·20% 3단계) 실시간 비교 시뮬레이터
  * **자진 상장폐지 & 거래소 재량 영역 분리 (유가증권시장 상장규정 제7조)**: SPAC/ETF/환매금지펀드 절대 금지, ELW 100%·ETN 1년 경과(`>365일`) 엄격 경계 검증 및 **제4항제1~3호 기계 결정 영역 vs 제4항제4호 거래소 재량 영역 격리 불변식** 증명
  * **Lean 4 커널 기계 증명서 (`formal/KRXRules/*.lean`)**: 3개 도메인 총 **26개 정리(`sorry` 0건, `axiom` 0건)**를 Lean 4 커널로 검증하고, 로컬 실시간 재검증 및 클라우드 증명서(`formal/proof_manifest.json`) 열람·`.lean` 소스 다운로드 지원

---

## 🛠 설치 방법 (Installation) - 로컬 실행용

### 1. 저장소 클론 (Clone)
```bash
git clone https://github.com/keimania/rule_search.git
cd rule_search
```

### 2. 가상환경 설정 (선택 사항)
```bash
python -m venv venv
source venv/bin/activate   # Mac/Linux
# venv\Scripts\activate    # Windows
```

### 3. 필수 패키지 설치 (Install Dependencies)
```bash
pip install -r requirements.txt
```

---

## 🚀 사용 방법 (Usage)

### 1. 대시보드 실행
```bash
./run.sh        # Mac / Linux
# 또는
streamlit run app.py
```

### 2. `rule.krx.co.kr` 직접 파싱 및 과거 전체 연혁 수집 (로컬 수동 실행)
> `rule.krx.co.kr`은 해외 IP 접속을 차단(Akamai `403`)하므로, GitHub Actions 정기 자동 동기화는 비활성화되어 있습니다. 필요할 때 한국 IP 로컬 환경에서 아래 방법 중 하나로 실행하세요. (Supabase가 설정되어 있으면 라이브 Streamlit 웹 앱에도 즉시 반영됩니다.)

* **로컬 원커맨드 수동 동기화 (`./sync.sh`, 권장)**:
  ```bash
  ./sync.sh         # 전체 공개 KRX 규정(94개) 최신본을 로컬 SQLite + Supabase에 동기화
  ./sync.sh --push  # 동기화 후 변경된 regulation_master.db(90MB 미만 시)도 GitHub에 커밋·푸시
  ```
* **로컬 웹 UI 원클릭 동기화 (`./run.sh` 실행 시)**:
  * 사이드바 `📁 참고 자료 관리` ➜ `(0) 🌐 rule.krx.co.kr 직접 파싱` 또는 메뉴 2·4 상단 **"🌐 rule.krx.co.kr 과거 연혁 직접 가져오기"**에서 원하는 규정의 2005년~현재 전체 과거 연혁을 즉시 DB에 적재 (Streamlit Cloud 등 해외 호스팅 환경에서는 직접 파싱 대신 `(1) 신규 파일 업로드`를 사용)
* **CLI 대량 수집 (`scripts/crawl_krx.py`)**:
  ```bash
  # 공개 KRX 규정 목록 및 예상 누적 연혁 수 확인
  python scripts/crawl_krx.py --list --scope core

  # 특정 규정의 2005년 제정본 ~ 최신본 과거 전체 연혁 수집 (SQLite + Supabase)
  python scripts/crawl_krx.py --reg "유가증권시장 업무규정" --history all

  # 전체 공개 KRX 규정(94개) 최신본 일괄 동기화
  python scripts/crawl_krx.py --scope all --history latest

  # 전체 공개 KRX 규정(94개) 과거 전체 연혁(~1,978개) 로컬 전용 아카이브 DB 구축
  python scripts/crawl_krx.py --scope all --history all --target sqlite --db-file regulation_full_history.db
  KRX_SQLITE_DB=regulation_full_history.db streamlit run app.py
  ```

### 3. 규정 무결성 정적 형식검증 CLI (`scripts/verify_rules.py`)
```bash
# 전체 공개 규정(93개) 최신본 정적 무결성 일괄 검증 (로컬 SQLite 또는 --supabase)
python scripts/verify_rules.py
python scripts/verify_rules.py --supabase

# 특정 조문 삭제·개정 시 1~3차 연쇄 영향도 시뮬레이션
python scripts/verify_rules.py --impact "유가증권시장 업무규정" "제67조" --depth 3

# Lean 4 형식명세(.lean) 및 JSON 감사 리포트 내보내기
python scripts/verify_rules.py --reg "유가증권시장 업무규정" --export-lean verify_kospi.lean --export-json audit.json
```

### 4. 핵심 규칙 형식검증 CLI (`scripts/formal_verify.py` · Z3 SMT & Lean 4)
```bash
# 3대 핵심 도메인(호가단위·가격제한폭, 서킷브레이커 3단계, 자진 상장폐지) Z3 + Lean 4 통합 검증
python scripts/formal_verify.py --strict
python scripts/formal_verify.py --supabase --strict

# Lean 4 커널 증명 재실행 및 formal/proof_manifest.json 갱신 + JSON 감사 리포트 내보내기
python scripts/formal_verify.py --save-manifest --export-json formal_audit.json --strict
```

### 5. HWP/TXT/CSV 파일 업로드 및 기존 파이프라인 동기화
* **웹 UI 원스톱 업로드**: 사이드바 `📁 참고 자료 관리`에서 `규정명_전문_YYYYMMDD.hwp` (`.txt`, `.csv` 포함) 파일을 업로드하면 변환 및 DB 적재가 한 번에 완료됩니다.
* **CLI / GitHub Actions 일괄 동기화**:
  ```bash
  python scripts/sync_regulations.py              # 기존 로컬 HWP -> TXT -> CSV -> DB 동기화
  python scripts/sync_regulations.py --from-krx   # HWP 동기화 + rule.krx.co.kr 직접 파싱 연계
  ```

---

## 📂 프로젝트 구조 (Project Structure)

```text
rule_search/
├── app.py                        # Streamlit 메인 애플리케이션 (Menu 1~10 통합)
├── formal/
│   ├── proof_manifest.json       # Lean 4 커널 검증 증명서 (정리 목록·SHA-256·sorry 0건)
│   └── KRXRules/
│       ├── TickSizeAndPriceLimit.lean  # 호가가격단위·가격제한폭 11개 정리 (Lean 4)
│       ├── CircuitBreaker.lean         # 서킷브레이커 3단계 FSM 7개 정리 (Lean 4)
│       └── VoluntaryDelisting.lean     # 자진 상장폐지·재량 분리 8개 정리 (Lean 4)
├── modules/
│   ├── krx_client.py             # rule.krx.co.kr 세션·CSRF·카탈로그·전체 과거 연혁 HTTP 클라이언트
│   ├── krx_html_parser.py        # KRX HTML DOM 정밀 파서 (본칙/부칙·HTML 표·공식 참조 링크·별표)
│   ├── krx_sync.py               # SQLite/Supabase 증분 동기화 및 용량 안전 가드 엔진
│   ├── rule_verifier.py          # 5대 규정 무결성 정적 형식검증 & Lean 4 명세 생성 엔진 (Phase 2)
│   └── formal_engine.py          # 핵심 수치·조건 규칙 Rule IR + Z3/SMT + Lean 4 커널 검증 엔진 (Phase 3)
├── scripts/
│   ├── crawl_krx.py              # rule.krx.co.kr 직접 파싱 · 과거 전체 연혁 수집 CLI
│   ├── verify_rules.py           # 규정 무결성 정적 형식검증 및 개정 영향도·Lean 4 CLI
│   ├── formal_verify.py          # 핵심 규칙 Z3/SMT + Lean 4 커널 검증 CLI
│   └── sync_regulations.py       # HWP 및 KRX 직접 파싱 통합 동기화 파이프라인
├── tests/
│   ├── test_krx_direct_parser.py # KRX HTML 파서·연혁 추출·DB 동기화 단위 테스트
│   ├── test_rule_verifier.py     # 정적 형식검증(참조·SCC·위임·영향도·Lean 4) 단위 테스트
│   ├── test_formal_engine.py     # 핵심 규칙 Z3/SMT + Lean 4 커널 검증 단위 테스트
│   └── test_app_regression.py    # 기존 메뉴 1~10 검색·분석·검증 무회귀 테스트
├── hwp_to_txt.py                 # HWP -> TXT 일괄 변환 CLI 스크립트
├── 규정_txt_to_csv.py             # TXT -> CSV 표준 법령 파서 모듈 및 CLI 스크립트
├── migrate_to_supabase.py        # 로컬 SQLite -> Supabase 클라우드 마이그레이션 도구
├── run.sh / run.bat              # 앱 실행 스크립트 (Mac·Linux / Windows)
├── sync.sh                       # KRX 규정 로컬 수동 동기화 스크립트 (한국 IP 전용)
├── regulation_master.db          # 로컬 SQLite 백업 DB (전체 93개 공개 규정)
├── requirements.txt              # 의존성 패키지 목록 (z3-solver 포함)
└── 규정/                          # 규정 원본·변환 데이터 폴더 (HWP, TXT, CSV)
```
