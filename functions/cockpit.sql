-- Cockpit machine status, fault aggregation, and bot notification feed (SPEC-0006).
--
-- Lock order: ssc.cockpit_machines (by id) -> advisory lock on incident revisions.
-- Whoever changes a row of ssc.cockpit_applies locks its machine first, so only one of them is at work at a time.
-- Every contract function is SECURITY DEFINER with fixed search_path and UTC time zone.

-- ---------------------------------------------------------------- helpers (not executable by anyone)

create or replace function ssc._require_superadmin(p_me ssc.members)
returns ssc.members
language plpgsql stable
as $$
begin
  if (p_me.role = 'superadmin') is not true then
    raise exception 'superadmin only' using errcode = '42501';
  end if;
  return p_me;
end $$;

create or replace function ssc._cockpit_clean_line(p_text text, p_max int)
returns text
language sql immutable
as $$
  select rtrim(left(
    nullif(
      btrim(
        regexp_replace(
          regexp_replace(coalesce(p_text, ''), E'[\u0001-\u001f\u007f-\u009f\u2028\u2029]+', ' ', 'g'),
          '[[:space:]]+', ' ', 'g'
        )
      ),
      ''
    ),
    p_max
  ))
$$;

create or replace function ssc._cockpit_optional_time(p_value jsonb)
returns timestamptz
language plpgsql stable
as $$
declare
  v_text text;
  v_ts timestamptz;
begin
  if p_value is null or jsonb_typeof(p_value) = 'null' then
    return null;
  end if;
  if jsonb_typeof(p_value) <> 'string' then
    raise exception 'timestamp field must be a string' using errcode = '22023';
  end if;
  v_text := p_value #>> '{}';
  if v_text !~ '(Z|[+-][0-9]{2}:?[0-9]{2})$' then
    raise exception 'timestamp field must include a time zone' using errcode = '22023';
  end if;
  begin
    v_ts := v_text::timestamptz;
  exception when invalid_datetime_format or datetime_field_overflow or sqlstate '22009' then
    raise exception 'invalid timestamp' using errcode = '22023';
  end;
  if not ssc._is_time(v_ts) then
    raise exception 'timestamp out of range' using errcode = '22023';
  end if;
  return v_ts;
end $$;

create or replace function ssc._cockpit_lock_revisions()
returns void
language sql volatile
as $$
  select pg_advisory_xact_lock(hashtext('ssc.incidents.revision'))
$$;

create or replace function ssc._cockpit_prune_incidents()
returns void
language sql volatile
as $$
  delete from ssc.incidents where resolved_at < now() - interval '1 year'
$$;

-- Opens machine_silent incidents for machines silent over 3 minutes (never before first report).
create or replace function ssc._cockpit_settle_silence()
returns void
language plpgsql volatile
as $$
declare
  v_threshold interval := interval '3 minutes';
  m ssc.cockpit_machines;
  v_existing bigint;
begin
  for m in select * from ssc.cockpit_machines order by id for update loop
    if m.seen_at is not null and m.seen_at < now() - v_threshold then
      select id into v_existing
        from ssc.incidents
       where source = 'machine' and machine_id = m.id and kind = 'machine_silent'
         and subject = m.id and resolved_at is null;
      if v_existing is null then
        perform ssc._cockpit_lock_revisions();
        insert into ssc.incidents (revision, source, machine_id, kind, subject, label, opened_at, last_seen_at)
        values (nextval('ssc.incident_revision_seq'), 'machine', m.id, 'machine_silent', m.id,
                left(btrim(m.name), 80), m.seen_at + v_threshold, now());
      else
        update ssc.incidents set last_seen_at = now() where id = v_existing;
      end if;
    end if;
  end loop;
  perform ssc._cockpit_prune_incidents();
end $$;

-- What a new reason of an open fault means for the post of the bot, which has one post for each fault and edits it when
-- the revision rises. An edit makes no sound, so what somebody has to hear is a fault of its own.
--   'other'   a full disk that got worse: the next ten percent, one more place, or another place than the only one
--   'same'    nothing to tell. The percent of a disk moves all the time, and p_told keeps the worst that was told
--   'changed' any other new reason: the post says it
-- A disk says disk-full:<percent>%[:<the fullest place>][(<places, if more than one>)], from ssc-control.
create or replace function ssc._cockpit_compare_reasons(p_told text, p_new text)
returns text
language plpgsql immutable
as $$
declare
  v_form text := '^disk-full:([0-9]{1,3})%(?::([^ ()]+))?(?:[(]([0-9]{1,3})[)])?$';
  v_told text[] := regexp_match(p_told, v_form);
  v_new text[] := regexp_match(p_new, v_form);
begin
  if v_told is null or v_new is null then
    return case when p_told is not distinct from p_new then 'same' else 'changed' end;
  end if;
  return case
    when (v_new[1]::int / 10, coalesce(v_new[3]::int, 1)) > (v_told[1]::int / 10, coalesce(v_told[3]::int, 1))
      or v_told[3] is null and v_new[2] is distinct from v_told[2]
    then 'other' else 'same' end;
end $$;

create or replace function ssc._cockpit_parse_commits(p_commits jsonb)
returns jsonb
language plpgsql immutable
as $$
declare
  k text;
  v jsonb;
  v_count int := 0;
