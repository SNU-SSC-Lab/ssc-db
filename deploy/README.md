# DB 기계에 설치하기

**동아리의 DB 기계에는 이 폴더의 스크립트로 설치하지 않는다.** 설치는 `ssc-infra`의 `machines/db-vm/deploy.sh`, 접속을 여닫는 것은 `machines/db-vm/access.sh`다. `deploy.sh`는 적어 둔 커밋만 보내고, 다른 설치가 도는 동안에는 멈춘다. `push.sh`와 `set-pg-access.sh`를 직접 쓰는 것은 시험 기계에서뿐이다.

`deploy/install.sh`는 DB 기계 한 대에 PostgreSQL 16, 강화된 PostgREST, `nginx` 리버스 프록시(`127.0.0.1:8080`)를 설치하고, 이 체크아웃의 migration과 함수를 적용한다. 활동 기록의 파일을 디스크에 두고 서명한 주소로 준다. Rocky Linux 9와 10에서 시험한다.

## 시험 기계에 설치한다

이 저장소의 클론에서 실행한다. `<ssh host>`는 DB 기계에 들어가는 SSH 이름이고, 그 계정은 암호 없이 sudo를 쓸 수 있어야 한다.

```bash
bash deploy/push.sh <ssh host>            # HEAD를 보낸다
bash deploy/push.sh <ssh host> <commit>   # 다른 커밋을 보낸다
```

`push.sh`는 그 커밋의 파일을 기계에 다 받은 뒤에 `/opt/ssc-db`와 바꾼다. 전송이 끊기면 예전 파일이 그대로 남는다. 바꾸기 전에 그 커밋의 실행기로 `--plan`을 돌린다. DB에 적용한 migration을 모르는 옛 커밋이거나 DB가 답하지 않으면 아무것도 바꾸지 않고 멈춘다. 까닭은 [SPEC-0007](../SPEC/0007-papers.md)의 rollback에 있다. 그다음 기계에서 `sudo bash /opt/ssc-db/deploy/install.sh`를 실행한다. 설치와 확인이 끝나면 커밋 ID를 `/opt/ssc-db/DEPLOYED_COMMIT`에 적는다. 기계에는 git이 없어도 된다.

끝에 확인마다 한 줄(`ok` 또는 오래된 백업 시 `WARN`)이 찍히고 `installed:`로 시작하는 줄이 나온다.

같은 명령을 다시 실행해도 된다. 이미 맞는 것은 건드리지 않고 서비스를 다시 시작하지 않는다. 새 migration이 있으면 적용한다. `functions/`의 함수는 매번 다시 넣고, PostgREST가 스키마를 다시 읽게 한다.

설치가 중간에 끊겼으면 같은 명령을 다시 실행한다. PostgREST의 실행 파일, 서비스 정의, 비밀키 가운데 하나가 바뀌었는데 재시작하지 못하고 끝났다면 다음 실행이 재시작한다.

## 확인한다

```bash
# 설치된 PostgREST와 nginx에 읽기 요청을 보내고 백업 신선도(48시간), 시간 제한, sshd의 설정, 파일의 주소와 타이머를 확인한다
# 파일이 하나라도 있으면 nginx가 그 파일을 읽는지도 본다. SELinux가 막으면 여기서 드러난다
sudo /opt/ssc-db/.venv/bin/python /opt/ssc-db/deploy/verify.py

# 이 기계의 PostgreSQL과 PostgREST로 전체 테스트를 돌린다
sudo bash /opt/ssc-db/deploy/selftest.sh
```

`selftest.sh`는 임시 DB `ssc_test`와 포트 3999의 두 번째 PostgREST를 쓰고, 끝나면 지운다. 동아리 DB는 읽거나 쓰지 않는다.

`verify.py`는 읽기만 하고 세션을 만들지 않는다. `ssc-db-verify.timer`가 매일 아침 8시(KST)에 한 번 돌린다. 설치나 복구가 도는 중일 수 있으므로 10분 뒤와 30분 뒤에 다시 보고, 그때도 틀리면 `ssc-db-verify.service`가 실패로 끝난다. `ssc-infra`의 `machines/db-vm/programs.conf`에 이 타이머가 있으면 컨트롤 모듈이 그 실패를 고장으로 알린다. 백업과 파일 정리의 마지막 실행이 실패한 것은 컨트롤 모듈이 따로 알리므로 여기서는 적기만 한다. 백업이 48시간 넘게 없으면 이 확인도 실패한다. 이 확인이 없던 커밋(`d1f44b1`과 그 앞)으로 돌아갈 때는 먼저 `systemctl disable --now ssc-db-verify.timer`를 돌린다. 그대로 두면 매일 아침 실패한다. 까닭은 `journalctl -u ssc-db-verify`에 있다. 고친 뒤 `systemctl start ssc-db-verify.service`로 다시 돌리면 고장이 닫힌다.

이 확인은 기계 안에서 기계의 열쇠로 묻는다. 밖에서 들어오는 길이 막힌 것과 사이트에 적힌 열쇠가 틀린 것은 보지 못한다.

