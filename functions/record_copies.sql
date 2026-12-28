-- Copying one record and its files (SPEC-0004). functions/record_sources.sql opens and closes their source.
--
-- A record comes as one JSON object. A shape that the tables refuse is 'bad_request', and nothing of it stays.

-- ---------------------------------------------------------------- what is not stored

-- A day of a chat with no text and no file left is no record.
create or replace function ssc._forget_empty_day(p_record bigint)
returns boolean
language plpgsql volatile
as $$
begin
  delete from ssc.records
   where id = p_record and kind = 'chat' and body !~ '\S'
     and not exists (select from ssc.record_files where record_id = p_record);
  return found;
end $$;

-- Whether a text of a record still shows a person or a secret. ax-server removes them before it sends the record.
create or replace function ssc._has_personal_data(p_record jsonb)
returns boolean
language sql immutable
as $$
  with fields as (
    select value #>> '{}' as text from jsonb_path_query(p_record, '$.fields.** ? (@.type() == "string")') value
  ), texts as (
    select text from fields
    union all select unnest(array[p_record ->> 'title', p_record ->> 'body'])
    union all select unnest(array[file ->> 'name', file ->> 'caption'])
                from jsonb_array_elements(p_record -> 'files') file
  )
  select exists (select from texts where text ~ any (array[
           '[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}',                                 -- an email
           -- Known tokens. A Korean letter may stand before one, and \m would call it a part of the word.
           '(?<![A-Za-z0-9])((xox[a-z]|xapp|tskey|glpat)-\w|(gh[opsur]|ntn)_[A-Za-z0-9]{16}|github_pat_\w)',
           '(?<![A-Za-z0-9])(secret_[A-Za-z0-9]{40}|sk-[\w-]{20}|AKIA[A-Z0-9]{16}|AIza[\w-]{30})',
           '(?<![A-Za-z0-9])eyJ[\w-]{10,}\.[\w-]{10}',
           '-----BEGIN [A-Z ]*PRIVATE KEY',
           '<@'])                                                                           -- a person in Slack
         -- A phone number, but not a run of zeros and ones or the decimals of a number.
         or regexp_replace(text, '(?<!\d)[01]{8,}(?!\d)', '', 'g') ~ (
           '(?<!\d)(?<!\d\.)(0|\+?82[-–. ]{0,3}0?)(1[016789][-–. )]{0,3}|(2|[3-6]\d|70)[-–. )]{1,3})'
           '\d{3,4}[-–. ]{0,3}\d{4}(?!\d)'))
      or exists (select from fields where text ~* '^[0-9a-f]{8}-?([0-9a-f]{4}-?){3}[0-9a-f]{12}$')  -- one in Notion
$$;

-- Why a record is not stored, or null.
create or replace function ssc._refusal(p_team text, p_record jsonb)
returns text
language sql stable
as $$
  select case
    when exists (select from ssc.withdrawals where source_id = p_record ->> 'source_id' and line is null)
      then 'withdrawn'
    when ssc._is_after_the_end(p_team, p_record ->> 'kind', (p_record ->> 'happened_on')::date) then 'after_end'
    when ssc._has_personal_data(p_record) then 'personal_data' end
$$;

-- ---------------------------------------------------------------- files

-- Whether a file still has to come. A withdrawn one never does.
create or replace function ssc._is_wanted(f ssc.files)
returns boolean
language sql stable
as $$
  select f.withdrawn_at is null and f.stored_at is null
     and f.bytes > (select coalesce(sum(octet_length(content)), 0) from ssc.file_parts where sha256 = f.sha256)
$$;

-- The files of a record that still have to come, and their views.
create or replace function ssc._wanted(p_record bigint)
returns text[]
language sql stable
as $$
  select array(
    select distinct f.sha256::text
      from ssc.record_files a
      join ssc.files given on given.sha256 = a.sha256
      join ssc.files f on f.sha256 in (given.sha256, given.view_sha256)
     where a.record_id = p_record and ssc._is_wanted(f))
$$;

create or replace function ssc._given_files(p_files jsonb)
returns table (key text, name text, caption text, sha256 text, bytes bigint, media_type text, view jsonb, problem text,
               pos bigint)
language sql immutable
as $$
  select * from rows from (jsonb_to_recordset(p_files) as (
    key text, name text, caption text, sha256 text, bytes bigint, media_type text, view jsonb, problem text))
    with ordinality
$$;

-- Puts the given files in the place of those that the record had. Of a file that the database knows, the hash is
-- enough. An image whose view was withdrawn comes withdrawn. What was once called an image stays one, because only
-- an image is kept from being opened without a view.
create or replace function ssc._write_files(p_record bigint, p_files jsonb)
returns void
language plpgsql volatile
as $$
begin
  insert into ssc.files (sha256, bytes, media_type)
  select view ->> 'sha256', (view ->> 'bytes')::bigint, 'image/webp'
    from ssc._given_files(p_files) where view ->> 'sha256' is not null
  on conflict do nothing;
  insert into ssc.files (sha256, bytes, media_type, view_sha256, withdrawn_at)
  select distinct on (g.sha256) g.sha256, g.bytes, g.media_type, v.sha256, v.withdrawn_at
    from ssc._given_files(p_files) g left join ssc.files v on v.sha256 = g.view ->> 'sha256'
   where g.sha256 is not null and g.bytes is not null
  on conflict (sha256) do update
     set view_sha256 = excluded.view_sha256, withdrawn_at = excluded.withdrawn_at,
         media_type = case when files.media_type like 'image/%' then files.media_type else excluded.media_type end
   where files.view_sha256 is null and files.withdrawn_at is null;
  delete from ssc.record_files where record_id = p_record;
  insert into ssc.record_files (record_id, position, key, name, caption, sha256, bytes, problem)
  select p_record, pos, key, name, caption, sha256, case when sha256 is null then bytes end, problem
    from ssc._given_files(p_files);
