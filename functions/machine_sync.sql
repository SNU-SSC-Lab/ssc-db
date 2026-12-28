-- What the PC tells and what it gets back, and the calculations that an owner stops (SPEC-0002).

-- ---------------------------------------------------------------- tcad_sync, step by step

-- A time that the PC measured. Without a time zone it could be hours off, and a clock that is ahead would keep
-- a reservation in use.
create or replace function ssc._measured_at(p_text text)
returns timestamptz
language plpgsql stable
as $$
begin
  if p_text !~ '(Z|[+-][0-9]{2}:?[0-9]{2})$' or p_text::timestamptz > now() + interval '5 minutes' then
    raise exception 'a time of p_sample has no time zone or lies in the future' using errcode = '22023';
  end if;
  return p_text::timestamptz;
end $$;

create or replace function ssc._read_sample(p_machine text, p_sample jsonb)
returns ssc.machine_samples
language plpgsql stable
as $$
declare s ssc.machine_samples;
begin
  if not coalesce(p_sample @@ '
       $.taken_at.type() == "string"
       && $.cpu_percent >= 0 && $.ram_used_gib >= 0 && $.ram_total_gib >= 0 && $.disk_free_gib >= 0
       && $.accounts.type() == "array" && $.seats.type() == "array"
       && !exists ($.seats[*] ? (!(@.resource.type() == "string" && @.linux_account.type() == "string"
                                   && @.last_used_at.type() == "string")))', false) then
    raise exception 'p_sample lacks a measurement or has one of the wrong kind' using errcode = '22023';
  end if;
  perform ssc._measured_at(seat ->> 'last_used_at') from jsonb_array_elements(p_sample -> 'seats') seat;
  s := jsonb_populate_record(null::ssc.machine_samples, p_sample);
  s.machine_id := p_machine;
  s.sampled_at := least(ssc._measured_at(p_sample ->> 'taken_at'), now());
  return s;
end $$;

-- Keeps one sample a minute for 30 days.
create or replace function ssc._store_sample(s ssc.machine_samples)
returns void
language sql volatile
as $$
  insert into ssc.machine_samples as old select s.*
  on conflict (machine_id, date_trunc('minute', sampled_at at time zone 'UTC')) do update
     set (sampled_at, cpu_percent, ram_used_gib, ram_total_gib, disk_free_gib, accounts, seats)
         = (excluded.sampled_at, excluded.cpu_percent, excluded.ram_used_gib, excluded.ram_total_gib,
            excluded.disk_free_gib, excluded.accounts, excluded.seats)
   where old.sampled_at <= excluded.sampled_at;
  delete from ssc.machine_samples where machine_id = s.machine_id and sampled_at < now() - interval '30 days'
$$;

-- Moves the last use of each account to the reservation of its member that runs. There is at most one.
create or replace function ssc._note_use(s ssc.machine_samples)
returns void
language sql volatile
as $$
  update ssc.reservations r
     set last_used_at = used.at
    from (select m.id as member_id, max((seat ->> 'last_used_at')::timestamptz) as at
            from jsonb_array_elements(s.seats) seat
            join ssc.members m on m.linux_account = seat ->> 'linux_account'
           group by m.id) used
   where r.member_id = used.member_id and r.machine_id = s.machine_id and ssc._runs(r)
     and used.at > coalesce(r.last_used_at, '-infinity')
$$;

-- p_waiting is [{"reservation_id", "linux_account", "since"}]: a reservation that runs without its seats, an account
-- whose calculation holds them, and since when. Waiting counts as use, so nobody loses a reservation that way.
-- After an hour one event tells it, once for each reservation.
create or replace function ssc._note_waiting(s ssc.machine_samples, p_waiting jsonb)
returns void
language sql volatile
as $$
  update ssc.reservations r set last_used_at = greatest(r.last_used_at, s.sampled_at)
   where r.machine_id = s.machine_id and ssc._runs(r)
     and r.id in (select (w ->> 'reservation_id')::uuid from jsonb_array_elements(p_waiting) w);
  insert into ssc.reservation_events (machine_id, reservation_id, member_id, actor, action, detail)
  select r.machine_id, r.id, r.member_id, 'tcad', 'waiting_for_calculation',
         jsonb_build_object('linux_accounts', jsonb_agg(w.linux_account), 'since', min(ssc._measured_at(w.since)))
    from jsonb_to_recordset(p_waiting) w (reservation_id uuid, linux_account text, since text)
    join ssc.reservations r on r.id = w.reservation_id and r.machine_id = s.machine_id and ssc._runs(r)
   where ssc._measured_at(w.since) <= now() - interval '1 hour'
   group by r.id
  on conflict (reservation_id) where action = 'waiting_for_calculation' do nothing
$$;

-- Whether a reservation of the account's member runs now.
create or replace function ssc._has_reservation(p_machine text, p_account text)
returns boolean
language sql stable
as $$
  select exists (select from ssc.reservations r join ssc.members m on m.id = r.member_id
                  where r.machine_id = p_machine and m.linux_account = p_account and ssc._runs(r))
$$;

-- A request is over when the PC has done it, or when the account has a reservation again: that protects what it runs.
create or replace function ssc._finish_stop_requests(p_machine text, p_stopped jsonb)
returns void
language sql volatile
as $$
  update ssc.stop_requests set finished_at = now()
   where machine_id = p_machine and finished_at is null
     and (id in (select value::bigint from jsonb_array_elements_text(p_stopped))
          or ssc._has_reservation(p_machine, linux_account))
$$;

-- What the PC acts on: the reservations that run or start within a day, the capacities and what is asked of it.
create or replace function ssc._work_for_pc(p_machine text)
returns jsonb
language sql stable
as $$
  select jsonb_build_object(
    'now', now(),
    'reservations', to_jsonb(array(
      select ssc._reservation_json(r) || jsonb_build_object('linux_account', m.linux_account)
        from ssc.reservations r join ssc.members m on m.id = r.member_id
       where r.machine_id = p_machine and r.state = 'booked' and r.ends_at > now()
         and r.starts_at <= now() + interval '24 hours' and m.linux_account is not null
       order by r.starts_at, r.id)),
    'capacity', (select jsonb_object_agg(name, capacity) from ssc.resources where machine_id = p_machine),
    'takeovers', to_jsonb(array(
      select jsonb_build_object('id', t.id, 'reservation_id', r.id, 'linux_account', m.linux_account,
                                'requested_at', t.requested_at, 'closes_at', t.closes_at)
        from ssc.takeovers t
        join ssc.reservations r on r.id = t.reservation_id
        join ssc.members m on m.id = r.member_id
       where r.machine_id = p_machine and t.state = 'open'
       order by t.id)),
    'stop_requests', to_jsonb(array(
      select jsonb_build_object('id', id, 'linux_account', linux_account, 'reason', reason,
                                'requested_at', requested_at)
        from ssc.stop_requests where machine_id = p_machine and finished_at is null
       order by id)))
$$;

create or replace function ssc.tcad_sync(p_machine text, p_sample jsonb)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare s ssc.machine_samples := ssc._read_sample(p_machine, p_sample);
begin
  perform from ssc.machines where id = p_machine for update;
  if not found then
    return ssc._answer('not_found');
  end if;
  perform ssc._begin_the_ten_minutes(p_machine);
  perform ssc._store_sample(s);
  perform ssc._note_use(s);
  perform ssc._note_waiting(s, p_sample -> 'waiting');
  perform ssc._settle_takeovers(p_machine, s.sampled_at);
  perform ssc._finish_stop_requests(p_machine, p_sample -> 'stopped');
  return ssc._answer('ok', ssc._work_for_pc(p_machine));
end $$;

-- ---------------------------------------------------------------- stopping a calculation

-- Asks the PC to end what an account still runs after its reservation.
create or replace function ssc._stop_calculation(p_me ssc.members, p_via text, p_machine text, p_account text,
                                                 p_reason text)
returns jsonb
language plpgsql volatile
as $$
declare
  v_reason text := ssc._reason(p_reason);
  v_refusal text;
begin
  perform from ssc.machines where id = p_machine for update;
  v_refusal := case
    when (p_me.role >= 'owner') is not true then 'forbidden'
    when not found then 'not_found'
    when v_reason is null then 'reason_required'
    when exists (select from ssc.stop_requests
                  where machine_id = p_machine and linux_account = p_account and finished_at is null)
      then 'already_asked'
    when ssc._no_news(p_machine) then 'no_news'
    when ssc._has_reservation(p_machine, p_account) then 'has_reservation'
    when not exists (select from ssc._newest_sample(p_machine) s, jsonb_array_elements(s.seats) seat
                      where seat ->> 'linux_account' = p_account)
      then 'nothing_runs' end;
  if v_refusal is not null then
    return ssc._answer(v_refusal);
  end if;
  insert into ssc.stop_requests (machine_id, linux_account, requested_by, reason)
  values (p_machine, p_account, p_me.id, v_reason);
  insert into ssc.reservation_events (machine_id, member_id, actor, action, detail)
  values (p_machine, (select id from ssc.members where linux_account = p_account), p_via || ':' || p_me.id,
          'calculation_stop_asked', jsonb_build_object('linux_account', p_account, 'reason', v_reason));
  return ssc._answer('asked');
end $$;

create or replace function ssc.op_stop_calculation(p_token_hash bytea, p_machine text, p_account text, p_reason text)
returns jsonb
language sql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
  select ssc._stop_calculation(ssc._require_owner(ssc._session_member(p_token_hash)), 'web', p_machine, p_account,
                               p_reason)
$$;

-- Answers 'forbidden' and raises nothing, because the PC reads every error of the database as "not reached".
create or replace function ssc.tcad_stop_calculation(p_linux_account text, p_machine text, p_account text, p_reason text)
returns jsonb
language sql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
  select ssc._stop_calculation(ssc._member_by_linux_account(p_linux_account), 'tcad', p_machine, p_account, p_reason)
$$;

grant execute on function ssc.op_stop_calculation(bytea, text, text, text) to ssc_web;
grant execute on function ssc.tcad_sync(text, jsonb),
                          ssc.tcad_stop_calculation(text, text, text, text)
   to ssc_tcad;
