# P10 출처 승인 매트릭스와 수집 준비안 (조사·설계 문서, Registry 승인 문서 아님)

작성: 2026-12-02 (확인일). 확장: 같은 날, 공공기관·통계기관·해외 전문매체 추가 조사.
**판정 기준 (문서 ↔ Registry 초안 대응, 최종)**
- 문서의 `APPROVED` = 이용약관·라이선스·robots 등 **조사 근거상 기술적·정책적 수집 후보로 적합**하다는 조사 판정이다. 회사의 최종 승인이나 실제 수집 승인이 아니다.
- Registry 초안의 `license.status=pending` = **회사의 최종 승인 및 실제 운영 등록은 미완료**. `reviewed_on`·`reviewed_by`는 빈 문자열이며, 사람이 검토하는 Registry 변경 PR에서만 `approved`로 바뀐다.
- 따라서 **`gov_uk_news`(APPROVED)도 실제 수집 승인·활성화 상태가 아니다.** 초안의 12개 출처는 판정과 무관하게 모두 `enabled=false`·`status=pending`이며, `COLLECTION_ENABLED`는 `False`, 운영 `ops/` 파일은 그대로다.
- Registry 스키마는 변경하지 않았다(판정 등급은 문서에만 있고 JSON에는 없다).

이 문서의 **APPROVED는 "법인 내부 수집·이용 조건이 문서 근거로 충분히 확인됨"이라는 뜻**이며, Registry 등록·`enabled`·`COLLECTION_ENABLED` 변경은 **별도 사람 승인 PR**이다. 초안 JSON은 전부 `enabled=false`, `license.status=pending`이다.
조사 방법: 웹 검색과 공식 안내 페이지(약관·저작권 정책·robots.txt) 열람만. **피드·기사 목록·기사 본문은 수집하지 않았다.** RSS 존재만으로 이용 가능하다고 보지 않았다.
표기: ✔ 근거 확인 / ✘ 금지·불가 확인 / ? **미확인**(추정하지 않음).

## 1. 판정 기준과 요약

| 판정 | 기준 |
|---|---|
| APPROVED | 라이선스·약관(법인 내부 이용)·robots·피드/목록 주소가 공식 근거로 확인되고 현재 검증기와 호환 |
| CONDITIONAL | 이용 근거는 있으나 일부 항목(피드 주소·robots·표시 범위·서면 확인)이 미확인 |
| HOLD | 근거 부족, 조건 상충, 또는 기술 제약(쿼리·http·robots 차단) |
| REJECTED | 약관·라이선스가 자동 수집·재이용에 부적합 |

판정별 건수(25개 출처): **APPROVED 1 / CONDITIONAL 7 / HOLD 8 / REJECTED 9.**

| # | source_id | 출처 | 구분 | 방식 | 판정 |
|---|---|---|---|---|---|
| 1 | `gov_uk_news` | GOV.UK News and communications | 해외·정부 | Atom | **APPROVED** (주제 관련성 낮음) |
| 2 | `kr_molit_press` | 국토교통부 보도자료 | 국내·정부 | RSS(비공식 보고) | CONDITIONAL |
| 3 | `kr_knto_press` | 한국관광공사 보도자료 | 국내·공공 | HTML 목록 | CONDITIONAL |
| 4 | `kr_krihs` | 국토연구원(KRIHS) | 국내·연구원 | 미확인 | CONDITIONAL |
| 5 | `kr_kosis` | 국가데이터처 KOSIS(통계·뉴스 RSS) | 국내·통계 | RSS(주소 미확인) | CONDITIONAL |
| 6 | `hospitalitynet` | Hospitality Net | 해외·전문매체 | RSS | CONDITIONAL |
| 7 | `us_census` | US Census Bureau 뉴스룸 | 해외·통계 | RSS | CONDITIONAL |
| 8 | `us_hud` | US HUD | 해외·정부 | RSS | CONDITIONAL |
| 9 | `kr_policy_briefing` | 정책브리핑 보도자료 | 국내·정부 | HTML(RSS 중단) | HOLD |
| 10 | `kr_reb_press` | 한국부동산원 보도자료 | 국내·공공 | HTML 목록 | HOLD (쿼리 URL) |
| 11 | `kr_seoul_mediahub` | 서울시 미디어허브 `news/rss/03`(주택) | 국내·지자체 | RSS | HOLD (이용조건 상충) |
| 12 | `kr_auri` | 건축공간연구원(AURI) | 국내·연구원 | ? | HOLD (robots 전면 차단) |
| 13 | (초안 미포함) LH | 한국토지주택공사 | 국내·공공 | ? | HOLD (미조사) |
| 14~16 | (초안 미포함) `housingherald`·`cityfact`·`gcen` | 하우징헤럴드·도시팩트·건설환경뉴스 | 국내·매체 | RSS | HOLD (약관 미확인) |
| 17 | (미포함) `dezeen` | Dezeen | 해외·매체 | RSS | REJECTED |
| 18~19 | (미포함) `archdaily`·`designboom` | ArchDaily·Designboom(DAAily) | 해외·매체 | ? | REJECTED |
| 20 | (미포함) `realestate114` | 부동산114 | 국내·민간 | ? | REJECTED |
| 21~22 | (미포함) `c3korea`·`aiarchijournal` | C3코리아·건축AI저널 | 국내·매체 | ? | REJECTED |
| 23 | (미포함) `condenast_ad` | Architectural Digest(Condé Nast) | 해외·매체 | ? | REJECTED |
| 24 | (미포함) `architectural_edition` | Architectural Edition | 해외·매체 | ? | REJECTED |
| 25 | (미포함) `architizer` | Architizer | 해외·매체 | ? | REJECTED |

