-- Taking over a reservation that nobody uses (SPEC-0002).
--
-- A takeover is open until the member before uses TCAD again (withdrawn), or until that reservation is over or
-- ten minutes have passed without use (done). Until then it holds its time: _usage and _overlaps count it.

-- Whether a reservation was used within the three hours before p_at. The time until its member first
-- comes counts from its start.
create or replace function ssc._in_use(r ssc.reservations, p_at timestamptz)
returns boolean
language sql immutable
as $$
  select greatest(r.starts_at, r.last_used_at) > p_at - interval '3 hours'
$$;

create or replace function ssc._no_news(p_machine text)
returns boolean
language sql stable
as $$
  select not exists (select from ssc.machine_samples
                      where machine_id = p_machine and sampled_at >= now() - interval '5 minutes')
$$;

-- Why p_me may not take r over, or null if p_me may. The page and _take_over both ask here.
-- p_closes_at is the end of the ten minutes if a takeover of r is open.
create or replace function ssc._takeover_refusal(p_me ssc.members, r ssc.reservations, p_closes_at timestamptz)
returns jsonb
language sql stable
as $$
  select case
    when p_me.linux_account is null then ssc._answer('no_account')
    when r.id is null then ssc._answer('not_found')
    when r.member_id = p_me.id then ssc._answer('mine')
    when p_closes_at is not null then ssc._answer('already_asked', jsonb_build_object('closes_at', p_closes_at))
    when not ssc._runs(r) then ssc._answer('not_running')
    when ssc._no_news(r.machine_id) then ssc._answer('no_news')
    when ssc._in_use(r, now()) then ssc._answer('in_use', jsonb_build_object('last_used_at', r.last_used_at))
    else coalesce(ssc._closed(r.machine_id),
                  ssc._overlaps(p_me.id, r.machine_id, now(), now() + interval '10 minutes'))
  end
$$;

-- Books at once if there is room. Else asks for the time of p_target, whose member has ten minutes to come back.
create or replace function ssc._take_over(p_me ssc.members, p_via text, p_target uuid, p_id uuid,
                                          p_ends_at timestamptz, p_amounts jsonb)
returns jsonb
language plpgsql volatile
as $$
declare
  r ssc.reservations := ssc._lock_reservation(p_target);
  v_open ssc.takeovers;
  v_closes_at timestamptz := now() + interval '10 minutes';
  v_refusal jsonb;
  v_booking jsonb;
begin
  select * into v_open from ssc.takeovers where reservation_id = r.id and state = 'open';
  v_refusal := ssc._takeover_refusal(p_me, r, v_open.closes_at);
  if v_refusal ->> 'result' in ('no_account', 'not_found', 'mine') or v_open.member_id = p_me.id then
    return v_refusal;
  end if;
  v_booking := ssc._reserve(p_me, p_via, p_id, r.machine_id, now(), p_ends_at, p_amounts);
  if v_booking ->> 'result' <> 'short' then
    return v_booking;
  end if;
  v_refusal := coalesce(
    v_refusal,
    case when p_ends_at <= v_closes_at then ssc._answer('bad_time') end,
    ssc._short(r.machine_id, now(), p_ends_at, p_amounts, r.id));
  if v_refusal is not null then
    return v_refusal;
  end if;
  insert into ssc.takeovers (reservation_id, member_id, new_id, ends_at, amounts, closes_at)
  values (r.id, p_me.id, p_id, p_ends_at, p_amounts, v_closes_at);
  perform ssc._log(p_via || ':' || p_me.id, 'takeover_asked', r,
                   jsonb_build_object('by_member_id', p_me.id, 'closes_at', v_closes_at));
  return ssc._answer('asked', jsonb_build_object('closes_at', v_closes_at));
end $$;

-- The event tells the member who asked.
create or replace function ssc._close_takeover(t ssc.takeovers, p_state text, p_actor text, p_action text,
                                               p_detail jsonb default '{}')
returns void
language sql volatile
as $$
  update ssc.takeovers set state = p_state where id = t.id;
  insert into ssc.reservation_events (machine_id, reservation_id, member_id, actor, action, detail)
  select machine_id, id, t.member_id, p_actor, p_action, p_detail from ssc.reservations where id = t.reservation_id
