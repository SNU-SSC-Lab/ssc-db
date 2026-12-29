-- Reservations of the FPGA boards, by the day (SPEC-0005).
--
-- Every writer begins with _equipment_lock: the member first, then the boards. A reservation changes and an event is
-- written only under the lock of its board.
--
-- The writers and the page ask the same functions what is past and what may be picked up. The values of a locker leave
-- the database only in _equipment_own.

-- ---------------------------------------------------------------- the clock

-- The clock of the rules, in Korea. Its day is the one of _today().
create or replace function ssc._equipment_now()
returns timestamp
language sql stable
as $$
  select ssc._today() + (now() at time zone 'Asia/Seoul')::time
$$;

-- ---------------------------------------------------------------- the rules

create or replace function ssc._equipment_holder(p_item bigint)
returns ssc.equipment_reservations
language sql stable
as $$
  select * from ssc.equipment_reservations where item_id = p_item and status = 'picked_up'
$$;

-- The last day on which a reservation can be picked up: the day after its first one, or after the board came back.
-- While somebody is late with the board, it is the last day of the reservation.
create or replace function ssc._equipment_pickup_until(r ssc.equipment_reservations)
returns date
language sql stable
as $$
  select case when r.starts_on <= ssc._today() and (ssc._equipment_holder(r.item_id)).id is not null then r.ends_on
              else least(r.ends_on, 1 + greatest(r.starts_on, (
                select max(returned_at) at time zone 'Asia/Seoul' from ssc.equipment_reservations
                 where item_id = r.item_id)::date)) end
$$;

-- Whether nobody picked a reservation up in time. The first condition is only for speed: that time is never over before
-- the second day, and most reservations are still to come.
create or replace function ssc._equipment_is_missed(r ssc.equipment_reservations)
returns boolean
language sql stable
as $$
  select r.status = 'reserved' and r.starts_on < ssc._today() and ssc._equipment_pickup_until(r) < ssc._today()
$$;

-- Why a member who has not picked the board up cannot do it today: 'expired' | 'too_early' | 'previous_not_returned' |
-- 'has_overdue', or null.
create or replace function ssc._equipment_pickup_refusal(r ssc.equipment_reservations)
returns text
language sql stable
as $$
  select case when r.status <> 'reserved' or ssc._equipment_is_missed(r) then 'expired'
              when r.starts_on > ssc._today() then 'too_early'
              when (ssc._equipment_holder(r.item_id)).id is not null then 'previous_not_returned'
              when ssc._equipment_member_refusal(r.member_id) = 'has_overdue' then 'has_overdue' end
$$;

-- The reservations that take their board. One that nobody picked up in time does not, also before a writer closes it.
create or replace function ssc._equipment_live()
returns setof ssc.equipment_reservations
language sql stable
as $$
  select * from ssc.equipment_reservations r
   where r.status in ('reserved', 'picked_up') and not ssc._equipment_is_missed(r)
$$;

create or replace function ssc._equipment_is_taken(p_item bigint, p_from date, p_to date)
returns boolean
language sql stable
as $$
  select exists (select from ssc._equipment_live() where item_id = p_item and starts_on <= p_to and ends_on >= p_from)
$$;

-- Why nobody can reserve a board now, whatever the days: 'unavailable' | 'item_overdue', or null.
create or replace function ssc._equipment_item_refusal(i ssc.equipment_items)
returns text
language sql stable
as $$
  select case when i.condition <> 'available'
                or (select passcode from ssc.equipment_lockers where id = i.locker_id) is null then 'unavailable'
              when (ssc._equipment_holder(i.id)).ends_on < ssc._today() then 'item_overdue' end
$$;

-- Why a member cannot reserve any board now: 'has_overdue' | 'limit_reached', or null.
create or replace function ssc._equipment_member_refusal(p_member_id bigint)
returns text
language sql stable
as $$
  select case when bool_or(status = 'picked_up' and ends_on < ssc._today()) then 'has_overdue'
              when count(*) > 0 then 'limit_reached' end
    from ssc._equipment_live() where member_id = p_member_id
$$;

-- ---------------------------------------------------------------- locking, and closing what is past