## 설치 뒤의 상태

| 무엇 | 어디에 어떻게 |
| --- | --- |
| PostgreSQL 16 | 배포판 패키지. 클러스터는 `/var/lib/pgsql/data`, 인코딩은 UTF8, 로케일은 `C.UTF-8` |
| DB `ssc` | migration과 함수는 `postgres` 시스템 사용자가 Unix 소켓으로 적용한다 |
| PostgREST | `/usr/local/bin/postgrest`, 서비스 `ssc-postgrest`, `127.0.0.1:3000` (`PGRST_OPENAPI_MODE=disabled`, 관리 포트 `127.0.0.1:3001/ready`, `MAX_ROWS=500`) |
| 로그인 역할 `ssc_rest` | 같은 이름의 시스템 사용자가 Unix 소켓으로 접속한다. `ssc_web`과 `web_anon`만 될 수 있다 (`ssc_ax`, `ssc_tcad`, `ssc_control` 불가) |
| JWT 대칭 JWKS | `/etc/ssc-db/jwt.jwks` (`0640 root:ssc_rest`), `/etc/ssc-db/postgrest.env` (`0600 root:root`, `PGRST_JWT_SECRET=@/etc/ssc-db/jwt.jwks`). 기존 평문 비밀키가 있으면 `k1`으로 무손실 변환한다. `deploy/rotate-jwt.sh`로 `SIGUSR2` 무중단 교체한다 |
| `nginx` 리버스 프록시 | `/etc/nginx/nginx.conf`(기본 80번 포트 블록 없음, `worker_processes 2`), `/etc/nginx/conf.d/ssc-db.conf`(`127.0.0.1:8080`). `ssc_db/contract.py`에 있는 `ssc_web`의 함수만 허용(`POST` 전용), `limit_req` 앞의 `X-SSC-Site-Key` 선검사(`/etc/ssc-db/nginx-site-key.map` `0640 root:nginx`), `Bearer` 형식 검사, 요청의 크기는 함수를 부를 때 256 KiB까지(파일의 조각을 받는 `web_paper_upload_part`만 3 MiB)이고 나머지는 16 KiB까지, RPC·`/healthz` 분리 `limit_req`, 사이트가 `X-SSC-Client`(방문자 주소의 해시 32글자)를 보내면 방문자마다의 한도(초당 10번, 순간 100번), 비밀 미기록 접근 로그 |
| uv | `/usr/local/bin/uv`. 가상환경 `.venv`는 체크아웃 안에 생긴다 |
| 활동 기록과 Paper의 파일 | `/srv/ssc/files` (`2750 postgres:nginx`). 부원에게 여는 파일은 `0640`, 사진의 원본은 `0600`이라 nginx도 읽지 못한다. `ssc-db-files.timer`가 1분마다 `deploy/files.py run`을 돌린다 |
| 파일 주소의 서명 열쇠 | `/etc/ssc-db/nginx-files-key.map` (`0640 root:nginx`). 사이트가 같은 열쇠를 갖는다 |
| 자동 보안 업데이트 | `/etc/dnf/automatic.conf`와 `dnf-automatic.timer`. 매일 아침 6시와 7시 사이에 보안 업데이트를 넣는다. PostgreSQL도 포함한다. 기계를 재부팅하지는 않는다 |
| 매일 하는 확인 | `ssc-db-verify.timer`. 매일 아침 8시(KST)에 `deploy/verify.py --daily`를 돌린다 |
| 시간 제한 | 사이트의 함수 하나는 8초까지(`ssc_web`의 `statement_timeout`), 봇이 함수의 답을 받고 확정하지 않은 채로는 30초까지(`ssc_ax_app`의 `idle_in_transaction_session_timeout`). 값은 `deploy/entrance_lib.py`의 `TIME_LIMITS`에 있다. 멈춘 프로그램이 쥔 잠금을 다른 사람이 끝없이 기다리지 않게 한다. nginx는 10초에 포기한다. 8초는 함수가 시작한 뒤부터 센다. 그 앞에 연결을 5초까지 기다릴 수 있어서, 아주 바쁘면 nginx가 포기한 뒤에 저장될 수 있다. 사이트는 5초에 포기하므로 "실패"라고 본 예약이 저장되어 있을 수 있다. 목록을 다시 열면 보인다. 시험 모음 전체에서 사이트의 함수 가운데 가장 오래 걸린 것은 4.2초였다 (2027-01-01, 디스크가 여러 번 멈춘 바쁜 컴퓨터에서 잼) |
| 로컬 백업 | `/var/backups/ssc-db/local` (`0700 postgres:postgres`). 매일 03:00 KST(`ssc-db-backup.timer`)에 덤프·행 수·권한 복구 대조 후 최근 14개 유지 |
| 암호화 반출 | `/var/backups/ssc-db/export` (`2750 postgres:ssc-backup` setgid, 파일 `0640`). `/etc/ssc-db/backup-recipient.crt`가 있으면 인증 암호문(`.dump.cms`)과 `.sha256`을 14개 유지. 활동 기록의 파일은 `export/files/`에 암호문 하나씩(`<해시>.cms`, `<해시>.cms.sha256`)과 나간 파일의 목록 `removed` |
| 반출 전용 계정 | 시스템 사용자 `ssc-backup` (`/sbin/nologin`)과 `/etc/ssh/sshd_config.d/50-ssc-backup.conf` (`ChrootDirectory /var/backups/ssc-db`, `ForceCommand internal-sftp -R`, 공개키 `/etc/ssh/authorized_keys/ssc-backup`) |

