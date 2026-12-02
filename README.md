# Hanwha_Highend

하이엔드 주거·라이프스타일 트렌드 자료를 정리하고, 이미 보유한 주간 데이터로 **규칙 기반** 주간·월간 보고서를 만드는 저장소입니다.

> **현재 운영 상태 (중요)**
> - AI 호출은 **전면 차단**되어 있습니다(`ops/ai_policy.json` → `"ai_calls": "blocked"`). 별도 승인 없이 AI 모델·API·SDK를 도입하지 않으며, 중국 기업이 개발·소유·운영·통제하는 AI는 쓰지 않습니다.
> - 외부 기사 **수집은 비활성**입니다(`source_runner.COLLECTION_ENABLED = False`). 환경변수나 인자로 켤 수 없고, 코드 상수를 승인된 PR로 바꿀 때만 켜집니다.
> - **출처 Registry는 비어 있습니다**(`ops/source_registry.json` → `"sources": []`, 활성 출처 0건).
> - 보고서 생성(`run_reports.py`)은 **기본이 미리보기(dry run)** 이며 파일을 쓰지 않습니다. 실제 저장은 `--write`와 `--out-dir`을 둘 다 줄 때만 일어나고, 아직 운영 저장은 승인되지 않았습니다.
> - 따라서 이 저장소는 새 기사를 수집하지 않습니다. 보고서의 입력은 `data/`에 이미 있는 주간 파일뿐입니다.

## 분류 체계 (14개)

분류 ID·표시명·순서는 `ops/view_registry.json`이 단일 원천이며 로드할 때 기존 데이터 키와 대조해 검증합니다. 임의로 바꾸지 않습니다.

| 영역 | ID | 표시명 |
|---|---|---|
| 주거 (`insight`) | `trend` | 트렌드 |
| | `amenity` | 어메니티 |
| | `facility` | 부대시설 |
| | `global_case` | 개발 사례 (기존 "해외 개발 사례" 범위 유지) |
| 라이프스타일 (`lifestyle`) | `lifestyle_trend` | Lifestyle 분석 |
| | `architecture` | 주거와 건축 |
| | `artisan` | 장인과 철학 |
| | `gastronomy` | 미식과 요리 |
| | `private_travel` | 프라이빗 여행 |
| | `culture` | 수집과 문화생활 |
| | `personal_collection` | 나만의 수집품 |
| | `hidden_luxury` | 숨겨진 고급 |
| | `wellness` | 건강 관리 |
| | `luxury_goods` | 명품 생활용품 |

주거와 라이프스타일은 **독립적으로 집계**하고, 공통 태그(`ops/view_registry.json`의 `common_tags`)로만 교차 분석합니다. 공통 키워드는 `ops/common_keywords.json`에서 따로 관리합니다.

## 구조

| 영역 | 파일 | 역할 |
|---|---|---|
| 데이터 | `data/` | 주간 파일 `YYYY-MM-Wn_<분류ID>.json`, 월간·기타 파일. 보고서 코드는 **읽기만** 합니다 |
| 정책·안전 (P5) | `ai_policy.py`, `ops/ai_policy.json`, `source_registry.py`, `ops/source_registry.json`, `safe_fetch.py`, `source_runner.py`, `run_sources.py` | AI 차단, 출처 Registry(라이선스·이용 범위), 공인 IP 검증·robots 등을 갖춘 안전한 조회기, 비활성 수집 경로 |
| 분류 (P6) | `view_registry.py`, `view_pipeline.py`, `view_region.py`, `view_output.py` | 14개 분류와 키워드, 문서 파싱·분류(네트워크 없음), 국내/해외/미확인 구분, HTML·Markdown 이스케이프 |
| 보고서 (P7) | `report_items.py` → `report_aggregate.py` → `report_scoring.py` → `report_weekly.py` / `report_monthly.py` → `report_render.py`, `report_store.py`, `run_reports.py` | 기존 데이터를 읽어 고유 기사로 집계하고, 키워드 증감·이슈·점수를 규칙으로 계산해 주간·월간·교차 보고서를 만들고, Markdown으로 렌더링하고, 안전하게 저장 |
| 기사 파이프라인 (P9) | `source_adapter.py`, `source_adapters.py`, `article_model.py`, `collection_pipeline.py`, `article_store.py`, `run_articles.py`, `ops/source_feeds.json` | AI 없는 수집·정규화·분류 파이프라인(기본 비활성). RSS/Atom·HTML 목록 Adapter, 표준 Article 모델, 승인된 출처만 통과시키는 게이트, 월별 저장 |
| 상태·기간·키 | `ops_state.py`, `dates.py`, `article_keys.py`, `public_validation.py`, `strict_json.py`, `robots_matcher.py` | 상태 파일·잠금, 주차·월 계산, 기사 키, URL 검증, 엄격한 JSON, robots 규칙 |
| 기존 파이프라인 | `main.py`, `collect*.py`, `run_insight.py`, `run_lifestyle.py`, `report.py` | AI 호출이 필요한 이전 방식의 수집·월간 리포트. 지금은 정책에 따라 `STATUS=BLOCKED`/`SKIPPED`로 끝나며 데이터를 쓰지 않습니다 |
| 사이트 | `index.html`, `api/` | 저장소의 `data/` 파일을 읽는 정적 사이트와 API |