create or replace function ssc._equipment_log(p_event text, r ssc.equipment_reservations,
                                              p_actor_id bigint default null, p_detail jsonb default '{}')
returns void
language sql volatile
as $$
  insert into ssc.equipment_events (event, item_id, reservation_id, member_id, actor_id, detail)
  values (p_event, r.item_id, r.id, r.member_id, p_actor_id, p_detail)
$$;

-- Ends a reservation without a return: nobody came, somebody cancelled it, or the board is lost.
create or replace function ssc._equipment_close(r ssc.equipment_reservations, p_status text, p_event text,
                                                p_actor_id bigint default null, p_detail jsonb default '{}')
returns void
language sql volatile
as $$
  update ssc.equipment_reservations set status = p_status, updated_at = now() where id = r.id;
  select ssc._equipment_log(p_event, r, p_actor_id, p_detail)
$$;

-- Closes the reservations of these boards that were not picked up in time. Nobody missed the time of one whose board
-- never came back, so the club cancels that one.
create or replace function ssc._equipment_settle(p_items bigint[])
returns void
language plpgsql volatile
as $$
declare r ssc.equipment_reservations;
begin
  for r in select * from ssc.equipment_reservations e
            where e.item_id = any(p_items) and ssc._equipment_is_missed(e)
            order by e.starts_on loop
    if (ssc._equipment_holder(r.item_id)).id is null then
      perform ssc._equipment_close(r, 'no_show', 'no_show');
    else
      perform ssc._equipment_close(r, 'cancelled', 'cancelled_by_club', null, '{"cause": "previous_not_returned"}');
    end if;
  end loop;
end $$;

-- Locks these members, then these boards and every board that the members have or wait for, in the order of their IDs.
create or replace function ssc._equipment_lock(p_members bigint[], p_items bigint[])
returns void
language plpgsql volatile
as $$
declare v_items bigint[];
begin
  perform from ssc.members where id = any(p_members) order by id for update;
  select array_agg(id) into v_items from (
    select id from ssc.equipment_items
     where id = any(p_items)
        or id in (select item_id from ssc.equipment_reservations
                   where member_id = any(p_members) and status in ('reserved', 'picked_up'))
     order by id for update) boards;
  perform ssc._equipment_settle(v_items);
end $$;

-- The member of a session, locked together with the board p_item. Asked again after the wait, because the member may
-- have been deactivated meanwhile.
create or replace function ssc._equipment_lock_me(p_token_hash bytea, p_item bigint default null)
returns ssc.members
language plpgsql volatile
as $$
declare me ssc.members := ssc._require_member(p_token_hash);
begin
  perform ssc._equipment_lock(array[me.id], array[p_item]);
  return ssc._require_member(p_token_hash);
end $$;

-- ---------------------------------------------------------------- the page

create or replace function ssc._equipment_own(r ssc.equipment_reservations)
returns jsonb
language sql stable
as $$
  select jsonb_build_object(
    'id', r.id, 'item_id', r.item_id, 'starts_on', r.starts_on, 'ends_on', r.ends_on, 'status', r.status,
    'pickup_until', case when r.status = 'reserved' then ssc._equipment_pickup_until(r) end,
    'pickup_refusal', case when r.status = 'reserved' then ssc._equipment_pickup_refusal(r) end,
    'locker', case when r.status = 'picked_up' or ssc._equipment_pickup_refusal(r) is null then (
      select jsonb_build_object('location', l.location, 'passcode', l.passcode)
        from ssc.equipment_items i join ssc.equipment_lockers l on l.id = i.locker_id where i.id = r.item_id) end)
$$;

-- The boards with their reservations from p_from to p_to. A board that did not come back counts as taken until today.
-- The day of a reservation is for everybody, and the rest of it for its member and for owners.
create or replace function ssc.web_equipment(p_token_hash bytea, p_from date, p_to date)
returns jsonb
language plpgsql stable security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  me ssc.members := ssc._require_member(p_token_hash);
  v_is_owner boolean := me.role >= 'owner';
