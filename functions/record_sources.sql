-- The sources of the copies: ax-server opens one, saves its records and closes it (SPEC-0004).

-- Every writer of records takes this lock first. So nobody ends a team, withdraws a line or moves a page between
-- the moment another writer looks and the moment it writes.
create or replace function ssc._lock_records()
returns void
language sql volatile
as $$
  select pg_advisory_xact_lock(hashtext('ssc.records'))
$$;

-- An import is the work of an admin or above.
create or replace function ssc._may_import(p_linux_account text)
returns boolean
language sql stable
as $$
  select coalesce((ssc._member_by_linux_account(p_linux_account)).role >= 'admin', false)
$$;

-- Writes what a source says about itself. The day a team ended counts only from an import that brings a new team.
create or replace function ssc._write_source(p_source jsonb)
returns void
language plpgsql volatile
as $$
declare
  v_team text := p_source #>> '{team,name}';
  v_ended_on date := p_source #>> '{team,ended_on}';
  v_generation int := p_source ->> 'generation';
begin
  -- Without a team the source is for every member, so half a team must not pass for none.
  if jsonb_typeof(p_source -> 'team') <> 'null' and v_team is null then
    raise exception 'a team has a name' using errcode = '22023';
  end if;
  if v_ended_on > ssc._today() or v_ended_on is not null and p_source ->> 'kind' <> 'import' then
    raise exception 'this source cannot end a team on that day' using errcode = '22023';
  end if;
  if v_team is not null then
    insert into ssc.teams (name, generation, ended_on) values (v_team, v_generation, v_ended_on)
    on conflict (name) do update set generation = coalesce(excluded.generation, teams.generation);
  end if;
  insert into ssc.sources (name, kind, title, team, generation)
  values (p_source ->> 'name', p_source ->> 'kind', p_source ->> 'title', v_team, v_generation)
  on conflict (name) do update
     set title = excluded.title, team = excluded.team, generation = excluded.generation;
  perform ssc._forget_days_after_the_end(v_team);
end $$;

-- What the database has of a source, so that only what is new gets read. A record is complete when no file has to come.
create or replace function ssc._known(p_source text)
returns jsonb
language sql stable
as $$
  select jsonb_build_object(
    'records', to_jsonb(array(
      select jsonb_build_object(
               'source_id', r.source_id, 'edited_at', r.edited_at, 'copied_at', r.copied_at,
               'complete', ssc._wanted(r.id) = '{}' and not exists (
                 select from ssc.record_files where record_id = r.id and problem = 'unreadable'),
               'files', to_jsonb(array(select jsonb_build_object('key', key, 'sha256', sha256)
                                         from ssc.record_files where record_id = r.id order by position)))
        from ssc.records r where r.source = s.name order by r.source_id)),
    'withdrawn', to_jsonb(array(select source_id from ssc.withdrawals where line is null order by source_id)),
    'participants', s.participants,
    'ended_on', (select ended_on from ssc.teams where name = s.team))
    from ssc.sources s where s.name = p_source
$$;

-- Begins to copy a source. An import needs the account of an admin.
-- Result: 'ok' with what the database knows | 'wrong_kind' | 'forbidden' | 'bad_request'.
create or replace function ssc.ax_open_source(p_source jsonb, p_linux_account text default null)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
begin
  if p_source ->> 'kind' = 'import' and not ssc._may_import(p_linux_account) then
    return ssc._answer('forbidden');
  end if;
  perform ssc._lock_records();
  if exists (select from ssc.sources where name = p_source ->> 'name' and kind <> p_source ->> 'kind') then
    return ssc._answer('wrong_kind');
  end if;
  perform ssc._write_source(p_source);
  return ssc._answer('ok', ssc._known(p_source ->> 'name'));
exception when data_exception or integrity_constraint_violation then
  return ssc._answer('bad_request');
end $$;

-- Ends a night. Either p_seen lists every source_id that the source has, or p_problem says why nobody knows.
-- With a problem no record is called gone. p_people are the Slack IDs in the channel, so only a channel has them.
-- Those of no member are dropped.
-- Result: 'ok' with the number of records that went and came back | 'not_found' | 'bad_request'.
create or replace function ssc.ax_close_source(p_source text, p_seen text[] default null, p_problem text default null,
                                               p_people text[] default null)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  v_source ssc.sources;
  v_counts jsonb;
begin
  perform ssc._lock_records();
  select * into v_source from ssc.sources where name = p_source;
  if not found then
    return ssc._answer('not_found');
  end if;
  if num_nonnulls(p_seen, p_problem) <> 1 or p_people is not null and v_source.kind <> 'slack' then
    return ssc._answer('bad_request');
  end if;
  update ssc.sources set problem = p_problem, read_at = case when p_problem is null then now() else read_at end
   where name = p_source;
  if p_people is not null then
    delete from ssc.team_members where team = v_source.team;
    insert into ssc.team_members (team, member_id)
    select v_source.team, id from ssc.members where slack_user_id = any(p_people);
  end if;
  with changed as (
    update ssc.records set gone_at = case when source_id = any(p_seen) then null else now() end
     where p_seen is not null and source = p_source and (gone_at is null) <> (source_id = any(p_seen))
    returning gone_at
  )
  select jsonb_build_object('gone', count(gone_at), 'back', count(*) - count(gone_at)) into v_counts from changed;
  return ssc._answer('ok', v_counts);
end $$;

-- Takes an import out again. What an owner withdrew stays withdrawn, and its team stays with the day it ended.
-- Result: 'dropped' with the number of records and files | 'not_import' | 'forbidden' | 'not_found'.
create or replace function ssc.ax_drop_source(p_source text, p_linux_account text)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  v_kind text;
  v_counts jsonb;
begin
  if not ssc._may_import(p_linux_account) then
    return ssc._answer('forbidden');
  end if;
  perform ssc._lock_records();
  select kind into v_kind from ssc.sources where name = p_source;
  if v_kind is distinct from 'import' then
    return ssc._answer(case when v_kind is null then 'not_found' else 'not_import' end);
  end if;
  select jsonb_build_object('records', count(distinct r.id), 'files', count(a)) into v_counts
    from ssc.records r left join ssc.record_files a on a.record_id = r.id where r.source = p_source;
  delete from ssc.records where source = p_source;
  delete from ssc.sources where name = p_source;
  perform ssc._log_record_event(ssc._member_by_linux_account(p_linux_account), 'source_dropped', p_source, v_counts);
  return ssc._answer('dropped', v_counts);
end $$;

grant execute on function ssc.ax_open_source(jsonb, text),
                          ssc.ax_close_source(text, text[], text, text[]),
                          ssc.ax_drop_source(text, text)
   to ssc_ax;