PostgREST와 uv의 버전과 체크섬은 `install.sh` 맨 위에 있다. `tests/test_deploy_pins.py`가 개발 스택(`dev/run.sh`)과 같은 버전인지 확인한다.

- 처음 설치한 직후에는 DB 비밀번호가 없다. 접속은 모두 Unix 소켓의 peer 인증이다. 80, 3000, 3001, 5432, 8080 모두 기계 밖에서 닿지 않는다.
- `set-pg-access.sh`를 돌리면 정해 준 기계에만 5432가 열리고, 그 로그인에는 비밀번호가 생긴다. 나머지 포트는 그대로 닫혀 있다.
- PostgREST는 `ssc_ax`, `ssc_tcad`, `ssc_control`이 될 수 없다. ax-server, TCAD 에이전트, 컨트롤 모듈의 기계 담당은 PostgreSQL 연결로 자기 함수를 부른다 ([ADR-0001](../ADR/0001-sql-functions-are-the-contract.md)).

## JWT 비밀키 무중단 교체 (`deploy/rotate-jwt.sh`)

```bash
# 현재 활성 kid 확인 (비밀 값은 출력하지 않음)
sudo bash /opt/ssc-db/deploy/rotate-jwt.sh show-kids

# 새 키 추가 후 SIGUSR2로 무중단 반영 (기존 키와 새 키 동시 허용)
sudo bash /opt/ssc-db/deploy/rotate-jwt.sh add --out-key-file /root/new-jwt.b64

# 사이트 환경변수 교체 뒤 예전 키 제거 (SIGUSR2)
sudo bash /opt/ssc-db/deploy/rotate-jwt.sh prune --keep k2
```

## PostgreSQL TLS 1.3 원격 접근과 부원 명단 관리

기본 설치(`deploy/install.sh`)는 PostgreSQL을 로컬 유닉스 소켓으로만 열어 둔다. 사설망에서 `ax-server`(`ssc_ax_app` → `ssc_ax`)나 TCAD 에이전트(`ssc_tcad_app` → `ssc_tcad`)가 `5432`로 붙을 때만 아래 스크립트로 명시된 인터페이스와 클라이언트 `/32` IP만 연다.

```bash
# 1. TLS 인증서·개인키 배치 (0644/0640 root:postgres). PostgreSQL이 이미 ssl=on이면 재시작 없이 reload 후 지문 확인
sudo bash /opt/ssc-db/deploy/set-certificate.sh /path/to/server.crt /path/to/server.key

# 2. 역할별 hostssl /32 접근과 scram-sha-256 로그인 역할 설정 (매 실행마다 활성 호출자 플래그를 모두 전달)
#    첫 생성이나 --rotate-*-password 시에만 --*-password-out <파일>에 0600으로 비밀번호를 기록한다.
sudo bash /opt/ssc-db/deploy/set-pg-access.sh \
  --ax-listen-ip <DB_AX_IP> --ax-client-ip <AX_CLIENT_IP> --ax-password-out /root/ax-app.pw \
  --tcad-listen-ip <DB_TCAD_IP> --tcad-client-ip <TCAD_CLIENT_IP> --tcad-password-out /root/tcad-app.pw

# 3. 유닉스 소켓 peer 인증으로 부원 명단 관리 (명단 파일은 Git에 넣지 않음; 개인정보는 표준 입력으로만 전달)
#    TSV 열: slack_user_id<TAB>email<TAB>display_name[<TAB>linux_account[<TAB>role[<TAB>division[<TAB>generation]]]]
sudo bash /opt/ssc-db/deploy/members.sh import --plan < roster.tsv
sudo bash /opt/ssc-db/deploy/members.sh import < roster.tsv
sudo bash /opt/ssc-db/deploy/members.sh list              # 이름·단계·서버 계정·분과·기수·활성·Google 연결
sudo bash /opt/ssc-db/deploy/members.sh list --full       # 이메일·Slack ID 포함
sudo bash /opt/ssc-db/deploy/members.sh set U0MEM01 --account ssc02 --role member --active yes
sudo bash /opt/ssc-db/deploy/members.sh set U0MEM01 --unlink-google   # Google 계정을 새로 만든 부원
```