begin
  if (p_from <= p_to) is not true then
    raise exception 'p_from must not be after p_to' using errcode = '22023';
  end if;
  -- Written as json and read once as jsonb, which takes half the time of building jsonb step by step.
  return json_build_object(
    'result', 'ok',
    'today', ssc._today(),
    'refusal', ssc._equipment_member_refusal(me.id),
    'my_reservations', array_to_json(array(
      select ssc._equipment_own(r) from ssc._equipment_live() r where r.member_id = me.id
       order by r.starts_on, r.item_id)),
    'items', array_to_json(array(
      select json_build_object(
               'id', i.id, 'model', i.model, 'case_label', i.case_label, 'has_cable', i.has_cable,
               'condition', i.condition, 'refusal', ssc._equipment_item_refusal(i),
               'note', case when v_is_owner then i.note end,
               'asset_code', case when v_is_owner then i.asset_code end,
               'updated_at', case when v_is_owner then i.updated_at end,
               'reservations', array_to_json(array(
                 select json_build_object('starts_on', r.starts_on, 'ends_on', r.ends_on, 'mine', r.member_id = me.id,
                                          'id', case when seen.whole then r.id end,
                                          'status', case when seen.whole then r.status end,
                                          'name', case when seen.whole then m.display_name end)
                   from ssc._equipment_live() r
                   join ssc.members m on m.id = r.member_id
                  cross join lateral (select v_is_owner or r.member_id = me.id) seen (whole)
                  where r.item_id = i.id and r.starts_on <= p_to
                    and (r.ends_on >= p_from or r.status = 'picked_up' and ssc._today() >= p_from)
                  order by r.starts_on)))
        from ssc.equipment_items i order by i.sort_order)))::jsonb;
end $$;

-- ---------------------------------------------------------------- what a member does

create or replace function ssc._equipment_reserve(p_actor_id bigint, p_member_id bigint, p_id uuid, p_item bigint,
                                                  p_starts_on date, p_ends_on date, p_override_reason text)
returns jsonb
language plpgsql volatile
as $$
declare
  i ssc.equipment_items;
  r ssc.equipment_reservations;
  v_refusal text;
begin
  if p_id is null then
    raise exception 'p_id is required' using errcode = '22023';
  end if;
  select * into r from ssc.equipment_reservations where id = p_id;
  if found then
    return ssc._answer(case
      when (r.member_id, r.item_id, r.starts_on, r.ends_on, r.override_reason)
           is not distinct from (p_member_id, p_item, p_starts_on, p_ends_on, p_override_reason)
       and r.status in ('reserved', 'picked_up') then 'unchanged' else 'id_conflict' end);
  end if;
  select * into i from ssc.equipment_items where id = p_item;
  v_refusal := case
    when i.id is null then 'not_found'
    when (p_starts_on between ssc._today() and ssc._today() + 28
          and p_ends_on between p_starts_on and p_starts_on + case when p_override_reason is null then 6 else 181 end)
         is not true then 'out_of_range'
    else coalesce(
      nullif(ssc._equipment_member_refusal(p_member_id),
             case when p_override_reason is not null then 'limit_reached' end),
      ssc._equipment_item_refusal(i),
      case when ssc._equipment_is_taken(p_item, p_starts_on, p_ends_on) then 'overlap' end) end;
  if v_refusal is not null then
    return ssc._answer(v_refusal);
  end if;
  insert into ssc.equipment_reservations (id, item_id, member_id, starts_on, ends_on, override_reason)
  values (p_id, p_item, p_member_id, p_starts_on, p_ends_on, p_override_reason)
  on conflict (id) do nothing returning * into r;
  if not found then                                      -- somebody took the ID at the same moment, for another board
    return ssc._answer('id_conflict');
  end if;
  perform ssc._equipment_log('booked', r, p_actor_id);
  return ssc._answer('booked');
end $$;

create or replace function ssc.web_equipment_reserve(p_token_hash bytea, p_id uuid, p_item bigint, p_starts_on date,
                                                     p_ends_on date)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare me ssc.members := ssc._equipment_lock_me(p_token_hash, p_item);
begin
  return ssc._equipment_reserve(me.id, me.id, p_id, p_item, p_starts_on, p_ends_on, null);
