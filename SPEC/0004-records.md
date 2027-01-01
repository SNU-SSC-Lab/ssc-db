# SPEC-0004 · 활동 기록의 사본

- Status: Draft
- Related RFC / ADR: [ADR-0001](../ADR/0001-sql-functions-are-the-contract.md), [SPEC-0001](./0001-club-record-db.md)
- Owner: 저장소 책임자

## 사용자 시나리오·범위·제외 범위

- ax-server가 매일 밤 Notion과 고른 Slack 채널을 읽어 새것과 바뀐 것을 DB에 보낸다. 지난 대화와 문서는 admin이 한 번에 넣는다. 부원은 사이트에서 훑거나 자기 AI에게 물어 찾는다. 대화는 사이트의 목록에 나오지 않는다. owner 이상은 사본을 내리고, 팀의 대회가 끝난 날을 정한다.
- 범위: 표 열 개(`migrations/0006_records.sql`)와 함수 열두 개. 읽는 함수는 `functions/records.sql`, 출처를 열고 닫는 함수는 `functions/record_sources.sql`, 기록 하나를 저장하는 함수는 `functions/record_copies.sql`, owner의 함수는 `functions/record_changes.sql`에 있다. 파일을 디스크에 놓고 지우고 암호문을 만드는 `deploy/files.py`와, 서명한 주소로 파일을 주는 nginx도 이 문서의 범위다.
- 제외: 암호문을 다른 기계로 가져가는 스크립트, Notion과 Slack을 읽는 프로그램, 사이트의 화면.

| 말 | 뜻 |
| --- | --- |
| 출처 | 기록이 온 곳 하나. Notion DB 하나, Slack 채널 하나, 한 번에 넣은 묶음 하나가 각각 출처다 |
| 기록 | 화면에서 한 줄이 되는 것. 세션 하나, 프로젝트 하나, 대화 하루치 하나가 각각 기록이다 |
| 내리기 | 사본을 지우고 다시 복사되지 않게 하는 일 |
| 줄인 사진 | 촬영 위치와 시각을 지운 작은 WebP. 사진은 이것만 보여 준다 |

## 규칙

1. **어느 부원이 보는지는 `_can_read` 하나가 정한다.** 봇에게서 대화를 빼는 것만 규칙 2가 더한다. 읽는 함수 넷이 모두 `_readable_records`를 지나고, 이 함수가 출처마다 `_can_read`를 묻는다. 출처에 팀이 없거나 팀의 끝난 날이 오늘이거나 지났으면 활성 부원 모두가 본다. 그래서 이름이 없는 `team`은 없는 것으로 읽지 않고 `bad_request`로 거절한다. 끝난 날이 비어 있으면 그 팀과 owner 이상만 본다.
2. **Slack에서 물으면 활성 부원 모두가 볼 수 있는 기록만 나온다.** 묻는 사람이 owner여도 같다. 봇의 답은 채널에 있는 모두가 읽기 때문이다. **대화(`chat`)는 끝난 것도 나오지 않는다 (2027-01-01).** 찾기, 읽기, 이어진 기록의 이름에서 모두 빠진다. 봇이 찾은 글은 답을 쓰는 외부 AI 회사로 가는데, 사람들은 그럴 줄 모르고 대화했기 때문이다.
3. **볼 수 없는 기록과 없는 기록은 같은 답 `not_found`다.** 이어진 기록도 볼 수 있는 것만 이름이 나온다.
4. **끝난 날 뒤의 대화는 저장하지 않는다.** 끝난 날을 정하거나 출처를 끝난 팀에 묶으면 그 뒤의 하루치를 그 자리에서 지운다. 글과 파일이 모두 없는 하루치도 지운다.
5. **내린 것은 다시 들어오지 않는다.** 기록과 줄은 원본의 ID로, 파일은 내용의 해시로 막는다. 묶음을 통째로 뺐다가 같은 `source_id`로 다시 넣어도 그대로다. 줄은 앞뒤 빈칸을 뺀 글로 견주고 해시만 남긴다. 사진을 내리면 줄인 사진이 같은 다른 사진도 함께 내린다. 기록 전체를 내리면 그 파일도 내린다. 다른 기록이나 Paper, 사이트의 페이지([SPEC-0007](./0007-papers.md))가 같은 파일이나 같은 사진을 보여 주면 그 파일은 남긴다.
6. **목록을 받지 못한 밤에는 "사라졌다"는 표시를 하지 않는다.** `ax_close_source`가 목록과 문제 가운데 하나만 받는다.
7. **팀은 그 Slack 채널에 지금 있는 사람이다.** 그래서 팀이 없는 `slack` 출처와 한 팀의 두 번째 `slack` 출처는 `bad_request`다. 명단에 없는 Slack ID는 저장하지 않는다.
8. **쓰는 함수는 한 번에 하나씩 돈다.** 모두 `_lock_records`를 먼저 부른다. 파일의 조각만 그 파일의 행을 잠근다.
9. **기수는 팀에 적힌 값, 출처에 적힌 값, 날짜 순으로 정한다.** 볼 때 계산하므로 `generations`를 고치면 바로 맞는다. 1기는 시작한 날을 모르므로 `-infinity`다. 팀의 기수는 그 팀을 적은 출처가 기수를 말할 때마다 바뀐다.
10. **찾기는 제목과 본문에 그 말이 들어 있는지 본다.** 영문은 대소문자를 가리지 않는다. 색인은 없다. 찾을 글을 소문자로 바꾼 칸 `words`를 기록의 행 안에 둔다. 이 칸이 없으면 5,000건을 찾는 데 100 ms를 넘는다 (측정, 2026-12-29).
11. **대화는 사이트의 목록에서 뺀다 (2026-12-31).** 종류가 `chat`인 기록은 `web_records`의 목록, 수, 찾기에 owner에게도 나오지 않는다. owner 이상은 `p_kind = 'chat'`으로 대화만 볼 수 있다. 줄을 내리려면 봐야 하기 때문이다. 부원이 그렇게 물으면 빈 목록이다. **읽을 권한은 그대로다.** PC에서 물으면(`p_place = 'pc'`) `ax_find_records`와 `ax_read_record`는 대화도 찾고, `web_record`는 읽을 수 있는 사람 모두에게 대화를 열어 준다. 그래서 AI가 준 주소가 열린다. 진행 중인 팀의 팀원도 자기 팀의 대화를 찾기와 주소로만 본다. 빼는 종류는 `_kinds_left_out` 한 곳에 있다.

