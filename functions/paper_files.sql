-- The files of the papers and the pictures of the site (SPEC-0007).
--
-- They live beside the files of the records: a row in ssc.files, and deploy/files.py brings the bytes to the disk and
-- takes away what nothing uses. Whoever attaches a file has sent all of it, and it is looked at before it comes into the
-- store, so neither the hash of a file that somebody else may read nor a wrong content gets in.

-- ---------------------------------------------------------------- what may lie where

create or replace function ssc._paper_slot(p_slot text)
returns table (media_type text, most_bytes bigint)
language sql immutable
as $$
  select slot.media_type, slot.mib * 1024 * 1024
    from (values ('pdf', 'application/pdf', 20), ('page', 'image/webp', 5), ('thumbnail', 'image/webp', 1))
         slot (name, media_type, mib)
   where slot.name = p_slot
$$;

-- What a member may keep in all their papers.
create or replace function ssc._paper_storage_limit()
returns bigint
language sql immutable
as $$
  select 200 * 1024 * 1024::bigint
$$;

-- What may wait for deploy/files.py at a time, from everybody: it lies in the database, whoever deleted its paper since.
create or replace function ssc._most_waiting_bytes()
returns bigint
language sql immutable
as $$
  select 1024 * 1024 * 1024::bigint
$$;

-- What the files of a member take, with those on their way. Not counted is what lies in one place, which gets another file.
create or replace function ssc._paper_bytes(p_member_id bigint, p_but_paper bigint default null, p_but_slot text default null)
returns bigint
language sql stable
as $$
  select coalesce(sum(taken.bytes), 0)::bigint
    from ssc.papers p
    join (select a.paper_id, a.slot, f.bytes from ssc.paper_files a join ssc.files f using (sha256)
          union all
          select paper_id, slot, bytes from ssc.paper_uploads) taken on taken.paper_id = p.id
   where p.member_id = p_member_id and (taken.paper_id, taken.slot) is distinct from (p_but_paper, p_but_slot)
$$;

-- ---------------------------------------------------------------- the store

-- The files of a paper as others get them. While a new one is not on the disk yet, it is the one before. A new one that an
-- owner withdrew leaves the disk too, but does not bring back what it replaced.
create or replace function ssc._paper_files_shown(p_paper bigint)
returns table (slot text, name text, media_type text, sha256 text, bytes bigint, ready boolean)
language sql stable
as $$
  select a.slot, a.name, (ssc._paper_slot(a.slot)).media_type, f.sha256, f.bytes, f.stored_at is not null
    from ssc.paper_files a
    join ssc.files given on given.sha256 = a.sha256
    left join ssc.files earlier on earlier.sha256 = a.before_sha256 and earlier.stored_at is not null
    join ssc.files f on f.sha256 = case when given.stored_at is null and given.withdrawn_at is null
                                        then coalesce(earlier.sha256, given.sha256)
                                        else given.sha256 end
   where a.paper_id = p_paper and f.withdrawn_at is null
$$;

-- What the papers and the pictures of the site use of the store. deploy/files.py keeps these files, and nginx may read
-- them. The one before a new file counts until the new one is on the disk.
create or replace function ssc._paper_files_used()
returns setof text
language sql stable
as $$
  select sha256 from ssc.paper_files
  union
  select a.before_sha256 from ssc.paper_files a join ssc.files f using (sha256)
   where a.before_sha256 is not null and f.stored_at is null and f.withdrawn_at is null
  union
  select sha256 from ssc.site_pictures
$$;

-- Whether a file is not what it is called, or tells more than its picture: a WebP says in its header whether it has EXIF
-- or XMP, where the place of a photo stands. Result: 'wrong_type' | 'has_metadata', or null.
create or replace function ssc._content_problem(p_content bytea, p_media_type text)
returns text
language sql immutable
as $$
  select case
    when p_media_type = 'application/pdf' then
      case when substring(p_content from 1 for 5) <> '%PDF-' then 'wrong_type' end
    when octet_length(p_content) < 30 or substring(p_content from 1 for 4) <> 'RIFF'
         or substring(p_content from 9 for 4) <> 'WEBP' then 'wrong_type'
    when substring(p_content from 13 for 4) = 'VP8X' and get_byte(p_content, 20) & 12 <> 0 then 'has_metadata' end
