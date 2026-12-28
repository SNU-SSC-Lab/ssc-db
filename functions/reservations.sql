-- Reservations of a machine (SPEC-0002).
--
-- web_*, ax_* and tcad_* find the member and call the same inner function. Only the owner may execute a
-- function whose name begins with _, and it runs with the settings of its caller: search_path and time zone.
-- Every answer is one jsonb object with "result".
--
-- Every writer locks machines before members. The lock on the machine lets one of them at a time look for
-- room and take it.

-- ---------------------------------------------------------------- the caller and the answer

create or replace function ssc._require_member(p_token_hash bytea)
returns ssc.members
language plpgsql stable
as $$
declare me ssc.members := ssc._session_member(p_token_hash);
begin
  if me.id is null then
    raise exception 'valid session required' using errcode = '42501';
  end if;
  return me;
end $$;

create or replace function ssc._member_by_linux_account(p_linux_account text)
returns ssc.members
language sql stable
as $$
  select * from ssc.members where linux_account = p_linux_account and active
$$;

-- Whether a member may have reservations: active, with an account on the PC. A writer that waited for the lock on
-- the machine asks again, because the member may just have lost one of the two.
create or replace function ssc._may_reserve(p_member_id bigint)
returns boolean
language sql stable
as $$
  select exists (select from ssc.members where id = p_member_id and active and linux_account is not null)
$$;

create or replace function ssc._answer(p_result text, p_fields jsonb default '{}')
returns jsonb
language sql immutable
as $$
  select jsonb_build_object('result', p_result) || p_fields
$$;

-- An owner's reason, or null when it says nothing.
create or replace function ssc._reason(p_reason text)
returns text
language sql immutable
as $$
  select left(nullif(btrim(p_reason), ''), 500)
$$;

create or replace function ssc._log(p_actor text, p_action text, r ssc.reservations, p_detail jsonb default '{}')
returns void
language sql volatile
as $$
  insert into ssc.reservation_events (machine_id, reservation_id, member_id, actor, action, detail)
  values (r.machine_id, r.id, r.member_id, p_actor, p_action, p_detail)
$$;

-- ---------------------------------------------------------------- the rules

-- PostgreSQL writes later years with five digits, which Python and JavaScript do not read.
create or replace function ssc._is_time(p_at timestamptz)
returns boolean
language sql immutable
as $$
  select coalesce(isfinite(p_at) and p_at < '10000-01-01T00:00:00Z', false)
$$;

create or replace function ssc._runs(r ssc.reservations)
returns boolean
language sql stable
as $$
  select r.state = 'booked' and r.starts_at <= now() and r.ends_at > now()
$$;

-- How many reservations of a member wait for their start, and how many may.
create or replace function ssc._waiting(p_member_id bigint, out my_waiting int, out my_waiting_max int)
language sql stable
as $$
  select count(*)::int, 2 from ssc.reservations
   where member_id = p_member_id and state = 'booked' and starts_at > now() and ends_at > now()  -- ends_at has the index
$$;

-- The bundle with exactly these seats, if the memory is a whole number. Compared as text, because jsonb
-- takes 1.0 for 1.
create or replace function ssc._bundle(p_machine text, p_amounts jsonb)
returns text
language sql stable
as $$
  select name from ssc.bundles
   where machine_id = p_machine
     and (amounts - 'ram_gib')::text = (p_amounts - 'ram_gib')::text
     and (p_amounts -> 'ram_gib')::text ~ '^[0-9]+$'
$$;

-- How much of each resource is taken, from when to when. Of an open takeover and the reservation before it
-- only one will run, so while both last the larger amount counts.
create or replace function ssc._usage(p_machine text, p_skip uuid default null)
returns table (resource text, starts_at timestamptz, ends_at timestamptz, used int)
language sql stable
as $$
  with steps (resource, at, delta) as (
    select name, '-infinity'::timestamptz, 0 from ssc.resources where machine_id = p_machine
    union all
    select a.key, step.at, step.delta
      from ssc.reservations r
     cross join jsonb_each_text(r.amounts) a
     cross join lateral (values (r.starts_at, a.value::int), (r.ends_at, -a.value::int)) step (at, delta)
     where r.machine_id = p_machine and r.state = 'booked' and r.ends_at > now() and r.id is distinct from p_skip
    union all
    select a.key, step.at, step.delta
      from ssc.takeovers t
      join ssc.reservations r on r.id = t.reservation_id
     cross join jsonb_each_text(t.amounts) a
     cross join lateral (select least(a.value::int, coalesce((r.amounts ->> a.key)::int, 0))) shared (amount)
     cross join lateral (values (t.requested_at, a.value::int - shared.amount),
                                (least(r.ends_at, t.ends_at), shared.amount),
                                (t.ends_at, -a.value::int)) step (at, delta)
     where t.state = 'open' and r.machine_id = p_machine and r.id is distinct from p_skip
  )
  select resource, at, lead(at, 1, 'infinity') over (partition by resource order by at),
         (sum(sum(delta)) over (partition by resource order by at))::int
    from steps group by resource, at
