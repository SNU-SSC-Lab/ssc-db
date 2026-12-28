-- Machine reservations, live usage state, and seat-free orders (SPEC-0002).
--
-- Access model (ADR-0001 / SPEC-0001):
--   * Every new table lives in schema `ssc` with RLS enabled, zero policies, and no table grants.
--   * New non-login role `ssc_tcad` executes only `tcad_*` functions.
--   * `web_*` and `op_*` remain executable only by `ssc_web`; `ax_*` only by `ssc_ax`; `_*` by none.
--   * Migration 0002 already revoked default PUBLIC execute on new functions; each public function
--     below receives an explicit GRANT EXECUTE for its prefix role only.

-- ---------------------------------------------------------------- role

do $$ begin
  create role ssc_tcad nologin;
exception when duplicate_object then null; end $$;

grant usage on schema ssc to ssc_tcad;

-- ---------------------------------------------------------------- tables

create table if not exists ssc.machines (
  id            text primary key check (id ~ '^[a-z][a-z0-9_-]{0,63}$'),
  name          text not null check (length(btrim(name)) between 1 and 200),
  open          boolean not null default true,
  closed_reason text,
  updated_at    timestamptz not null default now(),
  updated_by    text not null default 'migration:0003',
  check ((open and closed_reason is null)
         or (not open and closed_reason is not null and length(btrim(closed_reason)) between 1 and 500))
);

create table if not exists ssc.resources (
  machine_id      text not null references ssc.machines (id) on delete cascade,
  name            text not null check (name ~ '^[a-z][a-z0-9_]{0,63}$'),
  capacity        int not null check (capacity >= 0),
  per_reservation int not null check (per_reservation >= 0 and per_reservation <= capacity),
  is_window       boolean not null default false,
  sort_order      int not null default 0,
  updated_at      timestamptz not null default now(),
  updated_by      text not null default 'migration:0003',
  primary key (machine_id, name)
);

-- Stored states are only `booked` and `cancelled`.
-- In-progress (`starts_at <= now < ends_at`) and finished (`ends_at <= now`) are derived from time.
create table if not exists ssc.reservations (
  id         uuid primary key,
  machine_id text not null references ssc.machines (id),
  member_id  bigint not null references ssc.members (id),
  starts_at  timestamptz not null check (isfinite(starts_at) and starts_at < '10000-01-01T00:00:00Z'::timestamptz),
  ends_at    timestamptz not null check (isfinite(ends_at) and ends_at < '10000-01-01T00:00:00Z'::timestamptz and ends_at > starts_at),
  state      text not null default 'booked' check (state in ('booked', 'cancelled')),
  reason     text,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  unique (id, machine_id)
);
create index if not exists reservations_machine_live_idx
  on ssc.reservations (machine_id, ends_at, starts_at)
  where state = 'booked';
create index if not exists reservations_member_live_idx
  on ssc.reservations (member_id, ends_at, starts_at)
  where state = 'booked';

create table if not exists ssc.reservation_amounts (
  reservation_id uuid not null,
  machine_id     text not null,
  resource       text not null,
  amount         int not null check (amount > 0),
  primary key (reservation_id, resource),
  foreign key (reservation_id, machine_id) references ssc.reservations (id, machine_id) on delete cascade,
  foreign key (machine_id, resource) references ssc.resources (machine_id, name)
);
create index if not exists reservation_amounts_res_idx
  on ssc.reservation_amounts (reservation_id, resource) include (amount);

-- Append-only event stream for notifications and audit.
create table if not exists ssc.reservation_events (
  id             bigint generated always as identity primary key,
  at             timestamptz not null default now(),
  machine_id     text not null references ssc.machines (id),
  reservation_id uuid references ssc.reservations (id) on delete set null,
  member_id      bigint references ssc.members (id) on delete set null,
  actor          text not null,
  action         text not null,
  detail         jsonb not null default '{}'::jsonb
);

-- Latest usage snapshot per machine (overwritten on each sync with taken_at >= sampled_at).
create table if not exists ssc.machine_state (
  machine_id    text primary key references ssc.machines (id) on delete cascade,
  sampled_at    timestamptz not null check (isfinite(sampled_at) and sampled_at < '10000-01-01T00:00:00Z'::timestamptz),
  cpu_percent   numeric not null check (cpu_percent >= 0),
  ram_used_gib  numeric not null check (ram_used_gib >= 0),
  ram_total_gib numeric not null check (ram_total_gib >= 0),
  disk_free_gib numeric not null check (disk_free_gib >= 0),
  accounts      jsonb not null default '[]'::jsonb check (jsonb_typeof(accounts) = 'array'),
  seats         jsonb not null default '[]'::jsonb check (jsonb_typeof(seats) = 'array'),
  updated_at    timestamptz not null default now()
);

-- Time-series samples (~1 row/minute, 30-day retention pruned incrementally inside tcad_sync).
create table if not exists ssc.machine_samples (
  id            bigint generated always as identity primary key,
  machine_id    text not null references ssc.machines (id) on delete cascade,
  sampled_at    timestamptz not null check (isfinite(sampled_at) and sampled_at < '10000-01-01T00:00:00Z'::timestamptz),
  cpu_percent   numeric not null check (cpu_percent >= 0),
  ram_used_gib  numeric not null check (ram_used_gib >= 0),
  ram_total_gib numeric not null check (ram_total_gib >= 0),
  disk_free_gib numeric not null check (disk_free_gib >= 0),
  accounts      jsonb not null default '[]'::jsonb check (jsonb_typeof(accounts) = 'array'),
  seats         jsonb not null default '[]'::jsonb check (jsonb_typeof(seats) = 'array'),
  unique (machine_id, sampled_at)
);
create index if not exists machine_samples_machine_time_idx
  on ssc.machine_samples (machine_id, sampled_at desc);
create index if not exists machine_samples_sampled_at_idx
  on ssc.machine_samples (sampled_at);

-- Seat-free orders executed by the machine agent. linux_account is not constrained to ssc.members
-- so unknown or administrator accounts holding a window can still be ordered closed.
create table if not exists ssc.machine_orders (
  id            bigint generated always as identity primary key,
  machine_id    text not null references ssc.machines (id) on delete cascade,
  resource      text not null,
  linux_account text not null check (length(btrim(linux_account)) between 1 and 64),
  why           text not null check (why in ('my_time', 'idle')),
  ordered_by    bigint references ssc.members (id) on delete set null,
  ordered_at    timestamptz not null default now(),
  state         text not null default 'ordered'
                  check (state in ('ordered', 'warned', 'waiting', 'closed', 'withdrawn', 'gone')),
  closes_at     timestamptz check (closes_at is null or (isfinite(closes_at) and closes_at < '10000-01-01T00:00:00Z'::timestamptz)),
  updated_at    timestamptz not null default now(),
  foreign key (machine_id, resource) references ssc.resources (machine_id, name)
);
create unique index if not exists machine_orders_open_uniq
  on ssc.machine_orders (machine_id, resource, linux_account)
  where state in ('ordered', 'warned', 'waiting');

alter table ssc.machines enable row level security;
alter table ssc.resources enable row level security;
alter table ssc.reservations enable row level security;
alter table ssc.reservation_amounts enable row level security;
alter table ssc.reservation_events enable row level security;
alter table ssc.machine_state enable row level security;
alter table ssc.machine_samples enable row level security;
alter table ssc.machine_orders enable row level security;

revoke all on ssc.machines,
              ssc.resources,
              ssc.reservations,
              ssc.reservation_amounts,
              ssc.reservation_events,
              ssc.machine_state,
              ssc.machine_samples,
              ssc.machine_orders
  from public;