- `members.sh import`는 한 트랜잭션이다. 한 줄이라도 틀리면 아무것도 바꾸지 않고 줄 번호와 이유만 출력한다(줄 내용·이메일·이름 미출력). `--plan`은 실제로 쓰고 되돌리므로 등록할 때와 같은 줄을 보여 준다. 빈 칸은 지금 값을 그대로 둔다. 같은 파일을 두 번 넣으면 두 번째는 모두 `unchanged`다. 파일에 없는 부원은 건드리지 않고, 비활성인 부원(`active=no`)을 다시 활성으로 만들지 않는다.
- 처음 넣는 명단에는 `superadmin`이 한 명 이상 있어야 한다. 단계가 둘이던 DB를 올리면 `operator`는 `owner`가 되고 superadmin이 없다. 그때는 `members.sh set <Slack_ID> --role superadmin`을 먼저 한다.
- `--unlink-google`은 "이미 다른 Google 계정에 연결된 이메일"이라고 나오는 부원에게 쓴다. 세션이 끝나고, **다음에 그 이메일로 로그인하는 Google 계정이 연결된다.** 본인이 새 계정을 만든 것이 맞는지 먼저 묻는다.
- `members.sh`는 사이트와 Slack의 단추가 부르는 것과 같은 함수를 부른다. 규칙은 [SPEC-0001](../SPEC/0001-club-record-db.md)에 있다. `member_events`에는 `cli:<실행한 Linux 계정>`으로 남는다.
- `set-pg-access.sh`는 `conf.d/ssc-pg-access.conf` (`ssl = on`, `ssl_min_protocol_version = 'TLSv1.3'`, `password_encryption = 'scram-sha-256'`), 역할별 `/32` `hostssl`만 허용하고 나머지 TCP를 전부 `reject`하는 `pg_hba.conf`, `/etc/sysctl.d/60-ssc-db-nonlocal-bind.conf` (`net.ipv4.ip_nonlocal_bind = 1`)을 선언적으로 관리한다. 부팅 시 사설망 주소가 아직 없어도 PostgreSQL이 정상 기동하고, 주소가 붙는 순간 재시작 없이 원격 TLS 연결을 받는다.
- 같은 플래그로 다시 실행하면 비밀번호를 바꾸지 않고 PostgreSQL도 재시작하지 않는다. 설정은 언제나 다시 읽게 하므로, 중간에 끊긴 실행은 같은 명령을 다시 돌리면 끝난다. 듣는 주소가 바뀌었을 때만 재시작한다. 재시작·리로드·TLS 1.3 핸드셰이크에 실패하면 이전 설정으로 자동 되돌린다.
- `ssc_ax_app`과 `ssc_tcad_app`은 각각 `ssc_ax`와 `ssc_tcad`의 `LOGIN INHERIT` 멤버이며 직접 표·함수 권한을 가지지 않는다. `deploy/backup_lib.py`의 권한 불변식과 `tests/test_contract.py`가 `ssc_db/contract.py`로 이를 유지한다.

## 새 기수를 넣는다

활동 기록은 날짜로 기수를 정한다([SPEC-0004](../SPEC/0004-records.md)). 새 기수가 시작하면 admin이 한 줄을 넣는다. 시작한 날을 고치면 기록의 기수가 바로 바뀐다.

```bash
sudo -u postgres psql -d ssc -c "insert into ssc.generations (number, started_on) values (3, '2027-03-01')"
sudo -u postgres psql -d ssc -c "update ssc.generations set started_on = '2027-03-02' where number = 3"
```

## 활동 기록의 파일

파일이 디스크에 놓이고 지워지는 규칙, 주소에 서명하는 방법, `removed`의 모양은 [SPEC-0004](../SPEC/0004-records.md)에 있다. 사람이 할 일은 아래뿐이다.

```bash
# 다음 1분을 기다리지 않고 지금 돌린다. 실패하면 이유를 본다
sudo systemctl start ssc-db-files.service
sudo journalctl -u ssc-db-files.service -n 20
```

| 실패의 말 | 할 일 |
| --- | --- |
| `came with another content and is wanted again` | 없다. 다음 밤에 다시 온다. 밤마다 나오면 보내는 쪽의 잘못이다 |
| `file(s) wait in the database: 20 GB stay free` | 디스크를 늘리거나 비운다. 파일은 DB에서 기다린다 |
| `is not on the disk`, `is damaged`, `is neither on the disk nor in` | 백업에서 그 파일을 가져와 `files.py restore`를 돌린다. 아래 "파일을 복구한다"와 같다 |
| `the database does not know it` | 옛 덤프로 돌아간 뒤에 나온다. `files.py restore`를 돌린다. 그 뒤에도 나오면 암호문이 없는 파일이다. 인증서를 확인한다 |

