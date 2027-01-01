-- What an owner does to the copies: withdrawing them and ending a team (SPEC-0004).

create or replace function ssc._log_record_event(p_me ssc.members, p_action text, p_target text, p_detail jsonb)
returns void
language sql volatile
as $$
  insert into ssc.record_events (member_id, action, target, detail) values (p_me.id, p_action, p_target, p_detail)
$$;

-- ---------------------------------------------------------------- withdrawing

-- A line is known by its text, wherever it is indented.
create or replace function ssc._line_hash(p_line text)
returns bytea
language sql immutable
as $$
  select sha256(convert_to(btrim(p_line, E' \t\r'), 'UTF8'))
$$;

create or replace function ssc._without_withdrawn_lines(p_source_id text, p_body text)
returns text
language sql stable
as $$
  select case when p_body is not null then coalesce(string_agg(line, E'\n' order by pos), '') end
    from string_to_table(p_body, E'\n') with ordinality as lines (line, pos)
   where not exists (select from ssc.withdrawals w
                      where w.source_id = p_source_id and w.line = ssc._line_hash(lines.line))
$$;

-- A file with its view and every image that has the same view: what shows one picture.
create or replace function ssc._same_picture(p_sha256 text)
returns setof text
language sql stable
as $$
  with recursive same as (
    select sha256, view_sha256 from ssc.files where sha256 = p_sha256
    union
    select f.sha256, f.view_sha256
      from same s join ssc.files f on f.sha256 = s.view_sha256 or f.view_sha256 = s.sha256
  )
  select sha256 from same
$$;

-- Keeps files away for good, with everything that shows the same picture and with what is on its way to the disk. The
-- DB machine removes what is on the disk. A file that the database does not know gets a row, because only a row stops
-- it: deploy/files.py brings such files after an older dump was restored. Returns whether one was not withdrawn before.
create or replace function ssc._withdraw_files(p_sha256 text[])
returns boolean
language plpgsql volatile
as $$
declare v_withdrawn boolean;
begin
  insert into ssc.files (sha256, bytes, media_type)
  select unnest(p_sha256), 0, 'application/octet-stream' on conflict do nothing;
  update ssc.files set withdrawn_at = now()
   where withdrawn_at is null and sha256 in (select ssc._same_picture(given) from unnest(p_sha256) given);
  v_withdrawn := found;
  delete from ssc.file_parts p using ssc.files f where f.sha256 = p.sha256 and f.withdrawn_at is not null;
  return v_withdrawn;
end $$;

-- The three withdrawals answer 'withdrawn' | 'already' | 'not_found'.

-- The files go with the record, except what another record, a paper or a page of the site shows.
create or replace function ssc._withdraw_record(r ssc.records)
returns text
language plpgsql volatile
as $$
declare
  v_files text[] := array(select sha256::text from ssc.record_files where record_id = r.id and sha256 is not null);
begin
  insert into ssc.withdrawals (source_id, record_id) values (r.source_id, r.id);
  delete from ssc.records where id = r.id;
  perform ssc._withdraw_files(array(
    select given from unnest(v_files) given
     where not exists (select from ssc._same_picture(given) same
                        where same in (select sha256 from ssc.record_files) or same in (select ssc._paper_files_used()))));
  return 'withdrawn';
end $$;

create or replace function ssc._withdraw_line(r ssc.records, p_line text)
returns text
language plpgsql volatile
as $$
declare v_line bytea := ssc._line_hash(p_line);
begin
  if exists (select from ssc.withdrawals where source_id = r.source_id and line = v_line) then
    return 'already';
  end if;
  if not exists (select from string_to_table(r.body, E'\n') line where ssc._line_hash(line) = v_line) then
    return 'not_found';
  end if;
  insert into ssc.withdrawals (source_id, line, record_id) values (r.source_id, v_line, r.id);
  update ssc.records set body = ssc._without_withdrawn_lines(source_id, body) where id = r.id;
  perform ssc._forget_empty_day(r.id);
  return 'withdrawn';
end $$;

-- p_sha256 is a file of the record or its view.
create or replace function ssc._withdraw_file(r ssc.records, p_sha256 text)
returns text
language plpgsql volatile
as $$
begin
  if not exists (select from ssc.record_files a join ssc.files f on f.sha256 = a.sha256
                  where a.record_id = r.id and p_sha256 in (f.sha256, f.view_sha256)) then
    return 'not_found';
  end if;
  return case when ssc._withdraw_files(array[p_sha256]) then 'withdrawn' else 'already' end;
end $$;

