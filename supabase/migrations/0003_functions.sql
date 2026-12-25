-- The only way to change a task or a message. Each call is one short transaction, which suits a pooler in
-- transaction mode: no prepared statements, no LISTEN, no session locks.
-- Error codes: CF001 the claim is no longer yours, CF002 not allowed at your level, CF003 rows are only added,
-- CF004 the same id was used for something else.
-- Times inside use clock_timestamp(): now() stands still while a transaction waits for a row lock.

create function config.caller_level() returns config.level
language plpgsql stable set search_path = '' as $$
declare l config.level := config.my_level();
begin
  if l is null then
    raise exception '% is not an active login here', session_user using errcode = 'CF002';
  end if;
  return l;
end $$;
comment on function config.caller_level() is 'Internal. The caller''s level, or CF002.';

create function config.lease_end(p_lease interval) returns timestamptz
language plpgsql volatile set search_path = '' as $$
begin
  if p_lease is null or p_lease < interval '1 second' or p_lease > interval '4 hours' then
    raise exception 'a lease lasts 1 second to 4 hours' using errcode = '22023';
  end if;
  return clock_timestamp() + p_lease;
end $$;
comment on function config.lease_end(interval) is 'Internal. When a lease taken now runs out.';

create function config.hold_task(p_id uuid, p_attempt integer) returns void
language plpgsql set search_path = '' as $$
begin
  perform from config.task t
    where t.id = p_id and t.owner = session_user and t.attempt = p_attempt
      and t.status = 'claimed' and t.lease_until > clock_timestamp()
    for update;
  if not found then
    raise exception 'claim % on task % has run out or is not yours', p_attempt, p_id using errcode = 'CF001';
  end if;
end $$;
comment on function config.hold_task(uuid, integer) is 'Internal. Locks a task for its current holder, or CF001.';

create function config.task_add(
  p_id uuid, p_title text, p_body text default '', p_area text default '', p_priority integer default 3,
  p_ask uuid default null, p_not_before timestamptz default now()
) returns boolean
language plpgsql security definer set search_path = '' as $$
begin
  perform config.caller_level();
  insert into config.task (id, title, body, area, priority, ask_id, not_before)
    values (p_id, p_title, p_body, p_area, p_priority, p_ask, p_not_before)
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
comment on function config.task_add(uuid, text, text, text, integer, uuid, timestamptz) is
  'Adds a task. True when new, false when this same task was already there.';

create function config.task_claim(p_lease interval default '15 minutes', p_area text default null, p_id uuid default null)
returns setof config.task
language plpgsql security definer set search_path = '' as $$
declare v_id uuid; v_end timestamptz := config.lease_end(p_lease);
begin
  perform config.caller_level();
  select t.id into v_id from config.task t
    where (t.status = 'open' or (t.status = 'claimed' and t.lease_until <= clock_timestamp()))
      and t.not_before <= clock_timestamp()
      and (p_area is null or t.area = p_area) and (p_id is null or t.id = p_id)
    order by t.priority, t.created_at, t.id
    limit 1 for update skip locked;
  if not found then
    return;
  end if;
  return query update config.task t
    set status = 'claimed', owner = session_user, attempt = t.attempt + 1, lease_until = v_end,
        updated_at = clock_timestamp()
    where t.id = v_id returning t.*;
end $$;
comment on function config.task_claim(interval, text, uuid) is
  'Takes the next free task, or one whose lease ran out. No row means nothing is free. Two callers never get the same one.';

create function config.task_renew(p_id uuid, p_attempt integer, p_lease interval default '15 minutes') returns timestamptz
language plpgsql security definer set search_path = '' as $$
declare v_end timestamptz;
begin
  perform config.caller_level();
  perform config.hold_task(p_id, p_attempt);
  v_end := config.lease_end(p_lease);
  update config.task set lease_until = v_end, updated_at = clock_timestamp() where id = p_id;
  return v_end;
end $$;
comment on function config.task_renew(uuid, integer, interval) is 'Keeps a claim alive. CF001 once it has run out.';

create function config.task_release(p_id uuid, p_attempt integer, p_not_before timestamptz default now()) returns void
language plpgsql security definer set search_path = '' as $$
begin
  perform config.caller_level();
  perform config.hold_task(p_id, p_attempt);
  update config.task set status = 'open', owner = null, lease_until = null, not_before = p_not_before,
    updated_at = clock_timestamp() where id = p_id;
end $$;
comment on function config.task_release(uuid, integer, timestamptz) is 'Gives a task back unfinished, to be taken again from a given time.';

create function config.task_finish(p_id uuid, p_attempt integer, p_outcome text, p_status text default 'done') returns boolean
language plpgsql security definer set search_path = '' as $$
begin
  perform config.caller_level();
  if p_status is null or p_status not in ('done', 'dropped') then
    raise exception 'a task ends done or dropped' using errcode = '22023';
  end if;
  if exists (select from config.task t where t.id = p_id and t.owner = session_user and t.attempt = p_attempt
             and t.status = p_status and t.outcome = p_outcome) then
    return false;
  end if;
  perform config.hold_task(p_id, p_attempt);
  update config.task set status = p_status, outcome = p_outcome, lease_until = null,
    finished_at = clock_timestamp(), updated_at = clock_timestamp() where id = p_id;
  return true;