- **사이트에 서명 열쇠를 준다.** `/etc/ssc-db/nginx-files-key.map`의 64자를 사이트의 환경변수로 옮긴다. 열쇠를 바꾸려면 이 파일을 지우고 `install.sh`를 돌린 뒤 사이트를 고친다. 그사이에는 파일이 열리지 않는다. 전에 만든 주소도 열리지 않는다.
- **SELinux가 켜져 있으면** `install.sh`가 `/srv/ssc/files`에 `httpd_sys_content_t` 라벨을 붙인다. 라벨이 없으면 nginx가 `/srv` 아래를 읽지 못한다. 라벨을 적는 명령 `semanage`가 없으면 패키지 `policycoreutils-python-utils`를 설치한다.
- 백업의 인증서를 바꿔도 이미 만든 암호문은 그대로다. 옛 개인키를 함께 보관한다. 새 인증서로 모두 다시 만들려면 먼저 `files.py run --compare`가 0으로 끝나는지 본다. 상한 파일은 지금의 암호문이 하나뿐인 성한 사본이다. 그다음 `export/files/`의 `.cms`와 `.cms.sha256`을 지운다.

## 포스터와 사이트의 사진을 넣는다

규칙과 `paper.json`의 모양은 [SPEC-0007](../SPEC/0007-papers.md)에 있다. 파일은 root만 읽을 수 있는 곳에 두어도 된다. 원본과 사진은 Git에 넣지 않는다.

```bash
# 먼저 --plan으로 본다. 아무것도 바뀌지 않는다
sudo bash /opt/ssc-db/deploy/papers.sh add first-poster --owner U0MEM01 --fields paper.json \
  --pdf poster.pdf --page page.webp --thumbnail thumbnail.webp --state public --plan
sudo bash /opt/ssc-db/deploy/papers.sh picture program-study study.webp --alt-ko "세미나실의 부원들" --alt-en "Members in a seminar room" --plan
```

- `--plan`을 빼면 넣고, `ssc-db-files.service`를 돌려 바로 열리게 한다. 같은 명령을 다시 돌리면 모두 `unchanged`다. `add` 뒤의 이름이 같으면 같은 Paper를 고친다.
- `has_metadata`는 그림에 촬영 정보가 있다는 뜻이다. `webpmux -strip exif a.webp -o b.webp`로 빼고, `xmp`도 같은 방법으로 뺀다.

## 백업과 복구 대조

`ssc-db-backup.timer` (`Persistent=true`)가 매일 03:00 KST(+ 최대 10분 무작위 지연)에 `ssc-db-backup.service` (`TimeoutStartSec=30min`)를 실행한다. 서비스는 `postgres` 사용자로 `deploy/backup.sh`를 돌린다. 먼저 `deploy/files.py run --compare`가 활동 기록의 파일을 정리하고 모두 다시 읽어 DB의 목록과 견준다. 20분이 지나면 멈춘다. 이것이 실패해도 덤프는 만들고, 서비스는 실패로 끝난다. 그다음 `pg_export_snapshot()`과 `pg_dump --format=custom --lock-wait-timeout=10s --snapshot=...`으로 한 시점의 `.dump`, 표별 행 수·migration·`DEPLOYED_COMMIT` 목록(`.counts`), 체크섬(`.sha256`)을 숨겨진 스테이징 디렉터리에 기록한다. 이어서 `deploy/restore-check.sh`가 `flock`으로 직렬화한 임시 DB에 복구해 행 수·migration·스키마 권한·표 권한 0건·RLS(정책 0건)·함수 권한·`ALTER DEFAULT PRIVILEGES`를 대조한 뒤에만 `/var/backups/ssc-db/local/`로 옮긴다.

- 덤프에는 디스크를 기다리는 파일의 조각(`ssc.file_parts`, `ssc.paper_upload_parts`)이 없다. `.counts`에는 0행으로 적는다.
- 다른 DB(`SSC_DB_NAME`)를 백업하거나 `files` 폴더가 없는 곳(`SSC_DB_BACKUP_EXPORT_DIR`)으로 반출하면 활동 기록의 파일은 건드리지 않는다.
- 내용·체크섬·행 수·migration 검사 실패 또는 복구 중단(종료 코드 1) 시 미검증 덤프 묶음을 `/var/backups/ssc-db/local/failed/`로 격리하고 이전 정상 덤프를 건드리지 않는다(`failed/`는 손상뿐 아니라 중간에 끊긴 검사 결과도 포함한다).
- 내용 검사는 통과했으나 권한 불변식만 실패하면(종료 코드 20) 데이터 보존을 위해 덤프를 `local/`에 남기고 이전 덤프 정리를 건너뛴 채 실패로 끝난다.
- 모두 통과하면 방금 쓴 파일을 제외한 오래된 덤프를 정리해 최근 14개를 남긴다.
- `ssc-db-backup.service`나 `ssc-db-files.service`의 마지막 실행이 실패했으면 `deploy/verify.py`가 알린다.
- `deploy/verify.py`는 기존 백업 묶음이 48시간 넘게 갱신되지 않았거나 미래 시각으로 찍혀 있으면 실패로 알린다(`--require-backup`은 덤프 부재도 실패 처리, `install.sh`가 부르는 `--warn-stale-backup`은 배포를 막지 않도록 경고만 출력).

