-- The rules for changing members (SPEC-0001). The site, AX and deploy/members.sh all come through _change_members.
--
-- A change is an object with a slack_user_id and the new value of each column to set. The other columns stay.
-- A Slack ID that nobody has yet is a new member. A list names each member once.
--
-- Every change locks the machines first, like every writer of reservations: a member who leaves loses them. The same
-- lock lets one change at a time look at the other members, for a taken email or the last superadmin. The FPGA boards
-- are locked last, once every member of the list is written.

-- The member of each change as it is and as it will be. before is null for a new one. A tab or a line break in a name
-- would break the table of members.sh list, so every white space becomes one space.
create or replace function ssc._changes(p_changes jsonb)
returns table (before ssc.members, after ssc.members)
language plpgsql stable
as $$
declare v_change jsonb;
begin
  for v_change in select jsonb_array_elements(p_changes) loop
    select * into before from ssc.members where slack_user_id = v_change ->> 'slack_user_id';
    if not found then
      v_change := '{"role": "member", "active": true}' || v_change;
    end if;
    after := jsonb_populate_record(before, v_change);
    after.email := lower(btrim(after.email));
    after.display_name := left(btrim(regexp_replace(coalesce(after.display_name, ''), '\s+', ' ', 'g')), 200);
    after.linux_account := nullif(lower(btrim(after.linux_account)), '');
    after.division := nullif(btrim(regexp_replace(after.division, '\s+', ' ', 'g')), '');
    return next;
  end loop;
end $$;

-- What becomes of each change if a member of p_tier asks for all of them at once.
-- Below the top, both the member's tier and the new one have to be lower than p_tier. A superadmin changes anybody,
-- but has to leave an active superadmin.
create or replace function ssc._judge_changes(p_tier ssc.member_role, p_changes jsonb)
returns table (before ssc.members, after ssc.members, result text)
language sql stable
as $$
  with changes as (
    select * from ssc._changes(p_changes)
  ), later as (
    select (after).* from changes
    union all
    select * from ssc.members m where not exists (select from changes where (before).id = m.id)
  )
  select before, after, case
           when before is not distinct from after then 'unchanged'
           when p_tier is distinct from 'superadmin'
                and (greatest((before).role, (after).role) < p_tier) is not true then 'forbidden'
           when exists (select from later where email = (after).email and slack_user_id <> (after).slack_user_id)
             then 'email_taken'
           when exists (select from later
                         where linux_account = (after).linux_account and slack_user_id <> (after).slack_user_id)
             then 'account_taken'
           when p_tier = 'superadmin' and not exists (select from later where role = 'superadmin' and active)
             then 'last_operator'
           when (before).id is null then 'created'
           else 'updated' end
    from changes
$$;

-- Writes a member, and what follows: without the right to reserve no reservation stays. Without activity no session
-- stays, nor with a new email, which may belong to a different Google account, nor when deploy/members.sh takes the
-- link to the Google account away. The next login links the account that comes then.
create or replace function ssc._write_member(m ssc.members, p_fields text[], p_actor text)
returns void
language plpgsql volatile
as $$
declare
  v_id bigint;
  v_old_role ssc.member_role := (select role from ssc.members where id = m.id);
  v_forgets_google boolean := p_fields && array['email', 'google_sub'];
begin
  update ssc.members
     set email = m.email, display_name = m.display_name, role = m.role, linux_account = m.linux_account,
         active = m.active, division = m.division, generation = m.generation,
         google_sub = case when not v_forgets_google then google_sub end,
         updated_at = now(), updated_by = p_actor
   where id = m.id returning id into v_id;
  if not found then
    insert into ssc.members (slack_user_id, email, display_name, role, linux_account, active, division, generation,
                             updated_by)
    values (m.slack_user_id, m.email, m.display_name, m.role, m.linux_account, m.active, m.division, m.generation,
            p_actor)
    returning id into v_id;
  end if;
  if not m.active or v_forgets_google then
    delete from ssc.sessions where member_id = v_id;
  end if;
  if not ssc._may_reserve(v_id) then
    perform ssc._end_reservations(v_id, p_actor);
  end if;
  insert into ssc.member_events (member_id, actor, action, detail)
  values (v_id, p_actor,
          case when m.id is null then 'registered'
               when 'active' <> all(p_fields) then 'updated'
               when m.active then 'activated'
               else 'deactivated' end,
          jsonb_build_object('fields', p_fields, 'old_role', v_old_role, 'role', m.role,
                             'linux_account', m.linux_account, 'active', m.active));
end $$;

-- Makes all of the changes, or none if one is refused. Answers one row for each, in their order.
-- p_by is the member who asks, or null for deploy/members.sh: it runs as root and may do what a superadmin may.
-- p_at_most is the highest tier that counts of p_by: what cannot prove who asks gives less than the member has.
-- p_actor is how the events name who asked.
-- Results: 'created' | 'updated' with the columns in fields | 'unchanged', refused 'email_taken' | 'account_taken' |
-- 'last_operator'. A change that the tiers do not allow is an error.
create or replace function ssc._change_members(p_by bigint, p_actor text, p_changes jsonb,
                                               p_at_most ssc.member_role default 'superadmin')
returns table (member ssc.members, result text, fields text[])
language plpgsql volatile set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  v_tier ssc.member_role := 'superadmin';
  v_left bigint[];
  c record;
begin
  if (select count(distinct change ->> 'slack_user_id') < count(*) from jsonb_array_elements(p_changes) change) then
    raise exception 'a change without a Slack ID, or two for one member' using errcode = '22023';
  end if;
  perform ssc._lock_machines();
  if p_by is not null then
    -- As it is now that nobody changes it. Null, and so no right at all, if there is no such row.
    select least(role, p_at_most) into v_tier from ssc.members where id = p_by and active;
  end if;
  set constraints ssc.members_email_key, ssc.members_linux_account_key deferred;
  for c in select *, bool_or(j.result not in ('created', 'updated', 'unchanged')) over () as one_is_refused
             from ssc._judge_changes(v_tier, p_changes) j loop
    if c.result = 'forbidden' then
      raise exception 'a higher tier is required' using errcode = '42501';
    end if;
    member := c.after;
    result := c.result;
    fields := array(select key from jsonb_each(to_jsonb(c.before))
                     where result = 'updated' and value is distinct from to_jsonb(c.after) -> key);
    if result <> 'unchanged' and not c.one_is_refused then
      perform ssc._write_member(member, fields, p_actor);
      if 'active' = any(fields) and not member.active then
        v_left := v_left || member.id;
      end if;
    end if;
    return next;
  end loop;
  perform ssc._equipment_leave(v_left, p_by) where v_left is not null;
  set constraints ssc.members_email_key, ssc.members_linux_account_key immediate;
end $$;