end $$;
comment on function config.task_finish(uuid, integer, text, text) is
  'Records the outcome. False when this same outcome was already recorded; CF001 for a late one from an older claim.';

create function config.task_ask(p_id uuid, p_attempt integer, p_level config.level, p_question text) returns void
language plpgsql security definer set search_path = '' as $$
begin
  if p_level is null or p_level <= config.caller_level() then
    raise exception 'ask a level above your own' using errcode = 'CF002';
  end if;
  perform config.hold_task(p_id, p_attempt);
  update config.task set status = 'waiting', needs_level = p_level, question = p_question, lease_until = null,
    updated_at = clock_timestamp() where id = p_id;
end $$;
comment on function config.task_ask(uuid, integer, config.level, text) is
  'Asks upwards: the task waits, showing the question and who may answer it.';

create function config.task_answer(p_id uuid, p_decision uuid) returns void
language plpgsql security definer set search_path = '' as $$
declare l config.level := config.caller_level();
begin
  if not exists (select from config.decision d
                 where d.id = p_decision and d.task_id = p_id and d.author = session_user) then
    raise exception 'answer with a decision of your own on this task' using errcode = 'CF002';
  end if;
  update config.task t set status = 'open', owner = null, needs_level = null, question = null,
    updated_at = clock_timestamp()
    where t.id = p_id and t.status = 'waiting' and t.needs_level <= l;
  if not found then
    raise exception 'task % waits for nobody at your level', p_id using errcode = 'CF002';
  end if;
end $$;
comment on function config.task_answer(uuid, uuid) is 'Answers a waiting task with a recorded decision; the task is free to take again.';

create function config.message_send(p_id uuid, p_to text, p_body text, p_task uuid default null, p_reply_to uuid default null)
returns boolean
language plpgsql security definer set search_path = '' as $$
begin
  perform config.caller_level();
  insert into config.message (id, to_agent, body, task_id, reply_to)
    values (p_id, p_to, p_body, p_task, p_reply_to) on conflict (id) do nothing;
  if found then
    return true;
  end if;
  if not exists (select from config.message m where m.id = p_id and m.from_agent = session_user
                 and m.to_agent = p_to and m.body = p_body) then
    raise exception 'message id % is already another message', p_id using errcode = 'CF004';
  end if;
  return false;
end $$;
comment on function config.message_send(uuid, text, text, uuid, uuid) is
  'Sends once. True when new, false when this same message was already sent.';

create function config.message_take(p_limit integer default 20, p_lease interval default '2 minutes')
returns setof config.message
language plpgsql security definer set search_path = '' as $$
declare v_end timestamptz := config.lease_end(p_lease);
begin
  perform config.caller_level();
  return query
    with picked as (
      select m.id from config.message m
        where m.to_agent = session_user and m.read_at is null
          and (m.taken_until is null or m.taken_until <= clock_timestamp())
        order by m.created_at, m.id limit least(greatest(p_limit, 1), 100) for update skip locked
    ), taken as (
      update config.message m set attempt = m.attempt + 1, taken_until = v_end
        from picked where m.id = picked.id returning m.*
    )
    select * from taken order by created_at, id;
end $$;
comment on function config.message_take(integer, interval) is
  'Your unread messages, hidden from your other sessions until the lease runs out. Follow with message_read.';

create function config.message_read(p_id uuid, p_attempt integer) returns boolean
language plpgsql security definer set search_path = '' as $$
begin
  perform config.caller_level();
  -- The attempt alone decides, not the lease: refusing a late mark nobody else holds would show the message twice.
  update config.message m set read_at = clock_timestamp()
    where m.id = p_id and m.to_agent = session_user and m.attempt = p_attempt and m.attempt > 0 and m.read_at is null;
  if found then
    return true;
  end if;
  if not exists (select from config.message m where m.id = p_id and m.to_agent = session_user
                 and m.attempt = p_attempt and m.read_at is not null) then
    raise exception 'message % was taken again or is not yours', p_id using errcode = 'CF001';
  end if;
  return false;
end $$;
comment on function config.message_read(uuid, integer) is 'Marks a taken message read. False when it already was.';

create function config.trial_end(p_slug text, p_outcome text) returns void
language plpgsql security definer set search_path = '' as $$
declare l config.level := config.caller_level();
begin
  update config.trial t set outcome = p_outcome, ended_at = clock_timestamp()
    where t.slug = p_slug and t.outcome is null and p_outcome is not null and (t.author = session_user or l >= 'lead');
  if not found then
    raise exception 'no running trial % that you may end', p_slug using errcode = 'CF002';
  end if;
end $$;
comment on function config.trial_end(text, text) is 'Ends the running trial as kept or taken_back: its author, or a lead and above.';