end $$;

create or replace function ssc.web_equipment_cancel(p_token_hash bytea, p_id uuid)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  me ssc.members := ssc._equipment_lock_me(p_token_hash);
  r ssc.equipment_reservations;
begin
  select * into r from ssc.equipment_reservations where id = p_id and member_id = me.id;
  if r.status = 'reserved' then
    perform ssc._equipment_close(r, 'cancelled', 'cancelled', me.id);
    return ssc._answer('cancelled');
  end if;
  return ssc._answer(case when r.id is null then 'not_found'
                          when r.picked_up_at is not null then 'already_picked_up'
                          else 'unchanged' end);
end $$;

create or replace function ssc.web_equipment_pickup(p_token_hash bytea, p_id uuid)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  me ssc.members := ssc._equipment_lock_me(p_token_hash);
  r ssc.equipment_reservations;
  v_result text;
begin
  select * into r from ssc.equipment_reservations where id = p_id and member_id = me.id;
  v_result := case when r.id is null then 'not_found'
                   when r.picked_up_at is not null then 'unchanged'
                   else coalesce(ssc._equipment_pickup_refusal(r), 'picked_up') end;
  if v_result = 'picked_up' then
    update ssc.equipment_reservations
       set status = 'picked_up', picked_up_at = ssc._equipment_now() at time zone 'Asia/Seoul', updated_at = now()
     where id = r.id;
    perform ssc._equipment_log('picked_up', r, me.id);
  end if;
  return ssc._answer(v_result);
end $$;

-- Extends a reservation by up to seven days, from the day before its end on.
create or replace function ssc.web_equipment_extend(p_token_hash bytea, p_id uuid, p_ends_on date)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  me ssc.members := ssc._equipment_lock_me(p_token_hash);
  r ssc.equipment_reservations;
  v_result text;
begin
  select * into r from ssc.equipment_reservations where id = p_id and member_id = me.id;
  v_result := case
    when r.id is null then 'not_found'
    when r.status <> 'picked_up' then 'not_picked_up'
    when p_ends_on = r.ends_on then 'unchanged'
    when ssc._equipment_member_refusal(me.id) = 'has_overdue' then 'has_overdue'
    when ssc._today() < r.ends_on - 1 then 'too_early'
    when (p_ends_on between r.ends_on + 1 and r.ends_on + 7) is not true then 'out_of_range'
    when ssc._equipment_is_taken(r.item_id, r.ends_on + 1, p_ends_on) then 'overlap'
    else 'extended' end;
  if v_result = 'extended' then
    update ssc.equipment_reservations set ends_on = p_ends_on, updated_at = now() where id = r.id;
    perform ssc._equipment_log('extended', r, me.id,
                               jsonb_build_object('old_ends_on', r.ends_on, 'new_ends_on', p_ends_on));
  end if;
  return ssc._answer(v_result);
end $$;

-- ---------------------------------------------------------------- a board comes back, or goes out of use

-- Gives a board another condition. Nobody can reserve one that is not available, so its reservations go.
create or replace function ssc._equipment_set_condition(p_item bigint, p_condition text, p_actor_id bigint)
returns void
language sql volatile
as $$
  update ssc.equipment_items set condition = p_condition, updated_at = now() where id = p_item;
  select ssc._equipment_close(r, 'cancelled', 'cancelled_by_club', p_actor_id, jsonb_build_object('cause', p_condition))
    from ssc.equipment_reservations r
   where r.item_id = p_item and r.status = 'reserved' and p_condition <> 'available'
   order by r.starts_on
$$;

create or replace function ssc._equipment_take_back(r ssc.equipment_reservations, p_has_cable boolean, p_note text,
                                                    p_actor_id bigint)
returns void
language sql volatile
as $$
  update ssc.equipment_reservations
     set status = 'returned', returned_at = ssc._equipment_now() at time zone 'Asia/Seoul',
         returned_with_cable = p_has_cable, return_note = p_note, updated_at = now()
   where id = r.id;
  select ssc._equipment_log('returned', r, p_actor_id);
  select ssc._equipment_log('cable_missing', r, p_actor_id)
    from ssc.equipment_items where id = r.item_id and has_cable and not p_has_cable;
  update ssc.equipment_items set has_cable = p_has_cable, updated_at = now() where id = r.item_id