$$;

-- Looks at a whole file and puts it into the store.
-- Result: 'wrong_content' for another hash | 'wrong_type' | 'has_metadata' | 'withdrawn', or null when it is in.
create or replace function ssc._store_file(p_sha256 text, p_content bytea, p_media_type text)
returns text
language plpgsql volatile
as $$
declare
  v_problem text := case when encode(sha256(p_content), 'hex') is distinct from p_sha256 then 'wrong_content'
                         else ssc._content_problem(p_content, p_media_type) end;
  f ssc.files;
begin
  if v_problem is not null then
    return v_problem;
  end if;
  perform ssc._lock_records();              -- so files.py does not take away a file while something begins to use it
  select * into f from ssc.files where sha256 = p_sha256;
  if f.withdrawn_at is not null then
    return 'withdrawn';
  end if;
  if f.stored_at is null then
    insert into ssc.files (sha256, bytes, media_type) values (p_sha256, octet_length(p_content), p_media_type)
    on conflict (sha256) do update set bytes = excluded.bytes;
    delete from ssc.file_parts where sha256 = p_sha256;
    insert into ssc.file_parts (sha256, part, content) values (p_sha256, 1, p_content);
  end if;
  return null;
end $$;

-- Whether the store has a file or is about to: not withdrawn, and not lost in a restoration.
create or replace function ssc._has_file(p_sha256 text)
returns boolean
language sql stable
as $$
  select exists (select from ssc.files f where f.sha256 = p_sha256 and f.withdrawn_at is null and not ssc._is_wanted(f))
$$;

-- Result: 'saved' | 'unchanged' | 'too_large' | what _store_file refuses.
create or replace function ssc._put_paper_file(p_paper bigint, p_slot text, p_name text, p_sha256 text, p_content bytea)
returns text
language plpgsql volatile
as $$
declare
  v_slot record := ssc._paper_slot(p_slot);
  v_problem text;
begin
  if ssc._has_paper_file(p_paper, p_slot, p_sha256) then
    return 'unchanged';
  end if;
  if octet_length(p_content) > v_slot.most_bytes then
    return 'too_large';
  end if;
  v_problem := ssc._store_file(p_sha256, p_content, v_slot.media_type);
  if v_problem is not null then
    return v_problem;
  end if;
  insert into ssc.paper_files (paper_id, slot, name, sha256, before_sha256)
  values (p_paper, p_slot, p_name, p_sha256,
          (select shown.sha256 from ssc._paper_files_shown(p_paper) shown where shown.slot = p_slot and shown.ready))
  on conflict (paper_id, slot) do update
     set name = excluded.name, sha256 = excluded.sha256, before_sha256 = excluded.before_sha256;
  update ssc.papers set updated_at = now() where id = p_paper;
  return 'saved';
end $$;

create or replace function ssc._has_paper_file(p_paper bigint, p_slot text, p_sha256 text)
returns boolean
language sql stable
as $$
  select ssc._has_file(p_sha256) and exists (
    select from ssc.paper_files where paper_id = p_paper and slot = p_slot and sha256 = p_sha256)
$$;

-- ---------------------------------------------------------------- a member sends a file

-- The site sends a part in one request, as base64. deploy/nginx-ssc-db.conf lets that much through.
create or replace function ssc._part_bytes()
returns int
language sql immutable
as $$
  select 2 * 1024 * 1024
$$;

create or replace function ssc._received_parts(p_paper bigint, p_slot text)
returns int[]
language sql stable
as $$
  select array(select part from ssc.paper_upload_parts where paper_id = p_paper and slot = p_slot order by part)
$$;

-- Begins to send a file into its place, or goes on with it. Parts that nobody finished within a day go.
-- Result: 'ok' with how to cut it and the parts that are there | 'unchanged' if it lies there already | 'too_large' |
-- 'storage_full' | 'withdrawn' | 'bad_request' | 'not_found'.
create or replace function ssc.web_paper_upload(p_token_hash bytea, p_paper bigint, p_slot text, p_name text,
                                                p_sha256 text, p_bytes bigint)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  me ssc.members := ssc._paper_lock_me(p_token_hash);
  p ssc.papers := ssc._my_paper(p_token_hash, p_paper);
  v_most_bytes bigint := (select most_bytes from ssc._paper_slot(p_slot));
  v_name text := btrim(p_name);
