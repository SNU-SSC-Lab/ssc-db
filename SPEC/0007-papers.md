# SPEC-0007 · 논문, 포스터, 보고서와 사이트의 사진

- Status: Draft
- Related RFC / ADR: [ADR-0001](../ADR/0001-sql-functions-are-the-contract.md), [SPEC-0001](./0001-club-record-db.md), [SPEC-0004](./0004-records.md)
- Owner: 저장소 책임자

## 사용자 시나리오·범위·제외 범위

- 부원이 사이트에서 논문, 포스터, 보고서를 올린다. 파일과 정보를 채우고 부원만 보게 하거나 모두에게 공개한다. 공개한 것은 로그인하지 않은 사람도 본다. 댓글은 부원만 읽고 쓴다.
- owner 이상은 누구의 것이든 내린다. DB 기계에서는 명령으로 첫 포스터와 사이트의 사진을 넣는다. 원본 파일과 사진은 공개 저장소에 두지 않는다.
- 범위: 표 일곱 개(`migrations/0013_papers.sql`), 함수 열다섯 개(`functions/papers.sql`, `functions/paper_files.sql`, `functions/paper_comments.sql`), 명령 `deploy/papers.sh`. `web_session`이 분과와 기수도 주는 것은 [SPEC-0001](./0001-club-record-db.md)에 있다.
- 제외: 사이트의 화면, PDF를 그림으로 바꾸는 일(브라우저가 한다), Slack 알림.

| 말 | 뜻 |
| --- | --- |
| Paper | 올린 것 하나. 종류는 `paper`(논문), `poster`(포스터), `report`(보고서)다 |
| 올린 부원 | Paper를 등록한 부원. 저자(`authors`)는 자유로운 글이고 부원과 이어지지 않는다 |
| 파일의 자리 | `pdf`(원본), `page`(크게 보여 주는 그림), `thumbnail`(목록의 작은 그림). 자리마다 파일 하나다 |
| 사이트의 사진 | 페이지에 쓰는 공개 사진. `program-study` 같은 이름으로 찾는다 |

## 규칙

1. **누가 보는지는 `_sees_paper` 하나가 정한다.**

   | 상태 | 방문자 | 부원 | 올린 부원 | owner 이상 |
   | --- | --- | --- | --- | --- |
   | `draft` 임시 저장 | X | X | O | O |
   | `members` 부원만 | X | O | O | O |
   | `public` 모두에게 공개 | O | O | O | O |
   | `taken_down` 내려짐 | X | X | O | O |

   볼 수 없는 것과 없는 것은 같은 답 `not_found`다.
2. **제목, 저자, 날짜, PDF, 그림이 모두 있어야 `members`나 `public`이 된다.** 모자라면 `incomplete`이고 `missing`에 `title`, `authors`, `happened_on`, `pdf`, `page` 가운데 없는 것이 온다. `thumbnail`과 발표한 곳은 없어도 된다. 공개한 뒤에 이 값을 비우는 것도 `incomplete`다.
3. **고치고, 파일을 바꾸고, 상태를 바꾸는 것은 올린 부원만 한다.** owner 이상도 남의 것은 고치지 못하고 내리기만 한다.
4. **내린 것은 올린 부원이 다시 공개하지 못한다.** owner 이상이 되돌리면 `draft`가 되고, 올린 부원이 다시 공개한다. 내린 이유는 올린 부원과 owner 이상에게만 보인다.
5. **지우는 것은 `draft`와 `taken_down`만 된다.** 올린 부원이 지운다. 내린 것은 owner 이상도 지운다. 댓글과 파일도 함께 없어진다.
6. **댓글은 세션이 있는 활성 부원만 읽고 쓴다.** 방문자의 답에는 댓글도 그 수도 없다(`null`). 임시 저장이나 내려진 것에는 쓸 수 없다. 답글은 한 단계다.
7. **댓글은 쓴 사람이 지운다. owner 이상은 누구의 것이든 지운다.** 지우면 글이 DB에서 없어진다. 답글이 남은 댓글은 빈 자리로 남는다.
8. **파일은 활동 기록과 같은 곳에 둔다.** 이름은 내용의 해시이고, `deploy/files.py`가 디스크에 놓고 암호문을 만들고 지운다. 지우거나 바꾼 Paper의 파일은 1분쯤 뒤에 나간다. 활동 기록이나 다른 Paper, 사이트의 사진이 쓰면 남는다. owner가 `op_withdraw`로 내린 파일은 여기서도 사라지고 다시 올릴 수 없다.
9. **내용을 모두 보낸 사람만 파일을 붙인다.** DB가 이미 아는 파일이라도 해시만으로는 붙지 않는다. 그래서 해시를 아는 것만으로 남의 파일을 열 수 없다. 다 온 뒤에 크기, SHA-256, 파일의 첫 글자를 확인하고, 맞을 때만 저장소에 넣는다.
10. **올린 파일은 `files.py`가 돌면 열린다. 1분쯤 걸린다.** 그 전에는 `ready`가 거짓이다. 파일을 바꾸면 새 파일이 열릴 때까지 전의 파일이 그대로 보인다. 상태를 `members`나 `public`으로 바꾸면 전의 파일은 바로 잊는다. 남이 보기 전에 바꾼 파일이 남에게 보이지 않게 하려는 것이다.
11. **세션이 틀리거나 끝난 사람은 방문자다.** 방문자도 부르는 함수 네 개에서만 그렇다. 나머지 함수는 `42501`이다.

