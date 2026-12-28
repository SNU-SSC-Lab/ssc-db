-- The log of requests and the daily limits of a member (SPEC-0003).

-- Asks whether a member may use a tool now, and writes the request down if so.
-- Result: 'ok' | 'repeat' | 'id_taken' | 'rate_limited' | 'not_found' | 'inactive' | 'unknown_tool' |
-- 'forbidden' | 'bad_request'. Only 'ok' lets the caller run the tool.
create or replace function ssc.ax_begin_request(
  p_id uuid,
  p_channel text,
  p_tool text,
  p_slack_user_id text default null,
  p_linux_account text default null
)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare
  v_today timestamptz := date_trunc('day', now(), 'Asia/Seoul');
  v_member ssc.members;
  v_tool ssc.tools;
  v_request ssc.requests;
  v_quota jsonb;
  v_limit int;
  v_used int;
begin
  if p_id is null
     or p_channel is null or p_channel not in ('slack', 'mcp')
     or p_tool is null or btrim(p_tool) = ''
     or num_nonnulls(p_slack_user_id, p_linux_account) <> 1 then
    return jsonb_build_object('result', 'bad_request');
  end if;

  -- The lock lets one request of a member at a time look for a repeat and count.
  select * into v_member from ssc.members
   where slack_user_id = p_slack_user_id or linux_account = p_linux_account for update;
  if not found then
    return jsonb_build_object('result', 'not_found');
  end if;
  if not v_member.active then
    return jsonb_build_object('result', 'inactive');
  end if;

  select * into v_tool from ssc.tools where name = p_tool;
  if not found then
    return jsonb_build_object('result', 'unknown_tool');
  end if;
  if v_tool.owner_only and v_member.role < 'owner' then
    return jsonb_build_object('result', 'forbidden');
  end if;

  -- Before the count: a retry of the last request of the day is a repeat, not one too many.
  select * into v_request from ssc.requests where id = p_id;
  if found then
    if (v_request.member_id, v_request.channel, v_request.tool) = (v_member.id, p_channel, p_tool) then
      return jsonb_build_object('result', 'repeat', 'outcome', v_request.outcome,
                                'finished_at', v_request.finished_at);
    end if;
    return jsonb_build_object('result', 'id_taken');
  end if;

  -- A request lives for 90 days. Each call removes a few old ones, so no timer is needed.
  delete from ssc.requests where id in (
    select id from ssc.requests where started_at < now() - interval '90 days'
     order by started_at limit 100 for update skip locked);

  select daily_limit into v_limit from ssc.request_limits where name = v_tool.request_limit;
  select count(*) into v_used
    from ssc.requests r join ssc.tools t on t.name = r.tool
   where r.member_id = v_member.id and t.request_limit = v_tool.request_limit and r.started_at >= v_today;
  v_quota := jsonb_build_object('limit_group', v_tool.request_limit, 'limit', v_limit,
                                'resets_at', v_today + interval '24 hours');
  -- An owner is counted, but only a limit of 0, which turns the tools off, stops an owner.
  if v_used >= v_limit and (v_member.role < 'owner' or v_limit = 0) then
    return v_quota || jsonb_build_object('result', 'rate_limited', 'used', v_used);
  end if;

  insert into ssc.requests (id, member_id, channel, tool) values (p_id, v_member.id, p_channel, p_tool);
  return v_quota || jsonb_build_object('result', 'ok', 'member_id', v_member.id, 'used', v_used + 1);
end $$;

-- Result: 'ok' | 'unchanged' | 'not_found' | 'bad_request'.
create or replace function ssc.ax_finish_request(p_id uuid, p_outcome text)
returns jsonb
language plpgsql volatile security definer set search_path = ssc, pg_temp set TimeZone = 'UTC'
as $$
declare v_request ssc.requests;
begin
  if p_id is null or p_outcome is null or p_outcome not in ('ok', 'error', 'timeout') then
    return jsonb_build_object('result', 'bad_request');
  end if;
  select * into v_request from ssc.requests where id = p_id for update;
  if not found then
    return jsonb_build_object('result', 'not_found');
  end if;
  if v_request.outcome <> 'running' then
    return jsonb_build_object('result', 'unchanged', 'outcome', v_request.outcome,
                              'finished_at', v_request.finished_at);
  end if;
  update ssc.requests set finished_at = now(), outcome = p_outcome where id = p_id;
  return jsonb_build_object('result', 'ok', 'outcome', p_outcome, 'finished_at', now());
end $$;

grant execute on function ssc.ax_begin_request(uuid, text, text, text, text),
                          ssc.ax_finish_request(uuid, text)
   to ssc_ax;
