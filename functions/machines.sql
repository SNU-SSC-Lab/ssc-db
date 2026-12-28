-- The page of the machines, and what an owner sets on them (SPEC-0002).

-- ---------------------------------------------------------------- the page

create or replace function ssc._newest_sample(p_machine text)
returns ssc.machine_samples
language sql stable
as $$
  select * from ssc.machine_samples where machine_id = p_machine order by sampled_at desc limit 1
$$;

-- The last sample as p_me may see it: who holds a seat is for that member and for owners. Null before the first.
create or replace function ssc._state_json(p_me ssc.members, p_machine text)
returns jsonb
language sql stable
as $$
  select jsonb_build_object(
    'sampled_at', s.sampled_at, 'cpu_percent', s.cpu_percent,
    'ram_used_gib', s.ram_used_gib, 'ram_total_gib', s.ram_total_gib,
    'seats', to_jsonb(array(
      select jsonb_build_object(
               'resource', seat.resource,
               'holder', case when seat.linux_account = p_me.linux_account then 'me' else 'other' end,
               'holder_name', case when seat.linux_account = p_me.linux_account then p_me.display_name
                                   when p_me.role >= 'owner'
                                   then coalesce(nullif(m.display_name, ''), seat.linux_account) end,
               'linux_account', case when p_me.role >= 'owner' then seat.linux_account end,
               'can_stop', p_me.role >= 'owner' and not ssc._has_reservation(p_machine, seat.linux_account),
               'idle_minutes', greatest(0, floor(extract(epoch from now() - seat.last_used_at) / 60)))
        from rows from (jsonb_to_recordset(s.seats) as (resource text, linux_account text, last_used_at timestamptz))
             with ordinality seat (resource, linux_account, last_used_at, position)
        left join ssc.members m on m.linux_account = seat.linux_account
       order by seat.position)))
    from ssc._newest_sample(p_machine) s where s.machine_id is not null
$$;

create or replace function ssc._machine_json(p_me ssc.members, m ssc.machines, p_from timestamptz, p_to timestamptz)
returns jsonb
language sql stable
as $$
  select jsonb_build_object(
    'id', m.id, 'name', m.name, 'open', m.open, 'closed_reason', m.closed_reason,
    'resources', to_jsonb(array(
      select jsonb_build_object('name', name, 'capacity', capacity, 'per_reservation', per_reservation)
        from ssc.resources where machine_id = m.id order by sort_order)),
    'bundles', to_jsonb(array(
      select jsonb_build_object('name', name, 'amounts', amounts)
        from ssc.bundles where machine_id = m.id order by sort_order)),
    'state', ssc._state_json(p_me, m.id),
    'reservations', to_jsonb(array(
      select ssc._reservation_json(r) || jsonb_build_object(
               'mine', r.member_id = p_me.id,
               'name', case when r.member_id = p_me.id or p_me.role >= 'owner' then holder.display_name end,
               'can_take_over', ssc._takeover_refusal(p_me, r, t.closes_at) is null,
               'takeover_closes_at', t.closes_at)
        from ssc.reservations r
        join ssc.members holder on holder.id = r.member_id
        left join ssc.takeovers t on t.reservation_id = r.id and t.state = 'open'
       where r.machine_id = m.id and r.state = 'booked' and r.starts_at < p_to and r.ends_at > p_from
       order by r.starts_at, r.id)))
$$;

create or replace function ssc._machines(p_me ssc.members, p_from timestamptz, p_to timestamptz)
returns jsonb
language sql stable
as $$
  select case
    when p_me.id is null then ssc._answer('no_account')
    when not (ssc._is_time(p_from) and ssc._is_time(p_to) and p_from < p_to) then ssc._answer('bad_time')
    else ssc._answer('ok', to_jsonb(ssc._waiting(p_me.id)) || jsonb_build_object(
           'now', now(), 'my_reservations', ssc._own_reservations(p_me.id),
           'machines', to_jsonb(array(
             select ssc._machine_json(p_me, m, p_from, p_to) from ssc.machines m order by m.id)))) end
$$;

create or replace function ssc.web_machines(p_token_hash bytea, p_from timestamptz, p_to timestamptz)
returns jsonb
language sql stable security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$ select ssc._machines(ssc._require_member(p_token_hash), p_from, p_to) $$;