begin
  if p.id is null then
    return ssc._answer('not_found');
  end if;
  if (v_most_bytes > 0 and p_bytes > 0 and p_sha256 ~ '^[0-9a-f]{64}$'
      and length(v_name) between 1 and 200 and v_name !~ '[[:cntrl:]]') is not true then
    return ssc._answer('bad_request');
  end if;
  if p_bytes > v_most_bytes then
    return ssc._answer('too_large', jsonb_build_object('limit', v_most_bytes));
  end if;
  if exists (select from ssc.files where sha256 = p_sha256 and withdrawn_at is not null) then
    return ssc._answer('withdrawn');
  end if;
  delete from ssc.paper_uploads where paper_id = p.id and slot = p_slot and (sha256, bytes) <> (p_sha256, p_bytes);
  if ssc._has_paper_file(p.id, p_slot, p_sha256) then
    return ssc._answer('unchanged');
  end if;
  delete from ssc.paper_uploads where (paper_id, slot) in (
    select paper_id, slot from ssc.paper_uploads where started_at < now() - interval '1 day' for update skip locked);
  if ssc._paper_bytes(me.id, p.id, p_slot) + p_bytes > ssc._paper_storage_limit() then
    return ssc._answer('storage_full', jsonb_build_object('limit', ssc._paper_storage_limit()));
  end if;
  if (select coalesce(sum(octet_length(content)), 0) from ssc.file_parts) + p_bytes > ssc._most_waiting_bytes() then
    return ssc._answer('storage_full', jsonb_build_object('limit', ssc._most_waiting_bytes()));
  end if;
  insert into ssc.paper_uploads (paper_id, slot, name, sha256, bytes) values (p.id, p_slot, v_name, p_sha256, p_bytes)
  on conflict (paper_id, slot) do update set name = excluded.name, started_at = now();
  return ssc._answer('ok', jsonb_build_object(
    'part_bytes', ssc._part_bytes(), 'parts', (p_bytes - 1) / ssc._part_bytes() + 1,
    'received', ssc._received_parts(p.id, p_slot)));
end $$;

-- One part, in base64. The last one to come brings the file into its place.
-- Result: 'ok' with the parts that are there | 'saved' | 'wrong_content' | 'wrong_type' | 'has_metadata' | 'withdrawn' |
-- 'not_wanted' | 'bad_request' | 'not_found'.
create or replace function ssc.web_paper_upload_part(p_token_hash bytea, p_paper bigint, p_slot text, p_sha256 text,
                                                     p_part int, p_content text)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  p ssc.papers := ssc._my_paper(p_token_hash, p_paper);
  u ssc.paper_uploads;
  v_content bytea;
  v_received int[];
  v_result text;
begin
  if p.id is null then
    return ssc._answer('not_found');
  end if;
  select * into u from ssc.paper_uploads where paper_id = p.id and slot = p_slot and sha256 = p_sha256;
  if not found then
    return ssc._answer(case when ssc._has_paper_file(p.id, p_slot, p_sha256) then 'saved' else 'not_wanted' end);
  end if;
  begin
    v_content := decode(p_content, 'base64');
  exception when data_exception then
    return ssc._answer('bad_request');
  end;
  -- All parts are full but the last one, so they are never more than the file.
  if (p_part >= 1 and octet_length(v_content) = least(u.bytes - (p_part - 1)::bigint * ssc._part_bytes(), ssc._part_bytes()))
     is not true then
    return ssc._answer('bad_request');
  end if;
  insert into ssc.paper_upload_parts (paper_id, slot, part, content) values (p.id, p_slot, p_part, v_content)
  on conflict (paper_id, slot, part) do update set content = excluded.content;
  v_received := ssc._received_parts(p.id, p_slot);
  if cardinality(v_received) < (u.bytes - 1) / ssc._part_bytes() + 1 then
    return ssc._answer('ok', jsonb_build_object('received', v_received));
  end if;
  select string_agg(content, '' order by part) into v_content
    from ssc.paper_upload_parts where paper_id = p.id and slot = p_slot;
  v_result := ssc._put_paper_file(p.id, p_slot, u.name, u.sha256, v_content);
  delete from ssc.paper_uploads where paper_id = p.id and slot = p_slot;
  return ssc._answer(v_result);