-- ---------------------------------------------------------------- initial seed rows
-- Seeded once in 0003 only; operators adjust capacities through op_set_resource thereafter.

insert into ssc.machines (id, name, open, closed_reason)
values ('pc', 'TCAD PC', true, null)
on conflict (id) do nothing;

insert into ssc.resources (machine_id, name, capacity, per_reservation, is_window, sort_order)
values ('pc', 'swb',        1,  1, true,  10),
       ('pc', 'sdevice',    1,  1, false, 20),
       ('pc', 'sprocess',   1,  1, false, 30),
       ('pc', 'svisual',    1,  1, true,  40),
       ('pc', 'sparallel',  1,  1, false, 50),
       ('pc', 'sde',        3,  1, true,  60),
       ('pc', 'ram_gib',   36, 36, false, 70)
on conflict (machine_id, name) do nothing;

-- ---------------------------------------------------------------- internal helpers (0 callers)

create or replace function ssc._require_member(p_token_hash bytea)
returns ssc.members
language plpgsql stable security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare me ssc.members;
begin
  me := ssc._session_member(p_token_hash);
  if me.id is null then
    raise exception 'valid session required' using errcode = '42501';
  end if;
  return me;
end $$;

create or replace function ssc._member_by_linux_account(p_linux_account text)
returns ssc.members
language sql stable security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
  select m.*
    from ssc.members m
   where m.linux_account = nullif(lower(btrim(coalesce(p_linux_account, ''))), '')
     and m.active
$$;

-- Parse a JSON timestamp string strictly: finite, explicit timezone offset or Z, year <= 9999,
-- and (unless p_allow_future is true) no more than 5 minutes ahead of p_now.
create or replace function ssc._parse_sample_ts(
  p_text         text,
  p_now          timestamptz,
  p_allow_future boolean default false
)
returns timestamptz
language plpgsql immutable security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  v_trimmed text := btrim(coalesce(p_text, ''));
  v_ts timestamptz;
begin
  if v_trimmed = '' or v_trimmed !~* '(Z|UTC|GMT|[+-][0-9]{2}(:?[0-9]{2})?)$' then
    raise exception 'timestamp requires explicit timezone' using errcode = '22023';
  end if;
  begin
    v_ts := v_trimmed::timestamptz;
  exception when others then
    raise exception 'invalid timestamp' using errcode = '22023';
  end;
  if not isfinite(v_ts) or v_ts < '1970-01-01T00:00:00Z'::timestamptz
     or v_ts >= '10000-01-01T00:00:00Z'::timestamptz then
    raise exception 'timestamp out of allowed finite range' using errcode = '22023';
  end if;
  if not p_allow_future and v_ts > p_now + interval '5 minutes' then
    raise exception 'timestamp more than 5 minutes in the future' using errcode = '22023';
  end if;
  return v_ts;
end $$;

-- Earliest moment in [p_start, p_end) where adding p_want exceeds capacity for any wanted resource.
-- Uses an O(N log N) sweep line grouping simultaneous starts and ends before the running sum.
create or replace function ssc._shortage(
  p_machine text,
  p_start   timestamptz,
  p_end     timestamptz,
  p_want    jsonb,
  p_skip    uuid default null
)
returns table (resource text, at timestamptz, missing int)
language sql stable security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
  with want as (
    select e.key as name, e.value::int as amount, c.capacity
      from jsonb_each_text(p_want) e
      join ssc.resources c on c.machine_id = p_machine and c.name = e.key
  ),
  raw_events as (
    select w.name, p_start as t, 0 as delta
      from want w
    union all
    select a.resource as name, ev.t, ev.delta
      from ssc.reservations r
      join ssc.reservation_amounts a on a.reservation_id = r.id
      join want w on w.name = a.resource
     cross join lateral (
       values (greatest(r.starts_at, p_start), a.amount),
              (r.ends_at, -a.amount)
     ) as ev(t, delta)
     where r.machine_id = p_machine
       and r.state = 'booked'
       and r.starts_at < p_end
       and r.ends_at > p_start
       and r.id is distinct from p_skip
       and ev.t < p_end
  ),
  net_events as (
    select name, t, sum(delta) as net_delta
      from raw_events
     group by name, t
  ),
  running as (
    select n.name, n.t,
           sum(n.net_delta) over (partition by n.name order by n.t) as used
      from net_events n
  )
  select r.name as resource,
         r.t as at,
         (r.used + w.amount - w.capacity)::int as missing
    from running r
    join want w on w.name = r.name
   where r.used + w.amount > w.capacity
   order by r.t, r.name
   limit 1
$$;

create or replace function ssc._my_reservations_json(p_member_id bigint, p_now timestamptz)
returns jsonb
language sql stable security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
  select coalesce(
    jsonb_agg(
      jsonb_build_object(
        'id', r.id,
        'machine', r.machine_id,
        'starts_at', r.starts_at,
        'ends_at', r.ends_at,
        'amounts', coalesce((
          select jsonb_object_agg(a.resource, a.amount)
            from ssc.reservation_amounts a
           where a.reservation_id = r.id
        ), '{}'::jsonb)
      )
      order by r.starts_at, r.id
    ),
    '[]'::jsonb
  )
  from ssc.reservations r
  where r.member_id = p_member_id
    and r.state = 'booked'
    and r.ends_at > p_now
$$;

create or replace function ssc._machines(p_me ssc.members, p_from timestamptz, p_to timestamptz)
returns jsonb
language plpgsql stable security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  v_now timestamptz := now();
  v_waiting int;
  v_machines jsonb;
