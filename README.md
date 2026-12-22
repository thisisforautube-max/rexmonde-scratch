# 🏷️ 렉스몬드 흠집상품 PWA

렉스몬드(구 오케이몰) **흠집특가 상품**을 매일 **13:00 · 19:00(한국시간)** 자동으로 모아, 안드로이드 폰 홈 화면에 앱처럼 설치해 보는 웹앱(PWA)입니다.

- 상단 고정 헤더: 제목, 최종 갱신 시각, **브랜드 드롭박스 필터**(개수 표시·초기화), 표시 개수
- 맨 위 **`*특이사항`**(전일 최종 대비 당일 누적: 신규 · 가격 인하 · 가격 인상 · 품절 참고) → **남성 → 공용 → 여성** (각 그룹 판매가 내림차순)
- 카드에는 사진·브랜드·상품명·사이즈·정가(취소선)·판매가·할인율이 보이고, **카드를 누르면 렉스몬드 상품 페이지가 바로 열립니다** (링크 100개 제한 없음)
- 라이트/다크 모드 자동 대응, 오프라인에서도 마지막 데이터 표시(Service Worker)

## 파일 구성

| 파일 | 설명 |
|---|---|
| `index.html` | PWA 본체 (화면·필터·렌더링) |
| `manifest.json` | 앱 이름/아이콘/standalone 설정 |
| `sw.js` | Service Worker (`data.json` 네트워크 우선, 정적 파일 캐시) |
| `icon-192.png` · `icon-512.png` | 앱 아이콘 (RX 모노그램) |
| `data.json` | 현재 목록 + `*특이사항` 데이터 |
| `prev_day_snapshot.json` | 전일 최종 기준 스냅샷 (19:00 최종 실행에서만 갱신) |
| `thumbs/` | 상품 썸네일 (160×160 JPEG, 없으면 외부 이미지로 대체) |
| `scrape.py` · `requirements.txt` | 수집 스크립트와 의존성 |
| `.github/workflows/update.yml` | 13:00·19:00 KST 자동 수집 → 커밋 → GitHub Pages 배포 |

## GitHub Pages로 배포하기

1. GitHub에 새 저장소(Public 권장)를 만들고 **이 폴더의 내용을 전부 업로드**합니다. (웹에서 Add file → Upload files 로 올리거나 `git push`)
2. 저장소의 **Settings → Pages → Build and deployment → Source**를 **GitHub Actions**로 선택합니다.
3. 저장소의 **Actions** 탭 → `렉스몬드 흠집상품 자동 갱신` → **Run workflow**를 한 번 실행합니다. (1~3분)
   - 끝나면 `https://<GitHub아이디>.github.io/<저장소이름>/` 주소로 열립니다. (Pages 설정 화면에도 주소가 표시됩니다)
4. 만약 Actions 실행 중 `git push`가 권한 오류로 실패하면 **Settings → Actions → General → Workflow permissions**를 **Read and write permissions**로 바꿔 주세요.

이후에는 매일 **13:00 · 19:00 KST**에 자동으로 돌아갑니다. (GitHub Actions 스케줄은 몇 분 늦게 시작될 수 있습니다)
- 13:00 실행: `data.json`만 갱신 (전일 최종 스냅샷은 어제 19:00 기준 유지)
- 19:00 실행: `data.json` 갱신 + `--finalize-day`로 `prev_day_snapshot.json`을 오늘 19:00 수집본으로 갱신
- 수동 실행 시 `finalize_day`를 켜면 19시 최종 실행처럼 스냅샷까지 갱신합니다.

## 안드로이드 '홈 화면에 추가' (3줄)

1. 크롬에서 배포 주소를 엽니다.
2. 오른쪽 위 **⋮ 메뉴 → 홈 화면에 추가**(또는 **앱 설치**) → **설치**를 누릅니다.
3. 홈 화면의 **렉스몬드** 아이콘을 눌러 앱처럼 엽니다.

## 로컬에서 테스트하기

```bash
cd rexmonde-pwa
python3 -m http.server 8000
# 브라우저에서 http://localhost:8000 열기
```

> `index.html`을 파일로 직접 열면(`file://`) 브라우저 보안 때문에 `data.json`을 못 읽습니다. 위처럼 간단한 정적 서버로 열어 주세요.

## 수동으로 수집하기

```bash
pip install -r requirements.txt
python3 scrape.py                # 13:00용: data.json만 갱신
python3 scrape.py --finalize-day # 19:00 최종용: data.json + prev_day_snapshot.json 갱신
```

- 목록 페이지(`products/list?item_type=SCRATCH&sort=NEW&page=N`)를 마지막 페이지까지 순회하고, 각 상품 상세 페이지에서 **구매 가능한 옵션(재고 있는 사이즈)**과 카테고리를 확인합니다.
- 구매 가능한 옵션이 0개인 상품은 품절로 보고 목록에서 뺍니다. 전일 스냅샷에 있었다면 `*특이사항`의 **품절 참고**에 올라갑니다.
- `thumbs/{no}.jpg`가 없는 새 상품은 이미지를 내려받아 160×160 JPEG로 저장합니다.

## GitHub 없이 쓰기

`rexmonde-pwa.zip`을 풀어 나온 폴더를 그대로 정적 호스팅(또는 로컬 서버)에 올려도 앱은 똑같이 동작합니다. 다만 자동 갱신은 GitHub Actions가 하므로, GitHub에 올리지 않으면 데이터 갱신은 `python3 scrape.py`를 직접 실행해야 합니다.