end $$;

-- ---------------------------------------------------------------- one record

-- Adds the numbers of new participants. A person keeps a number, and no two people have the same.
create or replace function ssc._number_participants(p_source text, p_new jsonb)
returns void
language plpgsql volatile
as $$
declare
  v_known jsonb := (select participants from ssc.sources where name = p_source);
  v_all jsonb := v_known || p_new;
begin
  if (v_all @> v_known and (
        select count(key::ssc.sha256) = count(distinct value::int) and coalesce(min(value::int), 1) > 0
          from jsonb_each_text(v_all))) is not true then
    raise exception 'a number of a participant is taken' using errcode = '22023';
  end if;
  update ssc.sources set participants = v_all where name = p_source;
end $$;

-- What the copy of a record holds, to see whether it changed.
create or replace function ssc._copy(p_source_id text)
returns jsonb
language sql stable
as $$
  select to_jsonb(r) - '{id,copied_at,gone_at,words}'::text[] || jsonb_build_object('files', array(
           select to_jsonb(a) - 'record_id' from ssc.record_files a where record_id = r.id order by position))
    from ssc.records r where source_id = p_source_id
$$;

-- Makes the copy of a record like the given one, without its withdrawn lines.
-- p_result is 'created' | 'updated' | 'unchanged' | 'removed'.
create or replace function ssc._write_record(p_source ssc.sources, p_given jsonb, out p_id bigint, out p_result text)
language plpgsql volatile
as $$
declare
  r ssc.records := jsonb_populate_record(null::ssc.records, p_given);
  v_before jsonb := ssc._copy(r.source_id);
begin
  if v_before ->> 'source' <> p_source.name and not (p_source.kind = 'notion' and exists (
       select from ssc.sources where name = v_before ->> 'source' and kind = 'notion')) then
    raise exception 'only a page of Notion moves to another source' using errcode = '22023';
  end if;
  if jsonb_typeof(p_given -> 'files') is distinct from 'array' then
    raise exception 'a record has a list of files' using errcode = '22023';
  end if;
  insert into ssc.records (source, source_id, kind, title, happened_on, division, fields, related, body, url, edited_at)
  values (p_source.name, r.source_id, r.kind, r.title, r.happened_on, r.division, r.fields, r.related,
          ssc._without_withdrawn_lines(r.source_id, r.body), r.url, r.edited_at)
  on conflict (source_id) do update
     set source = excluded.source, kind = excluded.kind, title = excluded.title, happened_on = excluded.happened_on,
         division = excluded.division, fields = excluded.fields, related = excluded.related, body = excluded.body,
         url = excluded.url, edited_at = excluded.edited_at, copied_at = now(), gone_at = null
  returning id into p_id;
  perform ssc._write_files(p_id, p_given -> 'files');
  p_result := case when ssc._forget_empty_day(p_id) then 'removed'
                   when v_before is null then 'created'
                   when v_before <> ssc._copy(r.source_id) then 'updated'
                   else 'unchanged' end;
end $$;

-- Result: 'created' | 'updated' | 'unchanged' | 'removed' for a day with nothing left | 'withdrawn' | 'after_end' |
-- 'personal_data' | 'not_found' | 'bad_request'. The first four carry the files in "wanted" that still have to come.
create or replace function ssc.ax_save_record(p_source text, p_record jsonb, p_participants jsonb default '{}')
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  v_source ssc.sources;
  v_refusal text;
  v_written record;
begin
  perform ssc._lock_records();
  select * into v_source from ssc.sources where name = p_source;
  if not found then
    return ssc._answer('not_found');
  end if;
  v_refusal := ssc._refusal(v_source.team, p_record);
  if v_refusal is not null then
    return ssc._answer(v_refusal);
  end if;
  perform ssc._number_participants(p_source, p_participants);
  v_written := ssc._write_record(v_source, p_record);
  return ssc._answer(v_written.p_result, jsonb_build_object('wanted', ssc._wanted(v_written.p_id)));
exception when data_exception or integrity_constraint_violation then
  return ssc._answer('bad_request');
end $$;

-- One part of a file, 8 MB at most. Result: 'ok' | 'not_wanted' | 'bad_request'.
create or replace function ssc.ax_save_file_part(p_sha256 text, p_part int, p_parts int, p_content bytea)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare v_file ssc.files;
begin
  if (p_part between 1 and p_parts and octet_length(p_content) between 1 and 8 * 1024 * 1024) is not true then
    return ssc._answer('bad_request');
  end if;
  -- The lock keeps an owner from withdrawing the file before its part is in.
  select * into v_file from ssc.files where sha256 = p_sha256 for update;
  if not found or not ssc._is_wanted(v_file) then
    return ssc._answer('not_wanted');
  end if;
  insert into ssc.file_parts (sha256, part, content) values (p_sha256, p_part, p_content)
  on conflict (sha256, part) do update set content = excluded.content;
  return ssc._answer('ok');
end $$;

grant execute on function ssc.ax_save_record(text, jsonb, jsonb), ssc.ax_save_file_part(text, int, int, bytea)
   to ssc_ax;
