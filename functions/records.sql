-- Reading the copies of what the club wrote (SPEC-0004).
--
-- The site, the AI of a member and the bot read through _readable_records. _can_read decides who sees what, and the bot
-- gets no talk.

-- ---------------------------------------------------------------- who sees what

create or replace function ssc._today()
returns date
language sql stable
as $$
  select (now() at time zone 'Asia/Seoul')::date
$$;

-- Whether p_me sees what belongs to a team. Without a team, or after its competition, it is for every active member.
-- Null instead of a member sees what all of them see.
create or replace function ssc._can_read(p_me ssc.members, p_team text)
returns boolean
language sql stable
as $$
  select p_team is null
      or coalesce(p_me.role >= 'owner', false)
      or exists (select from ssc.teams where name = p_team and ended_on <= ssc._today())
      or exists (select from ssc.team_members where team = p_team and member_id = p_me.id)
$$;

create or replace function ssc._generation_on(p_date date)
returns table (number int)
language sql stable
as $$
  select number from ssc.generations where started_on <= p_date order by started_on desc limit 1
$$;

-- The kinds that the list of the site leaves out, and that the bot in Slack never gets. An owner or above gets one in the
-- list by asking for it, to take a line out of it, and learns that it is there. Who may read such a record still finds it
-- with the search of the AI tools on the PC, and web_record opens it.
create or replace function ssc._kinds_left_out()
returns text[]
language sql immutable
as $$
  select array['chat']
$$;

-- What p_me sees, with the generation that its team says, or its source, or its date. Without p_me it is what the bot in
-- Slack may tell: what every member sees, and no talk.
create or replace function ssc._readable_records(p_me ssc.members)
returns table (record ssc.records, generation int)
language sql stable
as $$
  select r, coalesce(t.generation, s.generation, by_date.number)
    from ssc.sources s
    left join ssc.teams t on t.name = s.team
    join ssc.records r on r.source = s.name
    left join lateral ssc._generation_on(r.happened_on) by_date on true
   where ssc._can_read(p_me, s.team) and (p_me.id is not null or r.kind <> all(ssc._kinds_left_out()))
$$;

-- ---------------------------------------------------------------- one record

-- An image is shown as its view only: the image itself may tell where it was taken. sha256 is what op_withdraw takes,
-- and the name of the file on the disk once can_open is true.
create or replace function ssc._files_json(p_record bigint)
returns jsonb
language sql stable
as $$
  select to_jsonb(array(
    select jsonb_build_object(
             'name', a.name, 'caption', a.caption, 'problem', a.problem, 'sha256', shown.sha256,
             'bytes', coalesce(shown.bytes, a.bytes), 'media_type', shown.media_type,
             'can_open', shown.stored_at is not null and (f.view_sha256 is not null or f.media_type not like 'image/%'))
      from ssc.record_files a
      left join ssc.files f on f.sha256 = a.sha256
      left join ssc.files shown on shown.sha256 = coalesce(f.view_sha256, f.sha256)
     where a.record_id = p_record and f.withdrawn_at is null
     order by a.position))
$$;

-- A record as p_me sees it, or null. Of the related ones it names those that p_me sees too.
create or replace function ssc._record_json(p_me ssc.members, p_record bigint)
returns jsonb
language sql stable
as $$
  select jsonb_build_object(
    'id', p_record, 'kind', (seen.record).kind, 'title', (seen.record).title,
    'happened_on', (seen.record).happened_on, 'generation', seen.generation, 'division', (seen.record).division,
    'fields', (seen.record).fields, 'body', (seen.record).body, 'files', ssc._files_json(p_record),
    'related', to_jsonb(array(
      select jsonb_build_object('id', (other.record).id, 'title', (other.record).title)
        from ssc._readable_records(p_me) other where (other.record).source_id = any((seen.record).related)
       order by (other.record).happened_on, (other.record).id)),
    'url', case when (seen.record).gone_at is null then (seen.record).url end,
    'gone', (seen.record).gone_at is not null, 'copied_at', (seen.record).copied_at)
    from ssc._readable_records(p_me) seen where (seen.record).id = p_record
$$;

-- Result: 'ok' | 'not_found', which also stands for a record that the member may not see.
create or replace function ssc.web_record(p_token_hash bytea, p_record bigint)
returns jsonb
language sql stable security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
  select coalesce(ssc._answer('ok', ssc._record_json(ssc._require_member(p_token_hash), p_record)),
                  ssc._answer('not_found'))
$$;

-- ---------------------------------------------------------------- the list on the site

-- Whether a record has these words in its title or its body. Without words every record has them.
create or replace function ssc._has_words(r ssc.records, p_words text)
returns boolean
language sql immutable
as $$
  select p_words is null or strpos(r.words, lower(btrim(p_words))) > 0
$$;