begin
  if p_from is null or p_to is null
     or not isfinite(p_from) or not isfinite(p_to)
     or p_from >= '10000-01-01T00:00:00Z'::timestamptz
     or p_to >= '10000-01-01T00:00:00Z'::timestamptz
     or p_to <= p_from then
    return jsonb_build_object('result', 'bad_time');
  end if;

  select count(*)::int into v_waiting
    from ssc.reservations r
   where r.member_id = p_me.id
     and r.state = 'booked'
     and r.starts_at > v_now;

  select coalesce(
    jsonb_agg(
      jsonb_build_object(
        'id', m.id,
        'name', m.name,
        'open', m.open,
        'closed_reason', m.closed_reason,
        'resources', coalesce((
          select jsonb_agg(
            jsonb_build_object(
              'name', res.name,
              'capacity', res.capacity,
              'per_reservation', res.per_reservation
            )
            order by res.sort_order, res.name
          )
          from ssc.resources res
          where res.machine_id = m.id
        ), '[]'::jsonb),
        'state', case when ms.machine_id is null then null else jsonb_build_object(
          'sampled_at', ms.sampled_at,
          'cpu_percent', ms.cpu_percent,
          'ram_used_gib', ms.ram_used_gib,
          'ram_total_gib', ms.ram_total_gib,
          'seats', coalesce((
            with seat_rows as (
              select elem.ord,
                     elem.val->>'resource' as resource,
                     elem.val->>'linux_account' as linux_account,
                     coalesce((elem.val->>'last_used_at')::timestamptz,
                              (elem.val->>'since')::timestamptz) as last_used_at
                from jsonb_array_elements(ms.seats) with ordinality as elem(val, ord)
            ),
            seat_counts as (
              select resource, count(*)::int as used_count
                from seat_rows
               group by resource
            ),
            live_holders as (
              select r.member_id, a.resource, sum(a.amount)::int as reserved_amount
                from ssc.reservations r
                join ssc.reservation_amounts a on a.reservation_id = r.id
               where r.machine_id = m.id
                 and r.state = 'booked'
                 and r.starts_at <= v_now
                 and r.ends_at > v_now
               group by r.member_id, a.resource
            ),
            my_held as (
              select resource, count(*)::int as held_count
                from seat_rows
               where p_me.linux_account is not null
                 and linux_account = p_me.linux_account
               group by resource
            ),
            evaluated as (
              select sr.ord,
                     sr.resource,
                     sr.linux_account,
                     greatest(0, floor(extract(epoch from (v_now - sr.last_used_at)) / 60)::int) as idle_minutes,
                     (p_me.linux_account is not null and sr.linux_account = p_me.linux_account) as is_me,
                     hm.display_name as holder_display_name,
                     o.id as open_order_id,
                     o.why as open_order_why,
                     o.closes_at as open_order_closes_at,
                     (ms.sampled_at >= v_now - interval '5 minutes'
                      and p_me.linux_account is not null
                      and sr.linux_account <> p_me.linux_account
                      and coalesce(res.is_window, false)
                      and res.capacity is not null
                      and sc.used_count >= res.capacity) as base_eligible,
                     coalesce((
                       select lh.reserved_amount from live_holders lh
                        where lh.member_id = p_me.id and lh.resource = sr.resource
                     ), 0) > coalesce((
                       select mh.held_count from my_held mh where mh.resource = sr.resource
                     ), 0) as me_reserved,
                     (hm.id is not null and exists (
                       select 1 from live_holders lh
                        where lh.member_id = hm.id and lh.resource = sr.resource
                     )) as holder_reserved,
                     (v_now - sr.last_used_at >= interval '3 hours') as is_idle
                from seat_rows sr
                join seat_counts sc on sc.resource = sr.resource
                left join ssc.resources res
                  on res.machine_id = m.id and res.name = sr.resource
                left join ssc.members hm
                  on hm.linux_account = sr.linux_account
                left join ssc.machine_orders o
                  on o.machine_id = m.id
                 and o.resource = sr.resource
                 and o.linux_account = sr.linux_account
                 and o.state in ('ordered', 'warned', 'waiting')
            )
            select jsonb_agg(
              jsonb_build_object(
                'resource', ev.resource,
                'holder', case when ev.is_me then 'me' else 'other' end,
                'holder_name', case
                  when ev.is_me then p_me.display_name
                  when p_me.role = 'operator' then coalesce(nullif(ev.holder_display_name, ''), ev.linux_account)
                  else null
                end,
                'idle_minutes', ev.idle_minutes,
                'can_free', (
                  ev.open_order_id is null
                  and ev.base_eligible
                  and ((ev.me_reserved and not ev.holder_reserved) or ev.is_idle)
                ),
                'why', case
                  when ms.sampled_at < v_now - interval '5 minutes' then null
                  when ev.open_order_id is not null then ev.open_order_why
                  when ev.base_eligible and ev.me_reserved and not ev.holder_reserved then 'my_time'
                  when ev.base_eligible and ev.is_idle then 'idle'
                  else null
                end,
                'closes_at', ev.open_order_closes_at
              )
              order by ev.ord
            )
            from evaluated ev
          ), '[]'::jsonb)
        ) end,
        'reservations', coalesce((
          select jsonb_agg(
            jsonb_build_object(
              'id', r.id,
              'starts_at', r.starts_at,
              'ends_at', r.ends_at,
              'amounts', coalesce((
                select jsonb_object_agg(a.resource, a.amount)
                  from ssc.reservation_amounts a
                 where a.reservation_id = r.id
              ), '{}'::jsonb),
              'mine', (r.member_id = p_me.id),
              'name', case
                when r.member_id = p_me.id or p_me.role = 'operator' then rm.display_name
                else null
              end
            )
            order by r.starts_at, r.id
          )
          from ssc.reservations r
          join ssc.members rm on rm.id = r.member_id
         where r.machine_id = m.id
           and r.state = 'booked'
           and r.starts_at < p_to
           and r.ends_at > p_from
        ), '[]'::jsonb)
      )
      order by m.id
    ),
    '[]'::jsonb
  )
  into v_machines
  from ssc.machines m
  left join ssc.machine_state ms on ms.machine_id = m.id;

  return jsonb_build_object(
    'result', 'ok',
    'now', v_now,
    'my_waiting', v_waiting,
    'my_waiting_max', 2,
    'my_reservations', ssc._my_reservations_json(p_me.id, v_now),
    'machines', v_machines
  );
end $$;

create or replace function ssc._reserve(
  p_me        ssc.members,
  p_id        uuid,
  p_machine   text,
  p_starts_at timestamptz,
  p_ends_at   timestamptz,
  p_amounts   jsonb,
  p_actor     text
)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  v_now timestamptz := now();
  v_machine ssc.machines;
  v_existing ssc.reservations;
  v_existing_amounts jsonb;
  v_start timestamptz;
  v_waiting int;
  v_key text;
  v_val jsonb;
  v_amt int;
  v_res ssc.resources;
  v_norm_amounts jsonb := '{}'::jsonb;
  v_short record;
begin
  if p_me.id is null or not p_me.active or p_me.linux_account is null then
    return jsonb_build_object('result', 'no_account');
  end if;
  if p_id is null then
    raise exception 'p_id is required' using errcode = '22023';
  end if;

  -- Always lock the machine row first to serialize overlapping reservations and avoid deadlocks.
  select * into v_machine from ssc.machines where id = p_machine for update;
  if v_machine.id is null then
    return jsonb_build_object('result', 'not_found');
  end if;

  -- Idempotency check by caller-generated p_id before open/waiting/shortage checks.
  select * into v_existing from ssc.reservations where id = p_id;
  if v_existing.id is not null then
    select coalesce(jsonb_object_agg(a.resource, a.amount), '{}'::jsonb)
      into v_existing_amounts
      from ssc.reservation_amounts a
     where a.reservation_id = v_existing.id;

    if v_existing.member_id = p_me.id
       and v_existing.machine_id = p_machine
       and v_existing.state = 'booked'
       and v_existing.ends_at = p_ends_at
       and v_existing_amounts = p_amounts
       and (
         v_existing.starts_at = p_starts_at
         or (p_starts_at is not null
             and p_starts_at <= v_now
             and v_existing.starts_at = v_existing.created_at)
       ) then
      return jsonb_build_object('result', 'unchanged');
    end if;
    return jsonb_build_object('result', 'id_taken');
  end if;

  if not v_machine.open then
    return jsonb_build_object('result', 'closed', 'reason', v_machine.closed_reason);
  end if;

  if p_starts_at is null or p_ends_at is null
     or not isfinite(p_starts_at) or not isfinite(p_ends_at)
     or p_starts_at >= '10000-01-01T00:00:00Z'::timestamptz
     or p_ends_at >= '10000-01-01T00:00:00Z'::timestamptz
     or p_ends_at <= p_starts_at
     or p_ends_at <= v_now then
    return jsonb_build_object('result', 'bad_time');
  end if;
  v_start := greatest(p_starts_at, v_now);

  if p_amounts is null or jsonb_typeof(p_amounts) <> 'object' or p_amounts = '{}'::jsonb then
    return jsonb_build_object('result', 'out_of_range', 'resource', null);
  end if;

  for v_key, v_val in
    select key, value from jsonb_each(p_amounts) order by key
  loop
    if jsonb_typeof(v_val) <> 'number' or v_val::text !~ '^[0-9]+$' then
      return jsonb_build_object('result', 'out_of_range', 'resource', v_key);
    end if;
    if (v_val::text)::numeric < 1 or (v_val::text)::numeric > 2147483647 then
      return jsonb_build_object('result', 'out_of_range', 'resource', v_key);
    end if;
    v_amt := (v_val::text)::int;
    select * into v_res from ssc.resources where machine_id = p_machine and name = v_key;
    if v_res.name is null or v_amt > v_res.per_reservation then
      return jsonb_build_object('result', 'out_of_range', 'resource', v_key);
    end if;
    v_norm_amounts := v_norm_amounts || jsonb_build_object(v_key, v_amt);
  end loop;

  -- Serialize concurrent bookings by the same member across machines (lock order: machines -> members).
  perform 1 from ssc.members where id = p_me.id for update;
  if v_start > v_now then
    select count(*)::int into v_waiting
      from ssc.reservations r
     where r.member_id = p_me.id
       and r.state = 'booked'
       and r.starts_at > v_now;
    if v_waiting >= 2 then
      return jsonb_build_object('result', 'too_many');
    end if;
  end if;

  select * into v_short from ssc._shortage(p_machine, v_start, p_ends_at, v_norm_amounts);
  if found then
    return jsonb_build_object(
      'result', 'short',
      'resource', v_short.resource,
      'at', v_short.at,
      'missing', v_short.missing
    );
  end if;

  insert into ssc.reservations (id, machine_id, member_id, starts_at, ends_at, state, created_at, updated_at)
  values (p_id, p_machine, p_me.id, v_start, p_ends_at, 'booked', v_now, v_now);

  insert into ssc.reservation_amounts (reservation_id, machine_id, resource, amount)
  select p_id, p_machine, e.key, e.value::int
    from jsonb_each_text(v_norm_amounts) e;

  insert into ssc.reservation_events (at, machine_id, reservation_id, member_id, actor, action, detail)
  values (
    v_now, p_machine, p_id, p_me.id, p_actor, 'booked',
    jsonb_build_object('starts_at', v_start, 'ends_at', p_ends_at, 'amounts', v_norm_amounts)
  );

  return jsonb_build_object('result', 'booked');
