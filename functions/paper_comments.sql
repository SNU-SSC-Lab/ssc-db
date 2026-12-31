-- The comments on papers (SPEC-0007). Only active members read and write them, and an answer to an answer is none.
--
-- The text of a deleted comment is gone. Its row stays, so that the answers to it keep their place.

-- ---------------------------------------------------------------- reading

create or replace function ssc._comment_json(p_me ssc.members, p ssc.papers, c ssc.paper_comments)
returns jsonb
language sql stable
as $$
  select jsonb_build_object(
    'id', c.id, 'name', case when c.deleted_at is null then m.display_name end, 'text', c.text, 'at', c.at,
    'by_owner', c.member_id = p.member_id, 'mine', c.member_id = p_me.id,
    'can_delete', c.deleted_at is null and (c.member_id = p_me.id or p_me.role >= 'owner'),
    'deleted', c.deleted_at is not null)
    from ssc.members m where m.id = c.member_id
$$;

-- The newest first, and the answers to each in their order. A deleted comment stands there only while it has answers.
create or replace function ssc._comments_json(p_me ssc.members, p ssc.papers)
returns jsonb
language sql stable
as $$
  with answers as (
    select parent_id, jsonb_agg(ssc._comment_json(p_me, p, c) order by c.at, c.id) as list
      from ssc.paper_comments c
     where c.paper_id = p.id and c.parent_id is not null and c.deleted_at is null group by c.parent_id
  )
  select to_jsonb(array(
    select ssc._comment_json(p_me, p, c) || jsonb_build_object('replies', coalesce(answers.list, '[]'))
      from ssc.paper_comments c left join answers on answers.parent_id = c.id
     where c.paper_id = p.id and c.parent_id is null and (c.deleted_at is null or answers.list is not null)
     order by c.at desc, c.id))
$$;

-- What others wrote on the papers of a member who has not read it.
create or replace function ssc._new_comments(p_member_id bigint)
returns setof ssc.paper_comments
language sql stable
as $$
  select c.* from ssc.paper_comments c join ssc.papers p on p.id = c.paper_id
   where p.member_id = p_member_id and c.member_id <> p_member_id and c.read_at is null and c.deleted_at is null
$$;

-- ---------------------------------------------------------------- writing

-- Writes a comment, or an answer to p_parent. The member of the paper who answers has read what they answer.
-- Result: 'added' | 'unchanged' | 'id_conflict' | 'limit_reached' | 'bad_request' | 'not_found'.
create or replace function ssc.web_paper_comment(p_token_hash bytea, p_paper bigint, p_id uuid, p_text text,
                                                 p_parent uuid default null)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  me ssc.members := ssc._paper_lock_me(p_token_hash);
  v_text text := btrim(p_text, E' \t\r\n');
  p ssc.papers;
  c ssc.paper_comments;
begin
  if p_id is null then
    raise exception 'p_id is required' using errcode = '22023';
  end if;
  if (length(v_text) between 1 and 2000) is not true then
    return ssc._answer('bad_request');
  end if;
  select * into c from ssc.paper_comments where id = p_id;
  if found then
    return ssc._answer(case when (c.member_id, c.paper_id, c.parent_id, c.text)
                                 is not distinct from (me.id, p_paper, p_parent, v_text) then 'unchanged'
                            else 'id_conflict' end);
  end if;
  select * into p from ssc.papers where id = p_paper and state in ('members', 'public') for share;
  if not found or p_parent is not null and not exists (
       select from ssc.paper_comments
        where id = p_parent and paper_id = p_paper and parent_id is null and deleted_at is null) then
    return ssc._answer('not_found');
  end if;
  if (select count(*) from ssc.paper_comments
       where member_id = me.id and at >= date_trunc('day', now(), 'Asia/Seoul')) >= 100 then
    return ssc._answer('limit_reached');
  end if;
  insert into ssc.paper_comments (id, paper_id, parent_id, member_id, text) values (p_id, p_paper, p_parent, me.id, v_text)
  on conflict (id) do nothing;
  if not found then                                      -- somebody took the ID at the same moment
    return ssc._answer('id_conflict');
  end if;
  update ssc.paper_comments set read_at = now()
   where p.member_id = me.id and p_parent in (id, parent_id) and id <> p_id and read_at is null;
  return ssc._answer('added');
end $$;

-- The writer deletes a comment, and an owner or above any. Result: 'deleted' | 'unchanged' | 'not_found'.
create or replace function ssc.web_paper_comment_delete(p_token_hash bytea, p_id uuid)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  me ssc.members := ssc._require_member(p_token_hash);
  c ssc.paper_comments;
begin
  select * into c from ssc.paper_comments where id = p_id for update;
  if (c.member_id = me.id or me.role >= 'owner' and c.id is not null) is not true then
    return ssc._answer('not_found');
  end if;
  if c.deleted_at is not null then
    return ssc._answer('unchanged');
  end if;
  update ssc.paper_comments set text = null, deleted_at = now() where id = c.id;
  if c.member_id <> me.id then
    perform ssc._log_paper_event('web:' || me.id, 'comment_deleted', c.paper_id, jsonb_build_object('member_id', c.member_id));
  end if;
  return ssc._answer('deleted');
end $$;

-- The member of a paper has read one comment, or without p_id all of them. Result: 'ok' with how many are left.
create or replace function ssc.web_paper_comments_read(p_token_hash bytea, p_id uuid default null)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare me ssc.members := ssc._require_member(p_token_hash);
begin
  update ssc.paper_comments set read_at = now()
   where id in (select id from ssc._new_comments(me.id)) and id = coalesce(p_id, id);
  return ssc._answer('ok', jsonb_build_object('new_comment_count', (select count(*) from ssc._new_comments(me.id))));
end $$;

grant execute on function ssc.web_paper_comment(bytea, bigint, uuid, text, uuid),
                          ssc.web_paper_comment_delete(bytea, uuid),
                          ssc.web_paper_comments_read(bytea, uuid)
   to ssc_web;
