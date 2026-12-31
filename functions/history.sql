-- Who changed what: reading member_events, record_events and paper_events (SPEC-0001, SPEC-0004, SPEC-0007).
--
-- The detail of a member's event has old_role since this file is there. In an older one it is missing, and a role may be
-- 'operator', from when there were two tiers.

-- The member whom an event names: 'web:<ID>' from the site, 'ax:<Slack ID>' from the bot. Nobody for 'cli:<user>',
-- which is deploy/members.sh, and for 'web:login'.
create or replace function ssc._event_actor(p_actor text)
returns ssc.members
language sql stable
as $$
  select * from ssc.members where p_actor in ('web:' || id, 'ax:' || slack_user_id)
$$;

-- The last p_limit changes of members, of the copies of the records and of the papers, the newest first, for an owner or
-- above.
create or replace function ssc.op_history(p_token_hash bytea, p_limit int default 100)
returns jsonb
language plpgsql stable security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
begin
  perform ssc._require_owner(ssc._session_member(p_token_hash));
  if p_limit is null or p_limit not between 1 and 500 then
    raise exception 'p_limit must be between 1 and 500' using errcode = '22023';
  end if;
  return ssc._answer('ok', jsonb_build_object(
    'members', to_jsonb(array(
      select jsonb_build_object(
               'id', e.id, 'at', e.at, 'actor', e.actor, 'actor_name', (ssc._event_actor(e.actor)).display_name,
               'member_id', e.member_id, 'display_name', m.display_name, 'action', e.action, 'detail', e.detail)
        from ssc.member_events e left join ssc.members m on m.id = e.member_id
       order by e.id desc limit p_limit)),
    'records', to_jsonb(array(
      select jsonb_build_object(
               'id', e.id, 'at', e.at, 'actor_name', m.display_name, 'action', e.action, 'target', e.target,
               'detail', e.detail)
        from ssc.record_events e join ssc.members m on m.id = e.member_id
       order by e.id desc limit p_limit)),
    'papers', to_jsonb(array(
      select jsonb_build_object(
               'id', e.id, 'at', e.at, 'actor', e.actor, 'actor_name', (ssc._event_actor(e.actor)).display_name,
               'action', e.action, 'paper_id', e.paper_id, 'detail', e.detail)
        from ssc.paper_events e order by e.id desc limit p_limit))));
end $$;

-- The events after p_after that touch the rights of an owner or above, for the notices that AX sends: such a member
-- came, or their tier, email or activity changed, or somebody became one. No emails and no Google IDs.
create or replace function ssc.ax_member_events(p_after bigint, p_limit int)
returns jsonb
language plpgsql stable security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
begin
  if p_limit is null or p_limit not between 1 and 500 then
    raise exception 'p_limit must be between 1 and 500' using errcode = '22023';
  end if;
  return ssc._answer('ok', jsonb_build_object('events', to_jsonb(array(
    select jsonb_build_object(
             'id', e.id, 'at', e.at, 'slack_user_id', m.slack_user_id, 'display_name', m.display_name,
             'actor', e.actor, 'actor_slack_user_id', (ssc._event_actor(e.actor)).slack_user_id,
             'action', e.action, 'detail', e.detail)
      from ssc.member_events e left join ssc.members m on m.id = e.member_id
     where e.id > coalesce(p_after, 0)
       and (e.detail ->> 'role' <> 'member' or e.detail ->> 'old_role' <> 'member')
       and (e.action = 'registered' or e.detail -> 'fields' ?| array['role', 'email', 'active'])
     order by e.id
     limit p_limit))));
end $$;

grant execute on function ssc.op_history(bytea, int) to ssc_web;
grant execute on function ssc.ax_member_events(bigint, int) to ssc_ax;