$$;

-- What the member writes about a board that does not work becomes the note of the board, where the owners see it.
create or replace function ssc.web_equipment_return(p_token_hash bytea, p_id uuid, p_has_cable boolean,
                                                    p_usable boolean, p_note text)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  me ssc.members := ssc._equipment_lock_me(p_token_hash);
  v_note text := ssc._reason(p_note);
  r ssc.equipment_reservations;
  v_result text;
begin
  if p_has_cable is null or p_usable is null then
    raise exception 'p_has_cable and p_usable are required' using errcode = '22023';
  end if;
  select * into r from ssc.equipment_reservations where id = p_id and member_id = me.id;
  v_result := case when r.id is null then 'not_found'
                   when r.picked_up_at is null then 'not_picked_up'
                   when r.status <> 'picked_up' then 'unchanged'
                   when not p_usable and v_note is null then 'note_required'
                   else 'returned' end;
  if v_result = 'returned' then
    perform ssc._equipment_take_back(r, p_has_cable, v_note, me.id);
    if not p_usable then
      perform ssc._equipment_log('returned_unusable', r, me.id, jsonb_build_object('note', v_note));
      update ssc.equipment_items set note = v_note where id = r.item_id;
      perform ssc._equipment_set_condition(r.item_id, 'broken', me.id);
    end if;
  end if;
  return ssc._answer(v_result);
end $$;

-- ---------------------------------------------------------------- owners

-- Sets everything that can change on a board. An empty note or asset code removes the old one. While a member has the
-- board, its condition stays. p_updated_at is the one on the page that the owner filled in, so that an old page does not
-- undo what a member reported since.
create or replace function ssc.op_equipment_update_item(p_token_hash bytea, p_item bigint, p_condition text,
                                                        p_has_cable boolean, p_note text, p_asset_code text,
                                                        p_updated_at timestamptz)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  v_owner ssc.members := ssc._require_owner(ssc._session_member(p_token_hash));
  v_note text := ssc._reason(p_note);
  v_asset_code text := ssc._reason(p_asset_code);
  i ssc.equipment_items;
begin
  -- Before the table checks them, because its error would show the note.
  if (p_condition in ('available', 'broken', 'lost', 'retired') and p_has_cable is not null and p_updated_at is not null)
     is not true then
    raise exception 'p_condition must be available, broken, lost or retired, and p_has_cable and p_updated_at are required'
      using errcode = '22023';
  end if;
  perform ssc._equipment_lock('{}', array[p_item]);
  perform ssc._require_owner(ssc._session_member(p_token_hash));  -- again, because the wait may have been long
  select * into i from ssc.equipment_items where id = p_item;
  if not found then
    return ssc._answer('not_found');
  end if;
  if i.updated_at <> p_updated_at then
    return ssc._answer('changed');
  end if;
  if (i.condition, i.has_cable, i.note, i.asset_code)
     is not distinct from (p_condition, p_has_cable, v_note, v_asset_code) then
    return ssc._answer('unchanged');
  end if;
  if i.condition is distinct from p_condition and (ssc._equipment_holder(p_item)).id is not null then
    return ssc._answer('has_active_loan');
  end if;
  update ssc.equipment_items set has_cable = p_has_cable, note = v_note, asset_code = v_asset_code, updated_at = now()
   where id = p_item;
  insert into ssc.equipment_events (event, item_id, actor_id, detail)
  values ('item_updated', p_item, v_owner.id, jsonb_build_object('condition', p_condition, 'has_cable', p_has_cable));
  if i.condition is distinct from p_condition then
    if p_condition = 'lost' then
      insert into ssc.equipment_events (event, item_id, actor_id, detail)
      values ('marked_lost', p_item, v_owner.id, jsonb_build_object('reason', v_note));
    end if;
    perform ssc._equipment_set_condition(p_item, p_condition, v_owner.id);
  end if;
  return ssc._answer('updated');