## 데이터·권한 계약

- 표는 `generations`, `teams`, `team_members`, `sources`, `records`, `files`, `record_files`, `file_parts`, `withdrawals`, `record_events`다. 모두 RLS를 켜고 정책은 두지 않는다. 어떤 역할에도 표 권한을 주지 않는다.
- `withdrawals`는 내린 기록과 내린 줄이다. 기록의 행이 지워져도 남는다. 내린 파일은 `files.withdrawn_at`에 적는다.
- `files`의 행은 사본의 목록이다. 줄인 사진도 파일이라 자기 행이 있고, 원본의 `view_sha256`이 그것을 가리킨다. `stored_at`은 디스크에 놓인 때다. 이 문서의 함수는 `stored_at`을 바꾸지 않고, 쓰는 기록이 없어진 파일의 행도 지우지 않는다. `deploy/files.py`가 한다. **`withdrawn_at`이 있는 행은 `files.py`도 지우지 않는다.** 내린 파일을 막는 것이 이 행뿐이다.
- `file_parts`는 디스크로 가는 길에 있는 조각이다. 조각의 크기를 더한 값이 `files.bytes`에 닿으면 다 온 것이다.
- `record_events`에는 내린 것, 끝난 날, 통째로 뺀 출처를 한 줄씩 넣는다. 글의 내용은 적지 않는다. 운영자는 `op_history`로 읽는다([SPEC-0001](./0001-club-record-db.md)). `action`은 `record_withdrawn`, `line_withdrawn`, `file_withdrawn`, `team_ended_on`, `source_dropped`다.

### 기록의 JSON

```json
{
  "source_id": "notion:<페이지 ID>",
  "kind": "session",
  "title": "3주차 세미나",
  "happened_on": "2026-11-20",
  "division": "Circuit Design",
  "fields": {"Session Type": "Weekly Research Seminar", "Day": "Friday"},
  "related": ["notion:<프로젝트 페이지 ID>"],
  "body": "# 이번 주 내용\n- 타이밍 분석",
  "url": "<Notion 페이지 주소>",
  "edited_at": "2026-11-21T02:10:00Z",
  "files": [
    {"key": "<주소의 해시>", "name": "party.jpg", "caption": null, "sha256": "<64자>", "bytes": 4210331,
     "media_type": "image/jpeg", "view": {"sha256": "<64자>", "bytes": 119000}, "problem": null}
  ]
}
```

- `kind`는 `session`, `project`, `progress`, `notice`, `solved`, `photos`, `archive`, `chat`, `document` 가운데 하나다.
- `division`, `url`, `edited_at`, `caption`은 비어도 된다. 나머지 열쇠는 모두 있어야 한다. `url`은 `https://`로 시작한다.
- 파일에는 `sha256`이나 `problem` 가운데 하나만 있다. `problem`은 `too_big`, `link_only`, `unreadable`이다. 이때 `bytes`는 원본의 크기이고 몰라도 된다.
- `media_type`은 소문자이고 뒤에 `;`로 붙는 값이 없다.
- DB가 이미 아는 파일은 `bytes`, `media_type`, `view`를 비워도 된다.
- 그림에 `view`가 없으면 사이트에서 열리지 않는다. 나중에 `view`를 보내면 그때부터 열린다.
- `source_id`는 전체에서 하나다. Notion 페이지만 다른 Notion 출처로 옮겨 갈 수 있다. 그 밖에 다른 출처의 `source_id`를 보내면 `bad_request`다.

### 거절하는 글