$$;

-- Ends the reservation before, r, and books the new one from now. If the new one does not fit any more, because an
-- operator lowered a limit or the PC was away until its end, r goes on and an event says why.
create or replace function ssc._start_takeover(t ssc.takeovers, r ssc.reservations)
returns void
language plpgsql volatile
as $$
declare
  v_actor text := 'takeover:' || t.id;
  v_refusal jsonb := case when t.ends_at <= now() then ssc._answer('bad_time')
                          else ssc._short(r.machine_id, now(), t.ends_at, t.amounts, r.id) end;
begin
  if v_refusal is not null then
    perform ssc._close_takeover(t, 'done', v_actor, 'takeover_refused', v_refusal);
    return;
  end if;
  update ssc.takeovers set state = 'done' where id = t.id;
  if ssc._runs(r) then
    perform ssc._set_end(r, now(), v_actor, 'taken_over');
  end if;
  perform ssc._book(t.member_id, v_actor, t.new_id, r.machine_id, now(), t.ends_at, t.amounts);
end $$;

-- The member before has ten minutes from when the PC can tell it. If the PC was away since the question, they begin
-- now. The caller has not stored the new sample yet.
create or replace function ssc._begin_the_ten_minutes(p_machine text)
returns void
language sql volatile
as $$
  update ssc.takeovers t set closes_at = now() + interval '10 minutes'
    from ssc.reservations r
   where r.id = t.reservation_id and r.machine_id = p_machine and t.state = 'open' and t.closes_at <= now()
     and not exists (select from ssc.machine_samples
                      where machine_id = p_machine and sampled_at >= t.requested_at)
$$;

-- Closes every open takeover that is decided. p_known_until is the time of the last sample, so nobody loses a
-- reservation before the PC could tell that it is used again.
create or replace function ssc._settle_takeovers(p_machine text, p_known_until timestamptz default '-infinity')
returns void
language plpgsql volatile
as $$
declare
  t ssc.takeovers;
  r ssc.reservations;
begin
  for t in select waits.* from ssc.takeovers waits join ssc.reservations before on before.id = waits.reservation_id
            where waits.state = 'open' and before.machine_id = p_machine order by waits.id loop
    select * into r from ssc.reservations where id = t.reservation_id;
    if ssc._in_use(r, t.requested_at) then
      perform ssc._close_takeover(t, 'withdrawn', 'takeover:' || t.id, 'takeover_withdrawn');
    elsif not ssc._runs(r) or t.closes_at <= p_known_until then
      perform ssc._start_takeover(t, r);
    end if;
  end loop;
end $$;

-- ---------------------------------------------------------------- one function per caller

create or replace function ssc.web_take_over(p_token_hash bytea, p_target uuid, p_id uuid, p_ends_at timestamptz,
                                             p_amounts jsonb)
returns jsonb
language sql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
  select ssc._take_over(ssc._require_member(p_token_hash), 'web', p_target, p_id, p_ends_at, p_amounts)
$$;

create or replace function ssc.ax_take_over(p_linux_account text, p_target uuid, p_id uuid, p_ends_at timestamptz,
                                            p_amounts jsonb)
returns jsonb
language sql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
  select ssc._take_over(ssc._member_by_linux_account(p_linux_account), 'ax', p_target, p_id, p_ends_at, p_amounts)
$$;

create or replace function ssc.tcad_take_over(p_linux_account text, p_target uuid, p_id uuid, p_ends_at timestamptz,
                                              p_amounts jsonb)
returns jsonb
language sql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
  select ssc._take_over(ssc._member_by_linux_account(p_linux_account), 'tcad', p_target, p_id, p_ends_at, p_amounts)
$$;

grant execute on function ssc.web_take_over(bytea, uuid, uuid, timestamptz, jsonb) to ssc_web;
grant execute on function ssc.ax_take_over(text, uuid, uuid, timestamptz, jsonb) to ssc_ax;
grant execute on function ssc.tcad_take_over(text, uuid, uuid, timestamptz, jsonb) to ssc_tcad;