create or replace function ssc.ax_machines(p_linux_account text, p_from timestamptz, p_to timestamptz)
returns jsonb
language sql stable security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$ select ssc._machines(ssc._member_by_linux_account(p_linux_account), p_from, p_to) $$;

create or replace function ssc.tcad_machines(p_linux_account text, p_from timestamptz, p_to timestamptz)
returns jsonb
language sql stable security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$ select ssc._machines(ssc._member_by_linux_account(p_linux_account), p_from, p_to) $$;

-- ---------------------------------------------------------------- owners

-- Stops or allows new reservations. Those that exist stay.
create or replace function ssc.op_set_open(p_token_hash bytea, p_machine text, p_open boolean, p_reason text)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  v_owner ssc.members := ssc._require_owner(ssc._session_member(p_token_hash));
  v_reason text := case when not p_open then ssc._reason(p_reason) end;
  m ssc.machines;
begin
  if not p_open and v_reason is null then
    return ssc._answer('reason_required');
  end if;
  select * into m from ssc.machines where id = p_machine for update;
  if not found then
    return ssc._answer('not_found');
  end if;
  if (m.open, m.closed_reason) is not distinct from (p_open, v_reason) then
    return ssc._answer('unchanged');
  end if;
  update ssc.machines set open = p_open, closed_reason = v_reason where id = p_machine;
  insert into ssc.reservation_events (machine_id, member_id, actor, action, detail)
  values (p_machine, v_owner.id, 'web:' || v_owner.id, 'machine_open_changed',
          jsonb_build_object('open', p_open, 'reason', v_reason));
  return ssc._answer('updated');
end $$;

-- The reservations that meet a moment at which more of a resource is taken than there is.
create or replace function ssc._over(p_machine text, p_resource text)
returns jsonb
language sql stable
as $$
  with too_much as materialized (
    select u.starts_at, u.ends_at
      from ssc._usage(p_machine) u
      join ssc.resources c on c.machine_id = p_machine and c.name = u.resource
     where u.resource = p_resource and u.used > c.capacity)
  select to_jsonb(array(
    select jsonb_build_object('id', r.id, 'name', m.display_name, 'starts_at', r.starts_at, 'ends_at', r.ends_at,
                              'resource', p_resource)
      from ssc.reservations r join ssc.members m on m.id = r.member_id
     where r.machine_id = p_machine and r.state = 'booked' and r.ends_at > now() and r.amounts ? p_resource
       and exists (select from too_much where too_much.starts_at < r.ends_at and too_much.ends_at > r.starts_at)
     order by r.starts_at, r.id))
$$;

-- Changes the limits. Reservations that no longer fit stay, and the answer lists them in "over".
create or replace function ssc.op_set_resource(p_token_hash bytea, p_machine text, p_resource text, p_capacity int,
                                               p_per_reservation int)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  v_owner ssc.members := ssc._require_owner(ssc._session_member(p_token_hash));
  v_resource ssc.resources;
  v_over jsonb;
begin
  if p_per_reservation is null or p_capacity is null or p_per_reservation not between 0 and p_capacity then
    return ssc._answer('out_of_range');
  end if;
  perform from ssc.machines where id = p_machine for update;
  select * into v_resource from ssc.resources where machine_id = p_machine and name = p_resource;
  if not found then
    return ssc._answer('not_found');
  end if;
  if (v_resource.capacity, v_resource.per_reservation) = (p_capacity, p_per_reservation) then
    return ssc._answer('unchanged');
  end if;
  update ssc.resources set capacity = p_capacity, per_reservation = p_per_reservation
   where machine_id = p_machine and name = p_resource;
  v_over := ssc._over(p_machine, p_resource);
  insert into ssc.reservation_events (machine_id, member_id, actor, action, detail)
  values (p_machine, v_owner.id, 'web:' || v_owner.id, 'resource_changed', jsonb_build_object(
            'resource', p_resource, 'capacity', p_capacity, 'per_reservation', p_per_reservation,
            'over_count', jsonb_array_length(v_over)));
  return ssc._answer('updated', jsonb_build_object('over', v_over));
end $$;

grant execute on function ssc.web_machines(bytea, timestamptz, timestamptz),
                          ssc.op_set_open(bytea, text, boolean, text),
                          ssc.op_set_resource(bytea, text, text, int, int)
   to ssc_web;
grant execute on function ssc.ax_machines(text, timestamptz, timestamptz) to ssc_ax;
grant execute on function ssc.tcad_machines(text, timestamptz, timestamptz) to ssc_tcad;