"초안 미포함/미포함"은 REJECTED·정보 부족 출처를 초안 Registry에 올리지 않았다는 뜻이다. 초안 Registry의 출처는 12개(1~12번)이며 모두 `pending`·`enabled=false`다.
호텔·리조트·럭셔리 라이프스타일의 **무료 기사형 출처 중 APPROVED는 0건**이다. 미조사(후속): Wallpaper*, Robb Report, Skift, Hotel Management, 국내 호텔·리조트 업계지 — 이용 가능으로 간주하지 않는다.

## 2. 출처별 근거·제약·후속 (확인일 2026-12-02)

**1) `gov_uk_news` — APPROVED**
- 라이선스 ✔ OGL v3.0(상업 이용 가능, 출처표시) https://www.gov.uk/help/terms-conditions
- 스크래핑 ✔ "robots.txt를 지키면 가능" https://www.gov.uk/help/reuse-govuk-content ; robots.txt ✔ `Disallow: /*/print$`, `/search/all*`뿐, 피드 경로 해당 없음.
- 피드 ✔ 검색 페이지에 Atom 구독 링크 제공(공식 블로그 https://insidegovuk.blog.gov.uk/2013/12/13/better-feed-links/ , 주소 `https://www.gov.uk/search/news-and-communications.atom`은 제3자 점검 기록으로도 일치).
- 제약: OGL 외 표기가 있는 콘텐츠·이미지 제외, 주제 필터 피드는 쿼리라 불가, 갱신 주기 공식 명시 ?.
- 후속: Registry 승인 시 robots 재확인, 사람 검토자 서명.

**2) `kr_molit_press` — CONDITIONAL**
- 국토교통 데이터채널 공공누리 제1유형 ✔ https://data.molit.go.kr/introduce/policy ; 보도자료 게시판 자체 표시 ?.
- RSS `http://www.molit.go.kr/dev/board/board_rss.jsp?rss_id=NEWS` 는 제3자 보고(공식 ?). robots ?(리다이렉트 오류).
- 제약: `http://`+쿼리 → 현재 검증기 비호환. 후속: HTTPS·무쿼리 공식 피드, 게시판 표시, robots, 부서 문의.

**3) `kr_knto_press` — CONDITIONAL**
- 보도자료 상세 페이지에 공공누리 제1유형 표시 ✔ 예: https://knto.or.kr/pressRelease/547389 (상세 주소는 쿼리 없음 ✔).
- 목록 주소·RSS ?, robots.txt는 404(CRAWL_NOT_FOUND)로 **규칙 확인 불가**(제한 없음으로 간주하지 않음).
- 후속: 목록 URL 공식 확인, robots 문의, 사진 제외.

**4) `kr_krihs` — CONDITIONAL**
- 저작권 정책: 공공누리 제1유형 마크 자료 자유이용 ✔. robots ✔ `User-agent: *` → `Allow: /`(Googlebot만 검색 경로 제외) https://www.krihs.re.kr/robots.txt
- RSS·목록 주소 ?, 마크 없는 자료·외부 저작물 협의 필요. 후속: 피드/목록 공식 확인.