## 보고서 생성

세 가지 보고서가 있습니다. 모두 같은 분석 규칙을 쓰고 서로 독립적으로 저장됩니다.

- **주거 보고서**: 주거 4개 분류
- **라이프스타일 보고서**: 라이프스타일 10개 분류
- **교차 보고서**: 두 영역의 공통 태그·공통 키워드 분포(표본이 부족하면 건수만 보이고 해석은 `insufficient`)

기간 규칙: 주는 월~일이고, **일요일이 속한 달**이 그 주의 월입니다. 비교 대상은 **직전 달력 주(월)** 하나뿐이며, 없으면 다른 기간으로 대신하지 않고 `insufficient`로 표시합니다. 실제 날짜를 읽지 못해 라벨로 귀속한 데이터(`basis="label"`)는 건수에는 들어가지만 증감·최신성·이슈 분석에서는 빠집니다.

### 미리보기 (기본, 파일을 쓰지 않음)

```powershell
py run_reports.py weekly 2026-09-W3
py run_reports.py monthly 2026-09
```

출력 예: `STATUS=DRY_RUN`, 만들어질 파일 수와 크기. 대상 기간에 쓸 수 있는 데이터가 없으면 `STATUS=NO_DATA`입니다. 입력은 저장소의 `data/`를 읽기만 하며(`--data-dir`로 바꿀 수 있음), 네트워크·AI·환경변수를 쓰지 않습니다. 생성일은 기본이 오늘(KST)이고, 같은 결과가 필요하면 `--generated-on YYYY-MM-DD`로 고정합니다.

### 실제 저장 (승인된 경우에만)

```powershell
py run_reports.py monthly 2026-09 --write --out-dir <data 폴더 경로>
```

- `--write`와 `--out-dir`을 **둘 다** 줘야 파일이 만들어집니다. `--out-dir`에는 기본값이 없습니다.
- 파일은 `--out-dir` 아래 `analytics/` 안에만 만들어집니다. `--out-dir` 바로 아래나 기존 `data/` 파일은 건드리지 않습니다.

| 종류 | 위치와 파일 |
|---|---|
| 주간 | `analytics/weekly/<주차>.insight.json`, `.lifestyle.json`, `.cross.json`, `<주차>.report.md` |
| 월간 | `analytics/monthly/<YYYY-MM>_report_insight.json`, `_report_lifestyle.json`, `_report_cross.json`, `<YYYY-MM>_report.md` |

저장 안전 규칙:
- 이미 있는 파일은 `--overwrite` 없이는 덮어쓰지 않습니다(나중에 생긴 파일도 보호). 하나라도 있으면 아무것도 쓰지 않습니다.
- 임시 파일에 쓰고 확정한 뒤 다시 읽어 검증합니다. 중간에 실패하면 이미 확정한 파일을 되돌리고, 되돌리지 못하면 `rollback_failed`와 백업 파일 경로를 알려 줍니다(백업은 지우지 않습니다).
- `--out-dir`에 `..`, 파일시스템 루트, 폴더가 아닌 경로, 심볼릭 링크·정션인 `analytics` 폴더 등은 거부합니다.
- 기사 제목 등에 비밀정보처럼 보이는 문자열이 있으면 위치(JSON 경로)와 함께 거부합니다(기사 URL의 `?token=` 같은 쿼리 이름은 허용).
- 같은 기간을 두 프로세스가 동시에 `--overwrite`로 저장하지 마세요. 프로세스 간 잠금은 두지 않았습니다(덮어쓰지 않는 기본 모드는 동시 실행에도 안전).
- 저장소가 `data/`를 정적으로 제공하므로 `data/analytics/`에 저장해 배포하면 **공개**됩니다. 공개 범위를 정한 뒤에 저장하세요.

