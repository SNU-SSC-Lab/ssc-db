-- Papers, posters and reports of the members (SPEC-0007). functions/paper_files.sql has their files and the pictures of
-- the site, and functions/paper_comments.sql the comments.
--
-- _sees_paper alone decides who sees what. A writer locks the member first, then the paper, then _lock_records.

-- ---------------------------------------------------------------- who sees what

-- p_me is null for a visitor.
create or replace function ssc._sees_paper(p_me ssc.members, p ssc.papers)
returns boolean
language sql stable
as $$
  select coalesce(p.state = 'public' or p.state = 'members' and p_me.id is not null or ssc._manages_paper(p_me, p), false)
$$;

-- Whether p_me sees a paper in every state, with what is missing in it: the member who put it up, and owners.
create or replace function ssc._manages_paper(p_me ssc.members, p ssc.papers)
returns boolean
language sql stable
as $$
  select coalesce(p.member_id = p_me.id or p_me.role >= 'owner', false)
$$;

create or replace function ssc._log_paper_event(p_actor text, p_action text, p_paper bigint, p_detail jsonb default '{}')
returns void
language sql volatile
as $$
  insert into ssc.paper_events (actor, action, paper_id, detail) values (p_actor, p_action, p_paper, p_detail)
$$;

-- ---------------------------------------------------------------- one paper

-- What a paper still needs before others may see it.
create or replace function ssc._paper_missing(p ssc.papers)
returns text[]
language sql stable
as $$
  with has as (select array(select slot from ssc._paper_files_shown(p.id)) as files)
  select array(
    select needed.name
      from has cross join lateral (values
             (1, 'title', p.title is not null), (2, 'authors', p.authors is not null),
             (3, 'happened_on', p.happened_on is not null),
             (4, 'pdf', 'pdf' = any(files)), (5, 'page', 'page' = any(files))) needed (place, name, is_there)
     where not needed.is_there order by needed.place)
$$;

create or replace function ssc._paper_json(p_me ssc.members, p ssc.papers)
returns jsonb
language sql stable
as $$
  select jsonb_build_object(
    'id', p.id, 'kind', p.kind, 'state', p.state, 'title', p.title, 'title_en', p.title_en, 'authors', p.authors,
    'venues', p.venues, 'venues_en', p.venues_en, 'happened_on', p.happened_on, 'background', p.background,
    'facts', p.facts, 'project', p.project,
    'files', (
      select jsonb_object_agg(slot, case when f.sha256 is not null then jsonb_build_object(
               'sha256', f.sha256, 'name', f.name, 'media_type', f.media_type, 'bytes', f.bytes, 'ready', f.ready) end)
        from unnest(array['pdf', 'page', 'thumbnail']) slot left join ssc._paper_files_shown(p.id) f using (slot)),
    'mine', coalesce(p.member_id = p_me.id, false),
    'owner_name', case when p_me.id is not null then (select display_name from ssc.members where id = p.member_id) end,
    'comment_count', case when p_me.id is not null then (
      select count(*) from ssc.paper_comments where paper_id = p.id and deleted_at is null) end,
    'missing', case when ssc._manages_paper(p_me, p) then to_jsonb(ssc._paper_missing(p)) end,
    'taken_down_reason', case when ssc._manages_paper(p_me, p) then p.taken_down_reason end)
$$;

-- Result: 'ok' | 'not_found', which also stands for a paper that the caller may not see. Whoever has no session, or one
-- that ran out, is a visitor.
create or replace function ssc.web_paper(p_paper bigint, p_token_hash bytea default null)
returns jsonb
language plpgsql stable security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  me ssc.members := ssc._session_member(p_token_hash);
  p ssc.papers;
begin
  select * into p from ssc.papers seen where seen.id = p_paper and ssc._sees_paper(me, seen);
  if not found then
    return ssc._answer('not_found');
  end if;
  return ssc._answer('ok', jsonb_build_object('paper', ssc._paper_json(me, p),
                                              'comments', case when me.id is not null then ssc._comments_json(me, p) end));