end $$;

create or replace function ssc._cancel(p_me ssc.members, p_id uuid, p_actor text)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  v_now timestamptz := now();
  v_machine_id text;
  r ssc.reservations;
begin
  if p_id is null then
    return jsonb_build_object('result', 'not_found');
  end if;

  select machine_id into v_machine_id from ssc.reservations where id = p_id;
  if not found then
    return jsonb_build_object('result', 'not_found');
  end if;

  perform 1 from ssc.machines where id = v_machine_id for update;
  select * into r from ssc.reservations where id = p_id for update;
  if r.id is null or r.member_id <> p_me.id then
    return jsonb_build_object('result', 'not_found');
  end if;
  if r.state = 'cancelled' then
    return jsonb_build_object('result', 'unchanged');
  end if;
  if r.ends_at <= v_now then
    return jsonb_build_object('result', 'finished');
  end if;
  if r.starts_at <= v_now then
    return jsonb_build_object('result', 'started');
  end if;

  update ssc.reservations
     set state = 'cancelled', updated_at = v_now
   where id = r.id;

  insert into ssc.reservation_events (at, machine_id, reservation_id, member_id, actor, action, detail)
  values (v_now, r.machine_id, r.id, r.member_id, p_actor, 'cancelled', '{}'::jsonb);

  return jsonb_build_object('result', 'cancelled');
end $$;

create or replace function ssc._free_seat(
  p_me       ssc.members,
  p_machine  text,
  p_resource text,
  p_actor    text
)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  v_now timestamptz := now();
  v_machine ssc.machines;
  v_res ssc.resources;
  v_ms ssc.machine_state;
  v_seats_used int;
  v_me_reserved_amt int;
  v_me_held int;
  v_me_reserved boolean;
  v_target text;
  v_why text;
  v_order ssc.machine_orders;
  v_holder_member_id bigint;
begin
  if p_me.id is null or not p_me.active or p_me.linux_account is null then
    return jsonb_build_object('result', 'no_account');
  end if;

  select * into v_machine from ssc.machines where id = p_machine for update;
  if v_machine.id is null then
    return jsonb_build_object('result', 'not_found');
  end if;

  select * into v_res from ssc.resources where machine_id = p_machine and name = p_resource;
  if v_res.name is null then
    return jsonb_build_object('result', 'not_found');
  end if;

  if not v_res.is_window then
    return jsonb_build_object('result', 'not_a_window');
  end if;

  select * into v_ms from ssc.machine_state where machine_id = p_machine;
  if v_ms.machine_id is null or v_ms.sampled_at < v_now - interval '5 minutes' then
    return jsonb_build_object('result', 'no_news');
  end if;

  select count(*)::int into v_seats_used
    from jsonb_array_elements(v_ms.seats) s
   where s->>'resource' = p_resource;

  if v_seats_used = 0 or v_seats_used < v_res.capacity then
    return jsonb_build_object('result', 'free');
  end if;

  -- If this caller already has an open order on this resource, do not kick a second seat.
  select * into v_order
    from ssc.machine_orders o
   where o.machine_id = p_machine
     and o.resource = p_resource
     and o.ordered_by = p_me.id
     and o.state in ('ordered', 'warned', 'waiting')
   order by o.ordered_at asc, o.id asc
   limit 1;
  if v_order.id is not null then
    return jsonb_build_object('result', 'already_ordered', 'closes_at', v_order.closes_at);
  end if;

  select coalesce(sum(a.amount), 0)::int
    into v_me_reserved_amt
    from ssc.reservations r
    join ssc.reservation_amounts a on a.reservation_id = r.id
   where r.machine_id = p_machine
     and r.member_id = p_me.id
     and r.state = 'booked'
     and r.starts_at <= v_now
     and r.ends_at > v_now
     and a.resource = p_resource;

  select count(*)::int
    into v_me_held
    from jsonb_array_elements(v_ms.seats) s
   where s->>'resource' = p_resource
     and s->>'linux_account' = p_me.linux_account;

  v_me_reserved := (v_me_reserved_amt > v_me_held);

  -- Priority 1 (my_time): caller holds a live reservation exceeding their held seats; pick the
  -- oldest unused seat held by another unreserved account that has no open order yet.
  if v_me_reserved then
    select s->>'linux_account'
      into v_target
      from jsonb_array_elements(v_ms.seats) s
      left join ssc.members hm on hm.linux_account = (s->>'linux_account')
     where s->>'resource' = p_resource
       and (s->>'linux_account') <> p_me.linux_account
       and not exists (
         select 1
           from ssc.machine_orders o
          where o.machine_id = p_machine
            and o.resource = p_resource
            and o.linux_account = (s->>'linux_account')
            and o.state in ('ordered', 'warned', 'waiting')
       )
       and not (hm.id is not null and exists (
         select 1
           from ssc.reservations r
           join ssc.reservation_amounts a on a.reservation_id = r.id
          where r.machine_id = p_machine
            and r.member_id = hm.id
            and r.state = 'booked'
            and r.starts_at <= v_now
            and r.ends_at > v_now
            and a.resource = p_resource
       ))
     order by coalesce((s->>'last_used_at')::timestamptz, (s->>'since')::timestamptz) asc,
              (s->>'linux_account') asc
     limit 1;
    if v_target is not null then
      v_why := 'my_time';
    end if;
  end if;

  -- Priority 2 (idle): pick the oldest unused seat held by another account idle >= 3h with no open order.
  if v_target is null then
    select s->>'linux_account'
      into v_target
      from jsonb_array_elements(v_ms.seats) s
     where s->>'resource' = p_resource
       and (s->>'linux_account') <> p_me.linux_account
       and not exists (
         select 1
           from ssc.machine_orders o
          where o.machine_id = p_machine
            and o.resource = p_resource
            and o.linux_account = (s->>'linux_account')
            and o.state in ('ordered', 'warned', 'waiting')
       )
       and v_now - coalesce((s->>'last_used_at')::timestamptz, (s->>'since')::timestamptz) >= interval '3 hours'
     order by coalesce((s->>'last_used_at')::timestamptz, (s->>'since')::timestamptz) asc,
              (s->>'linux_account') asc
     limit 1;
    if v_target is not null then
      v_why := 'idle';
    end if;
  end if;

  if v_target is null then
    select * into v_order
      from ssc.machine_orders o
     where o.machine_id = p_machine
       and o.resource = p_resource
       and o.state in ('ordered', 'warned', 'waiting')
     order by o.ordered_at asc, o.id asc
     limit 1;
    if v_order.id is not null then
      return jsonb_build_object('result', 'already_ordered', 'closes_at', v_order.closes_at);
    end if;
    return jsonb_build_object('result', 'not_allowed');
  end if;

  insert into ssc.machine_orders (machine_id, resource, linux_account, why, ordered_by, ordered_at, state, updated_at)
  values (p_machine, p_resource, v_target, v_why, p_me.id, v_now, 'ordered', v_now)
  returning * into v_order;

  select id into v_holder_member_id from ssc.members where linux_account = v_target;

  insert into ssc.reservation_events (at, machine_id, reservation_id, member_id, actor, action, detail)
  values (
    v_now, p_machine, null, v_holder_member_id, p_actor, 'seat_free_ordered',
    jsonb_build_object(
      'order_id', v_order.id,
      'resource', p_resource,
      'linux_account', v_target,
      'why', v_why,
      'requester_member_id', p_me.id
    )
  );

  return jsonb_build_object('result', 'ordered', 'closes_at', v_order.closes_at);