$$;

-- 'short' with the first moment at which the amounts do not fit, or null.
-- p_skip leaves out one reservation, together with the takeover that waits for it.
create or replace function ssc._short(p_machine text, p_from timestamptz, p_to timestamptz, p_amounts jsonb,
                                      p_skip uuid default null)
returns jsonb
language sql stable
as $$
  select ssc._answer('short', jsonb_build_object(
           'resource', u.resource, 'at', greatest(u.starts_at, p_from),
           'missing', u.used + (p_amounts ->> u.resource)::int - c.capacity))
    from ssc._usage(p_machine, p_skip) u
    join ssc.resources c on c.machine_id = p_machine and c.name = u.resource
   where u.starts_at < p_to and u.ends_at > p_from and u.used + (p_amounts ->> u.resource)::int > c.capacity
   order by greatest(u.starts_at, p_from), u.resource
   limit 1
$$;

-- 'overlaps' with the member's own reservation on this machine, or null. An open takeover counts as the
-- reservation that it will become.
create or replace function ssc._overlaps(p_member_id bigint, p_machine text, p_from timestamptz, p_to timestamptz)
returns jsonb
language sql stable
as $$
  select ssc._answer('overlaps', jsonb_build_object('id', own.id))
    from (select id, starts_at, ends_at from ssc.reservations
           where member_id = p_member_id and machine_id = p_machine and state = 'booked' and ends_at > now()
          union all
          select t.new_id, t.requested_at, t.ends_at
            from ssc.takeovers t join ssc.reservations r on r.id = t.reservation_id
           where t.member_id = p_member_id and r.machine_id = p_machine and t.state = 'open') own
   where own.starts_at < p_to and own.ends_at > p_from
   order by own.starts_at
   limit 1
$$;

create or replace function ssc._closed(p_machine text)
returns jsonb
language sql stable
as $$
  select ssc._answer('closed', jsonb_build_object('reason', closed_reason))
    from ssc.machines where id = p_machine and not open
$$;

-- 'out_of_range' with the resource whose amount is wrong, or without one when the seats are no bundle.
-- Only a number lies between two numbers in jsonb.
create or replace function ssc._out_of_range(p_machine text, p_amounts jsonb)
returns jsonb
language sql stable
as $$
  select ssc._answer('out_of_range', jsonb_build_object('resource', wrong.name))
    from (select ssc._bundle(p_machine, p_amounts)) bundle (name)
    left join lateral (
      select name from ssc.resources
       where machine_id = p_machine and p_amounts -> name not between '1' and to_jsonb(per_reservation)
       order by sort_order limit 1) wrong on true
   where bundle.name is null or wrong.name is not null
$$;

-- The answer to an ID that is in use: 'unchanged' to a repeat of the same request, else 'id_taken'.
create or replace function ssc._id_in_use(p_member_id bigint, p_id uuid, p_machine text, p_starts_at timestamptz,
                                          p_ends_at timestamptz, p_amounts jsonb)
returns jsonb
language sql stable
as $$
  select ssc._answer(case
           when (r.member_id, r.machine_id, r.state, r.ends_at, r.amounts)
                = (p_member_id, p_machine, 'booked', p_ends_at, p_amounts)
            and (r.starts_at = p_starts_at or (p_starts_at <= now() and r.starts_at = r.created_at))
           then 'unchanged' else 'id_taken' end)
    from ssc.reservations r where r.id = p_id
  union all
  select ssc._answer('id_taken') from ssc.takeovers where new_id = p_id and state = 'open'
$$;

-- ---------------------------------------------------------------- reserve, cancel, change the end

-- Locks the machine of a reservation and returns the reservation as it is then.
create or replace function ssc._lock_reservation(p_id uuid)
returns ssc.reservations
language sql volatile
as $$
  select from ssc.machines where id = (select machine_id from ssc.reservations where id = p_id) for update;
  select * from ssc.reservations where id = p_id
$$;

-- Writes a reservation that the caller has checked.
create or replace function ssc._book(p_member_id bigint, p_actor text, p_id uuid, p_machine text,
                                     p_starts_at timestamptz, p_ends_at timestamptz, p_amounts jsonb)