**5) `kr_kosis` — CONDITIONAL**
- 통계정보 이용지침: 출처 표시 시 상업 이용 포함 자유 이용(KOSIS 이용안내) ✔. robots ✔ `Allow: /`(Googlebot 검색 경로만 제외) https://kosis.kr/robots.txt
- 뉴스·공지 RSS 안내 페이지(https://kosis.kr/serviceInfo/rssGuide.do)는 확인했으나 **개별 피드 주소와 뉴스·공지 텍스트의 라이선스는 ?** (통계 데이터와 게시글을 구분). 수치 데이터 수집은 P9 범위 밖(외부 API 사용 금지).

**6) `hospitalitynet` — CONDITIONAL**
- 약관: 자사 조직 **내부 업무 목적** 다운로드·공유 허용, 출처 표시 인용 허용, 자동화 시스템은 예외 조항 외 금지, 대량 추출은 서면 합의 필요 ✔(조항 번호는 사람 재확인 필요). RSS 페이지 존재 ✔, robots ✔ `Allow: /rss/`, 쿼리 필터 일부 차단 https://www.hospitalitynet.org/robots.txt
- 상충: 과거 안내에 "개인·비영리 비상업 이용" 문구가 있고 약관 시행일이 갱신 중 → **법인 자동 수집 가능 여부 서면 확인 전 등록 금지**. 허용 범위는 link·title까지만 제안.

**7) `us_census` — CONDITIONAL**
- 공식 피드 안내 페이지 존재 ✔ https://www.census.gov/about/contact-us/feeds.html (개별 주소 ?). robots ✔ 일반 UA는 `/search-results.html`만 차단 https://www.census.gov/robots.txt
- 미국 연방정부 저작물 공공영역 여부의 **공식 문구는 미확보**. 사진 등 제3자 자료 제외. 주거통계 뉴스(해외 동향).

**8) `us_hud` — CONDITIONAL**
- RSS 안내 https://www.hud.gov/rss 존재 ✔(피드 주소 ?). 웹 정책상 사이트 콘텐츠 공공영역이라는 내부 정책 문서 확인(제3자 자료 제외) — 공식 웹 페이지 문구는 재확인 필요. robots ✔ 시스템 디렉터리(`/core/`,`/profiles/`)만 차단.

**9) `kr_policy_briefing` — HOLD** (기존 판정 유지)
- RSS 2026-07-01 중단 ✘ https://www.korea.kr/etc/noticeView.do?newsId=132038885 ; 공공누리 제1유형 텍스트 ✔ https://overtherainbow.korea.kr/guide/copyRight.do ; robots ✔ `Allow: /`.
- 기사 URL `?newsId=` 쿼리 → 비호환. RSS 중단 취지와 HTML 수집 양립 문의 필요.

**10) `kr_reb_press` — HOLD**
- 저작권 정책: 저작재산권 전부 보유 자료는 별도 허락 없이 자유이용(공공데이터법) ✔ https://www.reb.or.kr/reb/cm/cntnts/cntntsView.do?cntntsId=1293&mi=9977 ; robots ✔ 관리 경로·`/search/`·`/r-one/statistics/`만 차단 https://www.reb.or.kr/robots.txt
- 보도자료 목록·상세가 `?bbsId=…&mi=…` 쿼리 방식 → 비호환(기술 제약). RSS ?. 쿼리 허용 승인 시 CONDITIONAL로 재평가.

**11) `kr_seoul_mediahub` — HOLD**
- 공식 RSS 목록 중 `https://mediahub.seoul.go.kr/news/rss/03`(주택)은 HTTPS·무쿼리 → **기술 호환** ✔. robots ✔ `Allow: /`, 일부 상세(`/citizen/press/boardDetail.do`)·검색 차단 https://mediahub.seoul.go.kr/robots.txt (서울시 본 사이트 robots는 `Disallow: /` 후 일부 허용: https://www.seoul.go.kr/robots.txt).
- 상충: 서울 열린데이터 보도자료 데이터셋은 출처표시+**상업적 이용 금지+변경 금지** 조건 → 법인 업무 이용이 영리 관련으로 해석될 위험. RSS 항목의 공공누리 유형 ?. 후속: 서울시 문의로 유형 확인.

**12) `kr_auri` — HOLD**
- robots ✘ `User-agent: *` → `Disallow: /`(검색엔진 UA만 허용) https://www.auri.re.kr/robots.txt → 수집 불가. 라이선스 유형 표기는 확인했으나 적용 범위 ?. 기관 서면 허락 없이는 등록하지 않음.