```bash
# 즉시 1회 백업과 복구 대조 실행
sudo systemctl start ssc-db-backup.service

# 백업 신선도(48시간)를 포함한 상태 확인
sudo /opt/ssc-db/.venv/bin/python /opt/ssc-db/deploy/verify.py --require-backup

# 특정 덤프 파일만 수동 복구 대조
sudo -u postgres bash /opt/ssc-db/deploy/restore-check.sh /var/backups/ssc-db/local/ssc-db-YYYYMMDDTHHMMSSZ.dump
```

## 암호화 반출과 읽기 전용 SFTP 경계

`/etc/ssc-db/backup-recipient.crt` (`0644 root:root`, 공개 인증서만 배치, 개인키는 이 기계에 두지 않음)가 있으면 `deploy/backup.sh`는 내용 검사를 통과한 덤프를 `/var/backups/ssc-db/export/` 안에서 직접 임시 파일로 인증 암호화(`openssl cms -encrypt -binary -aes-256-gcm -outform DER`)하고 `0640` 권한으로 `ssc-db-YYYYMMDDTHHMMSSZ.dump.cms`와 `.dump.cms.sha256`(마지막)을 원자적으로 배치한다. 공개 인증서가 없으면 `export/`를 비워 평문 반출을 막는다.

- `export/`는 `2750 postgres:ssc-backup` setgid이므로 `postgres`가 `ssc-backup` 그룹에 들지 않아도 새 파일이 그룹 `ssc-backup`을 물려받는다.
- `50-ssc-backup.conf`는 `ssc-backup` 계정을 `/var/backups/ssc-db` chroot 안의 `internal-sftp -R`(읽기 전용, `DisableForwarding yes`)로 제한해 `/export/` 조회·다운로드만 허용하고 `/local/`, 쓰기, 삭제, 셸, 모든 포트·소켓 포워딩을 거절한다.

## 재해 복구 (`deploy/restore.sh`)

새 기계에서는 먼저 `deploy/install.sh`로 PostgreSQL, PostgREST, 역할(`ssc_web`, `ssc_ax`, `ssc_tcad`, `ssc_control`, `web_anon`, `ssc_rest`)을 세운 뒤 `deploy/restore.sh`를 실행한다(`restore.sh`는 역할을 새로 정의하지 않고 없으면 `install.sh`를 먼저 실행하라고 알린 뒤 멈춘다).

1. 운영 DB `ssc`를 먼저 지우지 않는다. 새 스테이징 DB `ssc_restore_<시각>_<pid>` (`UTF8`, `C.UTF-8`, `template0`)에 `pg_restore --exit-on-error --single-transaction`으로 복구한다. 덤프 손상이나 오류 시 운영 `ssc`와 `ssc-postgrest`는 그대로 남고 임시 스테이징 DB만 삭제된다.
2. 스테이징 DB에서 체크아웃의 `migrations/`와 스키마 버전을 대조한다. 체크아웃에 없는 **더 새 migration**이 든 덤프는 교체 전에 거절한다. 형제 `.sha256`과 `.counts`가 있으면 덤프 파일의 해시·행 수·migration·`DEPLOYED_COMMIT`을 확인한다(체크아웃과 `DEPLOYED_COMMIT`이 다르더라도 migration이 호환되면 안내만 출력하고 진행한다. 형제 파일이 없으면 생략 사실을 출력한다). 더 오래된 덤프면 스테이징 DB에 밀린 migration을 먼저 적용한다. 함수는 덤프의 것을 쓰지 않고 체크아웃의 `functions/`를 언제나 다시 넣는다. 체크아웃에 없는 함수가 덤프에 있으면 교체 전에 멈춘다. 그다음 전체 권한 불변식을 검사한 뒤 **교체 전에 스테이징 DB에서 `TRUNCATE TABLE ssc.sessions`**로 과거 세션을 비운다. 이어서 `after-restoration.sql`이 고장, 예약, 보드, 부원의 일의 번호를 지금 시각의 초로 올린다. 봇은 자기가 마지막으로 읽은 번호보다 큰 것만 알리므로, 덤프의 번호로 이어 가면 새 일이 조용히 지나간다. 기계의 마지막 보고 시각도 지금으로 옮겨서, 살아 있는 기계를 '응답 없음'으로 알리지 않는다.
3. 검증을 통과한 뒤에만 `ssc-postgrest`를 멈춘다. 그다음 지금의 `ssc`로 `files.py run --only-withdrawn`을 돌려, owner가 방금 내린 파일까지 디스크에서 지우고 `removed`에 적는다. 지금의 `ssc`가 쓰지 않는 파일은 덤프가 쓸 수 있으므로 남긴다. 적지 못하면 DB를 바꾸지 않고 멈춘다. 지금의 `ssc`가 고칠 수 없게 망가졌으면 `--live-is-broken`을 준다. 이때는 마지막으로 `files.py`가 돈 뒤에 내린 파일이 돌아올 수 있으므로 사이트에서 다시 내린다. 그다음 단일 트랜잭션으로 기존 `ssc`를 `ssc_old_<시각>`으로 보존하면서 스테이징 DB를 `ssc`로 교체한다(`--replace` 없이 기존 `ssc`가 있으면 거절, 동시 실행은 `flock -n`으로 즉시 거절). 교체 직후 옛 DB 이름과 끝날 때 남아 있는 모든 `ssc_old_*` 목록을 출력하고 `deploy/install.sh`로 PostgREST 재시작과 `deploy/verify.py`를 마무리한다.
4. 덤프에는 JWT 비밀키(`/etc/ssc-db/jwt.jwks`)와 사이트의 키(`/etc/ssc-db/nginx-site-key.map`)가 들어 있지 않으므로 새 기계에서 `install.sh`가 새로 만든 비밀키를 시크릿 저장소와 사이트에 맞춘다. 덤프 시점 이후의 부원 비활성화·역할 변경은 운영진이 다시 적용하고, 확인이 끝나면 보존된 `ssc_old_<시각>`을 수동으로 `DROP DATABASE`한다.