returns void
language sql volatile
as $$
  insert into ssc.reservations (id, machine_id, member_id, starts_at, ends_at, bundle, amounts)
  values (p_id, p_machine, p_member_id, p_starts_at, p_ends_at, ssc._bundle(p_machine, p_amounts), p_amounts);
  select ssc._log(p_actor, 'booked', r, jsonb_build_object(
           'starts_at', r.starts_at, 'ends_at', r.ends_at, 'bundle', r.bundle, 'amounts', r.amounts))
    from ssc.reservations r where r.id = p_id
$$;

create or replace function ssc._set_end(r ssc.reservations, p_ends_at timestamptz, p_actor text, p_action text)
returns void
language sql volatile
as $$
  update ssc.reservations set ends_at = p_ends_at where id = r.id;
  select ssc._log(p_actor, p_action, r, jsonb_build_object('old_ends_at', r.ends_at, 'new_ends_at', p_ends_at))
$$;

create or replace function ssc._reserve(p_me ssc.members, p_via text, p_id uuid, p_machine text,
                                        p_starts_at timestamptz, p_ends_at timestamptz, p_amounts jsonb)
returns jsonb
language plpgsql volatile
as $$
declare
  v_start timestamptz := greatest(p_starts_at, now());
  v_refusal jsonb;
begin
  perform from ssc.machines where id = p_machine for update;
  if not found then
    return ssc._answer('not_found');
  end if;
  if not ssc._may_reserve(p_me.id) then
    return ssc._answer('no_account');
  end if;
  v_refusal := coalesce(
    ssc._id_in_use(p_me.id, p_id, p_machine, p_starts_at, p_ends_at, p_amounts),
    ssc._closed(p_machine),
    case when not (ssc._is_time(p_starts_at) and ssc._is_time(p_ends_at) and v_start < p_ends_at)
      then ssc._answer('bad_time') end,
    ssc._out_of_range(p_machine, p_amounts),
    case when v_start > now() and (select my_waiting >= my_waiting_max from ssc._waiting(p_me.id))
      then ssc._answer('too_many') end,
    ssc._overlaps(p_me.id, p_machine, v_start, p_ends_at),
    ssc._short(p_machine, v_start, p_ends_at, p_amounts));
  if v_refusal is not null then
    return v_refusal;
  end if;
  perform ssc._book(p_me.id, p_via || ':' || p_me.id, p_id, p_machine, v_start, p_ends_at, p_amounts);
  return ssc._answer('booked');
end $$;

create or replace function ssc._cancel(p_me ssc.members, p_via text, p_id uuid)
returns jsonb
language plpgsql volatile
as $$
declare
  r ssc.reservations := ssc._lock_reservation(p_id);
  v_result text := case
    when p_me.id is null then 'no_account'
    when r.id is null or r.member_id <> p_me.id then 'not_found'
    when r.state = 'cancelled' then 'unchanged'
    when r.ends_at <= now() then 'finished'
    when r.starts_at <= now() then 'started'
    else 'cancelled' end;
begin
  if v_result = 'cancelled' then
    update ssc.reservations set state = 'cancelled' where id = r.id;
    perform ssc._log(p_via || ':' || p_me.id, 'cancelled', r);
  end if;
  return ssc._answer(v_result);
end $$;

-- Extends, shortens or ends a reservation. One that runs ends now at the earliest.
create or replace function ssc._change_end(p_me ssc.members, p_via text, p_id uuid, p_ends_at timestamptz)
returns jsonb
language plpgsql volatile
as $$
declare
  r ssc.reservations := ssc._lock_reservation(p_id);
  v_end timestamptz := case when r.starts_at > now() then p_ends_at else greatest(p_ends_at, now()) end;
  v_refusal jsonb := case
    when not ssc._may_reserve(p_me.id) then ssc._answer('no_account')
    when r.id is null or r.member_id <> p_me.id then ssc._answer('not_found')
    when r.state = 'cancelled' or r.ends_at <= now() then ssc._answer('finished')
    when not ssc._is_time(p_ends_at) or v_end <= r.starts_at then ssc._answer('bad_time')
    when v_end = r.ends_at then ssc._answer('unchanged')
    when v_end > r.ends_at then coalesce(
      ssc._closed(r.machine_id),
      ssc._overlaps(r.member_id, r.machine_id, r.ends_at, v_end),
      ssc._short(r.machine_id, r.ends_at, v_end, r.amounts, r.id)) end;