end $$;

-- ---------------------------------------------------------------- the lists

-- One page of the papers that others may see, the newest first. An owner or above also gets the drafts or what was taken
-- down, by asking for that state.
create or replace function ssc.web_papers(p_token_hash bytea default null, p_kind text default null,
                                          p_state text default null, p_page int default 1)
returns jsonb
language plpgsql stable security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  me ssc.members := ssc._session_member(p_token_hash);
  v_found bigint[] := array(
    select p.id from ssc.papers p
     where ssc._sees_paper(me, p) and p.kind = coalesce(p_kind, p.kind) and p.state = coalesce(p_state, p.state)
       and (p.state in ('members', 'public') or p_state is not null and me.role >= 'owner')
     order by p.happened_on desc nulls last, p.id desc);
  v_from int := 30 * (least(greatest(p_page, 1), 1000000) - 1);
begin
  return ssc._answer('ok', jsonb_build_object(
    'total', cardinality(v_found),
    'papers', to_jsonb(array(
      select ssc._paper_json(me, p)
        from unnest(v_found[v_from + 1:v_from + 30]) with ordinality as page (id, place)
        join ssc.papers p using (id) order by page.place))));
end $$;

-- What the page of a member shows: their papers, the comments of others that they have not read, and their own ones.
create or replace function ssc.web_my_papers(p_token_hash bytea)
returns jsonb
language plpgsql stable security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare me ssc.members := ssc._require_member(p_token_hash);
begin
  return ssc._answer('ok', jsonb_build_object(
    'papers', to_jsonb(array(
      select ssc._paper_json(me, p) from ssc.papers p where p.member_id = me.id order by p.updated_at desc, p.id desc)),
    'new_comment_count', (select count(*) from ssc._new_comments(me.id)),
    'new_comments', to_jsonb(array(
      select jsonb_build_object('id', c.id, 'paper_id', c.paper_id, 'paper_title', p.title, 'parent_id', c.parent_id,
                                'name', m.display_name, 'text', c.text, 'at', c.at)
        from ssc._new_comments(me.id) c join ssc.papers p on p.id = c.paper_id join ssc.members m on m.id = c.member_id
       order by c.at desc, c.id limit 100)),
    'my_comments', to_jsonb(array(
      select jsonb_build_object('id', c.id, 'paper_id', c.paper_id, 'paper_title', p.title, 'text', c.text, 'at', c.at)
        from ssc.paper_comments c join ssc.papers p on p.id = c.paper_id
       where c.member_id = me.id and c.deleted_at is null and ssc._sees_paper(me, p)
       order by c.at desc, c.id limit 50)),
    'stored_bytes', ssc._paper_bytes(me.id),
    'stored_limit', ssc._paper_storage_limit()));
end $$;

-- ---------------------------------------------------------------- what the member of a paper writes

-- The member of a session, locked, so that what they have is counted once at a time. Asked again after the wait, because
-- the member may have been deactivated meanwhile.
create or replace function ssc._paper_lock_me(p_token_hash bytea)
returns ssc.members
language plpgsql volatile
as $$
declare me ssc.members := ssc._require_member(p_token_hash);
begin
  perform from ssc.members where id = me.id for no key update;
  return ssc._require_member(p_token_hash);
end $$;

-- A paper of the member of a session, locked, or null. Nobody else changes one, whatever their tier.
create or replace function ssc._my_paper(p_token_hash bytea, p_paper bigint)
returns ssc.papers
language plpgsql volatile
as $$
declare
  me ssc.members := ssc._require_member(p_token_hash);
  p ssc.papers;
begin
  select * into p from ssc.papers where id = p_paper and member_id = me.id for no key update;
  return p;
end $$;

-- One line of text, or null when it says nothing.
create or replace function ssc._one_line(p_text text)
returns text
language sql immutable
as $$
  select nullif(btrim(regexp_replace(p_text, '\s+', ' ', 'g')), '')
$$;