end $$;

-- ---------------------------------------------------------------- website: reservations (`ssc_web`)

create or replace function ssc.web_machines(p_token_hash bytea, p_from timestamptz, p_to timestamptz)
returns jsonb
language plpgsql stable security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare me ssc.members;
begin
  me := ssc._require_member(p_token_hash);
  return ssc._machines(me, p_from, p_to);
end $$;

create or replace function ssc.web_reserve(
  p_token_hash bytea,
  p_id         uuid,
  p_machine    text,
  p_starts_at  timestamptz,
  p_ends_at    timestamptz,
  p_amounts    jsonb
)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare me ssc.members;
begin
  me := ssc._require_member(p_token_hash);
  return ssc._reserve(me, p_id, p_machine, p_starts_at, p_ends_at, p_amounts, 'web:' || me.id);
end $$;

create or replace function ssc.web_change_end(
  p_token_hash bytea,
  p_id         uuid,
  p_ends_at    timestamptz
)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  v_now timestamptz := now();
  v_me ssc.members;
  v_machine_id text;
  v_machine ssc.machines;
  r ssc.reservations;
  v_new_end timestamptz;
  v_amounts jsonb;
  v_short record;
begin
  v_me := ssc._require_member(p_token_hash);
  if p_id is null then
    return jsonb_build_object('result', 'not_found');
  end if;

  select machine_id into v_machine_id from ssc.reservations where id = p_id;
  if not found then
    return jsonb_build_object('result', 'not_found');
  end if;

  select * into v_machine from ssc.machines where id = v_machine_id for update;
  select * into r from ssc.reservations where id = p_id for update;
  if r.id is null or r.member_id <> v_me.id then
    return jsonb_build_object('result', 'not_found');
  end if;
  if r.state = 'cancelled' or r.ends_at <= v_now then
    return jsonb_build_object('result', 'finished');
  end if;
  if p_ends_at is null
     or not isfinite(p_ends_at)
     or p_ends_at >= '10000-01-01T00:00:00Z'::timestamptz then
    return jsonb_build_object('result', 'bad_time');
  end if;

  if r.starts_at > v_now then
    if p_ends_at <= r.starts_at then
      return jsonb_build_object('result', 'bad_time');
    end if;
    v_new_end := p_ends_at;
  else
    v_new_end := greatest(p_ends_at, v_now);
  end if;

  if v_new_end = r.ends_at then
    return jsonb_build_object('result', 'unchanged');
  end if;

  if v_new_end > r.ends_at then
    if not v_machine.open then
      return jsonb_build_object('result', 'closed', 'reason', v_machine.closed_reason);
    end if;
    select coalesce(jsonb_object_agg(a.resource, a.amount), '{}'::jsonb)
      into v_amounts
      from ssc.reservation_amounts a
     where a.reservation_id = r.id;
    select * into v_short from ssc._shortage(r.machine_id, r.ends_at, v_new_end, v_amounts, r.id);
    if found then
      return jsonb_build_object(
        'result', 'short',
        'resource', v_short.resource,
        'at', v_short.at,
        'missing', v_short.missing
      );
    end if;
  end if;

  if v_new_end <= r.starts_at then
    -- Same-microsecond early finish of an immediate booking: preserve ends_at > starts_at.
    update ssc.reservations
       set starts_at = v_new_end - interval '1 microsecond',
           ends_at = v_new_end,
           updated_at = v_now
     where id = r.id;
  else
    update ssc.reservations
       set ends_at = v_new_end,
           updated_at = v_now
     where id = r.id;
  end if;

  insert into ssc.reservation_events (at, machine_id, reservation_id, member_id, actor, action, detail)
  values (
    v_now, r.machine_id, r.id, r.member_id, 'web:' || v_me.id, 'end_changed',
    jsonb_build_object('old_ends_at', r.ends_at, 'new_ends_at', v_new_end)
  );

  return jsonb_build_object('result', 'changed');
end $$;

create or replace function ssc.web_cancel(p_token_hash bytea, p_id uuid)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare me ssc.members;
begin
  me := ssc._require_member(p_token_hash);
  return ssc._cancel(me, p_id, 'web:' || me.id);
end $$;

create or replace function ssc.web_free_seat(p_token_hash bytea, p_machine text, p_resource text)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare me ssc.members;
begin
  me := ssc._require_member(p_token_hash);
  return ssc._free_seat(me, p_machine, p_resource, 'web:' || me.id);
end $$;

-- ---------------------------------------------------------------- website: operator controls (`ssc_web`)

create or replace function ssc.op_cancel(p_token_hash bytea, p_id uuid, p_reason text)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  v_now timestamptz := now();
  v_op ssc.members;
  v_reason text := left(nullif(btrim(coalesce(p_reason, '')), ''), 500);
  v_machine_id text;
  r ssc.reservations;
