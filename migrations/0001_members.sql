-- Members and web sessions for the SSC Server Portal (member/login PoC, 2026-11-26).
--
-- Decisions (project owner, 2026-11-26):
--   * The database is the single source of truth for members: Slack email, role, Slack ID, server account.
--   * Login is Google, allowed only for an active member whose registered email (the Slack profile email)
--     matches the Google account. There is no sign-up screen; unknown or inactive accounts are blocked.
--   * New members are registered by an organizer pressing a button that AX posts when someone joins Slack.
--   * A member without a server account (sscNN) may log in but may not reserve.
--
-- Access model (RBAC):
--   * Tables live in schema `ssc` (not `public`, which Supabase exposes through its Data API).
--   * No role gets table privileges. Every read and write goes through a SECURITY DEFINER function below,
--     and each login role may execute only its own functions:
--       ssc_web  - the website server: web_* (login, session, logout) and op_* (organizer screen)
--       ssc_ax   - the AX server:      ax_*  (register, activate/deactivate, read for its cache)
--   * Organizer rights come from members.role = 'operator', checked inside op_* from the session.
--   * RLS is enabled with no policies, so even a mistaken grant exposes no rows.
--
-- Login roles and passwords are created outside Git (see db/README.md).

create schema if not exists ssc;
revoke all on schema ssc from public;

do $$ begin
  create type ssc.member_role as enum ('member', 'operator');
exception when duplicate_object then null; end $$;

create table if not exists ssc.members (
  id            bigint generated always as identity primary key,
  slack_user_id text not null unique check (slack_user_id ~ '^[UW][A-Z0-9]{2,}$'),
  email         text not null check (email = lower(btrim(email)) and email like '%_@_%'),
  display_name  text not null default '' check (length(display_name) <= 200),
  role          ssc.member_role not null default 'member',
  linux_account text unique check (linux_account ~ '^ssc[0-9]{2}$'),
  active        boolean not null default true,
  google_sub    text unique,
  created_at    timestamptz not null default now(),
  updated_at    timestamptz not null default now(),
  updated_by    text not null
);
create unique index if not exists members_email_key on ssc.members (email);

create table if not exists ssc.sessions (
  token_hash bytea primary key check (length(token_hash) = 32),
  member_id  bigint not null references ssc.members (id) on delete cascade,
  created_at timestamptz not null default now(),
  expires_at timestamptz not null
);
create index if not exists sessions_member_idx on ssc.sessions (member_id);

-- Who changed what, for organizers (no tokens, no Google IDs).
create table if not exists ssc.member_events (
  id        bigint generated always as identity primary key,
  member_id bigint references ssc.members (id) on delete set null,
  at        timestamptz not null default now(),
  actor     text not null,
  action    text not null,
  detail    jsonb not null default '{}'::jsonb
);

alter table ssc.members enable row level security;
alter table ssc.sessions enable row level security;
alter table ssc.member_events enable row level security;

do $$ begin
  create role ssc_web nologin;
exception when duplicate_object then null; end $$;
do $$ begin
  create role ssc_ax nologin;
exception when duplicate_object then null; end $$;
grant usage on schema ssc to ssc_web, ssc_ax;

-- ---------------------------------------------------------------- helpers (not executable by anyone)

create or replace function ssc._session_member(p_token_hash bytea)
returns ssc.members
language sql stable security definer set search_path = ssc, pg_temp
as $$
  select m.* from ssc.sessions s join ssc.members m on m.id = s.member_id
   where s.token_hash = p_token_hash and s.expires_at > now() and m.active
$$;

create or replace function ssc._require_operator(p_token_hash bytea)
returns ssc.members
language plpgsql stable security definer set search_path = ssc, pg_temp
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
language plpgsql volatile security definer set search_path = ssc, pg_temp
as $$
declare m ssc.members;
begin
  if p_google_sub is null or p_google_sub = '' or length(p_token_hash) <> 32
     or p_ttl <= interval '0' or p_ttl > interval '30 days' then
    raise exception 'invalid login request' using errcode = '22023';
  end if;
  select * into m from ssc.members where email = lower(btrim(p_email));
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
  delete from ssc.sessions where expires_at <= now();
  insert into ssc.sessions (token_hash, member_id, expires_at) values (p_token_hash, m.id, now() + p_ttl);
  return 'ok';
end $$;

create or replace function ssc.web_session(p_token_hash bytea)
returns table (member_id bigint, display_name text, email text, role ssc.member_role, linux_account text)
language sql stable security definer set search_path = ssc, pg_temp
as $$
  select m.id, m.display_name, m.email, m.role, m.linux_account
    from ssc._session_member(p_token_hash) m where m.id is not null
$$;

create or replace function ssc.web_logout(p_token_hash bytea)
returns void
language sql volatile security definer set search_path = ssc, pg_temp
as $$
  delete from ssc.sessions where token_hash = p_token_hash
$$;

-- ---------------------------------------------------------------- website: organizer screen

create or replace function ssc.op_members(p_token_hash bytea)
returns table (member_id bigint, display_name text, email text, slack_user_id text, role ssc.member_role,
               linux_account text, active boolean, google_linked boolean, updated_at timestamptz, updated_by text)
language plpgsql stable security definer set search_path = ssc, pg_temp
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
language plpgsql volatile security definer set search_path = ssc, pg_temp
as $$
declare
  me ssc.members;
  m ssc.members;
  account text := nullif(lower(btrim(coalesce(p_linux_account, ''))), '');
begin
  me := ssc._require_operator(p_token_hash);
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
language plpgsql volatile security definer set search_path = ssc, pg_temp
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
language plpgsql volatile security definer set search_path = ssc, pg_temp
as $$
declare m ssc.members;
begin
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
  end if;
  insert into ssc.member_events (member_id, actor, action)
  values (m.id, 'ax:' || p_actor, case when p_active then 'activated' else 'deactivated' end);
  return 'updated';
end $$;

-- What AX caches for A14/A15/`/server`: no emails, no Google IDs.
create or replace function ssc.ax_members()
returns table (slack_user_id text, display_name text, role ssc.member_role, linux_account text, active boolean)
language sql stable security definer set search_path = ssc, pg_temp
as $$
  select slack_user_id, display_name, role, linux_account, active from ssc.members order by slack_user_id
$$;

-- ---------------------------------------------------------------- privileges

revoke all on all tables in schema ssc from public;
revoke execute on all functions in schema ssc from public;
alter default privileges in schema ssc revoke execute on functions from public;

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