**13) LH — HOLD(미조사)**: 공공데이터포털에 LH 게시물 정보가 이용 제한 없음으로 안내되나 이는 데이터셋(API/파일)이고 사이트 저작권·RSS·robots 미확인.

**14~16) 하우징헤럴드·도시팩트·건설환경뉴스 — HOLD**: RSS 제공은 확인했으나 약관 미확인. 한국온라인신문협회 규칙은 RSS를 개인 구독용으로 한정, 법인 직접링크는 허락 필요 https://kona.or.kr/pages/page_64.php

**17~25 REJECTED 근거**
- Dezeen: 자동화·AI 데이터 추출 명시 금지, 개인 비상업 https://www.dezeen.com/copyright-notice/
- ArchDaily: 서면 허락 없는 로봇·스크래핑 금지 https://www.archdaily.com/content/terms-of-use ; DAAily(Designboom) 사전 서면 허락 없는 상업 이용 금지 https://daaily.com/terms-conditions.html
- 부동산114: 법인 링크도 허락, 대량 직접링크 기술적 금지 https://www.r114.com/?_a=CopyrightStatement&_c=information&_m=information
- C3코리아("AI학습 이용 금지")·건축AI저널("무단 전재·복사·배포 금함") 하단 문구.
- Architectural Digest(Condé Nast), Architectural Edition, Architizer: 자동 수집·스크래핑 금지 약관(각 사이트 이용약관 기준, 조항 번호는 사람 재확인).

## 3. 카테고리 연결 (14 분류, 주거 4 / 라이프스타일 10은 섞지 않음)

| source_id | 주거(housing) | 라이프스타일(lifestyle) | 비고 |
|---|---|---|---|
| `gov_uk_news` | trend | — | 해외 정책, 관련성 낮아 키워드 분류 의존 |
| `kr_molit_press` | trend, facility | — | 국내 정책·시설 기준 |
| `kr_policy_briefing` | trend | — | 보도자료 전재 |
| `kr_reb_press` | trend | — | 부동산 통계·시장 동향 |
| `kr_seoul_mediahub` | trend, amenity | — | 서울 주택 정책·단지 편의 |
| `kr_kosis` | trend | — | 인구·주택 통계 소식 |
| `kr_krihs` | trend | — | 국토·주거 연구 |
| `us_census`, `us_hud` | trend | — | 해외 주거 통계·정책 (global_case는 해외 개발 사례 전용이라 배정하지 않음) |
| `kr_auri` | facility | architecture | 건축 연구 |
| `kr_knto_press` | — | private_travel | 관광 정책·콘텐츠 |
| `hospitalitynet` | — | private_travel, hidden_luxury | 호텔·리조트 업계 |

- `global_case`(해외 개발·시설 사례)는 현재 APPROVED/CONDITIONAL 중 적합한 출처가 없다. 해외 전문 건축·인테리어 매체가 대부분 REJECTED다.
- `artisan`, `gastronomy`, `culture`, `personal_collection`, `wellness`, `luxury_goods`, `lifestyle_trend`에 연결할 이용 가능 출처는 현재 **0건**.

## 4. 수집 방식·주기·URL 호환성

| source_id | 수집 방식 | 권장 주기(공식 주기 ?는 보수적) | URL 호환 (P5 `validate_url`, P9 feeds) |
|---|---|---|---|
| `gov_uk_news` | Atom | 1일 1~2회 | ✔ 호환 |
| `kr_molit_press` | RSS(주소 확인 후) | 1일 1~2회 | ✘ http+쿼리 |
| `kr_knto_press` | HTML 목록(`ListSpec`) | 1일 1회 | 상세 ✔ / 목록 주소 ? |
| `kr_krihs`, `kr_kosis`, `us_census`, `us_hud`, `hospitalitynet` | RSS(주소 확인 후) | 1일 1~2회 | 주소 ? (미확인) |
| `kr_policy_briefing`, `kr_reb_press` | HTML 목록 | 1일 1회 | ✘ 쿼리 |
| `kr_seoul_mediahub` | RSS | 1일 1~2회 | ✔ 호환(HOLD 사유는 이용조건) |
| `kr_auri` | — | — | robots 차단 |

- 쿼리 허용(출처별 화이트리스트)은 P5 안전 게이트 완화이므로 별도 설계·테스트·승인 필요. 이번 작업은 코드를 바꾸지 않았다.
- 피드 초안(`source_feeds.draft.json`)에는 **APPROVED이며 호환되는 `gov_uk_news` 1건만** 둔다.