create or replace function ssc._is_short_text(p_value jsonb, p_most int)
returns boolean
language sql immutable
as $$
  select jsonb_typeof(p_value) in ('string', 'null') and length(btrim(coalesce(p_value #>> '{}', ''))) <= p_most
$$;

-- A list, or null for an empty one.
create or replace function ssc._is_short_list(p_value jsonb, p_most int)
returns boolean
language sql immutable
as $$
  select case jsonb_typeof(p_value) when 'null' then true when 'array' then jsonb_array_length(p_value) <= p_most end
$$;

-- What stands in a list, in its order.
create or replace function ssc._items(p_value jsonb)
returns setof jsonb
language sql immutable
as $$
  select jsonb_array_elements(case when jsonb_typeof(p_value) = 'array' then p_value else '[]' end)
$$;

create or replace function ssc._are_venues(p_value jsonb)
returns boolean
language sql immutable
as $$
  select case when ssc._is_short_list(p_value, 3) then not exists (
           select from ssc._items(p_value) venue
            where (jsonb_typeof(venue) = 'string' and ssc._is_short_text(venue, 150)) is not true) end
$$;

create or replace function ssc._are_facts(p_value jsonb)
returns boolean
language sql immutable
as $$
  select case when ssc._is_short_list(p_value, 10) then not exists (
           select from ssc._items(p_value) fact
            where (ssc._is_short_text(fact -> 'label', 30) and ssc._is_short_text(fact -> 'value', 120)
                   and ssc._one_line(fact ->> 'label') is not null and ssc._one_line(fact ->> 'value') is not null)
                  is not true) end
$$;

-- The first field of a paper that is missing or wrong, or null. Together they fit into the 16 KiB of a request.
create or replace function ssc._wrong_paper_field(p_fields jsonb)
returns text
language sql immutable
as $$
  select name from (values
    (1, 'kind', p_fields ->> 'kind' in ('paper', 'poster', 'report')),
    (2, 'title', ssc._is_short_text(p_fields -> 'title', 200)),
    (3, 'title_en', ssc._is_short_text(p_fields -> 'title_en', 200)),
    (4, 'authors', ssc._is_short_text(p_fields -> 'authors', 300)),
    (5, 'venues', ssc._are_venues(p_fields -> 'venues')),
    (6, 'venues_en', ssc._are_venues(p_fields -> 'venues_en')),
    (7, 'happened_on', case when ssc._is_short_text(p_fields -> 'happened_on', 10) then
                         coalesce(p_fields ->> 'happened_on', '') ~ '^(\d{4}-\d\d-\d\d)?$'
                         and pg_input_is_valid(nullif(p_fields ->> 'happened_on', ''), 'date') is not false end),
    (8, 'background', ssc._is_short_text(p_fields -> 'background', 1000)),
    (9, 'facts', ssc._are_facts(p_fields -> 'facts')),
    (10, 'project', ssc._is_short_text(p_fields -> 'project', 64)
                    and coalesce(p_fields ->> 'project', '') ~ '^([a-z0-9][a-z0-9-]*)?$')
  ) field (place, name, is_right)
  where is_right is not true order by place limit 1
$$;

create or replace function ssc._venues(p_value jsonb)
returns text[]
language sql immutable
as $$
  select array(select ssc._one_line(venue #>> '{}')
                 from ssc._items(p_value) with ordinality as given (venue, place)
                where ssc._one_line(venue #>> '{}') is not null order by place)
$$;

-- Result: 'updated' | 'unchanged' | 'incomplete' with what an edit would take from a paper that others see |
-- 'bad_request' with the field.
create or replace function ssc._write_paper(p ssc.papers, p_fields jsonb)
returns jsonb
language plpgsql volatile
as $$
declare
  n ssc.papers := p;
  v_wrong text := ssc._wrong_paper_field(p_fields);
  v_missing text[];
begin
  if v_wrong is not null then
    return ssc._answer('bad_request', jsonb_build_object('field', v_wrong));
  end if;
  n.kind := p_fields ->> 'kind';
  n.title := ssc._one_line(p_fields ->> 'title');
  n.title_en := ssc._one_line(p_fields ->> 'title_en');
  n.authors := ssc._one_line(p_fields ->> 'authors');
  n.venues := ssc._venues(p_fields -> 'venues');
  n.venues_en := ssc._venues(p_fields -> 'venues_en');
  n.happened_on := nullif(p_fields ->> 'happened_on', '')::date;
  n.background := nullif(btrim(replace(p_fields ->> 'background', E'\r\n', E'\n'), E' \t\n'), '');
  n.facts := to_jsonb(array(
    select jsonb_build_object('label', ssc._one_line(fact ->> 'label'), 'value', ssc._one_line(fact ->> 'value'))
      from ssc._items(p_fields -> 'facts') with ordinality as given (fact, place) order by place));
  n.project := nullif(p_fields ->> 'project', '');
  if n is not distinct from p then
    return ssc._answer('unchanged');
  end if;
  v_missing := ssc._paper_missing(n);
  if p.state in ('members', 'public') and not v_missing <@ ssc._paper_missing(p) then
    return ssc._answer('incomplete', jsonb_build_object('missing', v_missing));
  end if;
  update ssc.papers
     set kind = n.kind, title = n.title, title_en = n.title_en, authors = n.authors, venues = n.venues,
         venues_en = n.venues_en, happened_on = n.happened_on, background = n.background, facts = n.facts,
         project = n.project, updated_at = now()
   where id = p.id;
  return ssc._answer('updated');
end $$;

-- A new draft of a member whom the caller has locked. A request that comes again writes into the same paper.
-- Result: 'created' | 'limit_reached' | 'bad_request' | what _write_paper answers for the same request, all but the
-- second and the third with the id.
create or replace function ssc._create_paper(p_member_id bigint, p_request uuid, p_fields jsonb, p_actor text)
returns jsonb
language plpgsql volatile
as $$
declare
  p ssc.papers;
  v_wrong text := ssc._wrong_paper_field(p_fields);
begin
  if p_request is null then
    raise exception 'p_request is required' using errcode = '22023';
  end if;
  select * into p from ssc.papers where request_id = p_request for no key update;
  if p.member_id <> p_member_id then
    raise exception 'the request is of another member' using errcode = '22023';
  end if;
  if p.id is not null then
    return ssc._write_paper(p, p_fields) || jsonb_build_object('id', p.id);
  end if;
  if v_wrong is not null then
    return ssc._answer('bad_request', jsonb_build_object('field', v_wrong));
  end if;
  if (select count(*) from ssc.papers where member_id = p_member_id) >= 50 then
    return ssc._answer('limit_reached');
  end if;
  insert into ssc.papers (request_id, member_id, kind) values (p_request, p_member_id, p_fields ->> 'kind')
  returning * into p;
  perform ssc._write_paper(p, p_fields);
  perform ssc._log_paper_event(p_actor, 'created', p.id, jsonb_build_object('kind', p.kind));
  return ssc._answer('created', jsonb_build_object('id', p.id));
end $$;

create or replace function ssc.web_paper_create(p_token_hash bytea, p_request uuid, p_fields jsonb)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare me ssc.members := ssc._paper_lock_me(p_token_hash);
begin
  return ssc._create_paper(me.id, p_request, p_fields, 'web:' || me.id);
end $$;

-- Result: 'not_found' | what _write_paper answers.
create or replace function ssc.web_paper_update(p_token_hash bytea, p_paper bigint, p_fields jsonb)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare p ssc.papers := ssc._my_paper(p_token_hash, p_paper);
begin
  return case when p.id is null then ssc._answer('not_found') else ssc._write_paper(p, p_fields) end;
end $$;

-- ---------------------------------------------------------------- the state

-- Result: 'updated' | 'unchanged' | 'incomplete' with what is missing | 'taken_down', which only an owner ends.
create or replace function ssc._set_paper_state(p ssc.papers, p_state text, p_actor text)
returns jsonb
language plpgsql volatile
as $$
declare v_missing text[] := ssc._paper_missing(p);
begin
  if (p_state in ('draft', 'members', 'public')) is not true then
    raise exception 'p_state must be draft, members or public' using errcode = '22023';
  end if;
  if p.state in ('taken_down', p_state) then
    return ssc._answer(case when p.state = 'taken_down' then 'taken_down' else 'unchanged' end);
  end if;
  if p_state <> 'draft' and v_missing <> '{}' then
    return ssc._answer('incomplete', jsonb_build_object('missing', v_missing));
  end if;
  update ssc.papers set state = p_state, updated_at = now() where id = p.id;
  -- A file that was replaced before others saw the paper is not for them, also while the new one is not on the disk.
  update ssc.paper_files set before_sha256 = null where paper_id = p.id and p_state <> 'draft';
  perform ssc._log_paper_event(p_actor, 'state_changed', p.id, jsonb_build_object('old_state', p.state, 'state', p_state));
  return ssc._answer('updated');
end $$;

create or replace function ssc.web_paper_set_state(p_token_hash bytea, p_paper bigint, p_state text)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare p ssc.papers := ssc._my_paper(p_token_hash, p_paper);
begin
  return case when p.id is null then ssc._answer('not_found')
              else ssc._set_paper_state(p, p_state, 'web:' || p.member_id) end;
end $$;

-- Deletes a paper that others do not see, with its comments. Its files leave with the next run of deploy/files.py.
-- An owner or above deletes what was taken down. Result: 'deleted' | 'not_draft' | 'not_found'.
create or replace function ssc.web_paper_delete(p_token_hash bytea, p_paper bigint)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  me ssc.members := ssc._require_member(p_token_hash);
  p ssc.papers;
begin
  select * into p from ssc.papers where id = p_paper for update;
  if (p.member_id = me.id or me.role >= 'owner' and p.state = 'taken_down') is not true then
    return ssc._answer('not_found');
  end if;
  if p.state in ('members', 'public') then
    return ssc._answer('not_draft');
  end if;
  delete from ssc.papers where id = p.id;
  perform ssc._log_paper_event('web:' || me.id, 'deleted', p.id, jsonb_build_object('kind', p.kind, 'state', p.state));
  return ssc._answer('deleted');
end $$;

-- Takes a paper of anybody out of sight, or gives it back as a draft.
-- Result: 'taken_down' | 'restored' | 'unchanged' | 'reason_required' | 'not_found'.
create or replace function ssc.op_paper_take_down(p_token_hash bytea, p_paper bigint, p_down boolean, p_reason text)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  me ssc.members := ssc._require_owner(ssc._session_member(p_token_hash));
  v_reason text := ssc._reason(p_reason);
  v_result text := case when p_down then 'taken_down' else 'restored' end;
  p ssc.papers;
begin
  if p_down is null then
    raise exception 'p_down is required' using errcode = '22023';
  end if;
  if v_reason is null then
    return ssc._answer('reason_required');
  end if;
  select * into p from ssc.papers where id = p_paper for no key update;
  if not found then
    return ssc._answer('not_found');
  end if;
  if p_down = (p.state = 'taken_down') then
    return ssc._answer('unchanged');
  end if;
  update ssc.papers
     set state = case when p_down then 'taken_down' else 'draft' end,
         taken_down_reason = case when p_down then v_reason end, updated_at = now()
   where id = p.id;
  perform ssc._log_paper_event('web:' || me.id, v_result, p.id, jsonb_build_object('reason', v_reason, 'old_state', p.state));
  return ssc._answer(v_result);
end $$;

grant execute on function ssc.web_papers(bytea, text, text, int),
                          ssc.web_paper(bigint, bytea),
                          ssc.web_my_papers(bytea),
                          ssc.web_paper_create(bytea, uuid, jsonb),
                          ssc.web_paper_update(bytea, bigint, jsonb),
                          ssc.web_paper_set_state(bytea, bigint, text),
                          ssc.web_paper_delete(bytea, bigint),
                          ssc.op_paper_take_down(bytea, bigint, boolean, text)
   to ssc_web;