규칙의 숫자는 한 곳에만 있다.

| 숫자 | 있는 곳 |
| --- | --- |
| PDF 20 MiB, 그림 5 MiB, 작은 그림 1 MiB | 함수 `_paper_slot` |
| 조각 2 MiB | 함수 `_part_bytes`. nginx의 `web_paper_upload_part` 상한 3 MiB가 이것을 base64로 담는다 |
| 한 부원의 파일 200 MiB, Paper 50개 | 함수 `_paper_storage_limit`, `_create_paper` |
| 디스크를 기다리는 파일 모두 1 GiB | 함수 `_most_waiting_bytes` |
| 다 오지 않은 파일을 버리는 하루 | 함수 `web_paper_upload` |
| 댓글 2,000자, 하루 100개 | 함수 `web_paper_comment` |
| 글자 수 | 함수 `_wrong_paper_field` |

## 데이터·권한 계약

표의 권한, RLS, 함수 이름의 접두사는 [SPEC-0001](./0001-club-record-db.md)의 계약을 따른다.

| 표 | 담는 것 |
| --- | --- |
| `papers` | Paper 하나에 한 줄. `members`나 `public`인데 제목, 저자, 날짜가 빈 줄은 표가 거절한다 |
| `paper_files` | 자리마다 파일 하나. `before_sha256`은 새 파일이 디스크에 놓일 때까지 보여 줄 전의 파일이다 |
| `paper_uploads`, `paper_upload_parts` | 오고 있는 파일과 그 조각. 확인하기 전의 내용은 여기에만 있다. 백업의 덤프에는 조각의 내용이 없다 |
| `paper_comments` | 댓글과 답글. `read_at`은 올린 부원이 읽은 때다 |
| `site_pictures` | 사이트의 사진. 이름, 대체 글(한국어, 영어), 너비, 높이, 파일 |
| `paper_events` | 일어난 일. 넣기만 한다. `op_history`의 `papers`로 읽는다. 제목과 글은 적지 않는다 |

`paper_events`의 `action`은 `created`, `state_changed`, `taken_down`, `restored`, `deleted`, `comment_deleted`(남의 댓글을 owner 이상이 지웠을 때만), `picture_set`이다. `actor`는 `web:<부원 번호>`나 `cli:<DB 기계의 계정>`이다.

## 함수 계약

답은 모두 `result`가 든 JSON 하나다. 권한이 없으면 오류 코드 `42501`, 부르는 쪽의 잘못이면 `22023`이다. 사이트는 `POST /rpc/<이름>`으로 부른다. `bytea`는 `\x`로 시작하는 16진수다.

### 방문자도 부르는 함수

세션이 없으면 `p_token_hash`를 보내지 않거나 `null`로 보낸다.

| 함수 | 인자 | `result`와 부가 필드 |
| --- | --- | --- |
| `web_papers` | `p_token_hash bytea = null`, `p_kind text = null`, `p_state text = null`, `p_page int = 1` | `ok`(`total`, `papers` 30건까지) |
| `web_paper` | `p_paper bigint`, `p_token_hash bytea = null` | `ok`(`paper`, `comments`), `not_found` |
| `web_file` | `p_sha256 text`, `p_token_hash bytea = null` | `ok`(`name`, `media_type`, `bytes`, `public`), `not_found` |
| `web_site_pictures` | 없음 | `ok`(`pictures`) |

