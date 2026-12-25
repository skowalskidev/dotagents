-- One machine at a time does a job that must run once for the whole profile. A turn runs out by the database's clock.
-- The fence goes up with each take: a holder that slept past its end is refused when it writes, however late it wakes.

create table config.turn (
  name        text primary key check (name ~ '^[a-z][a-z0-9-]{1,40}$'),
  holder      text references config.agent,
  machine     text,
  fence       bigint not null default 0,
  lease_until timestamptz,
  next_at     timestamptz not null default now(),
  result      text,
  ended_at    timestamptz,
  constraint a_held_turn_names_who_where_and_until
    check ((holder is null) = (lease_until is null) and (holder is null) = (machine is null))
);
comment on table config.turn is 'Jobs that run once per profile, on whichever machine takes the turn. Changed only through the turn_ functions.';
comment on column config.turn.fence is 'Goes up with each take. A write carrying an older number is refused.';
alter table config.turn enable row level security;

create function config.hold_turn(p_name text, p_fence bigint) returns void
language plpgsql set search_path = '' as $$
begin
  perform from config.turn t
    where t.name = p_name and t.holder = session_user and t.fence = p_fence and t.lease_until > clock_timestamp()
    for update;
  if not found then
    raise exception 'turn % of % has run out or is not yours', p_fence, p_name using errcode = 'CF001';
  end if;
end $$;
comment on function config.hold_turn(text, bigint) is
  'Internal. Locks a turn for its current holder, or CF001. Every function that changes something under a turn calls it first.';

create function config.turn_take(p_name text, p_machine text, p_lease interval default '5 minutes') returns bigint
language plpgsql security definer set search_path = '' as $$
declare v_fence bigint; v_end timestamptz := config.lease_end(p_lease);
begin
  perform config.caller_level();
  if coalesce(p_machine, '') = '' then
    raise exception 'a turn names its machine' using errcode = '22023';
  end if;
  insert into config.turn (name) values (p_name) on conflict (name) do nothing;
  update config.turn t set holder = session_user, machine = p_machine, fence = t.fence + 1, lease_until = v_end
    where t.name = p_name and t.next_at <= clock_timestamp() and (t.holder is null or t.lease_until <= clock_timestamp())
    returning t.fence into v_fence;
  return v_fence;
end $$;
comment on function config.turn_take(text, text, interval) is
  'Takes a turn that is due and free, or whose holder ran out of time. The fence, or null when another machine has it or it is not due.';

create function config.turn_renew(p_name text, p_fence bigint, p_lease interval default '5 minutes') returns timestamptz
language plpgsql security definer set search_path = '' as $$
declare v_end timestamptz := config.lease_end(p_lease);
begin
  perform config.caller_level();
  perform config.hold_turn(p_name, p_fence);
  update config.turn set lease_until = v_end where name = p_name;
  return v_end;
end $$;
comment on function config.turn_renew(text, bigint, interval) is 'Keeps a turn for longer. CF001 once it has run out.';

create function config.turn_end(p_name text, p_fence bigint, p_result text, p_next_in interval default '1 hour') returns void
language plpgsql security definer set search_path = '' as $$
begin
  perform config.caller_level();
  if coalesce(p_result, '') = '' or p_next_in is null or p_next_in < interval '0' or p_next_in > interval '7 days' then
    raise exception 'a turn ends with a result, and the next one is due within 7 days' using errcode = '22023';
  end if;
  perform config.hold_turn(p_name, p_fence);
  update config.turn set holder = null, machine = null, lease_until = null, result = p_result,
    ended_at = clock_timestamp(), next_at = clock_timestamp() + p_next_in where name = p_name;
end $$;
comment on function config.turn_end(text, bigint, text, interval) is
  'Ends a turn with its result and says when the next one is due. CF001 for a late holder, whose result is thrown away.';

revoke all on config.turn from public;
revoke execute on function config.hold_turn(text, bigint), config.turn_take(text, text, interval),
  config.turn_renew(text, bigint, interval), config.turn_end(text, bigint, text, interval) from public;
grant select on config.turn to config_agent;
create policy everybody_reads on config.turn for select to config_agent using (true);
grant execute on function config.turn_take(text, text, interval), config.turn_renew(text, bigint, interval),
  config.turn_end(text, bigint, text, interval) to config_agent;