-- Takes a file, a line, or with neither the whole record out of the copies. It never comes back.
-- Result: 'withdrawn' | 'already' | 'reason_required' | 'not_found'.
create or replace function ssc.op_withdraw(p_token_hash bytea, p_record bigint, p_sha256 text, p_line text,
                                           p_reason text)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  me ssc.members := ssc._require_owner(ssc._session_member(p_token_hash));
  v_reason text := ssc._reason(p_reason);
  r ssc.records;
  v_result text;
begin
  if num_nonnulls(p_sha256, p_line) > 1 then
    raise exception 'a file or a line, not both' using errcode = '22023';
  end if;
  if p_line !~ '\S' then
    raise exception 'a blank line cannot be withdrawn' using errcode = '22023';
  end if;
  if v_reason is null then
    return ssc._answer('reason_required');
  end if;
  perform ssc._lock_records();
  select * into r from ssc.records where id = p_record;
  if not found then
    return ssc._answer(case when exists (select from ssc.withdrawals where record_id = p_record and line is null)
                            then 'already' else 'not_found' end);
  end if;
  v_result := case when p_sha256 is not null then ssc._withdraw_file(r, p_sha256)
                   when p_line is not null then ssc._withdraw_line(r, p_line)
                   else ssc._withdraw_record(r) end;
  if v_result = 'withdrawn' then
    perform ssc._log_record_event(
      me, case when p_sha256 is not null then 'file_withdrawn' when p_line is not null then 'line_withdrawn'
               else 'record_withdrawn' end,
      coalesce(p_sha256, r.source_id), jsonb_build_object('reason', v_reason));
  end if;
  return ssc._answer(v_result);
end $$;

-- ---------------------------------------------------------------- ending a team

-- What a team says after its competition is not copied.
create or replace function ssc._is_after_the_end(p_team text, p_kind text, p_date date)
returns boolean
language sql stable
as $$
  select p_kind = 'chat' and exists (select from ssc.teams where name = p_team and ended_on < p_date)
$$;

-- What a team wrote in its chat after a day. It leaves when that day becomes the last one.
create or replace function ssc._days_after(p_team text, p_day date)
returns setof bigint
language sql stable
as $$
  select r.id from ssc.records r join ssc.sources s on s.name = r.source
   where s.team = p_team and r.kind = 'chat' and r.happened_on > p_day
$$;

create or replace function ssc._forget_days_after_the_end(p_team text)
returns int
language plpgsql volatile
as $$
declare v_days int;
begin
  delete from ssc.records where id in (
    select ssc._days_after(p_team, (select ended_on from ssc.teams where name = p_team)));
  get diagnostics v_days = row_count;
  return v_days;
end $$;

-- Opens what a team has copied to every member, or closes it again without a day. Days of its chat after the end are
-- removed, and the answer counts them. Result: 'updated' | 'unchanged' | 'in_future' | 'not_found'.
create or replace function ssc.op_end_team(p_token_hash bytea, p_team text, p_ended_on date)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  me ssc.members := ssc._require_owner(ssc._session_member(p_token_hash));
  v_detail jsonb;
begin
  if p_ended_on > ssc._today() then
    return ssc._answer('in_future');
  end if;
  perform ssc._lock_records();
  update ssc.teams set ended_on = p_ended_on where name = p_team and ended_on is distinct from p_ended_on;
  if not found then
    return ssc._answer(case when exists (select from ssc.teams where name = p_team)
                            then 'unchanged' else 'not_found' end);
  end if;
  v_detail := jsonb_build_object('removed', ssc._forget_days_after_the_end(p_team));
  perform ssc._log_record_event(me, 'team_ended_on', p_team, v_detail || jsonb_build_object('ended_on', p_ended_on));
  return ssc._answer('updated', v_detail);
end $$;

-- How many days op_end_team would remove with this day. Result: 'ok' | 'in_future' | 'not_found'.
create or replace function ssc.op_days_after(p_token_hash bytea, p_team text, p_day date)
returns jsonb
language plpgsql stable security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
begin
  perform ssc._require_owner(ssc._session_member(p_token_hash));
  if p_day > ssc._today() then
    return ssc._answer('in_future');
  end if;
  if not exists (select from ssc.teams where name = p_team) then
    return ssc._answer('not_found');
  end if;
  return ssc._answer('ok', jsonb_build_object('days', (select count(*) from ssc._days_after(p_team, p_day))));
end $$;

grant execute on function ssc.op_withdraw(bytea, bigint, text, text, text), ssc.op_end_team(bytea, text, date),
                          ssc.op_days_after(bytea, text, date) to ssc_web;
