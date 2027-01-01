-- Members and web sessions (SPEC-0001).
--
-- Login is Google, for an active member whose registered email matches the Google account.
-- op_* and the buttons in Slack are for an active owner or above. What each tier may change is in member_changes.sql.

-- ---------------------------------------------------------------- helpers (not executable by anyone)

create or replace function ssc._session_member(p_token_hash bytea)
returns ssc.members
language sql stable security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
  select m.* from ssc.sessions s join ssc.members m on m.id = s.member_id
   where s.token_hash = p_token_hash and s.expires_at > now() and m.active
$$;

create or replace function ssc._member_by_slack_id(p_slack_user_id text)
returns ssc.members
language sql stable
as $$
  select * from ssc.members where slack_user_id = p_slack_user_id and active
$$;

create or replace function ssc._require_owner(p_me ssc.members)
returns ssc.members
language plpgsql stable
as $$
begin
  if (p_me.role >= 'owner') is not true then
    raise exception 'owner or above only' using errcode = '42501';
  end if;
  return p_me;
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
returns table (member_id bigint, display_name text, email text, role ssc.member_role, linux_account text,
               division text, generation int)
language sql stable security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
  select m.id, m.display_name, m.email, m.role, m.linux_account, m.division, m.generation
    from ssc._session_member(p_token_hash) m where m.id is not null
$$;

create or replace function ssc.web_logout(p_token_hash bytea)
returns void
language sql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
  delete from ssc.sessions where token_hash = p_token_hash
$$;

-- ---------------------------------------------------------------- website: the owners' screen

create or replace function ssc.op_members(p_token_hash bytea)
returns table (member_id bigint, display_name text, email text, slack_user_id text, role ssc.member_role,
               linux_account text, division text, generation int, active boolean, google_linked boolean,
               updated_at timestamptz, updated_by text)
language plpgsql stable security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
begin
  perform ssc._require_owner(ssc._session_member(p_token_hash));
  return query
    select m.id, m.display_name, m.email, m.slack_user_id, m.role, m.linux_account, m.division, m.generation, m.active,
           m.google_sub is not null, m.updated_at, m.updated_by
      from ssc.members m
     order by m.active desc, m.linux_account nulls first, m.display_name;
end $$;

-- Result: 'updated' | 'unchanged' | 'not_found' | 'changed' | 'account_taken' | 'last_operator'.
-- p_updated_at is the one of the page that the owner filled in, so that an old page does not undo what somebody else has
-- changed since. Without it nothing is compared.
create or replace function ssc.op_update_member(p_token_hash bytea, p_member_id bigint, p_role ssc.member_role,
                                                p_linux_account text, p_active boolean, p_division text,
                                                p_generation int, p_updated_at timestamptz default null)
returns text
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  me ssc.members := ssc._require_owner(ssc._session_member(p_token_hash));
  m ssc.members;
begin
  perform ssc._lock_machines();           -- as every change does first, so nobody comes between this look and the change
  select * into m from ssc.members where id = p_member_id;
  if not found then
    return 'not_found';
  end if;
  if m.updated_at <> p_updated_at then
    return 'changed';
  end if;
  return (select result from ssc._change_members(me.id, 'web:' || me.id, jsonb_build_array(jsonb_build_object(
    'slack_user_id', m.slack_user_id, 'role', p_role, 'linux_account', p_linux_account, 'active', p_active,
    'division', p_division, 'generation', p_generation))));
end $$;

-- ---------------------------------------------------------------- AX: Slack join / leave buttons, cache

-- p_actor is only what the bot says, so whoever has its login can name a superadmin. In these two nobody counts for more
-- than an owner. So they change plain members, and an owner or above is changed on the site or with deploy/members.sh.

-- p_actor pressed [등록] on a Slack join notice. Result: 'created' | 'updated' | 'reactivated' | 'unchanged' |
-- 'email_taken'. An existing member keeps their role and server account; email and name follow Slack.
create or replace function ssc.ax_register_member(p_slack_user_id text, p_email text, p_display_name text,
                                                  p_actor text)
returns text
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  me ssc.members := ssc._require_owner(ssc._member_by_slack_id(p_actor));
  v_change record;
begin
  select * into v_change from ssc._change_members(me.id, 'ax:' || p_actor, jsonb_build_array(jsonb_build_object(
    'slack_user_id', p_slack_user_id, 'email', p_email, 'display_name', p_display_name, 'active', true)), 'owner');
  return case when 'active' = any(v_change.fields) then 'reactivated' else v_change.result end;
end $$;

-- p_actor pressed [비활성] after Slack deactivated someone (or made them a guest).
-- Result: 'updated' | 'unchanged' | 'not_found'.
create or replace function ssc.ax_set_active(p_slack_user_id text, p_active boolean, p_actor text)
returns text
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare me ssc.members := ssc._require_owner(ssc._member_by_slack_id(p_actor));
begin
  if not exists (select from ssc.members where slack_user_id = p_slack_user_id) then
    return 'not_found';
  end if;
  return (select result from ssc._change_members(me.id, 'ax:' || p_actor, jsonb_build_array(jsonb_build_object(
    'slack_user_id', p_slack_user_id, 'active', p_active)), 'owner'));
end $$;

-- What AX caches for A14/A15/`/server`: no emails, no Google IDs.
create or replace function ssc.ax_members()
returns table (slack_user_id text, display_name text, role ssc.member_role, linux_account text, active boolean,
               division text, generation int)
language sql stable security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
  select slack_user_id, display_name, role, linux_account, active, division, generation
    from ssc.members order by slack_user_id
$$;

-- ---------------------------------------------------------------- privileges

grant execute on function ssc.web_login(text, text, bytea, interval),
                          ssc.web_session(bytea),
                          ssc.web_logout(bytea),
                          ssc.op_members(bytea),
                          ssc.op_update_member(bytea, bigint, ssc.member_role, text, boolean, text, int, timestamptz)
   to ssc_web;
grant execute on function ssc.ax_register_member(text, text, text, text),
                          ssc.ax_set_active(text, boolean, text),
                          ssc.ax_members()
   to ssc_ax;