end $$;

-- ---------------------------------------------------------------- the site gives a file

-- Whether the caller may have a file of a paper or a picture of the site, which is on the disk. public says that everybody
-- may. Result: 'ok' | 'not_found', which also stands for the files of the records.
create or replace function ssc.web_file(p_sha256 text, p_token_hash bytea default null)
returns jsonb
language plpgsql stable security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  me ssc.members := ssc._session_member(p_token_hash);
  v_file jsonb;
begin
  select jsonb_build_object('name', given.name, 'media_type', given.media_type, 'bytes', f.bytes,
                            'public', given.is_public) into v_file
    from (select name || '.webp', 'image/webp', true from ssc.site_pictures where sha256 = p_sha256
          union all
          select shown.name, shown.media_type, p.state = 'public'
            from ssc.papers p cross join lateral ssc._paper_files_shown(p.id) shown
           where p.id in (select paper_id from ssc.paper_files where p_sha256 in (sha256, before_sha256))
             and shown.sha256 = p_sha256 and ssc._sees_paper(me, p)) given (name, media_type, is_public)
    join ssc.files f on f.sha256 = p_sha256 and f.stored_at is not null and f.withdrawn_at is null
   order by given.is_public desc, given.name limit 1;
  return case when v_file is null then ssc._answer('not_found') else ssc._answer('ok', v_file) end;
end $$;

-- ---------------------------------------------------------------- the pictures of the site

create or replace function ssc.web_site_pictures()
returns jsonb
language sql stable security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
  select ssc._answer('ok', jsonb_build_object('pictures', to_jsonb(array(
    select jsonb_build_object('name', s.name, 'alt_ko', s.alt_ko, 'alt_en', s.alt_en, 'width', s.width,
                              'height', s.height, 'sha256', s.sha256, 'bytes', f.bytes, 'media_type', 'image/webp',
                              'ready', f.stored_at is not null)
      from ssc.site_pictures s join ssc.files f using (sha256) where f.withdrawn_at is null order by s.name))))
$$;

-- For deploy/papers.sh. Result: 'created' | 'updated' | 'unchanged' | what _store_file refuses.
create or replace function ssc._set_site_picture(p_given ssc.site_pictures, p_content bytea)
returns text
language plpgsql volatile
as $$
declare
  v_old ssc.site_pictures;
  v_problem text;
begin
  select * into v_old from ssc.site_pictures where name = p_given.name for update;
  if (v_old.alt_ko, v_old.alt_en, v_old.width, v_old.height, v_old.sha256)
     is not distinct from (p_given.alt_ko, p_given.alt_en, p_given.width, p_given.height, p_given.sha256)
     and ssc._has_file(p_given.sha256) then
    return 'unchanged';
  end if;
  v_problem := ssc._store_file(p_given.sha256, p_content, 'image/webp');
  if v_problem is not null then
    return v_problem;
  end if;
  insert into ssc.site_pictures (name, alt_ko, alt_en, width, height, sha256, updated_by)
  values (p_given.name, p_given.alt_ko, p_given.alt_en, p_given.width, p_given.height, p_given.sha256, p_given.updated_by)
  on conflict (name) do update
     set alt_ko = excluded.alt_ko, alt_en = excluded.alt_en, width = excluded.width, height = excluded.height,
         sha256 = excluded.sha256, updated_at = now(), updated_by = excluded.updated_by;
  perform ssc._log_paper_event(p_given.updated_by, 'picture_set', null,
                               jsonb_build_object('name', p_given.name, 'sha256', p_given.sha256));
  return case when v_old.name is null then 'created' else 'updated' end;
end $$;

grant execute on function ssc.web_paper_upload(bytea, bigint, text, text, text, bigint),
                          ssc.web_paper_upload_part(bytea, bigint, text, text, int, text),
                          ssc.web_file(text, bytea),
                          ssc.web_site_pictures()
   to ssc_web;