- **`web_papers`.** 날짜가 새것부터다. `p_state`를 비우면 `members`와 `public`에서 볼 수 있는 것이다. `draft`와 `taken_down`은 owner 이상만 물을 수 있고, 다른 사람이 물으면 빈 목록이다. 내 임시 저장은 `web_my_papers`에 있다.
- **`paper`.** 목록과 하나를 볼 때 모양이 같다.

```json
{
  "id": 1,
  "kind": "poster",
  "state": "public",
  "title": "예시 제목", "title_en": null,
  "authors": "홍길동 · 김철수",
  "venues": ["예시 경진대회", "예시 학술대회"], "venues_en": [],
  "happened_on": "2026-11-27",
  "background": "짧은 글",
  "facts": [{"label": "공정", "value": "0.5 μm CMOS"}],
  "project": "example-chip",
  "files": {
    "pdf": {"sha256": "<64자>", "name": "poster.pdf", "media_type": "application/pdf", "bytes": 4210331, "ready": true},
    "page": {"sha256": "<64자>", "name": "page.webp", "media_type": "image/webp", "bytes": 310331, "ready": true},
    "thumbnail": null
  },
  "mine": false,
  "owner_name": "부원 A",
  "comment_count": 3,
  "missing": null,
  "taken_down_reason": null
}
```

  - 방문자에게는 `owner_name`과 `comment_count`가 `null`이다. `missing`(목록)과 `taken_down_reason`은 올린 부원과 owner 이상에게만 온다. 모자란 것이 없으면 `missing`은 `[]`이다.
  - `background`의 줄바꿈은 그대로 온다. `project`는 사이트의 프로젝트를 가리키는 짧은 이름이고, 있는 프로젝트인지는 DB가 모른다.
  - `ready`가 거짓인 파일은 아직 열 수 없다.
- **`comments`.** 방문자에게는 `null`이다. 부원에게는 새 댓글부터 오고, 답글은 오래된 것부터 온다.

```json
[{"id": "<uuid>", "name": "부원 A", "by_owner": false, "mine": false, "can_delete": false, "deleted": false,
  "text": "글", "at": "2026-12-01T03:00:00+00:00",
  "replies": [{"id": "<uuid>", "name": "부원 B", "by_owner": true, "mine": true, "can_delete": true, "deleted": false,
               "text": "답글", "at": "2026-12-01T04:00:00+00:00"}]}]
```

  - `by_owner`는 올린 부원이 쓴 댓글이라는 뜻이다(화면의 "저자"). `deleted`면 `name`과 `text`가 `null`이고 답글만 남아 있다.