begin
  v_op := ssc._require_operator(p_token_hash);
  if v_reason is null then
    return jsonb_build_object('result', 'reason_required');
  end if;
  if p_id is null then
    return jsonb_build_object('result', 'not_found');
  end if;

  select machine_id into v_machine_id from ssc.reservations where id = p_id;
  if not found then
    return jsonb_build_object('result', 'not_found');
  end if;

  perform 1 from ssc.machines where id = v_machine_id for update;
  select * into r from ssc.reservations where id = p_id for update;
  if r.id is null then
    return jsonb_build_object('result', 'not_found');
  end if;
  if r.state = 'cancelled' then
    return jsonb_build_object('result', 'unchanged');
  end if;
  if r.ends_at <= v_now then
    return jsonb_build_object('result', 'finished');
  end if;

  update ssc.reservations
     set state = 'cancelled', reason = v_reason, updated_at = v_now
   where id = r.id;

  insert into ssc.reservation_events (at, machine_id, reservation_id, member_id, actor, action, detail)
  values (
    v_now, r.machine_id, r.id, r.member_id, 'web:' || v_op.id, 'operator_cancelled',
    jsonb_build_object('reason', v_reason, 'operator_member_id', v_op.id)
  );

  return jsonb_build_object('result', 'cancelled');
end $$;

create or replace function ssc.op_set_open(
  p_token_hash bytea,
  p_machine    text,
  p_open       boolean,
  p_reason     text
)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  v_now timestamptz := now();
  v_op ssc.members;
  v_reason text;
  v_machine ssc.machines;
begin
  v_op := ssc._require_operator(p_token_hash);
  if p_open is null then
    raise exception 'p_open is required' using errcode = '22023';
  end if;

  if p_open then
    v_reason := null;
  else
    v_reason := left(nullif(btrim(coalesce(p_reason, '')), ''), 500);
    if v_reason is null then
      return jsonb_build_object('result', 'reason_required');
    end if;
  end if;

  select * into v_machine from ssc.machines where id = p_machine for update;
  if v_machine.id is null then
    return jsonb_build_object('result', 'not_found');
  end if;

  if v_machine.open = p_open and v_machine.closed_reason is not distinct from v_reason then
    return jsonb_build_object('result', 'unchanged');
  end if;

  update ssc.machines
     set open = p_open,
         closed_reason = v_reason,
         updated_at = v_now,
         updated_by = 'web:' || v_op.id
   where id = p_machine;

  insert into ssc.reservation_events (at, machine_id, reservation_id, member_id, actor, action, detail)
  values (
    v_now, p_machine, null, v_op.id, 'web:' || v_op.id, 'machine_open_changed',
    jsonb_build_object('open', p_open, 'reason', v_reason)
  );

  return jsonb_build_object('result', 'updated');
end $$;

create or replace function ssc.op_set_resource(
  p_token_hash      bytea,
  p_machine         text,
  p_resource        text,
  p_capacity        int,
  p_per_reservation int
)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  v_now timestamptz := now();
  v_op ssc.members;
  v_res ssc.resources;
  v_over jsonb;
begin
  v_op := ssc._require_operator(p_token_hash);
  if p_capacity is null or p_per_reservation is null
     or p_capacity < 0 or p_per_reservation < 0 or p_per_reservation > p_capacity then
    return jsonb_build_object('result', 'out_of_range');
  end if;

  perform 1 from ssc.machines where id = p_machine for update;
  if not found then
    return jsonb_build_object('result', 'not_found');
  end if;

  select * into v_res
    from ssc.resources
   where machine_id = p_machine and name = p_resource
     for update;
  if v_res.name is null then
    return jsonb_build_object('result', 'not_found');
  end if;

  if v_res.capacity = p_capacity and v_res.per_reservation = p_per_reservation then
    return jsonb_build_object('result', 'unchanged');
  end if;

  update ssc.resources
     set capacity = p_capacity,
         per_reservation = p_per_reservation,
         updated_at = v_now,
         updated_by = 'web:' || v_op.id
   where machine_id = p_machine and name = p_resource;

  with live as (
    select r.id, r.member_id, r.starts_at, r.ends_at,
           greatest(r.starts_at, v_now) as eff_start,
           a.amount
      from ssc.reservations r
      join ssc.reservation_amounts a on a.reservation_id = r.id
     where r.machine_id = p_machine
       and r.state = 'booked'
       and r.ends_at > v_now
       and a.resource = p_resource
  ),
  raw_events as (
    select eff_start as t, amount as delta from live
    union all
    select ends_at as t, -amount as delta from live
  ),
  net_events as (
    select t, sum(delta) as net_delta from raw_events group by t
  ),
  running as (
    select t,
           lead(t) over (order by t) as next_t,
           sum(net_delta) over (order by t) as used
      from net_events
  ),
  over_spans as (
    select t, next_t from running where used > p_capacity and next_t is not null
  ),
  over_res as (
    select l.id, m.display_name as name, l.starts_at, l.ends_at
      from live l
      join ssc.members m on m.id = l.member_id
     where exists (
       select 1 from over_spans s
        where l.eff_start < s.next_t and l.ends_at > s.t
     )
  )
  select coalesce(
    jsonb_agg(
      jsonb_build_object(
        'id', o.id,
        'name', o.name,
        'starts_at', o.starts_at,
        'ends_at', o.ends_at,
        'resource', p_resource
      )
      order by o.starts_at, o.id
    ),
    '[]'::jsonb
  )
  into v_over
  from over_res o;

  insert into ssc.reservation_events (at, machine_id, reservation_id, member_id, actor, action, detail)
  values (
    v_now, p_machine, null, v_op.id, 'web:' || v_op.id, 'resource_changed',
    jsonb_build_object(
      'resource', p_resource,
      'capacity', p_capacity,
      'per_reservation', p_per_reservation,
      'over_count', jsonb_array_length(v_over)
    )
  );

  return jsonb_build_object('result', 'updated', 'over', v_over);
end $$;

-- ---------------------------------------------------------------- AX: reservations & events (`ssc_ax`)

create or replace function ssc.ax_machines(p_linux_account text, p_from timestamptz, p_to timestamptz)
returns jsonb
language plpgsql stable security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare me ssc.members;
begin
  me := ssc._member_by_linux_account(p_linux_account);
  if me.id is null then
    return jsonb_build_object('result', 'no_account');
  end if;
  return ssc._machines(me, p_from, p_to);
end $$;

create or replace function ssc.ax_reserve(
  p_linux_account text,
  p_id            uuid,
  p_machine       text,
  p_starts_at     timestamptz,
  p_ends_at       timestamptz,
  p_amounts       jsonb
)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare me ssc.members;
begin
  me := ssc._member_by_linux_account(p_linux_account);
  if me.id is null then
    return jsonb_build_object('result', 'no_account');
  end if;
  return ssc._reserve(me, p_id, p_machine, p_starts_at, p_ends_at, p_amounts, 'ax:' || me.linux_account);
end $$;

create or replace function ssc.ax_cancel(p_linux_account text, p_id uuid)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare me ssc.members;
begin
  me := ssc._member_by_linux_account(p_linux_account);
  if me.id is null then
    return jsonb_build_object('result', 'no_account');
  end if;
  return ssc._cancel(me, p_id, 'ax:' || me.linux_account);
end $$;

create or replace function ssc.ax_my_reservations(p_linux_account text)
returns jsonb
language plpgsql stable security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  v_now timestamptz := now();
  me ssc.members;
  v_waiting int;
begin
  me := ssc._member_by_linux_account(p_linux_account);
  if me.id is null then
    return jsonb_build_object('result', 'no_account');
  end if;

  select count(*)::int into v_waiting
    from ssc.reservations r
   where r.member_id = me.id
     and r.state = 'booked'
     and r.starts_at > v_now;

  return jsonb_build_object(
    'result', 'ok',
    'now', v_now,
    'my_waiting', v_waiting,
    'my_waiting_max', 2,
    'reservations', ssc._my_reservations_json(me.id, v_now)
  );
end $$;