제목, `fields`, 본문, 파일 이름, 설명에 아래가 있으면 `personal_data`이고 아무것도 저장하지 않는다. ax-server가 먼저 지우므로, 거기서 지우는 모양이 이 모양을 모두 덮어야 한다. 식의 원본은 `_has_personal_data`다.

| 무엇 | 모양 |
| --- | --- |
| 이메일 | `글자@글자.영문 두 자 이상`. `git@` 뒤에 주소가 오는 것도 걸린다 |
| 전화번호 | `010`, `011`, `016`부터 `019`로 시작하는 번호. 사이에 `-`, `–`, `.`, 빈칸이 세 개까지 있거나 없다. 앞자리는 괄호에 들어 있어도 된다. 지역 번호와 `070`은 사이가 있을 때만. `+82`로 시작해도 같다. 여덟 자리가 넘는 0과 1만의 줄, 소수점 뒤의 숫자는 번호로 보지 않는다 |
| 토큰 | Slack, GitHub, GitLab, Notion, AWS, Google, Tailscale의 앞머리, `sk-`로 시작하는 열쇠, JWT, 개인키의 첫 줄 |
| Slack 사용자 표시 | `<@` |
| Notion 사용자 ID | `fields`의 값 전체가 UUID 모양일 때. 줄표가 없어도 같다 |

## 파일이 놓이는 곳

```text
/srv/ssc/files/                         2750 postgres:nginx
  3f/3f9a…c2                            파일 하나. 이름은 내용의 SHA-256, 폴더는 앞 두 글자
/var/backups/ssc-db/export/files/       2750 postgres:ssc-backup
  3f9a…c2.cms                           위 파일의 암호문
  3f9a…c2.cms.sha256                    암호문의 해시. 마지막에 놓이므로, 이것이 있으면 암호문이 다 있다
  removed                               나간 파일의 목록
```

디스크에 쓰는 것은 `deploy/files.py` 하나다. 1분마다 돌고, 매일 덤프를 뜨기 전에 한 번 더 돈다. 한 번에 하나만 돌고, 뒤의 것은 기다린다.

| 차례 | 하는 일 |
| --- | --- |
| 0. 먼저 지운다 | 2를 한 번 먼저 한다. 받는 일이 오래 걸리거나 실패해도 내린 파일이 남지 않게 하려는 것이다 |
| 1. 받는다 | 다 온 조각을 잇고 SHA-256을 이름과 견준다. 같으면 디스크에 놓고 조각을 지운다. 다르면 조각을 지운다. 그러면 그 파일이 다시 `wanted`다 |
| 2. 지운다 | 내린 파일과 어느 기록도, Paper도, 사이트의 페이지도 쓰지 않는 파일을 디스크와 `export/files/`에서 지우고 `removed`에 적는다 |
| 3. 암호문을 만든다 | 덤프와 같은 방법(`openssl cms`, AES-256-GCM)으로 만든다. 만들기 전에 해시를 다시 잰다. 상한 파일로는 만들지 않고 실패로 알린다 |
| 4. 견준다 | 매일 한 번만 한다. 모든 파일을 다시 읽어 DB의 목록과 견준다. 없거나, 상했거나, DB가 모르는 파일이 있으면 실패로 끝난다. 아무것도 고치지 않는다 |

- **어디서 죽어도 다음 실행이 끝낸다.** 할 일을 DB와 디스크에서 찾아내므로, 어디까지 했는지를 따로 적지 않는다. 파일을 디스크에 놓은 뒤에만 `stored_at`을 적고, 지울 때는 `stored_at`을 먼저 비운다.
- **0으로 끝나면 할 일을 다 한 것이다.** 문제가 있으면 이름을 말하고 1로 끝난다. 끝까지 돌지 못했으면 1보다 큰 값이다.
- **사진의 원본은 nginx가 읽지 못한다.** 원본에는 찍은 곳과 때가 남아 있을 수 있다. 그래서 `web_record`가 보여 주지 않는 파일은 `0600`이고 나머지는 `0640`이다. Paper와 사이트의 페이지가 쓰는 그림은 촬영 정보가 없는 것만 들어오므로 `0640`이다([SPEC-0007](./0007-papers.md)). 사이트가 실수로 원본의 주소에 서명해도 403이다. 처음에 다른 형식으로 온 파일이 나중에 그림이 되면 1분쯤 뒤에 닫힌다.
- **빈자리가 20 GB보다 적어지면 새 파일을 받지 않는다.** 실패로 알리고, 지우는 일은 계속한다. 파일은 DB에서 기다린다.
- **`removed`는 한 줄에 `<해시> <나간 날(UTC)> <까닭>`이다.** 까닭은 셋이다. `withdrawn`은 owner가 내린 것이다. 파일을 내린 것과 기록 전체를 내린 것이 모두 여기에 든다. `unused`는 페이지나 묶음이 빼서 어느 기록도 쓰지 않게 된 것이다. `unknown`은 옛 덤프로 돌아갔을 때 DB가 모르던 것이다. 기록이 다시 쓰면 `unused`와 `unknown`의 줄은 없어진다. 백업을 보관하는 쪽은 이 목록에 적힌 지 30일이 지난 파일만 지운다.
- **`unknown`인 파일은 디스크에서만 나간다.** 암호문은 `export/files/`에 30일 더 있다. 틀린 덤프로 돌아갔을 때 이것으로 되살린다. 암호문이 없는 파일은 디스크에 남기고 실패로 알린다.
- **`removed`의 `withdrawn`은 DB보다 오래 남는다.** 옛 덤프로 돌아간 DB는 그 뒤에 내린 파일을 모른다. `files.py`는 돌 때마다 이 줄을 먼저 읽고 그 파일을 다시 내린다. `restore.sh`는 DB를 바꾸기 직전에 `files.py run --only-withdrawn`을 돌려, 방금 내린 것까지 지우고 이 목록에 적는다. 이때는 쓰지 않는 파일을 지우지 않는다. 곧 돌아올 덤프가 쓸 수 있기 때문이다.
- **덤프에는 `file_parts`와 `paper_upload_parts`의 내용이 없다.** 디스크를 기다리는 파일이 밤마다 덤프에 들어가지 않는다. 덤프로 돌아가면 그 파일은 다시 `wanted`다.
- 어느 기록도 쓰지 않게 된 파일은 행이 없어진다. 그 뒤에 다른 기록이 해시만 보내면 `bad_request`이므로, 보내는 쪽은 `ax_open_source`를 다시 부른다.