- **`web_file`.** 사이트가 `/file/<sha256>` 같은 주소로 파일을 줄 때 먼저 묻는다. 디스크에 있고 이 사람이 볼 수 있는 Paper의 파일이나 사이트의 사진일 때만 `ok`다. `public`이 참이면 누구나 보는 파일이고 공개로 캐시해도 된다. 거짓이면 `private, no-store`다. 활동 기록의 파일은 여기서 언제나 `not_found`다. 파일의 내용은 [서명한 주소](./0004-records.md#서명한-주소)에서 받는다. `name`과 `media_type`을 그대로 넣어 서명한다.
  - 내린 뒤에도 캐시에 남은 것은 DB가 거두지 못한다. 그래서 공개 캐시는 1시간까지로 한다.
- **`pictures`.** 하나는 `name`, `alt_ko`, `alt_en`, `width`, `height`, `sha256`, `bytes`, `media_type`, `ready`다. 이름 순이다.

### 부원이 부르는 함수

첫 인자는 모두 `p_token_hash bytea`이고 아래에는 뺐다. 세션이 없으면 `42501`이다. 남의 Paper를 고치려 하면 `not_found`다.

| 함수 | 인자 | `result`와 부가 필드 |
| --- | --- | --- |
| `web_my_papers` | 없음 | `ok`(`papers`, `new_comment_count`, `new_comments`, `my_comments`, `stored_bytes`, `stored_limit`) |
| `web_paper_create` | `p_request uuid`, `p_fields jsonb` | `created`(`id`), `limit_reached`, `bad_request`(`field`). 같은 `p_request`면 `web_paper_update`의 답과 `id` |
| `web_paper_update` | `p_paper bigint`, `p_fields jsonb` | `updated`, `unchanged`, `incomplete`(`missing`), `bad_request`(`field`), `not_found` |
| `web_paper_set_state` | `p_paper bigint`, `p_state text` | `updated`, `unchanged`, `incomplete`(`missing`), `taken_down`, `not_found` |
| `web_paper_delete` | `p_paper bigint` | `deleted`, `not_draft`, `not_found` |
| `web_paper_upload` | `p_paper bigint`, `p_slot text`, `p_name text`, `p_sha256 text`, `p_bytes bigint` | `ok`(`part_bytes`, `parts`, `received`), `unchanged`, `too_large`(`limit`), `storage_full`(`limit`), `withdrawn`, `bad_request`, `not_found` |
| `web_paper_upload_part` | `p_paper bigint`, `p_slot text`, `p_sha256 text`, `p_part int`, `p_content text` | `ok`(`received`), `saved`, `wrong_content`, `wrong_type`, `has_metadata`, `withdrawn`, `not_wanted`, `bad_request`, `not_found` |
| `web_paper_comment` | `p_paper bigint`, `p_id uuid`, `p_text text`, `p_parent uuid = null` | `added`, `unchanged`, `id_conflict`, `limit_reached`, `bad_request`, `not_found` |
| `web_paper_comment_delete` | `p_id uuid` | `deleted`, `unchanged`, `not_found` |
| `web_paper_comments_read` | `p_id uuid = null` | `ok`(`new_comment_count`) |

- **`p_fields`.** 열쇠 열 개를 모두 보낸다. 빈 칸은 `null`이나 `""`, 빈 목록은 `[]`이나 `null`이다. 틀린 칸이 있으면 `bad_request`이고 `field`가 그 열쇠다. 앞뒤 빈칸은 DB가 뺀다.

| 열쇠 | 값 |
| --- | --- |
| `kind` | `paper`, `poster`, `report` 가운데 하나. 꼭 있어야 한다 |
| `title`, `title_en` | 200자까지. 한 줄 |
| `authors` | 300자까지. 한 줄 |
| `venues`, `venues_en` | 글의 목록. 3개까지, 하나에 150자까지 |
| `happened_on` | `YYYY-MM-DD` |
| `background` | 1,000자까지. 줄바꿈이 된다 |
| `facts` | `{"label", "value"}`의 목록. 10개까지, 이름 30자, 값 120자까지. 둘 다 비면 안 된다 |
| `project` | 영문 소문자, 숫자, `-`. 64자까지 |

- **`web_paper_create`.** 브라우저가 화면을 열 때 `p_request`를 한 번 만든다. 답을 받지 못하면 같은 것으로 다시 보낸다. 새 줄이 생기지 않고, 그사이에 고친 글은 저장된다. `kind`만 있어도 만들어진다. 처음 상태는 `draft`다.
- **`web_paper_set_state`.** `p_state`는 `draft`, `members`, `public`이다. 다른 값은 `22023`이다. 공개한 것을 `draft`로 되돌리면 댓글은 남고 보이지 않는다.
- **`web_my_papers`.** `papers`는 최근에 고친 것부터고 모양은 위와 같다. `new_comments`는 내 Paper에 남이 쓴, 아직 읽지 않은 댓글이고 새것부터 100건까지다. 하나는 `id`, `paper_id`, `paper_title`, `parent_id`, `name`, `text`, `at`이다. 답글을 쓸 때 `p_parent`는 `parent_id`가 있으면 그것, 없으면 `id`다. `my_comments`는 내가 쓴 댓글이고 새것부터 50건까지다. 하나는 `id`, `paper_id`, `paper_title`, `text`, `at`이다. 지금 볼 수 있는 Paper의 것만 온다.
- **`web_paper_comment`.** ID는 브라우저가 만든다. 같은 내용을 다시 보내면 `unchanged`, 다른 내용이면 `id_conflict`다. 빈 글과 2,000자가 넘는 글은 `bad_request`다. 답글의 답글, 지운 댓글의 답글, 다른 Paper의 댓글에 단 답글은 `not_found`다. 올린 부원이 답글을 쓰면 그 댓글과 앞의 답글은 읽은 것이 된다.
- **`web_paper_comments_read`.** 하나만 읽었으면 그 ID를, "모두 읽음"이면 비운다. 답은 남은 수다. 남의 Paper의 댓글은 바뀌지 않는다.

### 파일을 올리는 순서

Vercel의 함수는 4.5 MB보다 큰 요청을 받지 못하므로 조각으로 나눈다.

1. 브라우저가 파일의 SHA-256과 크기를 잰다. 그림은 WebP로 만든다. `canvas`가 만든 WebP에는 촬영 정보가 없다.
2. `web_paper_upload`를 부른다. `p_slot`은 `pdf`, `page`, `thumbnail`이다. `p_name`은 저장할 때의 이름이고 1자부터 200자까지, 제어 문자가 없어야 한다. `ok`면 `parts`가 조각의 수, `part_bytes`가 조각의 크기, `received`가 이미 온 조각의 번호다. `unchanged`면 그 파일이 이미 그 자리에 있으므로 끝이다.
3. 조각마다 `web_paper_upload_part`를 부른다. 번호는 1부터다. `p_content`는 조각을 base64로 적은 글이다. 마지막 조각만 작다. 크기가 다르면 `bad_request`다. 순서는 상관없고, 같은 조각을 다시 보내도 된다.
4. 마지막으로 온 조각의 답이 `saved`면 파일이 그 자리에 붙었다. 그 뒤에 같은 조각을 다시 보내도 `saved`다.

| 답 | 뜻과 할 일 |
| --- | --- |
| `wrong_content` | 모은 내용의 SHA-256이 다르다. 온 조각을 버렸다. 2부터 다시 한다 |
| `wrong_type` | PDF나 WebP가 아니다. `%PDF-`로 시작하거나 `RIFF....WEBP`여야 한다. 온 조각을 버렸다 |
| `has_metadata` | WebP에 촬영 정보(EXIF, XMP)가 있다. 온 조각을 버렸다. 정보를 빼고 다시 올린다 |
| `withdrawn` | owner가 내린 파일이다. 다시 올릴 수 없다 |
| `not_wanted` | 올리고 있는 파일이 아니다. 다른 파일을 같은 자리에 올리기 시작했거나 하루가 지났다. 2부터 다시 한다 |
| `storage_full` | `limit`이 200 MiB(209715200)면 이 부원의 파일이 그보다 많아진다. 바꾸는 자리의 전 파일은 세지 않는다. `limit`이 1 GiB(1073741824)면 모두의 파일이 디스크를 기다리느라 밀렸다. 몇 분 뒤에 다시 한다 |

- 조각의 요청은 2.8 MB쯤이다. DB는 다른 함수처럼 8초에 끊는다(`deploy/entrance_lib.py`의 `TIME_LIMITS`). 마지막 조각은 파일 전체를 확인하므로 더 걸리는데, 20 MiB의 PDF가 CI에서 0.3초였다(2027-01-01). 끊겨도 조각은 남아 있어 마지막 조각만 다시 보내면 된다.
- 끊기면 2를 다시 부르고 `received`에 없는 조각만 보낸다.

### owner 이상이 부르는 함수

| 함수 | 인자 | `result`와 부가 필드 |
| --- | --- | --- |
| `op_paper_take_down` | `p_token_hash bytea`, `p_paper bigint`, `p_down boolean`, `p_reason text` | `taken_down`, `restored`, `unchanged`, `reason_required`, `not_found` |

- `p_down`이 참이면 어느 상태에서든 내린다. 거짓이면 내린 것을 `draft`로 되돌린다. 두 가지 모두 이유가 있어야 한다. `p_down`이 비면 `22023`이다.
- 남의 댓글은 `web_paper_comment_delete`, 내린 것은 `web_paper_delete`로 지운다.

## DB 기계의 명령

root가 돌린다. 파일은 명령이 읽어서 DB에 넣는다. 사이트를 거치지 않지만 같은 함수가 확인한다. 끝나면 `ssc-db-files.service`를 돌린다. 이미 돌고 있으면 기다렸다가 다시 돌린다. 명령이 0으로 끝나면 파일이 열린다.

```bash
sudo bash /opt/ssc-db/deploy/papers.sh add <열쇠> --owner <Slack_ID> --fields paper.json \
  [--pdf a.pdf] [--page a.webp] [--thumbnail b.webp] [--state draft|members|public] [--plan]
sudo bash /opt/ssc-db/deploy/papers.sh picture <이름> <파일.webp> --alt-ko <글> --alt-en <글> [--plan]
```

- `<열쇠>`는 운영자가 정하는 이름이다. 같은 열쇠로 다시 돌리면 같은 Paper를 고친다. 같은 내용이면 모두 `unchanged`다. `paper.json`은 `p_fields`와 같다.
- `--owner`는 올린 부원이 된다. 이미 있는 Paper의 올린 부원은 바뀌지 않고, 다른 사람을 적으면 멈춘다.
- 한 번의 명령은 한 트랜잭션이다. 하나라도 틀리면 아무것도 바뀌지 않는다. `--plan`은 쓰고 되돌리므로 같은 줄을 보여 준다.
- 사진의 너비와 높이는 파일에서 읽는다. EXIF나 XMP가 있는 WebP는 거절한다.

## 정상 흐름·장애·충돌·복구

- 잠그는 순서는 부원, Paper, `_lock_records`다. 파일을 붙이는 함수는 `_lock_records`를 지나므로, `files.py`가 지우는 동안 같은 파일이 다시 쓰여도 잃지 않는다.
- 답을 받지 못한 요청은 그대로 다시 보낸다. 지우기만 두 번째에 `not_found`다.
- 부원이 비활성이 되어도 공개한 Paper와 댓글은 남는다. 내리려면 owner 이상이 내린다.
- 옛 덤프로 돌아가면 [SPEC-0004](./0004-records.md)의 순서가 Paper의 파일도 되살린다. 백업에 없는 파일은 `ready`가 거짓으로 남는다. 올린 부원이 같은 파일을 다시 올리면 된다.

## 수락 기준

증거는 `tests/test_papers.py`다. 번호가 테스트 옆에 있다. 20은 두 곳에 있고, 21과 22는 `tests/test_files.py`, 23과 24는 `tests/test_papers_cli.py`다. 운영 DB에서 확인한 것은 아니다.

| ID | Given / When | Then |
| --- | --- | --- |
| 01 | 네 상태의 Paper를 방문자, 부원, 올린 부원, owner가 목록, 하나, 파일로 본다. 끝난 세션으로도 본다 | 규칙 1의 표와 같다. 세 함수가 같은 답을 한다. 끝난 세션은 방문자와 같다 |
| 02 | 하나씩 채우며 공개한다 | 모자란 것이 `missing`에 그대로 온다. 다 있으면 `updated`다 |
| 03 | 공개한 것의 제목, 저자, 날짜를 비운다 | `incomplete`이고 바뀌지 않는다 |
| 04 | 만드는 요청을 두 번 보낸다. 두 번째에는 고친 글이 있다 | Paper는 하나고 고친 글이 저장된다 |
| 05 | 칸마다 상한과 그다음 값, 틀린 모양을 보낸다. 열쇠를 빼고 보낸다 | 상한까지 되고 나머지는 `bad_request`와 그 `field`다 |
| 06 | 남이 고치고, 올리고, 공개하고, 지운다. owner도 한다 | `not_found`다. owner는 내리기만 된다 |
| 07 | owner가 내린다. 올린 부원이 공개한다. owner가 되돌린다. 부원이 내린다 | `taken_down`이고 이유가 올린 부원에게 보인다. 되돌리면 공개할 수 있다. 부원은 `42501`이다 |
| 08 | 네 상태에서 지운다. 내린 것을 owner가 지운다 | `draft`와 `taken_down`만 `deleted`다 |
| 09 | 방문자와 비활성 부원이 댓글을 읽고 쓴다 | 글도 수도 오지 않는다. 쓰면 `42501`이다 |
| 10 | 댓글과 답글을 단다. 답글의 답글, 다른 Paper의 댓글에 답글, 임시 저장에 댓글을 단다 | 한 단계로 온다. 나머지는 `not_found`다. 올린 부원의 것에 `by_owner`가 있다 |
| 11 | 쓴 사람, 남, 올린 부원, owner가 댓글을 지운다. 답글이 있는 것도 지운다 | 쓴 사람과 owner만 된다. 글이 DB에 없다. 답글이 있으면 빈 자리가 남고, 답글까지 지우면 없어진다 |
| 12 | 새 댓글을 하나 읽고, 답글을 쓰고, 모두 읽는다. 남이 읽음으로 바꾼다 | 수가 그만큼 준다. 남이 하면 그대로다 |
| 13 | 하루에 101번째 댓글, 51번째 Paper | `limit_reached`다 |
| 14 | 파일을 조각으로 보낸다. 순서를 바꾸고, 다시 보내고, 끊었다가 잇는다 | 마지막에 `saved`고, 저장소의 내용이 보낸 것과 같다. `received`가 맞다 |
| 15 | 내용이 다른 조각, 크기가 다른 조각, base64가 아닌 글, PDF가 아닌 파일, 촬영 정보가 든 WebP | `wrong_content`, `bad_request`, `wrong_type`, `has_metadata`다. 저장소에 남는 것이 없다 |
| 16 | 활동 기록에만 있는 파일의 해시를 적는다 | 내용을 다 보내야 붙는다. `web_file`은 그 전까지 `not_found`다 |
| 17 | 상한보다 1바이트 큰 파일, 200 MiB를 넘는 파일. 같은 부원이 동시에 올린다 | `too_large`, `storage_full`이다. 동시에 해도 넘지 않는다. 지운 Paper의 파일도 디스크를 기다리는 동안 1 GiB에 든다 |
| 18 | 하루가 지난 조각이 있는 채로 다른 부원이 올린다 | 옛 조각이 없어진다 |
| 19 | 사이트의 사진과 공개 Paper, 부원만 보는 Paper의 파일을 `web_file`로 묻는다 | `public`이 참, 참, 거짓이다. 방문자에게 뒤의 것은 `not_found`다 |
| 20 | Paper의 파일을 `files.py`가 놓는다. 바꾼다. 지운다 | 셋 다 nginx가 읽는 `0640`이다. 새 파일이 놓일 때까지 전의 것이 보인다. 남이 보기 전에 바꾼 것은 공개한 뒤에 보이지 않는다. 쓰지 않으면 디스크와 백업에서 나간다 |
| 21 | 같은 파일을 활동 기록, 다른 Paper, 사이트의 사진이 쓴다. 하나씩 뺀다. 기록을 통째로 내린다 | 마지막으로 쓰는 것이 없어질 때까지 남는다. 작게 만든 그림도 원본과 함께 남는다 |
| 22 | owner가 그 파일을 내린다 | 디스크에서 나가고, Paper에서 보이지 않고, 다시 올리면 `withdrawn`이다. 그 파일이 바꾼 전의 파일도 돌아오지 않는다 |
| 23 | `papers.sh add`를 `--plan`, 그냥, 다시, 고쳐서 돌린다. 틀린 파일로 돌린다 | 미리보기는 같은 줄을 보이고 DB를 바꾸지 않는다. 두 번째는 모두 `unchanged`다. 틀리면 아무것도 바뀌지 않는다 |
| 24 | `papers.sh picture`를 같은 방법으로 돌린다 | 위와 같다. 너비와 높이가 파일과 같다 |
| 25 | 공개한 Paper 300개와 한 Paper의 댓글 500개가 있는 DB에서 30번씩 부른다 | DB 안의 실행 시간 p95가 `web_papers`, `web_paper`, `web_file` 모두 100 ms 이하다 |

권한은 `tests/test_contract.py`가 본다. nginx를 지나는 조각과 명령, 백업은 `deploy/test.sh`가 본다.

## rollout·rollback·관측

- rollout: [SPEC-0001](./0001-club-record-db.md)의 순서를 따른다. migration과 `deploy/`가 바뀌므로 책임자의 단추가 아니라 `install.sh`로 설치한다. DB를 먼저, 사이트를 나중에 올린다.
- rollback: 새 migration과 함수 파일로 고친다. 급하면 적용 전의 덤프로 복구한다. **`0013`을 적용한 DB에 `0013`이 없는 커밋을 놓지 않는다.** 그 커밋의 `files.py`는 Paper와 사이트의 사진이 쓰는 파일을 모르고 디스크와 백업에서 모두 지운다. `push.sh`는 DB가 더 새것이면 코드를 바꾸기 전에 멈춘다. 다른 방법으로 코드를 놓을 때는 `ssc-db-files.timer`와 `ssc-db-backup.timer`를 먼저 끈다.
- 관측: `op_history`의 `papers`, `ssc-db-files.service`의 기록.