create or replace function ssc._page(p_me ssc.members, p_generation int, p_kind text, p_words text, p_page int)
returns jsonb
language sql stable
as $$
  with season as materialized (
    select (record).id, (record).kind, (record).title, (record).happened_on, (record).division,
           ssc._has_words(record, p_words) as has_words
      from ssc._readable_records(p_me) where generation = p_generation
  ), found as (
    select * from season
     where has_words and case when p_kind is null then kind <> all(ssc._kinds_left_out())
                              else kind = p_kind and (p_me.role >= 'owner' or kind <> all(ssc._kinds_left_out())) end
  )
  select jsonb_build_object(
    'generation', p_generation,
    'kinds', to_jsonb(array(
      select distinct kind from season where p_me.role >= 'owner' or kind <> all(ssc._kinds_left_out()) order by kind)),
    'left_out', to_jsonb(ssc._kinds_left_out()),
    'total', (select count(*) from found),
    'records', to_jsonb(array(
      select jsonb_build_object('id', id, 'kind', kind, 'title', title, 'happened_on', happened_on,
                                'division', division, 'files', jsonb_array_length(ssc._files_json(id)))
        from (select * from found order by happened_on desc, id desc   -- first the page, so that nobody counts the files before it
               limit 30 offset 30 * (greatest(p_page, 1)::bigint - 1)) shown
       order by happened_on desc, id desc)))
$$;

-- One page of the records of a generation, the newest first. Without p_generation it is the present one, and without
-- p_kind it has every kind but those in left_out.
create or replace function ssc.web_records(p_token_hash bytea, p_generation int default null, p_kind text default null,
                                           p_words text default null, p_page int default 1)
returns jsonb
language plpgsql stable security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare me ssc.members := ssc._require_member(p_token_hash);
begin
  p_generation := coalesce(p_generation, (select number from ssc._generation_on(ssc._today())));
  return ssc._answer('ok', ssc._page(me, p_generation, p_kind, p_words, p_page) || jsonb_build_object(
    'generations', to_jsonb(array(select number from ssc.generations order by started_on desc)),
    'copied_at', (select max(read_at) from ssc.sources where kind <> 'import'),
    'teams', case when me.role >= 'owner' then to_jsonb(array(
      select jsonb_build_object('name', name, 'generation', generation, 'ended_on', ended_on)
        from ssc.teams order by ended_on desc nulls first, name)) end));
end $$;

-- ---------------------------------------------------------------- the AI of a member

-- Whether an active member asks, from the account on the PC ('pc') or from Slack ('slack'), and as whom to read.
-- Everybody in a channel reads what the bot answers there, so there it reads as null: what every member sees, and no talk.
create or replace function ssc._asker(p_asker text, p_place text, out is_member boolean, out reads_as ssc.members)
language plpgsql stable
as $$
begin
  select * into reads_as from ssc.members
   where active and p_asker = case p_place when 'pc' then linux_account when 'slack' then slack_user_id end;
  is_member := found;
  if p_place = 'slack' then
    reads_as := null;
  end if;
end $$;

-- The 300 letters before and after the words, or the beginning if only the title has them.
create or replace function ssc._excerpt(p_body text, p_words text)
returns text
language sql immutable
as $$
  select substring(p_body from greatest(strpos(lower(p_body), lower(btrim(p_words))) - 300, 1)
                          for 600 + length(btrim(p_words)))
$$;

-- The 10 newest records with the words. Result: 'ok' | 'not_a_member' | 'bad_request' without words.
create or replace function ssc.ax_find_records(p_asker text, p_place text, p_words text, p_kind text default null,
                                               p_generation int default null)
returns jsonb
language plpgsql stable security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare v_asker record := ssc._asker(p_asker, p_place);
begin
  if not v_asker.is_member then
    return ssc._answer('not_a_member');
  end if;
  if coalesce(btrim(p_words), '') = '' then
    return ssc._answer('bad_request');
  end if;
  return ssc._answer('ok', jsonb_build_object('records', to_jsonb(array(
    with found as (
      select (record).id, (record).kind, (record).title, (record).happened_on, generation, (record).body
        from ssc._readable_records(v_asker.reads_as)
       where ssc._has_words(record, p_words)
         and (record).kind = coalesce(p_kind, (record).kind) and generation = coalesce(p_generation, generation)
       order by (record).happened_on desc, (record).id desc limit 10
    )
    select jsonb_build_object('id', id, 'kind', kind, 'title', title, 'happened_on', happened_on,
                              'generation', generation, 'excerpt', ssc._excerpt(body, p_words)) from found))));
end $$;

-- The first 20,000 letters of a record, with cut if there are more, and the names of its files.
-- Result: 'ok' | 'not_found' | 'not_a_member'.
create or replace function ssc.ax_read_record(p_asker text, p_place text, p_record bigint)
returns jsonb
language plpgsql stable security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  v_asker record := ssc._asker(p_asker, p_place);
  v_record jsonb;
begin
  if not v_asker.is_member then
    return ssc._answer('not_a_member');
  end if;
  v_record := ssc._record_json(v_asker.reads_as, p_record);
  if v_record is null then
    return ssc._answer('not_found');
  end if;
  return ssc._answer('ok', v_record || jsonb_build_object(
    'body', left(v_record ->> 'body', 20000), 'cut', length(v_record ->> 'body') > 20000,
    'files', jsonb_path_query_array(v_record, '$.files[*].name')));
end $$;

grant execute on function ssc.web_records(bytea, int, text, text, int), ssc.web_record(bytea, bigint) to ssc_web;
grant execute on function ssc.ax_find_records(text, text, text, text, int), ssc.ax_read_record(text, text, bigint)
   to ssc_ax;