### 서명한 주소

부원의 브라우저는 파일을 사이트가 아니라 DB 기계의 nginx에서 바로 받는다. 사이트가 주소에 서명하고 nginx가 확인한다. nginx는 누가 여는지 모른다. 주소를 가진 사람은 기한까지 그 파일을 열 수 있으므로, **사이트는 그 부원에게 `web_record`가 `can_open`을 참으로 준 파일에만, 1시간까지의 주소를 만든다.**

```text
/files/<sha256>?name=<이름>&type=<형식>&expires=<기한>&signature=<서명>
```

| 칸 | 값 |
| --- | --- |
| `sha256` | `web_record`의 `sha256` |
| `name` | 저장할 때의 이름. UTF-8을 `%XX`로 적는다. 그대로 두는 글자는 `A-Z a-z 0-9 - . _ ~`뿐이다. JavaScript의 `encodeURIComponent`는 `!'()*`를 그대로 두므로 이 다섯도 바꾼다 |
| `type` | `web_record`의 `media_type` |
| `expires` | 1970년부터 센 초 |
| `signature` | `<열쇠> <기한> /files/<sha256> <형식> <이름> <열쇠>`를 빈칸 하나로 이은 글의 MD5. base64url로 적고 끝의 `=`는 뺀다. 기한, 형식, 이름은 주소에 적힌 글자 그대로다. 열쇠는 `/etc/ssc-db/nginx-files-key.map`에 있다 |

같은 서명을 만드는 Python은 `ssc_db/file_link.py`다. 아래 예로 확인한다. 이름은 `3주차 발표 (1).pdf`다.

```text
열쇠  0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef
주소  /files/b3cc0475bb78a5026098858e9889acf666d31062d513d303314eca31d36e72f2?name=3%EC%A3%BC%EC%B0%A8%20%EB%B0%9C%ED%91%9C%20%281%29.pdf&type=application/pdf&expires=1800000000&signature=3_E_I7qxDTrqTn2nN2WCpQ
```

| 답 | 언제 |
| --- | --- |
| 200, 206 | PDF와 WebP는 브라우저에서 열린다. 나머지는 `type`이 무엇이든 `application/octet-stream`으로 내려받는다. HTML과 SVG 속의 스크립트가 돌지 않게 하려는 것이다 |
| 403 | 서명이 없거나 주소의 어느 칸이든 서명한 것과 다르다. 이름에 바꾸지 않은 글자가 있다. 사진의 원본이다. nginx에 열쇠가 없다 |
| 404 | 디스크에 없다. 내린 파일은 1분쯤 뒤에 404가 된다 |
| 405 | `GET`과 `HEAD`가 아니다 |
| 410 | 기한이 지났다 |
| 429 | 파일의 요청이 너무 많다. 이 한도는 `/rpc/`의 한도와 따로 센다. 서명이 틀린 요청은 세지 않는다 |

## 함수 계약

모든 함수는 `result`가 든 JSON 하나를 답한다. `web_`과 `op_`의 첫 인자는 세션 토큰의 해시다. 세션이 없으면 `42501`이고, `op_`는 owner 이상이 아니면 `42501`이다.