begin
  if p_commits is null or jsonb_typeof(p_commits) = 'null' then
    return '{}'::jsonb;
  end if;
  if jsonb_typeof(p_commits) <> 'object' then
    raise exception 'commits must be an object' using errcode = '22023';
  end if;
  for k, v in select * from jsonb_each(p_commits) loop
    v_count := v_count + 1;
    if v_count > 50 or k !~ '^[a-z0-9_-]{1,32}$' or jsonb_typeof(v) <> 'string' or (v #>> '{}') !~ '^[0-9a-f]{7,40}$' then
      raise exception 'invalid commits entry' using errcode = '22023';
    end if;
  end loop;
  return p_commits;
end $$;

create or replace function ssc._cockpit_parse_actions(p_actions jsonb)
returns jsonb
language plpgsql immutable
as $$
declare
  item jsonb;
  v_action text;
  v_seen text[] := '{}';
  v_out jsonb := '[]'::jsonb;
begin
  if p_actions is null or jsonb_typeof(p_actions) = 'null' then
    return '[]'::jsonb;
  end if;
  if jsonb_typeof(p_actions) <> 'array' or jsonb_array_length(p_actions) > 4 then
    raise exception 'actions must be an array of at most 4 items' using errcode = '22023';
  end if;
  for item in select value from jsonb_array_elements(p_actions) loop
    if jsonb_typeof(item) <> 'string' then
      raise exception 'action must be a string' using errcode = '22023';
    end if;
    v_action := item #>> '{}';
    if v_action not in ('restart', 'start', 'stop', 'run') or v_action = any(v_seen) then
      raise exception 'invalid or duplicate action' using errcode = '22023';
    end if;
    v_seen := array_append(v_seen, v_action);
    v_out := v_out || jsonb_build_array(v_action);
  end loop;
  return v_out;
end $$;

-- Whole numbers that a program reports beside its status, for example its waiting jobs. They open no fault.
create or replace function ssc._cockpit_parse_numbers(p_numbers jsonb)
returns jsonb
language plpgsql immutable
as $$
declare
  k text;
  v jsonb;
  v_number numeric;
  v_out jsonb := '{}'::jsonb;
begin
  if p_numbers is null or jsonb_typeof(p_numbers) = 'null' then
    return null;
  end if;
  if jsonb_typeof(p_numbers) <> 'object' or (select count(*) from jsonb_object_keys(p_numbers)) not between 1 and 4 then
    raise exception 'numbers must be an object of 1 to 4 entries' using errcode = '22023';
  end if;
  for k, v in select * from jsonb_each(p_numbers) loop
    if k !~ '^[a-z][a-z0-9_]{0,31}$' or jsonb_typeof(v) <> 'number' then
      raise exception 'invalid numbers entry' using errcode = '22023';
    end if;
    v_number := (v #>> '{}')::numeric;
    if v_number <> trunc(v_number) or v_number not between 0 and 1000000000000 then
      raise exception 'invalid numbers entry' using errcode = '22023';
    end if;
    v_out := v_out || jsonb_build_object(k, v_number::bigint);
  end loop;
  return v_out;
end $$;

-- The plan that a person signs, made by the machine. It is stored and compared as the exact text: this gives its
-- fields to look at, and nobody writes the JSON again.
create or replace function ssc._cockpit_parse_plan(p_plan text)
returns jsonb
language plpgsql stable
as $$
declare
  v_plan jsonb;
begin
  if p_plan is null or length(p_plan) > 2048 or p_plan ~ '[^ -~]' then
    raise exception 'a plan must be at most 2 KB of printable ASCII' using errcode = '22023';
  end if;
  begin
    v_plan := p_plan::jsonb;
  exception when data_exception then
    raise exception 'a plan must be JSON' using errcode = '22023';
  end;
  if (v_plan -> 'v' = '1'::jsonb
      and v_plan ->> 'id' ~ '^[0-9a-f]{32}$'
      and v_plan ->> 'machine' ~ '^[a-z][a-z0-9_-]{0,63}$'
      and v_plan ->> 'infra' ~ '^[0-9a-f]{40}$'
      and v_plan ->> 'db' ~ '^[0-9a-f]{40}$'
      and jsonb_typeof(v_plan -> 'made_at') = 'string'
      and jsonb_typeof(v_plan -> 'from') = 'object'
      and jsonb_typeof(v_plan -> 'to') = 'object') is not true then
    raise exception 'invalid plan' using errcode = '22023';
  end if;
  perform ssc._cockpit_optional_time(v_plan -> 'made_at');
  perform ssc._cockpit_parse_commits(v_plan -> 'from');
  perform ssc._cockpit_parse_commits(v_plan -> 'to');
  return v_plan;
end $$;

-- What the machine says about its last apply, or null.
create or replace function ssc._cockpit_parse_run(p_run jsonb)
returns jsonb
language plpgsql stable
as $$
begin
  if p_run is null or jsonb_typeof(p_run) = 'null' then
    return null;
  end if;
  if (p_run ->> 'id' ~ '^[0-9a-f]{32}$'
      and p_run ->> 'state' in ('running', 'done', 'failed', 'refused')
      and p_run ->> 'step' ~ '^[a-z][a-z0-9-]{0,31}$'
      and (p_run ->> 'message' is null or p_run ->> 'message' ~ '^[a-z][a-z0-9-]{0,31}$')
      and jsonb_typeof(p_run -> 'at') = 'string') is not true then
    raise exception 'invalid run' using errcode = '22023';
  end if;
  return jsonb_build_object(
    'id', p_run ->> 'id',
    'state', p_run ->> 'state',
    'step', p_run ->> 'step',
    'message', p_run ->> 'message',
    'at', ssc._cockpit_optional_time(p_run -> 'at'));
end $$;

-- What the machine should have by the recorded commits, and what changes on the way there. The subjects come
-- from commits, so they are text of others: cleaned and cut. Whether something differs is not decided here.
create or replace function ssc._cockpit_parse_config(p_config jsonb)
returns jsonb
language plpgsql stable
as $$
declare
  item jsonb;
  v_word jsonb;
  v_module text;
  v_count numeric;
  v_line text;
  v_subjects jsonb;
  v_notes jsonb;
  v_seen text[] := '{}';
  v_none constant jsonb := '[]'::jsonb;
  v_given jsonb;
  v_raw jsonb;
  v_changes jsonb := '[]'::jsonb;
  v_plan jsonb := nullif(p_config -> 'plan', 'null'::jsonb);
  v_run jsonb;
begin
  if p_config is null or jsonb_typeof(p_config) = 'null' then
    return null;
  end if;
  if jsonb_typeof(p_config) <> 'object' or octet_length(p_config::text) > 16384 then
    raise exception 'config must be an object of at most 16 KB' using errcode = '22023';
  end if;
  v_given := coalesce(nullif(p_config -> 'changes', 'null'::jsonb), v_none);
  if jsonb_typeof(v_given) <> 'array' or jsonb_array_length(v_given) > 10 then
    raise exception 'changes must be an array of at most 10 items' using errcode = '22023';
  end if;
  for item in select value from jsonb_array_elements(v_given) loop
    v_subjects := coalesce(nullif(item -> 'subjects', 'null'::jsonb), v_none);
    v_notes := coalesce(nullif(item -> 'notes', 'null'::jsonb), v_none);
    if jsonb_typeof(item) <> 'object' or jsonb_typeof(item -> 'module') is distinct from 'string'
       or jsonb_typeof(coalesce(item -> 'count', 'null'::jsonb)) not in ('null', 'number')
       or jsonb_typeof(v_subjects) <> 'array' or jsonb_typeof(v_notes) <> 'array' then
      raise exception 'invalid change' using errcode = '22023';
    end if;
    v_module := item ->> 'module';
    v_count := (item ->> 'count')::numeric;
    if v_module !~ '^[a-z0-9_-]{1,32}$' or v_module = any(v_seen)
       or v_count <> trunc(v_count) or v_count not between 0 and 100000
       or jsonb_array_length(v_subjects) > 5 or jsonb_array_length(v_notes) > 8 then
      raise exception 'invalid change' using errcode = '22023';
    end if;
    v_seen := array_append(v_seen, v_module);
    v_raw := v_subjects;
    v_subjects := v_none;
    for v_word in select value from jsonb_array_elements(v_raw) loop
      if jsonb_typeof(v_word) <> 'string' then
        raise exception 'a subject must be a string' using errcode = '22023';
      end if;
      v_line := ssc._cockpit_clean_line(v_word #>> '{}', 120);
      if v_line is not null then
        v_subjects := v_subjects || jsonb_build_array(v_line);
      end if;
    end loop;
    for v_word in select value from jsonb_array_elements(v_notes) loop
      if jsonb_typeof(v_word) <> 'string' or (v_word #>> '{}') !~ '^[a-z][a-z0-9-]{0,31}$' then
        raise exception 'invalid note' using errcode = '22023';
      end if;
    end loop;
    v_changes := v_changes || jsonb_build_array(jsonb_build_object(
      'module', v_module, 'count', v_count::int, 'subjects', v_subjects, 'notes', v_notes));
  end loop;
  if v_plan is not null then
    if jsonb_typeof(v_plan) <> 'string' then
      raise exception 'a plan must be a string' using errcode = '22023';
    end if;
    perform ssc._cockpit_parse_plan(v_plan #>> '{}');
  end if;
  v_run := ssc._cockpit_parse_run(p_config -> 'run');
  return jsonb_build_object(
    'looked_at', ssc._cockpit_optional_time(p_config -> 'looked_at'),
    'recorded', ssc._cockpit_parse_commits(p_config -> 'recorded'),
    'changes', v_changes
  ) || case when v_plan is null then '{}'::jsonb else jsonb_build_object('plan', v_plan) end
    || case when v_run is null then '{}'::jsonb else jsonb_build_object('run', v_run) end;
end $$;

create or replace function ssc._cockpit_parse_programs(p_programs jsonb)
returns jsonb
language plpgsql stable
as $$
declare
  item jsonb;
  v_name text;
  v_label text;
  v_kind text;
  v_status text;
  v_since timestamptz;
  v_last_ok timestamptz;
  v_next timestamptz;
  v_reason text;
  v_actions jsonb;
  v_numbers jsonb;
  v_seen text[] := '{}';
  v_out jsonb := '[]'::jsonb;
begin
  if p_programs is null or jsonb_typeof(p_programs) <> 'array' or jsonb_array_length(p_programs) > 100 then
    raise exception 'programs must be an array of at most 100 items' using errcode = '22023';
  end if;
  for item in select value from jsonb_array_elements(p_programs) loop
    if jsonb_typeof(item) <> 'object' then
      raise exception 'program item must be an object' using errcode = '22023';
    end if;
    if jsonb_typeof(item -> 'name') is distinct from 'string' or jsonb_typeof(item -> 'label') is distinct from 'string'
       or jsonb_typeof(item -> 'kind') is distinct from 'string' or jsonb_typeof(item -> 'status') is distinct from 'string' then
      raise exception 'program item lacks required string fields' using errcode = '22023';
    end if;
    v_name := item ->> 'name';
    v_label := ssc._cockpit_clean_line(item ->> 'label', 80);
    v_kind := item ->> 'kind';
    v_status := item ->> 'status';
    if v_name !~ '^[a-z0-9][a-z0-9._@-]{0,63}$' or v_name = any(v_seen)
       or v_label is null or v_kind not in ('service', 'timer')
       or v_status not in ('ok', 'stopped', 'failed', 'unknown') then
      raise exception 'invalid program item' using errcode = '22023';
    end if;
    v_seen := array_append(v_seen, v_name);
    v_since := ssc._cockpit_optional_time(item -> 'since');
    v_last_ok := ssc._cockpit_optional_time(item -> 'last_ok_at');
    v_next := ssc._cockpit_optional_time(item -> 'next_at');
    if (item ? 'reason') and jsonb_typeof(item -> 'reason') not in ('null', 'string') then
      raise exception 'reason must be a string or null' using errcode = '22023';
    end if;
    v_reason := ssc._cockpit_clean_line(item ->> 'reason', 160);
    v_actions := ssc._cockpit_parse_actions(item -> 'actions');
    v_numbers := ssc._cockpit_parse_numbers(item -> 'numbers');
    v_out := v_out || jsonb_build_array(jsonb_build_object(
      'name', v_name,
      'label', v_label,
      'kind', v_kind,
      'status', v_status,
      'since', v_since,
      'last_ok_at', v_last_ok,
      'next_at', v_next,
      'reason', v_reason,
      'actions', v_actions
    ) || case when v_numbers is null then '{}'::jsonb else jsonb_build_object('numbers', v_numbers) end);
  end loop;
  return v_out;
end $$;

create or replace function ssc._cockpit_request_json(
  r ssc.cockpit_requests,
  p_requester_name text
)
returns jsonb
language sql stable
as $$
  select jsonb_build_object(
    'id', r.id,
    'action', r.action,
    'state', case
      when r.state = 'pending' and r.requested_at < now() - interval '5 minutes' then 'expired'
      when r.state = 'taken' and r.taken_at < now() - interval '2 minutes' then 'unanswered'
      else r.state
    end,
    'reason', r.reason,
    'message', r.message,
    'requested_at', r.requested_at,
    'finished_at', r.finished_at,
    'requested_by', p_requester_name
  )
$$;

create or replace function ssc._incident_json(i ssc.incidents, p_machine_name text)
returns jsonb
language sql immutable
as $$
  select jsonb_build_object(
    'id', i.id,
    'revision', i.revision,
    'source', i.source,
    'machine_id', i.machine_id,
    'machine_name', p_machine_name,
    'kind', i.kind,
    'subject', i.subject,
    'label', i.label,
    'reason', i.reason,
    'opened_at', i.opened_at,
    'last_seen_at', i.last_seen_at,
    'occurrences', i.occurrences,
    'resolved_at', i.resolved_at
  )
$$;

-- Closes what nobody will end: an approval that the machine did not take in time, and an apply that said no end.
create or replace function ssc._cockpit_settle_applies(p_machine text)
returns void
language sql volatile
as $$
  update ssc.cockpit_applies
     set state = 'expired', finished_at = requested_at + interval '5 minutes'
   where machine_id = p_machine and state = 'pending' and requested_at < now() - interval '5 minutes';
  update ssc.cockpit_applies
     set state = 'unanswered', finished_at = taken_at + interval '30 minutes'
   where machine_id = p_machine and state = 'taken' and taken_at < now() - interval '30 minutes';
$$;

-- An apply as the cockpit shows it. The assertion stays in the table: only the machine gets it.
create or replace function ssc._cockpit_apply_json(a ssc.cockpit_applies)
returns jsonb
language sql stable
as $$
  select jsonb_build_object(
    'id', a.id,
    'plan_id', a.plan_id,
    'plan', a.plan,
    'state', a.state,
    'step', a.step,
    'message', a.message,
    'requested_at', a.requested_at,
    'taken_at', a.taken_at,
    'finished_at', a.finished_at,
    'requested_by', (select coalesce(nullif(btrim(u.display_name), ''), u.email)
                       from ssc.members u where u.id = a.requested_by)
  )
$$;

-- The machine reports its last apply again with every report, so the same run changes nothing the second time.
create or replace function ssc._cockpit_note_run(p_machine text, p_run jsonb)
returns void
language plpgsql volatile
as $$
declare
  v_state text := p_run ->> 'state';
begin
  -- An end corrects 'unanswered', because the way to the database may have been cut. An end stays as it is.
  update ssc.cockpit_applies
     set state = case v_state when 'running' then state else v_state end,
         finished_at = case v_state when 'running' then null else now() end,
         step = p_run ->> 'step',
         message = p_run ->> 'message'
   where machine_id = p_machine and plan_id = p_run ->> 'id'
     and (state = 'taken' or (state = 'unanswered' and v_state <> 'running'));

  -- The fault follows the run and not the row: an apply by hand on the machine has no row, and it can repair, too.
  if v_state = 'failed' then
    perform ssc._cockpit_lock_revisions();
    insert into ssc.incidents as i (revision, source, machine_id, kind, subject, label, reason, last_event_at)
    values (nextval('ssc.incident_revision_seq'), 'machine', p_machine, 'apply', 'apply', '구성 맞추기',
            concat_ws(': ', p_run ->> 'step', p_run ->> 'message'), (p_run ->> 'at')::timestamptz)
    on conflict (source, coalesce(machine_id, ''), kind, subject) where resolved_at is null
    do update set occurrences = i.occurrences + 1, last_seen_at = now(), last_event_at = excluded.last_event_at,
                  reason = excluded.reason, revision = excluded.revision
     where i.last_event_at <> excluded.last_event_at;
  elsif v_state = 'done' then
    perform ssc._cockpit_lock_revisions();
    update ssc.incidents
       set resolved_at = now(), last_seen_at = now(), revision = nextval('ssc.incident_revision_seq')
     where source = 'machine' and machine_id = p_machine and kind = 'apply' and resolved_at is null;
  end if;
end $$;

-- ---------------------------------------------------------------- machine agent

create or replace function ssc.control_sync(p_payload jsonb)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  m ssc.cockpit_machines;
  v_commits jsonb;
  v_programs jsonb;
  v_config jsonb;
  v_names text[] := '{}';
  p jsonb;
  v_name text;
  v_label text;
  v_status text;
  v_since timestamptz;
  v_reason text;
  v_inc ssc.incidents;
  v_news text;
  v_again boolean;
begin
  -- Before this report counts: a silence that ends with it, or one of another machine, is history
  -- also when nobody looked. It comes first, because it locks the machines in the order of their ids.
  perform ssc._cockpit_settle_silence();
  select * into m from ssc.cockpit_machines where login = session_user for update;
  if not found then
    raise exception 'unknown control login' using errcode = '42501';
  end if;
  if p_payload is null or jsonb_typeof(p_payload) <> 'object' then
    raise exception 'p_payload must be an object' using errcode = '22023';
  end if;
  v_commits := ssc._cockpit_parse_commits(p_payload -> 'commits');
  v_programs := ssc._cockpit_parse_programs(p_payload -> 'programs');
  v_config := ssc._cockpit_parse_config(p_payload -> 'config');

  update ssc.cockpit_machines
     set seen_at = now(), commits = v_commits, programs = v_programs, config = v_config
   where id = m.id;

  -- Resolve open silence incident if this machine was marked silent.
  select * into v_inc from ssc.incidents
   where source = 'machine' and machine_id = m.id and kind = 'machine_silent'
     and subject = m.id and resolved_at is null;
  if found then
    perform ssc._cockpit_lock_revisions();
    update ssc.incidents
       set resolved_at = now(), last_seen_at = now(), revision = nextval('ssc.incident_revision_seq')
     where id = v_inc.id;
  end if;

  for p in select value from jsonb_array_elements(v_programs) loop
    v_name := p ->> 'name';
    v_label := p ->> 'label';
    v_status := p ->> 'status';
    v_since := (p ->> 'since')::timestamptz;
    v_reason := p ->> 'reason';
    v_names := array_append(v_names, v_name);
    -- Keep the program in the snapshot without changing its last confirmed incident.
    continue when v_status = 'unknown';

    select * into v_inc from ssc.incidents
     where source = 'machine' and machine_id = m.id and kind = 'program'
       and subject = v_name and resolved_at is null;

    if v_status = 'failed' then
      v_news := case when found then ssc._cockpit_compare_reasons(v_inc.reason, v_reason) else 'other' end;
      -- It failed once more if it did so at another time, or if the report before this one, which m still has, was good.
      v_again := v_since is not null and v_since is distinct from v_inc.last_event_at
                 or jsonb_path_exists(m.programs, '$[*] ? (@.name == $name && @.status == "ok")',
                                      jsonb_build_object('name', v_name));
      if v_news = 'other' then
        perform ssc._cockpit_lock_revisions();
        update ssc.incidents
           set resolved_at = now(), last_seen_at = now(), revision = nextval('ssc.incident_revision_seq'),
               reason = left('새 고장으로 이어짐: ' || substr(reason, length('disk-full:') + 1), 160)
         where id = v_inc.id;
        insert into ssc.incidents (revision, source, machine_id, kind, subject, label, reason,
                                   opened_at, last_seen_at, last_event_at)
        values (nextval('ssc.incident_revision_seq'), 'machine', m.id, 'program', v_name, v_label, v_reason,
                now(), now(), v_since);
      elsif v_again or v_news = 'changed' then
        perform ssc._cockpit_lock_revisions();
        update ssc.incidents
           set occurrences = occurrences + v_again::int, last_seen_at = now(),
               last_event_at = coalesce(v_since, last_event_at), label = v_label,
               reason = case v_news when 'changed' then v_reason else reason end,
               revision = nextval('ssc.incident_revision_seq')
         where id = v_inc.id;
      else
        update ssc.incidents set last_seen_at = now(), label = v_label where id = v_inc.id;
      end if;
    -- A program often runs for some minutes though the cause is still there. So a fault is over ten minutes after its last
    -- failure, and until then the next failure is the same fault and makes no new post. A program that somebody stopped
    -- has no fault at once.
    elsif found and (v_status = 'stopped' or v_inc.last_seen_at < now() - interval '10 minutes') then
      perform ssc._cockpit_lock_revisions();
      update ssc.incidents
         set resolved_at = case v_status when 'stopped' then now() else last_seen_at end,
             revision = nextval('ssc.incident_revision_seq')
       where id = v_inc.id;
    end if;
  end loop;

  -- Close open program incidents for programs removed from this machine's reported list.
  for v_inc in
    select * from ssc.incidents
     where source = 'machine' and machine_id = m.id and kind = 'program'
       and resolved_at is null and not (subject = any(v_names))
     order by id
  loop
    perform ssc._cockpit_lock_revisions();
    update ssc.incidents
       set resolved_at = now(), last_seen_at = now(), revision = nextval('ssc.incident_revision_seq')
     where id = v_inc.id;
  end loop;

  if v_config ? 'run' then
    perform ssc._cockpit_note_run(m.id, v_config -> 'run');
  end if;

  perform ssc._cockpit_prune_incidents();
  return ssc._answer('ok', jsonb_build_object('now', now()));
end $$;

create or replace function ssc.control_take()
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  m ssc.cockpit_machines;
  v_req ssc.cockpit_requests;
begin
  select * into m from ssc.cockpit_machines where login = session_user;
  if not found then
    raise exception 'unknown control login' using errcode = '42501';
  end if;

  update ssc.cockpit_requests
     set state = 'expired', finished_at = requested_at + interval '5 minutes'
   where machine_id = m.id and state = 'pending' and requested_at < now() - interval '5 minutes';

  select * into v_req
    from ssc.cockpit_requests
   where machine_id = m.id and state = 'pending'
   order by id
   limit 1
   for update skip locked;
  if not found then
    return ssc._answer('ok', jsonb_build_object('request', null));
  end if;

  update ssc.cockpit_requests
     set state = 'taken', taken_at = now()
   where id = v_req.id
  returning * into v_req;

  return ssc._answer('ok', jsonb_build_object(
    'request', jsonb_build_object(
      'id', v_req.id,
      'program', v_req.program,
      'action', v_req.action
    )
  ));
end $$;

create or replace function ssc.control_finish(p_id bigint, p_ok boolean, p_message text default null)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  m ssc.cockpit_machines;
  v_req ssc.cockpit_requests;
  v_state text;
  v_message text := ssc._cockpit_clean_line(p_message, 160);
begin
  select * into m from ssc.cockpit_machines where login = session_user;
  if not found then
    raise exception 'unknown control login' using errcode = '42501';
  end if;
  if p_id is null or p_ok is null then
    raise exception 'p_id and p_ok are required' using errcode = '22023';
  end if;

  select * into v_req from ssc.cockpit_requests where id = p_id for update;
  if not found or v_req.machine_id <> m.id then
    return ssc._answer('not_found');
  end if;

  v_state := case when p_ok then 'done' else 'failed' end;
  if v_req.state in ('done', 'failed') then
    if v_req.state = v_state and v_req.message is not distinct from v_message then
      return ssc._answer('ok');
    end if;
    return ssc._answer('not_found');
  end if;
  if v_req.state <> 'taken' then
    return ssc._answer('not_found');
  end if;

  update ssc.cockpit_requests
     set state = v_state,
         finished_at = now(),
         message = v_message
   where id = v_req.id;

  return ssc._answer('ok');
end $$;

-- The approval for the machine of this login, once. The machine judges the signature.
create or replace function ssc.control_apply_take()
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  m ssc.cockpit_machines;
  v_apply ssc.cockpit_applies;
begin
  select * into m from ssc.cockpit_machines where login = session_user for update;
  if not found then
    raise exception 'unknown control login' using errcode = '42501';
  end if;
  perform ssc._cockpit_settle_applies(m.id);

  update ssc.cockpit_applies
     set state = 'taken', taken_at = now()
   where machine_id = m.id and state = 'pending'
  returning * into v_apply;
  if not found then
    return ssc._answer('ok', jsonb_build_object('approval', null));
  end if;
  return ssc._answer('ok', jsonb_build_object(
    'approval', jsonb_build_object('plan', v_apply.plan, 'assertion', v_apply.assertion)));
end $$;

-- ---------------------------------------------------------------- cockpit view and requests (superadmin only)

create or replace function ssc.op_control_request(
  p_token_hash bytea,
  p_machine text,
  p_program text,
  p_action text,
  p_reason text default null
)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  v_me ssc.members;
  v_machine ssc.cockpit_machines;
  v_prog jsonb;
  v_label text;
  v_reason text := ssc._cockpit_clean_line(p_reason, 160);
  v_req ssc.cockpit_requests;
  v_requester_name text;
begin
  v_me := ssc._require_superadmin(ssc._session_member(p_token_hash));
  if p_machine is null or btrim(p_machine) = ''
     or p_program is null or p_program !~ '^[a-z0-9][a-z0-9._@-]{0,63}$'
     or p_action is null or p_action not in ('restart', 'start', 'stop', 'run') then
    raise exception 'invalid control request arguments' using errcode = '22023';
  end if;

  -- FOR SHARE keeps the machine snapshot stable without serializing concurrent clicks off the partial unique index.
  select * into v_machine from ssc.cockpit_machines where id = p_machine for share;
  if not found then
    return ssc._answer('not_allowed');
  end if;
  if v_machine.seen_at is null or v_machine.seen_at < now() - interval '3 minutes' then
    return ssc._answer('silent');
  end if;

  select elem into v_prog
    from jsonb_array_elements(v_machine.programs) elem
   where elem ->> 'name' = p_program
   limit 1;
  if v_prog is null or not (coalesce(v_prog -> 'actions', '[]'::jsonb) ? p_action) then
    return ssc._answer('not_allowed');
  end if;
  if p_action = 'stop' and v_reason is null then
    return ssc._answer('reason_required');
  end if;
  v_label := coalesce(ssc._cockpit_clean_line(v_prog ->> 'label', 80), p_program);

  -- Close expired pending (>5m) or timed-out taken (>2m) rows so a new request is never permanently blocked.
  update ssc.cockpit_requests
     set state = 'expired', finished_at = requested_at + interval '5 minutes'
   where machine_id = p_machine and program = p_program
     and state = 'pending' and requested_at < now() - interval '5 minutes';
  update ssc.cockpit_requests
     set state = 'unanswered', finished_at = taken_at + interval '2 minutes'
   where machine_id = p_machine and program = p_program
     and state = 'taken' and taken_at < now() - interval '2 minutes';

  -- The open request that is in the way can end between the two statements. Then this one is new after all.
  loop
    insert into ssc.cockpit_requests (machine_id, program, label, action, reason, requested_by)
    values (p_machine, p_program, v_label, p_action, v_reason, v_me.id)
    on conflict (machine_id, program) where finished_at is null do nothing
    returning * into v_req;
    exit when found;
    select * into v_req
      from ssc.cockpit_requests
     where machine_id = p_machine and program = p_program and finished_at is null;
    exit when found;
  end loop;

  select coalesce(nullif(btrim(display_name), ''), email) into v_requester_name
    from ssc.members where id = v_req.requested_by;

  -- Somebody who asks to stop must not read "ok" when a restart is on its way.
  return ssc._answer(case when v_req.action = p_action then 'ok' else 'busy' end, jsonb_build_object(
    'request', ssc._cockpit_request_json(v_req, v_requester_name) || jsonb_build_object(
      'machine_id', v_req.machine_id,
      'machine_name', v_machine.name,
      'program', v_req.program,
      'label', v_req.label
    )
  ));
end $$;

-- Stores the approval of the plan that the machine shows now. It never judges the signature: only the machine knows
-- the keys, and it checks everything again.
create or replace function ssc.op_apply_request(p_token_hash bytea, p_machine text, p_plan text, p_assertion jsonb)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  v_me ssc.members := ssc._require_superadmin(ssc._session_member(p_token_hash));
  v_plan jsonb := ssc._cockpit_parse_plan(p_plan);
  v_machine ssc.cockpit_machines;
  v_apply ssc.cockpit_applies;
begin
  if v_plan ->> 'machine' is distinct from p_machine then
    raise exception 'the plan is not for this machine' using errcode = '22023';
  end if;
  if jsonb_typeof(p_assertion) is distinct from 'object' then
    raise exception 'the assertion must be an object' using errcode = '22023';
  end if;
  if (select count(*) <> 4 or sum(length(value #>> '{}')) > 4096
             or not bool_and(key in ('credential_id', 'client_data', 'authenticator_data', 'signature')
                             and jsonb_typeof(value) = 'string' and value #>> '{}' ~ '^[A-Za-z0-9_-]+$')
        from jsonb_each(p_assertion)) then
    raise exception 'invalid assertion' using errcode = '22023';
  end if;

  select * into v_machine from ssc.cockpit_machines where id = p_machine for update;
  if v_machine.seen_at is null or v_machine.seen_at < now() - interval '3 minutes' then
    return ssc._answer('silent');
  end if;
  perform ssc._cockpit_settle_applies(p_machine);
  select * into v_apply from ssc.cockpit_applies where machine_id = p_machine and finished_at is null;
  if found then
    return ssc._answer('busy', jsonb_build_object('apply', ssc._cockpit_apply_json(v_apply)));
  end if;
  -- The machine takes each plan once. After an approval of it ended, only a new plan helps.
  if v_machine.config ->> 'plan' is distinct from p_plan
     or exists (select from ssc.cockpit_applies where plan_id = v_plan ->> 'id') then
    return ssc._answer('changed');
  end if;
  -- The other machines call functions of the database, so it goes first. The plan says which commit it needs.
  if p_machine <> 'db'
     and (select commits ->> 'db' from ssc.cockpit_machines where id = 'db') is distinct from v_plan ->> 'db' then
    return ssc._answer('db_first');
  end if;

  insert into ssc.cockpit_applies (machine_id, plan_id, plan, assertion, requested_by)
  values (p_machine, v_plan ->> 'id', p_plan, p_assertion, v_me.id)
  returning * into v_apply;
  return ssc._answer('ok', jsonb_build_object('apply', ssc._cockpit_apply_json(v_apply)));
end $$;

create or replace function ssc.op_cockpit(p_token_hash bytea)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  v_threshold interval := interval '3 minutes';
begin
  perform ssc._require_superadmin(ssc._session_member(p_token_hash));
  perform ssc._cockpit_settle_silence();
  perform ssc._cockpit_settle_applies(id) from ssc.cockpit_machines;
  return ssc._answer('ok', jsonb_build_object(
    'now', now(),
    'machines', to_jsonb(array(
      select jsonb_build_object(
               'id', m.id,
               'name', m.name,
               'seen_at', m.seen_at,
               'silent', m.seen_at is not null and m.seen_at < now() - v_threshold,
               'silent_seconds', case when m.seen_at is not null
                                      then greatest(0, floor(extract(epoch from now() - m.seen_at))::int) end,
               'commits', m.commits,
               'config', m.config,
               'apply', (
                 select ssc._cockpit_apply_json(a)
                   from ssc.cockpit_applies a
                  where a.machine_id = m.id
                  order by a.id desc
                  limit 1
               ),
               'programs', (
                 select coalesce(jsonb_agg(
                   p || jsonb_build_object(
                     'actions', coalesce(p -> 'actions', '[]'::jsonb),
                     'request', (
                       select ssc._cockpit_request_json(r, coalesce(nullif(btrim(u.display_name), ''), u.email))
                         from ssc.cockpit_requests r
                         join ssc.members u on u.id = r.requested_by
                        where r.machine_id = m.id and r.program = p ->> 'name'
                        order by r.id desc
                        limit 1
                     )
                   )
                   order by ord
                 ), '[]'::jsonb)
                 from jsonb_array_elements(m.programs) with ordinality as elem(p, ord)
               )
             )
        from ssc.cockpit_machines m
       order by m.sort_order, m.id)),
    'open_incidents', to_jsonb(array(
      select ssc._incident_json(i, m.name)
        from ssc.incidents i
        left join ssc.cockpit_machines m on m.id = i.machine_id
       where i.resolved_at is null
       order by i.opened_at desc, i.id desc)),
    'recent_resolved', to_jsonb(array(
      select ssc._incident_json(i, m.name)
        from ssc.incidents i
        left join ssc.cockpit_machines m on m.id = i.machine_id
       where i.resolved_at is not null and i.resolved_at >= now() - interval '7 days'
       order by i.resolved_at desc, i.id desc
       limit 50)),
    'recent_requests', to_jsonb(array(
      select ssc._cockpit_request_json(r, coalesce(nullif(btrim(u.display_name), ''), u.email))
             || jsonb_build_object(
                  'machine_id', r.machine_id,
                  'machine_name', m.name,
                  'program', r.program,
                  'label', r.label
                )
        from ssc.cockpit_requests r
        join ssc.cockpit_machines m on m.id = r.machine_id
        join ssc.members u on u.id = r.requested_by
       order by r.id desc
       limit 50))
  ));
end $$;

-- ---------------------------------------------------------------- bot: feed and error reporting

create or replace function ssc.ax_incidents(p_after bigint, p_limit int)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
begin
  if p_limit is null or p_limit not between 1 and 500 then
    raise exception 'p_limit must be between 1 and 500' using errcode = '22023';
  end if;
  perform ssc._cockpit_settle_silence();
  perform ssc._cockpit_lock_revisions();
  return ssc._answer('ok', jsonb_build_object('incidents', to_jsonb(array(
    select ssc._incident_json(i, m.name)
      from ssc.incidents i
      left join ssc.cockpit_machines m on m.id = i.machine_id
     where i.revision > coalesce(p_after, 0)
     order by i.revision
     limit p_limit))));
end $$;

create or replace function ssc.ax_report_incident(p_subject text, p_label text, p_reason text)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  v_label text := ssc._cockpit_clean_line(p_label, 80);
  v_reason text := ssc._cockpit_clean_line(p_reason, 160);
  v_inc ssc.incidents;
begin
  if p_subject is null or p_subject !~ '^[a-z0-9][a-z0-9._@:/-]{0,63}$' or v_label is null then
    raise exception 'invalid subject or label' using errcode = '22023';
  end if;
  perform ssc._cockpit_lock_revisions();
  select * into v_inc from ssc.incidents
   where source = 'bot' and machine_id is null and kind = 'module_error'
     and subject = p_subject and resolved_at is null;
  if not found then
    insert into ssc.incidents (revision, source, machine_id, kind, subject, label, reason)
    values (nextval('ssc.incident_revision_seq'), 'bot', null, 'module_error', p_subject, v_label, v_reason)
    returning * into v_inc;
    return ssc._answer('opened', jsonb_build_object(
      'id', v_inc.id, 'revision', v_inc.revision, 'occurrences', v_inc.occurrences));
  end if;
  update ssc.incidents
     set occurrences = occurrences + 1, last_seen_at = now(), label = v_label, reason = v_reason,
         revision = nextval('ssc.incident_revision_seq')
   where id = v_inc.id
  returning * into v_inc;
  return ssc._answer('repeated', jsonb_build_object(
    'id', v_inc.id, 'revision', v_inc.revision, 'occurrences', v_inc.occurrences));
end $$;

create or replace function ssc.ax_resolve_incident(p_subject text)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  v_inc ssc.incidents;
begin
  if p_subject is null or p_subject !~ '^[a-z0-9][a-z0-9._@:/-]{0,63}$' then
    raise exception 'invalid subject' using errcode = '22023';
  end if;
  perform ssc._cockpit_lock_revisions();
  update ssc.incidents
     set resolved_at = now(), last_seen_at = now(), revision = nextval('ssc.incident_revision_seq')
   where source = 'bot' and machine_id is null and kind = 'module_error'
     and subject = p_subject and resolved_at is null
  returning * into v_inc;
  if not found then
    return ssc._answer('unchanged');
  end if;
  return ssc._answer('resolved', jsonb_build_object('id', v_inc.id, 'revision', v_inc.revision));
end $$;

-- ---------------------------------------------------------------- privileges

grant execute on function ssc.control_sync(jsonb),
                          ssc.control_take(),
                          ssc.control_finish(bigint, boolean, text),
                          ssc.control_apply_take()
   to ssc_control;
grant execute on function ssc.op_cockpit(bytea),
                          ssc.op_control_request(bytea, text, text, text, text),
                          ssc.op_apply_request(bytea, text, text, jsonb)
   to ssc_web;
grant execute on function ssc.ax_incidents(bigint, int),
                          ssc.ax_report_incident(text, text, text),
                          ssc.ax_resolve_incident(text)
   to ssc_ax;
