-- Request audit log and per-member daily tool limits (SPEC-0003).
--
-- Access model (ADR-0001 / SPEC-0001):
--   * Every new table lives in schema `ssc` with RLS enabled, zero policies, and no table grants.
--   * Only `ssc_ax` may execute `ax_begin_request` and `ax_finish_request`.
--   * Migration 0002 already revoked default PUBLIC execute on new functions.
--   * No prompt/question contents are stored in `ssc.requests`.

-- ---------------------------------------------------------------- tables

create table if not exists ssc.request_limits (
  name        text primary key check (name ~ '^[a-z][a-z0-9_]{0,63}$'),
  daily_limit int not null check (daily_limit >= 0),
  updated_at  timestamptz not null default now(),
  updated_by  text not null default 'migration:0004'
);

create table if not exists ssc.tools (
  name          text primary key check (name ~ '^[a-z][a-z0-9_]{0,63}$'),
  request_limit text not null references ssc.request_limits (name),
  operator_only boolean not null default false,
  updated_at    timestamptz not null default now(),
  updated_by    text not null default 'migration:0004'
);

create table if not exists ssc.requests (
  id          uuid primary key,
  member_id   bigint not null references ssc.members (id),
  channel     text not null check (channel in ('slack', 'mcp')),
  tool        text not null references ssc.tools (name),
  started_at  timestamptz not null default now()
              check (isfinite(started_at) and started_at < '10000-01-01T00:00:00Z'::timestamptz),
  finished_at timestamptz
              check (finished_at is null
                     or (isfinite(finished_at) and finished_at >= started_at
                         and finished_at < '10000-01-01T00:00:00Z'::timestamptz)),
  outcome     text not null default 'running'
              check (outcome in ('running', 'ok', 'error', 'timeout'))
);

create index if not exists requests_member_started_idx
  on ssc.requests (member_id, started_at desc);
create index if not exists requests_started_idx
  on ssc.requests (started_at);

alter table ssc.request_limits enable row level security;
alter table ssc.tools          enable row level security;
alter table ssc.requests       enable row level security;

revoke all on ssc.request_limits, ssc.tools, ssc.requests from public;

-- ---------------------------------------------------------------- seed rows (initial only)

insert into ssc.request_limits (name, daily_limit) values
  ('mcp', 100),
  ('ask', 10)
on conflict (name) do nothing;

insert into ssc.tools (name, request_limit, operator_only) values
  ('machine_status',     'mcp', false),
  ('my_reservations',    'mcp', false),
  ('reserve',            'mcp', false),
  ('cancel_reservation', 'mcp', false),
  ('notion_search',      'mcp', false),
  ('github_repo',        'mcp', false),
  ('slack_search',       'mcp', false),
  ('ask_bot',            'ask', false)
on conflict (name) do nothing;

-- ---------------------------------------------------------------- AX request gate and log

create or replace function ssc.ax_begin_request(
  p_id uuid,
  p_channel text,
  p_tool text,
  p_slack_user_id text default null,
  p_linux_account text default null
)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp
as $$
declare
  v_now         timestamptz := now();
  v_slack       text := nullif(btrim(coalesce(p_slack_user_id, '')), '');
  v_linux       text := nullif(lower(btrim(coalesce(p_linux_account, ''))), '');
  v_member      ssc.members;
  v_tool        record;
  v_existing    ssc.requests;
  v_day_start   timestamptz;
  v_day_end     timestamptz;
  v_used        int;
  v_inserted_id uuid;