| 함수 | 인자 | `result`와 부가 필드 |
| --- | --- | --- |
| `ax_open_source` | `(p_source jsonb, p_linux_account text default null)` | `ok`(`records`, `withdrawn`, `participants`, `ended_on`), `wrong_kind`, `forbidden`, `bad_request` |
| `ax_save_record` | `(p_source text, p_record jsonb, p_participants jsonb default '{}')` | `created`, `updated`, `unchanged`, `removed`(네 답 모두 `wanted`), `withdrawn`, `after_end`, `personal_data`, `not_found`, `bad_request` |
| `ax_save_file_part` | `(p_sha256 text, p_part int, p_parts int, p_content bytea)` | `ok`, `not_wanted`, `bad_request` |
| `ax_close_source` | `(p_source text, p_seen text[] default null, p_problem text default null, p_people text[] default null)` | `ok`(`gone`, `back`), `not_found`, `bad_request` |
| `ax_drop_source` | `(p_source text, p_linux_account text)` | `dropped`(`records`, `files`), `not_import`, `forbidden`, `not_found` |
| `ax_find_records` | `(p_asker text, p_place text, p_words text, p_kind text default null, p_generation int default null)` | `ok`(`records` 10건까지), `not_a_member`, `bad_request` |
| `ax_read_record` | `(p_asker text, p_place text, p_record bigint)` | `ok`(`web_record`의 필드와 `cut`), `not_found`, `not_a_member` |
| `web_records` | `(p_token_hash bytea, p_generation int default null, p_kind text default null, p_words text default null, p_page int default 1)` | `ok`(`generation`, `generations`, `kinds`, `total`, `left_out`, `records` 30건까지, `copied_at`, `teams`) |
| `web_record` | `(p_token_hash bytea, p_record bigint)` | `ok`(`id`, `kind`, `title`, `happened_on`, `generation`, `division`, `fields`, `body`, `files`, `related`, `url`, `gone`, `copied_at`), `not_found` |
| `op_withdraw` | `(p_token_hash bytea, p_record bigint, p_sha256 text, p_line text, p_reason text)` | `withdrawn`, `already`, `reason_required`, `not_found` |
| `op_end_team` | `(p_token_hash bytea, p_team text, p_ended_on date)` | `updated`(`removed`는 지운 하루치의 수), `unchanged`, `in_future`, `not_found` |
| `op_days_after` | `(p_token_hash bytea, p_team text, p_day date)` | `ok`(`days`), `in_future`, `not_found` |