종료 코드(`EXIT_CODE=`): `0` 성공·미리보기 / `1` 데이터 없음(`NO_DATA`, 정상 상황) / `2` 사용법·입력 오류 / `3` 저장 계층 오류(이미 있음, 쓰기·복구 실패 등, `REASON=`·`DETAIL=` 참조) / `70` 예기치 않은 내부 오류(`STATUS=INTERNAL_ERROR`).

## 기사 수집 파이프라인 (P9, 기본 비활성)

`조회(P5 SafeFetcher) → Adapter(RSS/Atom·HTML 목록) → 기사 URL별 Registry 재판정 → 정규화(날짜·중복) → 분류(14개 분류·공통 태그·국내/해외) → 월별 저장`.

- **지금은 아무것도 수집하지 않습니다.** `COLLECTION_ENABLED = False`이고 Registry는 비어 있으며 `ops/source_feeds.json`의 feed도 0건입니다. `py run_articles.py collect`는 `STATUS=COLLECTION_DISABLED`로 끝납니다. 실제 조회기(`SafeFetcher`) 연결은 코드에 없고, 수집을 켜려면 별도 승인된 PR이 필요합니다.
- feed는 `ops/source_feeds.json`에 적되, **Registry에 승인(라이선스 확인·이용 범위)된 출처의 URL**만 통과합니다. 미등록·비활성·라이선스 미확인·이용 범위(`use`) 불일치는 fail-closed로 막히고 고정 코드만 기록됩니다.
- 저장 범위는 `use`가 정합니다(link=URL만, title=제목, summary=요약, full_text도 **본문은 저장하지 않음**). 날짜를 해석할 수 없으면 `published=null`로 두며 추정하지 않습니다.
- 저장은 `article_store.save_articles`(P8 저장 계층 재사용, `articles/` 폴더의 월별 문서와 목차 문서)이며 CLI에는 저장 명령이 없습니다. `py run_articles.py check-store --dir <data 폴더>`는 저장된 문서를 읽기만 합니다.
- 사이트(`index.html`)의 Insight·Lifestyle 아래 "신규 기사" 목록은 `data/articles/` 목차가 없으면 "아직 수집된 기사가 없습니다."만 보여 줍니다.

## 숫자를 읽는 법

건수·비중·점수는 **관측된 보도량에서 파생한 규칙 기반 지표**입니다. 시장 수요, 영향력, 사업 성공 가능성을 뜻하지 않습니다. 표본이 작으면(비교 기간마다 기사 5건 미만 등) 증감·교차 해석을 하지 않고 `insufficient`로 표시합니다. 중요도 점수는 같은 영역 안에서만 비교하며, 구성요소와 이유(`reasons`)가 항상 함께 저장됩니다.

## 개발·테스트

Python 3.11 이상. 신규 의존성 없이 표준 라이브러리 `unittest`를 씁니다.

```powershell
py -m venv .venv
.venv\Scripts\Activate.ps1
py -m pip install -r requirements.txt
py -m unittest discover -s tests
```

- 테스트는 네트워크·AI·API 키를 쓰지 않습니다. 저장 테스트는 임시 폴더에서만 실행하고, 실제 `data/`는 읽기만 하며 해시로 변경 여부를 확인합니다.
- `requirements.txt`의 `anthropic`, `python-dotenv`, `openpyxl`은 이전 방식의 파이프라인과 Excel 출력을 위한 것입니다. 보고서 생성(P7)과 분류(P6), 정책·Registry(P5)는 이 패키지 없이도 동작합니다.
- `.github/workflows/test-minimal.yml`은 선택 패키지 없이 일부 모듈을 검증합니다. 전체 테스트는 `test.yml`이 실행합니다.

## 거버넌스

수집 정책, 출처 Registry, 상태 관리, 의존성, 워크플로 등은 `.github/CODEOWNERS`가 코드 소유자 리뷰 대상으로 지정합니다. 코드 소유자가 저장소 소유자 1명뿐이라 독립 검토는 보장되지 않는다는 한계가 파일 안에 적혀 있습니다.

## 참고

- 2026-07 월간 리포트 작성 예시(이전 방식 산출물): [2026-07 리포트](2026-07_하이엔드주거_트렌드보고서.md)
- 알려진 한계: 보유 데이터가 3개 주분뿐이라 실제 데이터의 증감·신규/지속 판정은 대부분 `insufficient`입니다. 새 데이터를 만드는 합법적 수집 경로(승인된 출처)가 아직 없습니다.