end $$;

-- Gives a member a board beside the one of their own. Every rule of a reservation holds but the 7 days.
create or replace function ssc.op_equipment_reserve(p_token_hash bytea, p_id uuid, p_member_id bigint, p_item bigint,
                                                    p_starts_on date, p_ends_on date, p_reason text)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  v_owner ssc.members := ssc._require_owner(ssc._session_member(p_token_hash));
  v_reason text := ssc._reason(p_reason);
begin
  if v_reason is null then
    return ssc._answer('reason_required');
  end if;
  perform ssc._equipment_lock(array[p_member_id], array[p_item]);
  perform ssc._require_owner(ssc._session_member(p_token_hash));  -- again, as above
  if not exists (select from ssc.members where id = p_member_id and active) then
    return ssc._answer('not_found');
  end if;
  return ssc._equipment_reserve(v_owner.id, p_member_id, p_id, p_item, p_starts_on, p_ends_on, v_reason);
end $$;

-- 'cancel' ends a reservation that waits, 'return' takes a board back for its member, 'lost' gives it up.
create or replace function ssc.op_equipment_resolve(p_token_hash bytea, p_id uuid, p_action text, p_has_cable boolean,
                                                    p_reason text)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  v_owner ssc.members := ssc._require_owner(ssc._session_member(p_token_hash));
  v_reason text := ssc._reason(p_reason);
  v_before text := case when p_action = 'cancel' then 'reserved' else 'picked_up' end;
  v_after text := case p_action when 'cancel' then 'cancelled' when 'return' then 'returned'
                                when 'lost' then 'lost' end;
  r ssc.equipment_reservations;
begin
  if v_after is null or (p_action = 'return' and p_has_cable is null) then
    raise exception 'p_action must be cancel, return or lost, and return needs p_has_cable' using errcode = '22023';
  end if;
  if v_reason is null then
    return ssc._answer('reason_required');
  end if;
  perform ssc._equipment_lock(array(select member_id from ssc.equipment_reservations where id = p_id), '{}');
  perform ssc._require_owner(ssc._session_member(p_token_hash));  -- again, as above
  select * into r from ssc.equipment_reservations where id = p_id;
  if r.status is distinct from v_before then
    return ssc._answer(case when r.id is null then 'not_found' when r.status = v_after then 'unchanged'
                            else 'not_allowed' end);
  end if;
  case p_action
    when 'cancel' then
      perform ssc._equipment_close(r, 'cancelled', 'cancelled_by_club', v_owner.id,
                                   jsonb_build_object('cause', 'operator', 'reason', v_reason));
    when 'return' then
      perform ssc._equipment_take_back(r, p_has_cable, v_reason, v_owner.id);
    when 'lost' then
      perform ssc._equipment_close(r, 'lost', 'marked_lost', v_owner.id, jsonb_build_object('reason', v_reason));
      perform ssc._equipment_set_condition(r.item_id, 'lost', v_owner.id);
  end case;
  return ssc._answer('resolved');
end $$;

create or replace function ssc._require_admin(p_me ssc.members)
returns ssc.members
language plpgsql stable
as $$
begin
  if (p_me.role >= 'admin') is not true then
    raise exception 'admin or above only' using errcode = '42501';
  end if;
  return p_me;
end $$;

-- Sets where the boards are and the code that opens it, for an admin or above. The event says only who and when.
create or replace function ssc.op_equipment_set_locker(p_token_hash bytea, p_locker text, p_location text,
                                                       p_passcode text)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  v_admin ssc.members := ssc._require_admin(ssc._session_member(p_token_hash));
  v_location text := btrim(p_location);
  v_passcode text := btrim(p_passcode);
begin
  if (length(v_location) between 1 and 200 and length(v_passcode) between 1 and 200) is not true then
    return ssc._answer('bad_request');
  end if;
  perform ssc._equipment_lock('{}', array(select id from ssc.equipment_items));
  perform ssc._require_admin(ssc._session_member(p_token_hash));  -- again, as above
  update ssc.equipment_lockers
     set location = v_location, passcode = v_passcode, updated_at = now(), updated_by = 'web:' || v_admin.id
   where id = p_locker;
  if not found then
    return ssc._answer('not_found');
  end if;
  insert into ssc.equipment_events (event, actor_id) values ('locker_updated', v_admin.id);
  return ssc._answer('updated');