- **`ax_open_source`.** `p_source`는 `{"name", "kind", "title", "generation", "team": {"name", "ended_on"}}`이다. `kind`는 `notion`, `slack`, `import`다. `generation`과 `team`은 비어도 된다. `import`는 admin 이상의 서버 계정이 필요하다. `ended_on`은 `import`만 보낼 수 있고, 팀이 처음 생길 때만 쓰인다. `ok`의 `records`는 `source_id`, `edited_at`, `copied_at`, `complete`, `files`(`key`, `sha256`)다. `complete`가 거짓이면 아직 오지 않은 파일이나 `unreadable`인 파일이 있으므로 다시 읽는다. `withdrawn`은 내린 기록의 `source_id`이고 읽지 않아도 된다. 출처의 이름은 바꿀 수 없다. 같은 채널을 다른 이름으로 열면 한 팀의 두 번째 채널이라서 `bad_request`다.
- **`ax_save_record`.** `p_participants`는 `{"<출처와 사람을 해시한 64자>": 번호}`다. 이미 아는 짝을 다시 보내도 된다. 번호가 이미 다른 사람의 것이거나 그 사람의 번호가 다르면 `bad_request`다. 거절된 기록과 함께 온 번호는 저장되지 않는다. `wanted`는 아직 오지 않은 파일과 줄인 사진의 해시다.
- **`ax_save_file_part`.** 조각 번호는 1부터 센다. 조각은 8 MB까지다. 조각이 다 온 뒤에 다시 보내면 `not_wanted`다.
- **`ax_close_source`.** `p_seen`은 이번에 본 모든 `source_id`이고 `p_problem`은 다 읽지 못한 이유다. 하나만 보낸다. `p_people`은 채널에 있는 사람의 Slack ID다. `slack` 출처만 보낼 수 있다. 비우면 팀을 그대로 둔다.
- **`ax_find_records`와 `ax_read_record`.** `p_place`가 `pc`면 `p_asker`는 서버 계정이고 `slack`이면 Slack ID다. 찾은 기록에는 말의 앞뒤 300자가 `excerpt`로 온다. 읽은 본문은 2만 자까지이고 더 있으면 `cut`이 참이다. `files`는 이름만 온다.
- **`web_records`.** `p_generation`을 비우면 지금 기수다. `p_kind`를 비우면 `left_out`에 있는 종류를 뺀 모두다. `left_out`은 목록에서 빼는 종류이고 누구에게나, 무엇을 물어도 `["chat"]`이다. `generations`는 기수의 표를 그대로 읽으므로 대화만 있는 기수도 나오고, 그 기수의 목록은 비어 있다. `kinds`는 그 기수에서 이 부원이 `p_kind`로 물을 수 있는 기록의 종류다. `chat`은 owner 이상에게만, 대화가 있을 때만 나온다. `copied_at`은 밤에 복사하는 출처를 마지막으로 끝까지 읽은 때다. `teams`는 owner 이상에게만 온다.
- **`web_record`의 `files`.** `name`, `caption`, `problem`, `sha256`, `bytes`, `media_type`, `can_open`이다. 사진이면 `sha256`, `bytes`, `media_type`이 줄인 사진의 것이다. 줄인 사진이 없는 그림은 원본의 해시가 나오지만 `can_open`이 거짓이다. 내릴 때 쓰라고 준다. 한 번 그림으로 온 파일은 나중에 다른 `media_type`으로 와도 그림이다. `can_open`이 참일 때만 [주소](#서명한-주소)를 만든다. `gone`이면 원본이 없다는 뜻이고 `url`이 빈다.
- **`op_withdraw`.** 다섯 인자를 모두 보낸다. `p_sha256`은 `web_record`가 준 해시, `p_line`은 본문의 한 줄이다. 둘 다 비우면 기록 전체를 내린다. 둘 다 있거나 `p_line`이 빈칸뿐이면 `22023`이다. 되돌리는 함수는 없다.
- **`op_end_team`.** 날짜를 비우면 다시 닫는다. 지운 하루치 가운데 Slack이 더는 보여 주지 않는 날은 다시 복사되지 않는다.
- **`op_days_after`.** 그 날을 마지막 날로 정하면 지워질 하루치의 수다. 사이트가 누르기 전에 보여 준다. 아무것도 바꾸지 않는다.

## 수락 기준

증거는 `tests/test_records.py`, `tests/test_records_copying.py`, `tests/test_records_random.py`, `tests/test_records_performance.py`다. 번호가 테스트 옆에 있다. 28부터는 `tests/test_files.py`와 `tests/test_file_link.py`이고, 42부터 47까지는 설치한 컨테이너에서 도는 `deploy/test-files.py`다. 48은 `tests/test_records.py`이고 2026-12-31에 통과했다. 2026-12-29에 일회용 PostgreSQL 16과 PostgREST, Rocky 10 컨테이너에서 통과했다. 운영 DB에서 확인한 것은 아니다. 컨테이너에는 SELinux가 없으므로 nginx가 파일을 읽는지는 진짜 기계에서 `deploy/verify.py`로 확인한다.

| ID | Given / When | Then |
| --- | --- | --- |
| 01 | 기록을 저장하고 부원이 읽는다 | 보낸 값이 그대로 나온다. 이어진 기록은 있는 것만 나온다 |
| 02 | 진행 중인 팀의 하루치를 부원, 팀원, owner, admin이 네 함수로 찾고 읽는다. 팀을 오늘로 끝낸다. 다시 닫는다 | 부원만 못 본다. 끝내는 순간 보이고 닫으면 다시 안 보인다. 네 함수가 같은 답을 한다. 목록만 11의 규칙을 따른다 |
| 03 | 팀원과 owner가 Slack에서 같은 것을 묻는다 | 진행 중인 팀의 기록은 나오지 않는다 |
| 04 | 활동을 끝낸 부원, 세션이 없는 사람, 모르는 계정이 묻는다 | `42501`이나 `not_a_member`다 |
| 05 | 사진, PDF, 줄인 사진이 없는 그림, 너무 큰 파일이 붙은 기록을 읽는다 | 사진은 줄인 사진의 해시로 나온다. 디스크에 놓이기 전과 줄인 사진이 없는 그림은 `can_open`이 거짓이다 |
| 06 | 한 기수에 기록이 32건이다. 쪽, 종류, 말, 기수로 거른다 | 한 쪽에 30건이고 새것이 먼저다. `%`와 `_`는 글자로 찾는다. 팀의 목록은 owner 이상에게만 온다 |
| 07 | 기수가 팀, 출처, 날짜에 따로 적혀 있다. 기수가 시작한 날을 고친다 | 팀, 출처, 날짜 순으로 정한다. 고치면 바로 바뀐다 |
| 08 | 같은 말이 든 기록이 13건이고 본문이 3만 자다 | 새것부터 10건, 앞뒤 300자, 본문 2만 자와 `cut`이 온다 |
| 09 | 기록, 줄, 파일, 사진을 내리고 원본을 다시 저장한다 | 다시 나오지 않는다. 같은 파일은 다른 기록에서도 사라진다. 같은 사진은 모양이 다른 사본도 함께 사라진다. 기록을 내리면 그 파일은 다른 페이지로 와도 받지 않는다. 다른 기록이 보여 주던 것은 남는다 |
| 10 | 이유 없이, 없는 줄과 파일을, 부원이 내린다 | `reason_required`, `not_found`, `42501`이다. 내린 것마다 누가 왜 내렸는지 남는다 |
| 11 | 지난 날을 끝난 날로 넣는다. 끝난 팀에 출처를 묶는다 | 그 뒤의 하루치가 없어지고 저장하면 `after_end`다. 문서는 남는다. `op_days_after`가 미리 말한 수와 같다 |
| 12 | 앞날, 없는 팀, 같은 날로 끝낸다. 부원이 끝낸다 | `in_future`, `not_found`, `unchanged`, `42501`이다 |
| 13 | 같은 기록을 두 번 저장한다. 한 칸씩 바꿔 저장한다 | 두 번째는 `unchanged`이고 행 수가 같다. 바꾸면 `updated`다 |
| 14 | Notion 페이지가 다른 Notion 출처로 옮겨 간다. 묶음이 같은 ID를 보낸다 | 같은 기록의 출처만 바뀐다. 묶음은 `bad_request`다 |
| 15 | 이메일, 전화번호, 토큰, `<@`를 다섯 자리에 하나씩 넣는다. 비슷하지만 해가 없는 글도 넣는다 | 앞의 것은 모두 `personal_data`이고 저장된 것이 없다. 뒤의 것은 저장된다 |
| 16 | 모양이 틀린 기록을 저장한다 | `bad_request`이고 저장된 것이 없다 |
| 17 | 참여자의 번호를 더한다. 남의 번호를 쓴다 | 번호가 바뀌지 않는다. 겹치면 `bad_request`다 |
| 18 | 하루치의 글과 파일이 모두 없어진다 | `removed`이고 기록이 없다 |
| 19 | 파일을 조각으로 보낸다. 아는 파일을 해시만으로 다시 붙인다 | 다 올 때까지 `wanted`에 있다. 다 오면 `complete`가 참이다 |
| 20 | 번호나 크기가 틀린 조각, 아무도 찾지 않는 파일을 보낸다 | `bad_request`, `not_wanted`다 |
| 21 | 출처를 여러 모양으로 연다. 부원과 owner가 묶음을 연다 | 표의 답과 같다. 끝난 날은 새 팀을 만드는 묶음에서만 받는다 |
| 22 | 목록에 없는 기록이 있다. 다시 나타나거나 다시 저장된다. 문제만 적어 닫는다 | 표시가 붙고 떨어진다. 문제만 적으면 표시가 늘지 않는다 |
| 23 | 채널의 사람이 바뀐다 | 팀이 바로 바뀐다. 사람을 보내지 않으면 그대로다 |
| 24 | 묶음을 통째로 빼고 다시 넣는다 | 기록이 처음과 같다. 팀과 그 끝난 날은 뺄 때도 남으므로, 끝난 날을 고치려면 `op_end_team`을 쓴다. 다른 출처가 쓰는 파일은 남는다. 내린 것은 내린 그대로다. owner는 뺄 수 없다 |
| 25 | 팀을 끝내거나 줄이나 파일을 내리는 동안 저장이 겹친다 | 뒤의 것이 기다렸다가 새 규칙을 따른다. 잠금을 뺀 복사본에서는 끝난 날 뒤의 하루치가 저장된다 |
| 26 | 무작위 1,000걸음마다 한 사람이 모두 찾고 읽는다 | 느린 기준 구현과 언제나 같다 |
| 27 | 기록 5,000건(한 건 4 KB)과 파일 10,000줄이 있다 | DB 안의 실행 시간 p95가 `web_records`(첫 쪽과 마지막 쪽)와 `web_record` 100 ms, `ax_find_records`와 `ax_read_record` 200 ms, `ax_save_record` 20 ms, 8 MB 조각 1초 이하다 |
| 28 | 파일을 열한 조각으로 보낸다. 빈 파일을 보낸다. 반만 보낸다 | 다 온 것만 디스크와 `export/files/`에 놓이고 `can_open`이 참이 된다. 암호문을 풀면 같다. 다시 돌리면 아무것도 바뀌지 않는다 |
| 29 | 조각 하나를 바꿔 보낸다 | 디스크에 놓이지 않고 실패로 알린다. 다시 `wanted`이고, 제대로 보내면 놓인다 |
| 30 | 사진, 줄인 사진이 없는 그림, 줄인 그림이 있는 동영상, HTML이 붙은 기록을 저장한다. 나중에 그림이 되거나 줄인 사진이 생긴다 | `can_open`이 참인 것만 nginx가 읽는다. 나중에 바뀐 것도 다음 실행에서 따라간다 |
| 31 | 줄인 사진을 내린다. 기록 전체를 내린다. 큰 파일을 받는 동안 돌린다 | 사진과 줄인 사진이 디스크와 `export/files/`에서 없어지고 `removed`에 `withdrawn`으로 남는다. 행은 남아서 다시 받지 않는다. 새 파일을 받기 전에 없어진다 |
| 32 | 파일을 기록에서 뺀다. 다시 붙인다 | 다른 기록이나 다른 사진이 쓰면 남는다. 아니면 없어지고 `unused`로 남는다. 다시 오면 그 줄이 없어진다 |
| 33 | 빈자리가 모자라다. 받다가 오류가 난다 | 받지 않고 실패로 알린다. 지우는 일은 한다. 자리가 생기면 받는다 |
| 34 | 백업의 인증서가 없다. 상했다. 암호문이 없는 파일이 상했다 | 암호문이 없고, `export/files/`에 평문도 없다. 상했으면 실패로 알린다. 제대로 된 인증서를 두면 밀린 것을 만든다. 상한 파일의 암호문은 만들지 않는다 |
| 35 | 파일이 없어지고, 상하고, DB가 모르는 파일이 생긴다 | 견줄 때만 셋을 모두 이름으로 말하고 실패한다. 모르는 파일을 지우지 않는다 |
| 36 | 디스크를 바꾸는 일, `openssl`, SQL 하나하나의 앞에서 `files.py`를 죽이고 다시 돌린다. `restore`도 같다 | 끝까지 돈 것과 결과가 같다. 죽은 뒤에도 반만 있는 파일이 제 이름을 갖지 않고, `stored_at`이 있는 파일은 디스크에 있다 |
| 37 | 새 기계에 덤프를 복구하고 백업의 파일로 `files.py restore`를 돌린다 | 덤프 뒤에 내린 파일과 내린 기록의 파일은 돌아오지 않고, 다시 보내도 받지 않는다. 나머지는 덤프 뒤에 페이지에서 뺀 것까지 모두 돌아온다. `removed`가 없는 폴더는 거절한다 |
| 38 | 같은 기계에서 옛 덤프로 돌아간다. 틀린 덤프로 돌아갔다가 맞는 덤프로 다시 돌아간다. 폴더의 파일이 이름과 다르다 | 없거나 상한 파일을 폴더에서 채운다. DB가 쓰는데 채우지 못한 파일은 모두 이름을 말하고 다시 `wanted`로 만들고 1로 끝난다. 틀린 덤프 때문에 나간 파일은 암호문이 30일 남고, 풀어서 주면 돌아온다. 내용이 다른 파일은 놓지 않는다 |
| 39 | 파일이 오는 동안 owner가 내린다. 파일이 나가는 동안 다른 기록이 쓰기 시작한다 | 내린 파일은 남지 않는다. 쓰기 시작한 파일은 남는다 |
| 40 | 두 번째 `files.py`가 첫 번째 도중에 시작한다 | 첫 번째가 끝날 때까지 기다린다 |
| 41 | 위의 예에 서명한다. 이름에 `&`, 따옴표, 줄바꿈을 넣는다 | 예와 같다. 이름이 주소의 다른 칸을 바꾸지 못한다 |
| 42 | 서명 없이, 칸 하나를 바꿔서, 기한이 지나서, 다른 경로로, `PUT`과 `DELETE`로 연다. PDF, WebP, HTML, SVG, 사진의 원본을 연다. 열쇠의 파일이 비었다 | 위 표의 답과 같다. 한글 이름이 그대로 저장된다 |
| 43 | 틀린 주소와 맞는 주소를 초당 100번 넘게 부르면서 사이트의 함수를 부른다 | 함수는 하나도 429를 받지 않는다. 로그에 서명과 파일 이름이 없다. 거절한 원본의 주소도 없다. 디스크가 고장 났을 때만 nginx의 오류 로그에 주소가 남는다 |
| 44 | `ssc-backup`이 SFTP로 암호문을 가져간다. 파일 하나가 상한 채로 백업이 돈다 | 해시가 맞고 풀면 같다. 쓰거나 지우지 못한다. 상한 파일이 있어도 덤프가 생기고, 백업은 실패로 끝나고, `verify.py`가 알린다. 덤프에 기다리는 조각이 없다 |
| 45 | 덤프 뒤에 사진을 내린다. `restore.sh` 직전에 기록을 내린다. 그 덤프로 돌아가고 `files.py restore`를 돌린다. `files.py`가 돌지 못하는 채로 돌아간다 | 전에 받은 주소가 404다. 돌아간 뒤에도 404다. 없어진 파일은 돌아온다. 내린 것을 적지 못하면 `restore.sh`가 DB를 바꾸지 않고 멈춘다. `--live-is-broken`을 주면 무엇이 돌아올 수 있는지 말하고 계속한다 |
| 46 | 새 파일을 받아 암호문을 만들고, 모두 견준다 | 3 GB를 받는 데 10분, 20 GB를 견주는 데 3분 이하인 빠르기다. 시험에서는 268 MB로 잰다 |
| 47 | 보존된 옛 DB를 백업한다. `files` 폴더가 없는 다른 폴더로 백업한다 | 덤프가 생기고 0으로 끝난다. 디스크의 파일과 암호문은 그대로다 |
| 48 | 한 기수에 대화 31건과 세션 1건, 다른 기수에 대화만 1건이 있다. 네 사람이 목록을 종류 없이, `chat`으로, 말로 연다. 부원과 팀원이 AI로 찾고 주소를 연다 | 종류 없이 열면 모두에게 세션 1건이다. `chat`은 owner 이상에게 31건이고 부원에게는 빈 목록이다. 두 기수가 모두 나온다. 부원은 AI로 대화를 찾고 주소로 연다. 진행 중인 팀의 대화는 팀원만이다 |
| 49 | 모두가 볼 수 있는 대화와 그 대화로 이어진 세션이 있다. 부원과 owner가 PC와 Slack에서 찾고 읽는다 | PC에서는 둘 다 나온다. Slack에서는 세션만 나오고, 종류를 `chat`으로 물어도 빈 목록이다. 대화의 번호로 읽으면 `not_found`이고, 세션을 읽어도 이어진 대화의 이름이 없다 |