```bash
# 로컬 평문 덤프로 복구
sudo bash /opt/ssc-db/deploy/restore.sh /var/backups/ssc-db/local/ssc-db-YYYYMMDDTHHMMSSZ.dump --replace

# 오프라인 개인키·인증서가 있는 관리자 기계에서 복호화(OpenSSL 3.5.7 이상 필수, CVE-2026-34182 수정 포함)
# 복호화가 성공으로 끝난 뒤 평문 SHA-256을 계산해 SSH 표준 입력으로 DB 기계에 보낸다(개인키는 DB 기계에 두지 않음).
# restore.sh - 는 --sha256 없이는 실행을 거절하며, /run/ssc-db/ 아래 0600 tmpfs 임시 파일로 받아 해시를 대조한 뒤 지운다.
umask 077
openssl cms -decrypt -binary -inform DER -recip backup-recipient.crt -inkey backup-recipient.key \
  -in ssc-db-YYYYMMDDTHHMMSSZ.dump.cms -out plain.dump \
  && sha=$(sha256sum plain.dump | awk '{print $1}') \
  && ssh <ssh host> "sudo bash /opt/ssc-db/deploy/restore.sh - --sha256 $sha --replace" < plain.dump
rm -f plain.dump

# 교체 뒤 보존된 ssc_old_<시각>으로 되돌리기 (예: ssc_old_20261227t030000z). 아래 세 줄의 시각을 모두 바꾼다.
# 두 번째 줄이 없으면 봇이 새 일을 알리지 않는다. ssc_failed_<시각>이 이미 있으면 ssc가 닫힌 채로 멈춘다
sudo systemctl stop ssc-postgrest
sudo -u postgres psql -X -v ON_ERROR_STOP=1 -d ssc_old_20261227t030000z -f /opt/ssc-db/deploy/after-restoration.sql
sudo -u postgres psql -X -v ON_ERROR_STOP=1 -d postgres <<'SQL'
alter database ssc with allow_connections false;
select pg_terminate_backend(pid, 5000) from pg_stat_activity where datname = 'ssc' and pid <> pg_backend_pid();
begin;
alter database ssc rename to ssc_failed_20261227t030000z;
alter database ssc_old_20261227t030000z rename to ssc;
commit;
SQL
sudo systemctl start ssc-postgrest
```

### 파일을 복구한다

`restore.sh`는 DB만 되돌린다. 파일은 그 뒤에 `files.py restore`가 맞춘다. DB가 쓰는 파일 가운데 없거나 상한 것을 폴더에서 채운다. 덤프 뒤에 페이지에서 뺀 파일도 덤프의 DB가 쓰면 돌아온다. 덤프 뒤에 내린 파일과 내린 기록의 파일은 돌려놓지 않는다. 암호문은 다시 만든다. 새 기계라면 사이트와 ax-server를 붙이기 전에 한다.

```bash
# 1. 개인키가 있는 관리자 기계에서 푼다. files/는 백업의 export/files/다. 이름은 해시만 남긴다
umask 077; mkdir plain
for file in files/*.cms; do
  openssl cms -decrypt -binary -inform DER -recip backup-recipient.crt -inkey backup-recipient.key \
    -in "$file" -out "plain/$(basename "$file" .cms)"
done
cp files/removed plain/    # 가장 새것. 이것이 없으면 files.py가 거절한다

# 2. DB 기계로 보내고, postgres만 읽게 한다
tar -c plain | ssh <ssh host> "sudo tar -x --no-same-owner -C /var/lib/pgsql && sudo chown -R postgres: /var/lib/pgsql/plain"

# 3. 맞춘다. 끝에 모든 파일을 견준다
ssh <ssh host> "sudo -u postgres /opt/ssc-db/.venv/bin/python /opt/ssc-db/deploy/files.py restore /var/lib/pgsql/plain"

# 4. 두 기계에서 평문 폴더를 지운다
ssh <ssh host> "sudo rm -rf /var/lib/pgsql/plain"; rm -rf plain
```