begin
  if v_refusal is not null then
    return v_refusal;
  end if;
  perform ssc._set_end(r, v_end, p_via || ':' || p_me.id, 'end_changed');
  perform ssc._settle_takeovers(r.machine_id);
  return ssc._answer('changed');
end $$;

-- An owner may end any reservation, also one that runs.
create or replace function ssc.op_cancel(p_token_hash bytea, p_id uuid, p_reason text)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  v_owner ssc.members := ssc._require_owner(ssc._session_member(p_token_hash));
  v_reason text := ssc._reason(p_reason);
  r ssc.reservations := ssc._lock_reservation(p_id);
  v_result text := case
    when v_reason is null then 'reason_required'
    when r.id is null then 'not_found'
    when r.state = 'cancelled' then 'unchanged'
    when r.ends_at <= now() then 'finished'
    else 'cancelled' end;
begin
  if v_result = 'cancelled' then
    update ssc.reservations set state = 'cancelled' where id = r.id;
    perform ssc._log('web:' || v_owner.id, 'operator_cancelled', r,
                     jsonb_build_object('reason', v_reason, 'operator_member_id', v_owner.id));
    perform ssc._settle_takeovers(r.machine_id);
  end if;
  return ssc._answer(v_result);
end $$;

-- A member who may not reserve keeps nothing: what runs ends now, what waits is cancelled, a takeover is withdrawn.
-- The caller has locked the machines with _lock_machines.
create or replace function ssc._end_reservations(p_member_id bigint, p_actor text)
returns void
language plpgsql volatile
as $$
declare r ssc.reservations;
begin
  perform ssc._close_takeover(t, 'withdrawn', p_actor, 'takeover_withdrawn')
     from ssc.takeovers t where t.member_id = p_member_id and t.state = 'open';
  for r in select * from ssc.reservations
            where member_id = p_member_id and state = 'booked' and ends_at > now() order by starts_at loop
    if r.starts_at < now() then
      perform ssc._set_end(r, now(), p_actor, 'end_changed');
    else
      update ssc.reservations set state = 'cancelled' where id = r.id;
      perform ssc._log(p_actor, 'cancelled', r);
    end if;
  end loop;
  perform ssc._settle_takeovers(id) from ssc.machines;
end $$;

-- The caller of _end_reservations calls this before it locks the member.
create or replace function ssc._lock_machines()
returns void
language sql volatile
as $$
  select from ssc.machines order by id for update
$$;

-- ---------------------------------------------------------------- reading

create or replace function ssc._reservation_json(r ssc.reservations)
returns jsonb
language sql stable
as $$
  select jsonb_build_object('id', r.id, 'starts_at', r.starts_at, 'ends_at', r.ends_at,
                            'bundle', r.bundle, 'amounts', r.amounts)
$$;

-- The reservations of a member that are not over.
create or replace function ssc._own_reservations(p_member_id bigint)
returns jsonb
language sql stable
as $$
  select to_jsonb(array(
    select ssc._reservation_json(r) || jsonb_build_object('machine', r.machine_id)
      from ssc.reservations r
     where r.member_id = p_member_id and r.state = 'booked' and r.ends_at > now()
     order by r.starts_at))
$$;

create or replace function ssc.ax_my_reservations(p_linux_account text)
returns jsonb
language sql stable security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
  select case when me.id is null then ssc._answer('no_account')
              else ssc._answer('ok', to_jsonb(ssc._waiting(me.id)) || jsonb_build_object(
                     'now', now(), 'reservations', ssc._own_reservations(me.id))) end
    from ssc._member_by_linux_account(p_linux_account) me
$$;

-- The events after p_after, for the notifications that AX sends. No emails and no Google IDs.
create or replace function ssc.ax_reservation_events(p_after bigint, p_limit int)
returns jsonb
language plpgsql stable security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
begin
  if p_limit is null or p_limit not between 1 and 500 then
    raise exception 'p_limit must be between 1 and 500' using errcode = '22023';
  end if;
  return ssc._answer('ok', jsonb_build_object('events', to_jsonb(array(
    select jsonb_build_object(
             'id', e.id, 'at', e.at, 'machine', e.machine_id, 'reservation_id', e.reservation_id,
             'slack_user_id', m.slack_user_id, 'display_name', m.display_name, 'linux_account', m.linux_account,
             'actor', e.actor, 'action', e.action, 'detail', e.detail)
      from ssc.reservation_events e
      left join ssc.members m on m.id = e.member_id
     where e.id > coalesce(p_after, 0)
     order by e.id
     limit p_limit))));
end $$;