create or replace function ssc.ax_reservation_events(p_after bigint, p_limit int)
returns jsonb
language plpgsql stable security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  v_after bigint := coalesce(p_after, 0);
  v_events jsonb;
begin
  if p_limit is null or p_limit < 1 or p_limit > 500 then
    raise exception 'p_limit must be between 1 and 500' using errcode = '22023';
  end if;

  select coalesce(
    jsonb_agg(
      jsonb_build_object(
        'id', ev.id,
        'at', ev.at,
        'machine', ev.machine_id,
        'reservation_id', ev.reservation_id,
        'slack_user_id', ev.slack_user_id,
        'display_name', ev.display_name,
        'linux_account', ev.linux_account,
        'actor', ev.actor,
        'action', ev.action,
        'detail', ev.detail
      )
      order by ev.id
    ),
    '[]'::jsonb
  )
  into v_events
  from (
    select e.id, e.at, e.machine_id, e.reservation_id,
           m.slack_user_id, m.display_name, m.linux_account,
           e.actor, e.action, e.detail
      from ssc.reservation_events e
      left join ssc.members m on m.id = e.member_id
     where e.id > v_after
     order by e.id
     limit p_limit
  ) ev;

  return jsonb_build_object('result', 'ok', 'events', v_events);
end $$;

-- ---------------------------------------------------------------- TCAD agent (`ssc_tcad`)

create or replace function ssc.tcad_machines(p_linux_account text, p_from timestamptz, p_to timestamptz)
returns jsonb
language plpgsql stable security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare me ssc.members;
begin
  me := ssc._member_by_linux_account(p_linux_account);
  if me.id is null then
    return jsonb_build_object('result', 'no_account');
  end if;
  return ssc._machines(me, p_from, p_to);
end $$;

create or replace function ssc.tcad_reserve(
  p_linux_account text,
  p_id            uuid,
  p_machine       text,
  p_starts_at     timestamptz,
  p_ends_at       timestamptz,
  p_amounts       jsonb
)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare me ssc.members;
begin
  me := ssc._member_by_linux_account(p_linux_account);
  if me.id is null then
    return jsonb_build_object('result', 'no_account');
  end if;
  return ssc._reserve(me, p_id, p_machine, p_starts_at, p_ends_at, p_amounts, 'tcad:' || me.linux_account);
end $$;

create or replace function ssc.tcad_cancel(p_linux_account text, p_id uuid)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare me ssc.members;
begin
  me := ssc._member_by_linux_account(p_linux_account);
  if me.id is null then
    return jsonb_build_object('result', 'no_account');
  end if;
  return ssc._cancel(me, p_id, 'tcad:' || me.linux_account);
end $$;

create or replace function ssc.tcad_free_seat(p_linux_account text, p_machine text, p_resource text)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare me ssc.members;
begin
  me := ssc._member_by_linux_account(p_linux_account);
  if me.id is null then
    return jsonb_build_object('result', 'no_account');
  end if;
  return ssc._free_seat(me, p_machine, p_resource, 'tcad:' || me.linux_account);
end $$;

create or replace function ssc.tcad_sync(p_machine text, p_sample jsonb)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  v_now timestamptz := now();
  v_taken_at timestamptz;
  v_cpu numeric;
  v_ram_used numeric;
  v_ram_total numeric;
  v_disk_free numeric;
  v_accounts jsonb;
  v_seats jsonb;
  v_orders jsonb;
  v_seat jsonb;
  v_ord jsonb;
  v_ord_id bigint;
  v_ord_state text;
  v_ord_closes_at timestamptz;
  v_existing ssc.machine_orders;
  v_cur_rank int;
  v_new_rank int;
  v_next_closes_at timestamptz;
  v_holder_member_id bigint;
  v_reservations jsonb;
  v_open_orders jsonb;