- 같은 기계에서 덤프로만 돌아갔고 디스크의 파일이 멀쩡하면 폴더 대신 `/var/backups/ssc-db/export/files`를 준다. 목록 `removed`가 그 안에 있다. 평문이 없으므로 없는 파일을 채우지는 못한다.
- DB가 쓰는데 채우지 못한 파일은 모두 이름을 말하고 1로 끝난다. 그 파일은 다시 `wanted`가 되고, Notion이나 Slack에 남아 있으면 ax-server가 다시 보낸다. 백업에 있으면 그 파일을 풀어 이 명령을 다시 돌린다. 이름 옆에 `its ciphertext is in`이 나오면 DB 기계의 그 폴더에도 암호문이 있다.
- 덤프가 모르는 파일은 디스크에서 나가고, 그 수를 화면에 말한다. 암호문은 `export/files/`에 30일 남는다.
- **틀린 덤프로 복구했으면** 맞는 덤프로 `restore.sh`를 다시 돌린다. 나간 파일은 저절로 돌아오지 않는다. `export/files/`의 암호문을 위의 1부터 풀어 폴더로 준다. 30일 안에 한다.
- **덤프 뒤에 내린 기록과 줄은 다시 보인다.** 파일만 `removed`에 남아 돌아오지 않는다. 그 기록과 줄은 owner가 사이트에서 다시 내린다.

## 이 스크립트가 하지 않는 것

- 가상머신 밖 보관처(외장 디스크 등)의 자동 수집 타이머는 이 저장소 밖에서 운영한다.
- 사이트가 PostgREST에 닿는 길을 열지 않는다. 방화벽과 SSH 방화벽 포트를 열지 않는다.
- JWT 비밀키를 사이트로 옮기지 않는다.

## 설치 스크립트를 시험한다

Docker가 필요하다.

```bash
bash deploy/test.sh                                    # Rocky 10
bash deploy/test.sh rockylinux/rockylinux:9-ubi-init   # Rocky 9
```

systemd가 도는 컨테이너에서 설치, 두 번째 실행, `selftest.sh`, 재시작 전에 끊긴 설치, `push.sh`(설치 스크립트가 없는 커밋, 끊긴 전송, 정상 전송), 재부팅, 다른 기계에서의 포트 확인을 차례로 한다. 활동 기록의 파일은 `deploy/test-files.py`가, 복구한 뒤의 봇의 알림은 `deploy/test-restoration.py`가 컨테이너 안에서 시험한다. 컨테이너 안에서는 SELinux가 꺼져 있다. 그래서 실제 기계에서는 위의 두 확인을 따로 돌린다.

### 컨트롤 모듈 전용 접속

`set-pg-access.sh`를 실행할 때마다 **유지할 모든 호출자**를 함께 지정한다. 생략한 호출자의 TCP 접속 규칙은 사라진다. 동아리의 기계에서는 이 명령을 직접 쓰지 않고, 열려 있는 길을 지켜 주는 `ssc-infra`의 `machines/db-vm/access.sh`를 쓴다. 기존 인자에 다음을 덧붙인다.

```sh
--control-listen-ip <DB_INTERNAL_IP> --control-pc-ip <PC_IP> --control-worker-ip <WORKER_IP> \
--control-listen-ip <DB_TAILNET_IP> --control-laptop-ip <LAPTOP_TAILNET_IP>
```

PC와 워커 가상머신은 가상머신과 PC 사이의 망으로, 노트북은 tailnet으로 들어온다. 그래서 `--control-listen-ip`는 여러 번 쓸 수 있다. 한 곳만 연결할 때는 해당 기계만 지정한다. 기계의 주소는 서로 달라야 한다. 다른 호출자와 같은 수신 주소는 한 번만 등록된다. 로그인은 각각 `ssc_control_pc`, `ssc_control_laptop`, `ssc_control_worker`이며 지정한 단일 주소에서만 TLS로 접속할 수 있다. 최초 실행에서만 로그인별 값을 DB 기계의 `/root/ssc-db-access/control-<기계>`에 0600으로 기록한다. 비밀번호를 바꾸려면 그 파일을 지우고 다시 실행한다. 값은 화면이나 명령줄에 출력하지 않는다. 클라이언트는 인증서 이름을 host로, 실제 주소를 hostaddr로 지정하고 verify-full을 사용한다.

DB 기계의 로컬 로그인 `ssc_control_db`는 TCP 허용 목록에 넣지 않는다. DB 관리자가 같은 이름의 전용 OS 계정과 LOGIN INHERIT 역할을 준비하고 `ssc_control` 멤버로 등록하면 기존 로컬 peer 규칙으로 접속한다. 각 기계에서 `session_user`와 해당 기계의 최근 보고 시각을 확인한다. 되돌릴 때는 다른 호출자의 기존 인자를 유지하고 컨트롤 인자만 뺀 뒤 다시 실행한다. 기존 로그인과 파일은 자동 삭제하지 않는다.