end $$;

-- ---------------------------------------------------------------- members who leave

-- _change_members calls this for the members that it has deactivated, after it has written all of them: the boards are
-- locked after the last member. What waits is cancelled. A board that is out stays with the member, and the owners
-- hear of it.
create or replace function ssc._equipment_leave(p_members bigint[], p_actor_id bigint)
returns void
language sql volatile
as $$
  select ssc._equipment_lock(p_members, '{}');
  select ssc._equipment_log('inactive_holder', r, p_actor_id)
    from ssc.equipment_reservations r where r.member_id = any(p_members) and r.status = 'picked_up';
  select ssc._equipment_close(r, 'cancelled', 'cancelled', p_actor_id, '{"cause": "member_inactive"}')
    from ssc.equipment_reservations r where r.member_id = any(p_members) and r.status = 'reserved'
$$;

-- ---------------------------------------------------------------- the control

-- Closes what is past on every board, writes the notices of the day from nine o'clock on, and answers the events after
-- p_after. It locks all boards, so no writer still holds back an event that is older than one of these. No emails and
-- no Google IDs.
create or replace function ssc.ax_equipment_events(p_after bigint, p_limit int)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
begin
  if p_limit is null or p_limit not between 1 and 500 then
    raise exception 'p_limit must be between 1 and 500' using errcode = '22023';
  end if;
  perform ssc._equipment_lock('{}', array(select id from ssc.equipment_items));
  if ssc._equipment_now()::time >= '09:00' then
    insert into ssc.equipment_events (event, item_id, reservation_id, member_id, on_date)
    select notice.event, r.item_id, r.id, r.member_id, ssc._today()
      from ssc._equipment_live() r
     cross join lateral (select case
             when r.status = 'picked_up' and r.ends_on = ssc._today() + 1 then 'due_tomorrow'
             when r.status = 'picked_up' and r.ends_on < ssc._today() then 'overdue'
             when r.status = 'reserved' and ssc._equipment_pickup_refusal(r) = 'previous_not_returned'
             then 'previous_overdue' end) notice (event)
     where r.starts_on <= ssc._today() and notice.event is not null
     order by r.starts_on
    on conflict (reservation_id, event, on_date) do nothing;
  end if;
  -- Written as json and read once as jsonb, which takes half the time of building jsonb step by step.
  return (
    select json_build_object('result', 'ok', 'events', coalesce(json_agg(happened), '[]'))
      from (select e.id, e.at, e.event, e.on_date, i.model, i.case_label, e.reservation_id, r.starts_on, r.ends_on,
                   m.slack_user_id, m.display_name, e.detail
              from ssc.equipment_events e
              left join ssc.equipment_items i on i.id = e.item_id
              left join ssc.equipment_reservations r on r.id = e.reservation_id
              left join ssc.members m on m.id = e.member_id
             where e.id > coalesce(p_after, 0)
             order by e.id
             limit p_limit) happened)::jsonb;
end $$;

-- ---------------------------------------------------------------- privileges

grant execute on function ssc.web_equipment(bytea, date, date),
                          ssc.web_equipment_reserve(bytea, uuid, bigint, date, date),
                          ssc.web_equipment_cancel(bytea, uuid),
                          ssc.web_equipment_pickup(bytea, uuid),
                          ssc.web_equipment_extend(bytea, uuid, date),
                          ssc.web_equipment_return(bytea, uuid, boolean, boolean, text),
                          ssc.op_equipment_update_item(bytea, bigint, text, boolean, text, text, timestamptz),
                          ssc.op_equipment_reserve(bytea, uuid, bigint, bigint, date, date, text),
                          ssc.op_equipment_resolve(bytea, uuid, text, boolean, text),
                          ssc.op_equipment_set_locker(bytea, text, text, text)
   to ssc_web;
grant execute on function ssc.ax_equipment_events(bigint, int) to ssc_ax;