## 5. 중복·저품질·분류 오류 대응 기준

- **중복**: 정규화 링크 동일 → P9가 제거. 출처 간 같은 보도자료(예: 부처→정책브리핑→국토부)는 **원출처(부처) 우선, 전재본은 제외**. 제목 정규화 동일 + 7일 이내는 한 건으로 묶는다. 출처별 중복률 80% 초과 지속 시 전재 출처 중단 검토.
- **저품질**: 요약 없음·제목만 반복·홍보성(구독·광고) 비율이 표본 30건 중 30% 초과면 해당 출처 `permitted_use`를 link·title로 축소하거나 중단. 날짜 불량 20% 초과 경고.
- **분류 오류**: 월 1회 무작위 30건 수동 검수, 정확도 70% 미만 경고·50% 미만 시 키워드 개선. **주거 4분류와 라이프스타일 10분류는 서로 교차 배정하지 않고**, 관련성 낮은 출처(예: GOV.UK)는 미분류가 정상이므로 출처별 기준을 따로 둔다. 기존 14분류 ID·이름·순서는 변경하지 않는다.
- 지표 경고·중단 기준(수집량·오류율·차단 항목 등)은 이전 판 표를 그대로 유지한다: 0건 3회 연속 경고/7일 연속 중단, 오류율 20% 경고, `robots_*`·`license_*`·`source_*` 코드 발생 시 즉시 중단, 차단 항목 5%/30%, 날짜 불량 20%/50%. 기록은 고정 코드와 건수만(제목·URL·본문 금지).

## 6. 파일럿 후보와 승인 체크리스트 (승인 이후에 한함)

| 단계 | 출처 | 목적 | 선결 조건 |
|---|---|---|---|
| A | `gov_uk_news` | 코드 경로(조회→파싱→분류→저장) 검증, OGL 출처표시 | Registry 승인 PR, 조회기 연결 PR |
| B | `kr_knto_press` 또는 `kr_molit_press` | 국내 공공 출처 | 목록/피드 공식 주소·robots 확인, 필요 시 쿼리 허용 승인 |
| 후속 | `hospitalitynet` | 호텔·리조트 분야 | 서면으로 법인 자동 수집 허락 확인 |

**출처 승인 체크리스트**(전 항목 ✔일 때만 `approved`)
1. 라이선스 유형·범위(텍스트/이미지, 상업·내부 이용)를 공식 URL로 확인했다.
2. 이용약관에 자동 수집·재배포·법인 이용 금지가 없다(있으면 서면 허락).
3. robots.txt를 확인했고 대상 경로가 허용된다(404/오류는 미확인으로 처리).
4. 피드 또는 목록 주소가 공식 출처로 확인되고 HTTPS·무쿼리다.
5. `permitted_use`가 라이선스 범위 안이다(excerpt/full_text는 open/public_domain/contract만).
6. 출처표시 문구가 정해져 있다. 7. 검토자·검토일·근거 URL을 Registry에 기록했다. 8. 담당자 문의가 필요한 항목은 회신이 있다.
순서: 사람 재확인 → Registry PR(`approved`+검토자·일자) → 조회기 연결 PR → 저장 없는 드라이런 → 2주 관찰 → 저장·공개 범위 승인. 약관·robots 변경 확인 시 즉시 `enabled=false`.

## 7. 미해결 승인 사항

1. 각 출처의 사람 재확인과 Registry 승인(현재 전부 pending).
2. 국토부 공식 HTTPS 피드·표시·robots, 한국관광공사 목록/robots, 서울시 공공누리 유형, KOSIS·Census·HUD 피드 주소, 국토연구원 피드.
3. Hospitality Net 서면 허락, 정책브리핑 문의, 국내 언론사 약관/허락, LH 조사.
4. P5 쿼리 허용 설계·승인(필요 시), 조회기 연결·`COLLECTION_ENABLED` 변경 PR.
5. 저장·공개 범위(공개 배포로 이어짐)와 출처표시 노출 위치.

## 8. 이번 작업에서 하지 않은 것

`COLLECTION_ENABLED`·`ops/`·P5/P6/P9 코드 미변경, 피드·기사 수집 없음, 운영 데이터 저장 없음, AI·신규 의존성·CI 변경 없음, git 스테이징·커밋·푸시·PR 없음.
