-- Members and web sessions (SPEC-0001).
--
-- Login is Google, for an active member whose registered email matches the Google account.
-- Organizer rights come from members.role = 'operator', which op_* checks from the session.

-- ---------------------------------------------------------------- helpers (not executable by anyone)

create or replace function ssc._session_member(p_token_hash bytea)
returns ssc.members
language sql stable security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
  select m.* from ssc.sessions s join ssc.members m on m.id = s.member_id
   where s.token_hash = p_token_hash and s.expires_at > now() and m.active
$$;

create or replace function ssc._require_operator(p_token_hash bytea)
returns ssc.members
language plpgsql stable security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare me ssc.members;
begin
  me := ssc._session_member(p_token_hash);
  if me.id is null or me.role <> 'operator' then
    raise exception 'operator only' using errcode = '42501';
  end if;
  return me;
end $$;

-- ---------------------------------------------------------------- website: login and session

-- Result: 'ok' | 'not_registered' | 'inactive' | 'account_mismatch'.
-- The first successful login binds the Google account (sub); later logins must use the same account.
create or replace function ssc.web_login(p_email text, p_google_sub text, p_token_hash bytea, p_ttl interval)
returns text
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare m ssc.members;
begin
  if p_google_sub is null or p_google_sub = '' or length(p_token_hash) <> 32
     or p_ttl <= interval '0' or p_ttl > interval '30 days' then
    raise exception 'invalid login request' using errcode = '22023';
  end if;
  -- Locked before the sessions, as in a deactivation, so the two never wait for each other.
  select * into m from ssc.members where email = lower(btrim(p_email)) for update;
  if m.id is null then
    return 'not_registered';
  end if;
  if not m.active then
    return 'inactive';
  end if;
  if m.google_sub is null then
    if exists (select 1 from ssc.members where google_sub = p_google_sub) then
      return 'account_mismatch';
    end if;
    update ssc.members set google_sub = p_google_sub, updated_at = now(), updated_by = 'web:login'
     where id = m.id;
    insert into ssc.member_events (member_id, actor, action) values (m.id, 'web:login', 'google_linked');
  elsif m.google_sub <> p_google_sub then
    return 'account_mismatch';
  end if;
  delete from ssc.sessions where member_id = m.id and expires_at <= now();
  insert into ssc.sessions (token_hash, member_id, expires_at) values (p_token_hash, m.id, now() + p_ttl);
  return 'ok';
end $$;

create or replace function ssc.web_session(p_token_hash bytea)
returns table (member_id bigint, display_name text, email text, role ssc.member_role, linux_account text)
language sql stable security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
  select m.id, m.display_name, m.email, m.role, m.linux_account
    from ssc._session_member(p_token_hash) m where m.id is not null
$$;

create or replace function ssc.web_logout(p_token_hash bytea)
returns void
language sql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
  delete from ssc.sessions where token_hash = p_token_hash
$$;

-- ---------------------------------------------------------------- website: organizer screen

create or replace function ssc.op_members(p_token_hash bytea)
returns table (member_id bigint, display_name text, email text, slack_user_id text, role ssc.member_role,
               linux_account text, active boolean, google_linked boolean, updated_at timestamptz, updated_by text)
language plpgsql stable security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
begin
  perform ssc._require_operator(p_token_hash);
  return query
    select m.id, m.display_name, m.email, m.slack_user_id, m.role, m.linux_account, m.active,
           m.google_sub is not null, m.updated_at, m.updated_by
      from ssc.members m
     order by m.active desc, m.linux_account nulls first, m.display_name;
end $$;

-- Result: 'updated' | 'unchanged' | 'not_found' | 'account_taken' | 'last_operator'.
create or replace function ssc.op_update_member(p_token_hash bytea, p_member_id bigint, p_role ssc.member_role,
                                                p_linux_account text, p_active boolean)
returns text
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  me ssc.members;
  m ssc.members;
  account text := nullif(lower(btrim(coalesce(p_linux_account, ''))), '');
  loses_reservations boolean := not p_active or account is null;