begin
  if p_sample is null or jsonb_typeof(p_sample) is distinct from 'object' then
    raise exception 'p_sample must be a JSON object' using errcode = '22023';
  end if;

  perform 1 from ssc.machines where id = p_machine for share;
  if not found then
    return jsonb_build_object('result', 'not_found');
  end if;

  if jsonb_typeof(p_sample->'taken_at') is distinct from 'string' then
    raise exception 'taken_at must be a JSON timestamp string' using errcode = '22023';
  end if;
  v_taken_at := ssc._parse_sample_ts(p_sample->>'taken_at', v_now, false);

  if jsonb_typeof(p_sample->'cpu_percent') is distinct from 'number'
     or jsonb_typeof(p_sample->'ram_used_gib') is distinct from 'number'
     or jsonb_typeof(p_sample->'ram_total_gib') is distinct from 'number'
     or jsonb_typeof(p_sample->'disk_free_gib') is distinct from 'number' then
    raise exception 'metric fields in p_sample must be JSON numbers' using errcode = '22023';
  end if;

  begin
    v_cpu := (p_sample->>'cpu_percent')::numeric;
    v_ram_used := (p_sample->>'ram_used_gib')::numeric;
    v_ram_total := (p_sample->>'ram_total_gib')::numeric;
    v_disk_free := (p_sample->>'disk_free_gib')::numeric;
  exception when others then
    raise exception 'invalid numeric metric in p_sample' using errcode = '22023';
  end;

  if v_cpu is null or v_ram_used is null or v_ram_total is null or v_disk_free is null
     or v_cpu < 0 or v_ram_used < 0 or v_ram_total < 0 or v_disk_free < 0 then
    raise exception 'missing or negative metric in p_sample' using errcode = '22023';
  end if;

  -- accounts and seats are required arrays; only orders may be omitted or null.
  if jsonb_typeof(p_sample->'accounts') is distinct from 'array' then
    raise exception 'accounts array is required in p_sample' using errcode = '22023';
  end if;
  if jsonb_typeof(p_sample->'seats') is distinct from 'array' then
    raise exception 'seats array is required in p_sample' using errcode = '22023';
  end if;
  v_accounts := p_sample->'accounts';
  v_seats := p_sample->'seats';
  v_orders := case
    when p_sample->'orders' is null or p_sample->'orders' = 'null'::jsonb then '[]'::jsonb
    else p_sample->'orders'
  end;
  if jsonb_typeof(v_orders) is distinct from 'array' then
    raise exception 'orders must be a JSON array' using errcode = '22023';
  end if;

  -- Validate seat objects strictly at the boundary (since and last_used_at are both required, finite, TZ-aware).
  for v_seat in select value from jsonb_array_elements(v_seats) loop
    if jsonb_typeof(v_seat) is distinct from 'object'
       or nullif(btrim(coalesce(v_seat->>'resource', '')), '') is null
       or nullif(btrim(coalesce(v_seat->>'linux_account', '')), '') is null
       or jsonb_typeof(v_seat->'since') is distinct from 'string'
       or jsonb_typeof(v_seat->'last_used_at') is distinct from 'string' then
      raise exception 'each seat requires resource, linux_account, since, and last_used_at' using errcode = '22023';
    end if;
    perform ssc._parse_sample_ts(v_seat->>'since', v_now, false);
    perform ssc._parse_sample_ts(v_seat->>'last_used_at', v_now, false);
  end loop;

  -- Overwrite latest state only if this sample is at least as new as the stored sample.
  insert into ssc.machine_state (
    machine_id, sampled_at, cpu_percent, ram_used_gib, ram_total_gib, disk_free_gib,
    accounts, seats, updated_at
  )
  values (
    p_machine, v_taken_at, v_cpu, v_ram_used, v_ram_total, v_disk_free,
    v_accounts, v_seats, v_now
  )
  on conflict (machine_id) do update
     set sampled_at    = excluded.sampled_at,
         cpu_percent   = excluded.cpu_percent,
         ram_used_gib  = excluded.ram_used_gib,
         ram_total_gib = excluded.ram_total_gib,
         disk_free_gib = excluded.disk_free_gib,
         accounts      = excluded.accounts,
         seats         = excluded.seats,
         updated_at    = excluded.updated_at
   where ssc.machine_state.sampled_at <= excluded.sampled_at;

  -- Store roughly one sample per minute; duplicate or out-of-order samples within 55s are skipped.
  if not exists (
    select 1 from ssc.machine_samples s
     where s.machine_id = p_machine
       and s.sampled_at > v_taken_at - interval '55 seconds'
       and s.sampled_at < v_taken_at + interval '55 seconds'
  ) then
    insert into ssc.machine_samples (
      machine_id, sampled_at, cpu_percent, ram_used_gib, ram_total_gib, disk_free_gib, accounts, seats
    )
    values (
      p_machine, v_taken_at, v_cpu, v_ram_used, v_ram_total, v_disk_free, v_accounts, v_seats
    )
    on conflict (machine_id, sampled_at) do nothing;
  end if;

  -- Incremental 30-day retention pruning (bounded per sync call).
  delete from ssc.machine_samples
   where id in (
     select id from ssc.machine_samples
      where sampled_at < v_now - interval '30 days'
      order by sampled_at
      limit 500
   );

  -- Apply agent order updates monotonically (ordered < warned < waiting < terminal);
  -- withdrawn is accepted only when order.why = 'idle', and closes_at is filled only when null.
  for v_ord in select value from jsonb_array_elements(v_orders) loop
    if jsonb_typeof(v_ord) is distinct from 'object' or jsonb_typeof(v_ord->'state') is distinct from 'string' then
      raise exception 'each order update must be a JSON object with string state' using errcode = '22023';
    end if;
    begin
      v_ord_id := (v_ord->>'id')::bigint;
      v_ord_state := v_ord->>'state';
    exception when others then
      raise exception 'invalid order id or state' using errcode = '22023';
    end;

    if v_ord_id is null or v_ord_state not in ('warned', 'waiting', 'closed', 'withdrawn', 'gone') then
      raise exception 'invalid order id or state' using errcode = '22023';
    end if;

    if v_ord ? 'at' and v_ord->'at' <> 'null'::jsonb then
      if jsonb_typeof(v_ord->'at') is distinct from 'string' then
        raise exception 'order.at must be a timestamp string' using errcode = '22023';
      end if;
      perform ssc._parse_sample_ts(v_ord->>'at', v_now, false);
    end if;

    if v_ord ? 'closes_at' and v_ord->'closes_at' <> 'null'::jsonb then
      if jsonb_typeof(v_ord->'closes_at') is distinct from 'string' then
        raise exception 'order.closes_at must be a timestamp string' using errcode = '22023';
      end if;
      v_ord_closes_at := ssc._parse_sample_ts(v_ord->>'closes_at', v_now, true);
    else
      v_ord_closes_at := null;
    end if;

    select * into v_existing
      from ssc.machine_orders o
     where o.id = v_ord_id and o.machine_id = p_machine
       for update;
    if v_existing.id is null then
      continue;
    end if;
    v_cur_rank := case v_existing.state
      when 'ordered' then 1
      when 'warned'  then 2
      when 'waiting' then 3
      else 4
    end;
    v_new_rank := case v_ord_state
      when 'warned'  then 2
      when 'waiting' then 3
      else 4
    end;
    if v_cur_rank >= 4 or v_new_rank < v_cur_rank then
      continue;
    end if;
    if v_ord_state = 'withdrawn' and v_existing.why <> 'idle' then
      continue;
    end if;

    v_next_closes_at := coalesce(v_existing.closes_at, v_ord_closes_at);
    if v_existing.state is distinct from v_ord_state
       or v_existing.closes_at is distinct from v_next_closes_at then
      update ssc.machine_orders
         set state = v_ord_state,
             closes_at = v_next_closes_at,
             updated_at = v_now
       where id = v_existing.id;

      select id into v_holder_member_id from ssc.members where linux_account = v_existing.linux_account;
      insert into ssc.reservation_events (at, machine_id, reservation_id, member_id, actor, action, detail)
      values (
        v_now, p_machine, null, v_holder_member_id, 'tcad:sync', 'seat_order_updated',
        jsonb_build_object(
          'order_id', v_existing.id,
          'resource', v_existing.resource,
          'linux_account', v_existing.linux_account,
          'why', v_existing.why,
          'state', v_ord_state,
          'closes_at', v_next_closes_at
        )
      );
    end if;
  end loop;

  -- Active reservations and reservations starting within the next 24 hours.
  select coalesce(
    jsonb_agg(
      jsonb_build_object(
        'id', r.id,
        'linux_account', m.linux_account,
        'starts_at', r.starts_at,
        'ends_at', r.ends_at,
        'amounts', coalesce((
          select jsonb_object_agg(a.resource, a.amount)
            from ssc.reservation_amounts a
           where a.reservation_id = r.id
        ), '{}'::jsonb)
      )
      order by r.starts_at, r.id
    ),
    '[]'::jsonb
  )
  into v_reservations
  from ssc.reservations r
  join ssc.members m on m.id = r.member_id
 where r.machine_id = p_machine
   and r.state = 'booked'
   and r.ends_at > v_now
   and r.starts_at <= v_now + interval '24 hours'
   and m.linux_account is not null;

  -- Open (non-terminal) seat-free orders for this machine.
  select coalesce(
    jsonb_agg(
      jsonb_build_object(
        'id', o.id,
        'resource', o.resource,
        'linux_account', o.linux_account,
        'why', o.why,
        'ordered_at', o.ordered_at,
        'state', o.state,
        'closes_at', o.closes_at
      )
      order by o.id
    ),
    '[]'::jsonb
  )
  into v_open_orders
  from ssc.machine_orders o
 where o.machine_id = p_machine
   and o.state in ('ordered', 'warned', 'waiting');

  return jsonb_build_object(
    'result', 'ok',
    'now', v_now,
    'reservations', v_reservations,
    'orders', v_open_orders
  );
end $$;

-- ---------------------------------------------------------------- privileges

grant execute on function ssc.web_machines(bytea, timestamptz, timestamptz),
                          ssc.web_reserve(bytea, uuid, text, timestamptz, timestamptz, jsonb),
                          ssc.web_change_end(bytea, uuid, timestamptz),
                          ssc.web_cancel(bytea, uuid),
                          ssc.web_free_seat(bytea, text, text),
                          ssc.op_cancel(bytea, uuid, text),
                          ssc.op_set_open(bytea, text, boolean, text),
                          ssc.op_set_resource(bytea, text, text, int, int)
   to ssc_web;

grant execute on function ssc.ax_machines(text, timestamptz, timestamptz),
                          ssc.ax_reserve(text, uuid, text, timestamptz, timestamptz, jsonb),
                          ssc.ax_cancel(text, uuid),
                          ssc.ax_my_reservations(text),
                          ssc.ax_reservation_events(bigint, int)
   to ssc_ax;

grant execute on function ssc.tcad_machines(text, timestamptz, timestamptz),
                          ssc.tcad_reserve(text, uuid, text, timestamptz, timestamptz, jsonb),
                          ssc.tcad_cancel(text, uuid),
                          ssc.tcad_free_seat(text, text, text),
                          ssc.tcad_sync(text, jsonb)
   to ssc_tcad;