begin
  if p_id is null
     or p_channel is null or p_channel not in ('slack', 'mcp')
     or p_tool is null or btrim(p_tool) = ''
     or ((v_slack is null) = (v_linux is null)) then
    return jsonb_build_object('result', 'bad_request');
  end if;

  -- Lock the member row first so concurrent requests from the same member serialize
  -- cleanly on daily quota checks and same-ID retries.
  if v_slack is not null then
    select * into v_member from ssc.members where slack_user_id = v_slack for update;
  else
    select * into v_member from ssc.members where linux_account = v_linux for update;
  end if;

  if v_member.id is null then
    return jsonb_build_object('result', 'not_found');
  end if;
  if not v_member.active then
    return jsonb_build_object('result', 'inactive');
  end if;

  select t.name, t.request_limit, t.operator_only, l.daily_limit
    into v_tool
    from ssc.tools t
    join ssc.request_limits l on l.name = t.request_limit
   where t.name = p_tool;

  if not found then
    return jsonb_build_object('result', 'unknown_tool');
  end if;
  if v_tool.operator_only and v_member.role <> 'operator' then
    return jsonb_build_object('result', 'forbidden');
  end if;

  -- Idempotency check runs before quota check so retrying a request that already consumed
  -- the last slot returns `repeat` (even while outcome = 'running') instead of `rate_limited`.
  select * into v_existing from ssc.requests where id = p_id;
  if v_existing.id is not null then
    if v_existing.member_id = v_member.id
       and v_existing.channel = p_channel
       and v_existing.tool = p_tool then
      return jsonb_build_object(
        'result', 'repeat',
        'outcome', v_existing.outcome,
        'finished_at', v_existing.finished_at
      );
    end if;
    return jsonb_build_object('result', 'id_taken');
  end if;

  -- Opportunistic 90-day retention pruning (bounded to 100 rows per call, lock-free across callers).
  delete from ssc.requests
   where id in (
     select r.id
       from ssc.requests r
      where r.started_at < v_now - interval '90 days'
      order by r.started_at asc
      limit 100
        for update skip locked
   );

  -- Daily boundary is midnight Asia/Seoul (KST).
  v_day_start := date_trunc('day', v_now at time zone 'Asia/Seoul') at time zone 'Asia/Seoul';
  v_day_end   := (date_trunc('day', v_now at time zone 'Asia/Seoul') + interval '1 day') at time zone 'Asia/Seoul';

  select count(*)::int into v_used
    from ssc.requests r
    join ssc.tools t on t.name = r.tool
   where r.member_id = v_member.id
     and t.request_limit = v_tool.request_limit
     and r.started_at >= v_day_start
     and r.started_at < v_day_end;

  if v_used >= v_tool.daily_limit then
    return jsonb_build_object(
      'result', 'rate_limited',
      'limit_group', v_tool.request_limit,
      'used', v_used,
      'limit', v_tool.daily_limit,
      'resets_at', v_day_end
    );
  end if;

  insert into ssc.requests (id, member_id, channel, tool, started_at, outcome)
  values (p_id, v_member.id, p_channel, p_tool, v_now, 'running')
  on conflict (id) do nothing
  returning id into v_inserted_id;

  if v_inserted_id is null then
    select * into v_existing from ssc.requests where id = p_id;
    if v_existing.id is not null
       and v_existing.member_id = v_member.id
       and v_existing.channel = p_channel
       and v_existing.tool = p_tool then
      return jsonb_build_object(
        'result', 'repeat',
        'outcome', v_existing.outcome,
        'finished_at', v_existing.finished_at
      );
    end if;
    return jsonb_build_object('result', 'id_taken');
  end if;

  return jsonb_build_object(
    'result', 'ok',
    'member_id', v_member.id,
    'limit_group', v_tool.request_limit,
    'used', v_used + 1,
    'limit', v_tool.daily_limit,
    'resets_at', v_day_end
  );
end $$;

create or replace function ssc.ax_finish_request(p_id uuid, p_outcome text)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp
as $$
declare
  v_req ssc.requests;
  v_end timestamptz;
begin
  if p_id is null or p_outcome is null or p_outcome not in ('ok', 'error', 'timeout') then
    return jsonb_build_object('result', 'bad_request');
  end if;

  select * into v_req from ssc.requests where id = p_id for update;
  if v_req.id is null then
    return jsonb_build_object('result', 'not_found');
  end if;
  if v_req.finished_at is not null or v_req.outcome <> 'running' then
    return jsonb_build_object(
      'result', 'unchanged',
      'outcome', v_req.outcome,
      'finished_at', v_req.finished_at
    );
  end if;

  v_end := greatest(clock_timestamp(), v_req.started_at);
  update ssc.requests
     set finished_at = v_end,
         outcome = p_outcome
   where id = v_req.id;

  return jsonb_build_object(
    'result', 'ok',
    'outcome', p_outcome,
    'finished_at', v_end
  );
end $$;

-- ---------------------------------------------------------------- privileges

revoke execute on function ssc.ax_begin_request(uuid, text, text, text, text),
                           ssc.ax_finish_request(uuid, text)
  from public;

grant execute on function ssc.ax_begin_request(uuid, text, text, text, text),
                          ssc.ax_finish_request(uuid, text)
  to ssc_ax;