begin
  me := ssc._require_operator(p_token_hash);
  if loses_reservations then
    perform ssc._lock_machines();
  end if;
  select * into m from ssc.members where id = p_member_id for update;
  if m.id is null then
    return 'not_found';
  end if;
  if m.role is not distinct from p_role and m.linux_account is not distinct from account
     and m.active is not distinct from p_active then
    return 'unchanged';
  end if;
  if account is not null and exists (select 1 from ssc.members where linux_account = account and id <> m.id) then
    return 'account_taken';
  end if;
  -- Never leave the portal without an active organizer.
  if m.role = 'operator' and m.active and (p_role <> 'operator' or not p_active)
     and not exists (select 1 from ssc.members where role = 'operator' and active and id <> m.id) then
    return 'last_operator';
  end if;
  update ssc.members
     set role = p_role, linux_account = account, active = p_active,
         updated_at = now(), updated_by = 'web:' || me.id
   where id = m.id;
  if not p_active then
    delete from ssc.sessions where member_id = m.id;
  end if;
  if loses_reservations then
    perform ssc._end_reservations(m.id, 'web:' || me.id);
  end if;
  insert into ssc.member_events (member_id, actor, action, detail)
  values (m.id, 'web:' || me.id, 'updated',
          jsonb_build_object('role', p_role, 'linux_account', account, 'active', p_active));
  return 'updated';
end $$;

-- ---------------------------------------------------------------- AX: Slack join / leave buttons, cache

-- An organizer pressed [등록] on a Slack join notice. Result: 'created' | 'updated' | 'reactivated' |
-- 'unchanged' | 'email_taken'. An existing member keeps their role and server account; email and name follow Slack.
create or replace function ssc.ax_register_member(p_slack_user_id text, p_email text, p_display_name text,
                                                  p_actor text)
returns text
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  m ssc.members;
  mail text := lower(btrim(p_email));
  name text := left(coalesce(p_display_name, ''), 200);
  actor text := 'ax:' || p_actor;
begin
  if exists (select 1 from ssc.members where email = mail and slack_user_id <> p_slack_user_id) then
    return 'email_taken';
  end if;
  select * into m from ssc.members where slack_user_id = p_slack_user_id for update;
  if m.id is null then
    insert into ssc.members (slack_user_id, email, display_name, updated_by)
    values (p_slack_user_id, mail, name, actor) returning * into m;
    insert into ssc.member_events (member_id, actor, action) values (m.id, actor, 'registered');
    return 'created';
  end if;
  if m.active and m.email = mail and m.display_name = name then
    return 'unchanged';
  end if;
  update ssc.members
     set email = mail, display_name = name, active = true,
         -- a changed email may belong to a different Google account: link again at the next login
         google_sub = case when m.email = mail then m.google_sub end,
         updated_at = now(), updated_by = actor
   where id = m.id;
  insert into ssc.member_events (member_id, actor, action)
  values (m.id, actor, case when m.active then 'refreshed' else 'reactivated' end);
  return case when m.active then 'updated' else 'reactivated' end;
end $$;

-- An organizer pressed [비활성] after Slack deactivated someone (or made them a guest).
-- Result: 'updated' | 'unchanged' | 'not_found' | 'last_operator'.
create or replace function ssc.ax_set_active(p_slack_user_id text, p_active boolean, p_actor text)
returns text
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare m ssc.members;
begin
  if not p_active then
    perform ssc._lock_machines();
  end if;
  select * into m from ssc.members where slack_user_id = p_slack_user_id for update;
  if m.id is null then
    return 'not_found';
  end if;
  if m.active = p_active then
    return 'unchanged';
  end if;
  if not p_active and m.role = 'operator'
     and not exists (select 1 from ssc.members where role = 'operator' and active and id <> m.id) then
    return 'last_operator';
  end if;
  update ssc.members set active = p_active, updated_at = now(), updated_by = 'ax:' || p_actor where id = m.id;
  if not p_active then
    delete from ssc.sessions where member_id = m.id;
    perform ssc._end_reservations(m.id, 'ax:' || p_actor);
  end if;
  insert into ssc.member_events (member_id, actor, action)
  values (m.id, 'ax:' || p_actor, case when p_active then 'activated' else 'deactivated' end);
  return 'updated';
end $$;

-- What AX caches for A14/A15/`/server`: no emails, no Google IDs.
create or replace function ssc.ax_members()
returns table (slack_user_id text, display_name text, role ssc.member_role, linux_account text, active boolean)
language sql stable security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
  select slack_user_id, display_name, role, linux_account, active from ssc.members order by slack_user_id
$$;

-- ---------------------------------------------------------------- privileges

grant execute on function ssc.web_login(text, text, bytea, interval),
                          ssc.web_session(bytea),
                          ssc.web_logout(bytea),
                          ssc.op_members(bytea),
                          ssc.op_update_member(bytea, bigint, ssc.member_role, text, boolean)
   to ssc_web;
grant execute on function ssc.ax_register_member(text, text, text, text),
                          ssc.ax_set_active(text, boolean, text),
                          ssc.ax_members()
   to ssc_ax;
