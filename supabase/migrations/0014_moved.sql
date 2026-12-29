-- The tasks of the area `moved` are old copies: their real rows are in the open work record. A claim that names no area
-- passes them over, also before anybody closed them (config_db_setup.py close-area). Everything else is as in 0006.
create or replace function config.task_claim(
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
      and (t.area <> 'moved' or p_area = 'moved')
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