-- The reservations that begin or end in the next p_minutes, for the reminders that AX sends. No emails and no
-- Google IDs.
create or replace function ssc.ax_upcoming_reservations(p_minutes int)
returns jsonb
language plpgsql stable security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare v_until timestamptz := now() + make_interval(mins => p_minutes);
begin
  if p_minutes is null or p_minutes not between 1 and 1440 then
    raise exception 'p_minutes must be between 1 and 1440' using errcode = '22023';
  end if;
  return ssc._answer('ok', jsonb_build_object('now', now(), 'reservations', to_jsonb(array(
    select jsonb_build_object('id', r.id, 'machine', r.machine_id, 'slack_user_id', m.slack_user_id,
                              'starts_at', r.starts_at, 'ends_at', r.ends_at)
      from ssc.reservations r join ssc.members m on m.id = r.member_id
     where r.state = 'booked'
       and (r.starts_at between now() and v_until or r.ends_at between now() and v_until)
     order by r.starts_at, r.id))));
end $$;

-- ---------------------------------------------------------------- one function per caller

create or replace function ssc.web_reserve(p_token_hash bytea, p_id uuid, p_machine text, p_starts_at timestamptz,
                                           p_ends_at timestamptz, p_amounts jsonb)
returns jsonb
language sql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
  select ssc._reserve(ssc._require_member(p_token_hash), 'web', p_id, p_machine, p_starts_at, p_ends_at, p_amounts)
$$;

create or replace function ssc.ax_reserve(p_linux_account text, p_id uuid, p_machine text, p_starts_at timestamptz,
                                          p_ends_at timestamptz, p_amounts jsonb)
returns jsonb
language sql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
  select ssc._reserve(ssc._member_by_linux_account(p_linux_account), 'ax', p_id, p_machine, p_starts_at, p_ends_at,
                      p_amounts)
$$;

create or replace function ssc.tcad_reserve(p_linux_account text, p_id uuid, p_machine text, p_starts_at timestamptz,
                                            p_ends_at timestamptz, p_amounts jsonb)
returns jsonb
language sql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
  select ssc._reserve(ssc._member_by_linux_account(p_linux_account), 'tcad', p_id, p_machine, p_starts_at, p_ends_at,
                      p_amounts)
$$;

create or replace function ssc.web_cancel(p_token_hash bytea, p_id uuid)
returns jsonb
language sql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$ select ssc._cancel(ssc._require_member(p_token_hash), 'web', p_id) $$;

create or replace function ssc.ax_cancel(p_linux_account text, p_id uuid)
returns jsonb
language sql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$ select ssc._cancel(ssc._member_by_linux_account(p_linux_account), 'ax', p_id) $$;

create or replace function ssc.tcad_cancel(p_linux_account text, p_id uuid)
returns jsonb
language sql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$ select ssc._cancel(ssc._member_by_linux_account(p_linux_account), 'tcad', p_id) $$;

create or replace function ssc.web_change_end(p_token_hash bytea, p_id uuid, p_ends_at timestamptz)
returns jsonb
language sql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$ select ssc._change_end(ssc._require_member(p_token_hash), 'web', p_id, p_ends_at) $$;

create or replace function ssc.ax_change_end(p_linux_account text, p_id uuid, p_ends_at timestamptz)
returns jsonb
language sql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$ select ssc._change_end(ssc._member_by_linux_account(p_linux_account), 'ax', p_id, p_ends_at) $$;

create or replace function ssc.tcad_change_end(p_linux_account text, p_id uuid, p_ends_at timestamptz)
returns jsonb
language sql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$ select ssc._change_end(ssc._member_by_linux_account(p_linux_account), 'tcad', p_id, p_ends_at) $$;

grant execute on function ssc.web_reserve(bytea, uuid, text, timestamptz, timestamptz, jsonb),
                          ssc.web_cancel(bytea, uuid),
                          ssc.web_change_end(bytea, uuid, timestamptz),
                          ssc.op_cancel(bytea, uuid, text)
   to ssc_web;
grant execute on function ssc.ax_reserve(text, uuid, text, timestamptz, timestamptz, jsonb),
                          ssc.ax_cancel(text, uuid),
                          ssc.ax_change_end(text, uuid, timestamptz),
                          ssc.ax_my_reservations(text),
                          ssc.ax_reservation_events(bigint, int),
                          ssc.ax_upcoming_reservations(int)
   to ssc_ax;
grant execute on function ssc.tcad_reserve(text, uuid, text, timestamptz, timestamptz, jsonb),
                          ssc.tcad_cancel(text, uuid),
                          ssc.tcad_change_end(text, uuid, timestamptz)
   to ssc_tcad;
