-- Machines take work themselves when they have room. A room is one machine or one login, with how many tasks it can hold
-- by its own fresh reading. A claim names its rooms and takes the task and a place in each of them in one step, so two
-- machines never both take the last place. A reading older than 10 minutes says nothing, so nothing is taken on it.

create table config.room (
  name       text primary key check (name ~ '^(machine|login)/[a-z0-9][a-z0-9._-]{0,60}$'),
  places     integer not null check (places between 0 and 1000),
  offers     text[] not null default '{}',
  why        text not null default '',
  read_at    timestamptz not null,
  written_by text not null default session_user references config.agent
);
comment on table config.room is 'One machine or one login and how many tasks it can hold, by its own reading. Changed only through room_report.';
comment on column config.room.places is 'All places, taken ones included. 0 when it is asleep, at its limit or closed by an order; why says which.';
comment on column config.room.offers is 'What it can do, e.g. macos, simulator, claude. A task is given only where every need is offered.';
alter table config.room enable row level security;

alter table config.task add column needs text[] not null default '{}', add column rooms text[] not null default '{}';
comment on column config.task.needs is 'What the rooms of a claim must offer together, e.g. {macos,claude}.';
comment on column config.task.rooms is 'The rooms of the newest claim. They are taken while the claim holds, and free by themselves after it.';
create index task_rooms on config.task using gin (rooms) where status = 'claimed';

create view config.room_now with (security_invoker = true) as
  select r.name, r.places, u.taken, r.offers, r.why, r.read_at,
         case when r.read_at < now() - interval '10 minutes' then null else greatest(r.places - u.taken, 0) end as free
  from config.room r
  cross join lateral (select count(*)::integer as taken from config.task t
                      where t.status = 'claimed' and t.lease_until > now() and r.name = any (t.rooms)) u;
comment on view config.room_now is 'Rooms with their free places. free is null when the reading is older than 10 minutes: unknown, never empty.';

create function config.room_report(p_name text, p_places integer, p_read_at timestamptz, p_offers text[] default '{}', p_why text default '')
returns boolean
language plpgsql security definer set search_path = '' as $$
begin
  perform config.caller_level();
  if p_read_at is null or p_read_at > clock_timestamp() + interval '1 minute' then
    raise exception 'a reading has a time, and not one that is still to come' using errcode = '22023';
  end if;
  insert into config.room as r (name, places, offers, why, read_at, written_by)
    values (p_name, p_places, p_offers, p_why, p_read_at, session_user)
    on conflict (name) do update set places = excluded.places, offers = excluded.offers, why = excluded.why,
      read_at = excluded.read_at, written_by = excluded.written_by
    where r.read_at < excluded.read_at;
  return found;
end $$;
comment on function config.room_report(text, integer, timestamptz, text[], text) is
  'Writes a room''s reading. False when a newer reading is already there: an old number never replaces a new one.';

drop function config.task_add(uuid, text, text, text, integer, uuid, timestamptz);
create function config.task_add(
  p_id uuid, p_title text, p_body text default '', p_area text default '', p_priority integer default 3,
  p_ask uuid default null, p_not_before timestamptz default now(), p_needs text[] default '{}'
) returns boolean
language plpgsql security definer set search_path = '' as $$
begin
  perform config.caller_level();
  insert into config.task (id, title, body, area, priority, ask_id, not_before, needs)
    values (p_id, p_title, p_body, p_area, p_priority, p_ask, p_not_before, p_needs)
    on conflict (id) do nothing;
  if found then
    return true;
  end if;
  if not exists (select from config.task t where t.id = p_id and t.created_by = session_user
                 and t.title = p_title and t.body = p_body and t.ask_id is not distinct from p_ask) then
    raise exception 'task id % is already another task', p_id using errcode = 'CF004';
  end if;
  return false;
end $$;
comment on function config.task_add(uuid, text, text, text, integer, uuid, timestamptz, text[]) is
  'Adds a task. True when new, false when this same task was already there.';

drop function config.task_claim(interval, text, uuid);
create function config.task_claim(
  p_lease interval default '15 minutes', p_area text default null, p_id uuid default null, p_rooms text[] default '{}'
) returns setof config.task
language plpgsql security definer set search_path = '' as $$
declare
  v_id uuid;
  v_end timestamptz := config.lease_end(p_lease);
  v_rooms text[] := array(select distinct x from unnest(p_rooms) x order by x);
  v_offers text[] := '{}';
  v_seen integer := 0;
  r config.room;
begin
  perform config.caller_level();
  -- Always in the order of their names, so two claims that share rooms wait for each other and never block for good.
  for r in select * from config.room where name = any (v_rooms) order by name for update loop
    v_seen := v_seen + 1;
    v_offers := v_offers || r.offers;
    if r.read_at < clock_timestamp() - interval '10 minutes' or r.places <= (
         select count(*) from config.task t
         where t.status = 'claimed' and t.lease_until > clock_timestamp() and r.name = any (t.rooms)) then
      return;
    end if;
  end loop;
  if v_seen < cardinality(v_rooms) then
    return;
  end if;
  -- Without rooms nobody vouches for what a task needs, so such a task is only taken by its id.
  select t.id into v_id from config.task t
    where (t.status = 'open' or (t.status = 'claimed' and t.lease_until <= clock_timestamp()))
      and t.not_before <= clock_timestamp()
      and (p_area is null or t.area = p_area) and (p_id is null or t.id = p_id)
      and (t.needs <@ v_offers or (p_id is not null and v_rooms = '{}'))
    order by t.priority, cardinality(t.needs) desc, t.created_at, t.id
    limit 1 for update skip locked;
  if not found then
    return;
  end if;
  return query update config.task t
    set status = 'claimed', owner = session_user, attempt = t.attempt + 1, lease_until = v_end, rooms = v_rooms,
        updated_at = clock_timestamp()
    where t.id = v_id returning t.*;
end $$;
comment on function config.task_claim(interval, text, uuid, text[]) is
  'Takes the next free task, or one whose lease ran out, and a place in each named room. No row means nothing fits: no task, no place, or no fresh reading. Two callers never get the same one.';

revoke all on config.room, config.room_now from public;
revoke execute on function config.room_report(text, integer, timestamptz, text[], text),
  config.task_add(uuid, text, text, text, integer, uuid, timestamptz, text[]), config.task_claim(interval, text, uuid, text[]) from public;
grant select on config.room, config.room_now to config_agent;
create policy everybody_reads on config.room for select to config_agent using (true);
grant execute on function config.task_add(uuid, text, text, text, integer, uuid, timestamptz, text[]) to config_agent, config_hook;
grant execute on function config.task_claim(interval, text, uuid, text[]),
  config.room_report(text, integer, timestamptz, text[], text) to config_agent;
