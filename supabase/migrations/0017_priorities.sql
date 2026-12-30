-- One ordered list of open work: `task` holds one row for each open item, with the raw facts that say what it is worth. The view `task_ranked`
-- works the order out each time it is read; no number 1 to n is stored. His own place beats what the facts say. This file only adds.

alter table config.task
  add column project    text not null default '',
  add column ref        text not null default '',
  add column said       uuid references config.fact,
  add column parent     uuid references config.task on delete set null,
  add column member     text not null default '',
  add column people     numeric check (people >= 0),
  add column usd_week   numeric,
  add column worth      text check (worth in ('measured', 'guess')),
  add column worth_why  text not null default '',
  add column hours_left numeric check (hours_left > 0),
  add column due        timestamptz,
  add column waits_for  text not null default '',
  add column blocked_by uuid[] not null default '{}',
  add column place      numeric,
  add column placed_by  text check (placed_by in ('ok', 'move')),
  add column placed_at  timestamptz,
  add column placed_words text,
  add constraint a_number_names_its_source check ((usd_week is null) = (worth is null) and (worth is null or worth_why <> '')),
  add constraint a_place_names_his_words check (num_nulls(place, placed_by, placed_at, placed_words) in (0, 4));
comment on column config.task.ref is 'What people call it: `#12` for a pull request, else a short name. One row for each in a project.';
comment on column config.task.said is 'His own message this task comes from, whole and never changed: one message can have many tasks. The title beside it is an agent''s reading.';
comment on column config.task.parent is 'The task this one is a step of. A step without a worth of its own takes its parent''s.';
comment on column config.task.member is 'What a member gets, or he himself, in plain words. For a pull request the newest pick says it.';
comment on column config.task.people is 'How many people a week meet it.';
comment on column config.task.usd_week is 'Revenue a week it brings, or keeps from being lost. Over people it is revenue per user; at the same spend it moves LTV:CAC alike. 0 = none.';
comment on column config.task.worth_why is 'Measured: where the number was read. Guess: what it rests on.';
comment on column config.task.due is 'A date from outside that makes it worthless or costly later, never our own estimate.';
comment on column config.task.waits_for is 'What no machine can speed up: his answer, a review by a store.';
comment on column config.task.place is 'His own place, between those of its neighbours. `ok`: he agreed to the list shown. `move`: he put this row there himself.';
create unique index task_ref on config.task (project, ref) where ref <> '';

-- A pull request is a task from its first reading to its end, whoever reads GitHub: no program has to remember it.
create function config.pr_task() returns trigger
language plpgsql security definer set search_path = '' as $$
declare
  v_id uuid := md5(new.project || ' #' || new.number)::uuid;
  v_who text := (select login from config.agent order by login = session_user desc, member_of = 'config_agent' desc, login limit 1);  -- an admin's write counts too
begin
  if new.state = 'OPEN' then
    insert into config.task (id, project, ref, title, area, created_by)
      values (v_id, new.project, '#' || new.number, coalesce(nullif(new.data ->> 'title', ''), '#' || new.number), 'pull request', v_who)
      on conflict (id) do update set status = 'open', owner = null, outcome = null, finished_at = null, updated_at = clock_timestamp()
        where task.status in ('done', 'dropped');
  else
    update config.task t set status = case new.state when 'MERGED' then 'done' else 'dropped' end, outcome = lower(new.state), owner = v_who,
      lease_until = null, needs_level = null, question = null, finished_at = new.seen_at, updated_at = clock_timestamp()
      where t.id = v_id and t.status not in ('done', 'dropped');
  end if;
  return null;
end $$;
comment on function config.pr_task() is 'Trigger: opens the task of a pull request that GitHub shows as open and ends it when GitHub shows it merged or closed.';
create trigger opens_its_task after insert on config.pr for each row execute function config.pr_task();
create trigger ends_its_task after update of state on config.pr for each row when (old.state <> new.state) execute function config.pr_task();
insert into config.task (id, project, ref, title, area, created_by)
  select md5(p.project || ' #' || p.number)::uuid, p.project, '#' || p.number, coalesce(nullif(p.data ->> 'title', ''), '#' || p.number), 'pull request', a.login
    from config.pr p, (select min(login) as login from config.agent where member_of = 'config_agent') a where p.state = 'OPEN';

create function config.task_set(p_project text, p_ref text, p_facts jsonb) returns config.task
language plpgsql security definer set search_path = '' as $$
declare
  v_task config.task; v_name text; v_first uuid;
  v_own constant text[] := '{title,area,said,member,people,usd_week,worth,worth_why,hours_left,due,waits_for,ask_id}';
begin
  perform config.caller_level();
  select k into v_name from jsonb_object_keys(p_facts) k where k <> all (v_own || '{parent,blocked_by,status,outcome}') limit 1;
  if found then
    raise exception '% is no fact of a task', v_name using errcode = '22023';
  end if;
  if p_facts ? 'title' then
    insert into config.task (id, project, ref, title) values (md5(p_project || ' ' || p_ref)::uuid, p_project, p_ref, p_facts ->> 'title')
      on conflict (project, ref) where ref <> '' do nothing;
  end if;
  select * into v_task from config.task t where t.project = p_project and t.ref = p_ref for update;
  if not found then
    raise exception 'no task % here: a new one needs its title', p_ref using errcode = 'P0002';
  end if;
  v_task := jsonb_populate_record(v_task, (select coalesce(jsonb_object_agg(key, value), '{}') from jsonb_each(p_facts) where key = any (v_own)));
  if p_facts ? 'blocked_by' then
    v_task.blocked_by := '{}';
    for v_name in select jsonb_array_elements_text(p_facts -> 'blocked_by') loop
      select t.id into v_first from config.task t where t.ref = v_name and t.id <> v_task.id order by t.project = p_project desc limit 1;
      if not found then
        raise exception 'no task % that it could wait for', v_name using errcode = 'P0002';
      end if;
      v_task.blocked_by := v_task.blocked_by || v_first;
    end loop;
  end if;
  if p_facts ? 'parent' then
    select t.id into v_task.parent from config.task t where t.ref = p_facts ->> 'parent' and t.id <> v_task.id order by t.project = p_project desc limit 1;
    if not found and p_facts ->> 'parent' is not null then
      raise exception 'no task % that it could be a step of', p_facts ->> 'parent' using errcode = 'P0002';
    end if;
  end if;
  if p_facts ->> 'status' in ('done', 'dropped') then
    v_task.status := p_facts ->> 'status'; v_task.outcome := p_facts ->> 'outcome'; v_task.finished_at := clock_timestamp();
    v_task.owner := session_user; v_task.lease_until := null; v_task.needs_level := null; v_task.question := null;
  elsif p_facts ? 'status' then
    raise exception 'a task ends done or dropped' using errcode = '22023';
  end if;
  update config.task t set title = v_task.title, area = v_task.area, said = v_task.said, parent = v_task.parent, member = v_task.member, people = v_task.people, usd_week = v_task.usd_week, worth = v_task.worth,
      worth_why = v_task.worth_why, hours_left = v_task.hours_left, due = v_task.due, waits_for = v_task.waits_for, ask_id = v_task.ask_id,
      blocked_by = v_task.blocked_by, status = v_task.status, outcome = v_task.outcome, finished_at = v_task.finished_at, owner = v_task.owner,
      lease_until = v_task.lease_until, needs_level = v_task.needs_level, question = v_task.question, updated_at = clock_timestamp()
    where t.id = v_task.id returning * into v_task;
  return v_task;
end $$;
comment on function config.task_set(text, text, jsonb) is
  'Writes the facts named in p_facts and leaves the others. With a title it adds the row when it is new. parent is a ref, blocked_by lists refs; status done or dropped ends it, with outcome.';

create function config.task_place(p_rows jsonb, p_words text) returns integer
language plpgsql security definer set search_path = '' as $$
declare v_changed integer;
begin
  perform config.caller_level();
  update config.task t set place = (r ->> 'place')::numeric, placed_by = r ->> 'by', placed_at = clock_timestamp(), placed_words = p_words, updated_at = clock_timestamp()
    from jsonb_array_elements(p_rows) r where t.id = (r ->> 'id')::uuid and t.status not in ('done', 'dropped');
  get diagnostics v_changed = row_count;
  return v_changed;
end $$;
comment on function config.task_place(jsonb, text) is 'Stores his order: {id, place, by} for each row that changes, with the words he gave it in.';

create view config.task_ranked with (security_invoker = true) as
with recursive
  picks as (select distinct on (f.project, f.prs[1]) f.project, f.prs[1] as number, f.data from config.fact f where f.kind = 'pick' order by f.project, f.prs[1], f.at desc),
  live as (
    select t.id, t.project, t.ref, t.area, t.title, t.body, t.said, t.member, t.hours_left, t.waits_for, t.blocked_by, t.status, t.owner, t.created_at,
           t.place, t.placed_by, t.placed_at, t.placed_words, w.people, w.usd_week, w.worth, w.worth_why, coalesce(t.due, up.due) as due,
           coalesce(nullif(up.ref, ''), up.title) as parent, p.number, p.data as gh, k.data as pick
      from config.task t
      left join config.task up on up.id = t.parent
      left join config.task w on w.id = case when t.usd_week is null and up.usd_week is not null then up.id else t.id end
      left join config.pr p on p.project = t.project and t.ref = '#' || p.number
      left join picks k on k.project = p.project and k.number = p.number
      where t.status not in ('done', 'dropped') and t.area not in ('start', 'moved')),
  -- Who stands before whom: as written in the task, and as the newest pick says ("waits for #12").
  edge (a, b) as (
    select a.id, b.id from live b join live a on a.id = any (b.blocked_by)
    union
    select a.id, b.id from live b cross join lateral regexp_matches(b.pick ->> 'holds', '#(\d+)', 'g') m join live a on a.project = b.project and a.number::text = m[1]
      where a.id <> b.id),
  frees (a, b) as (select a, b from edge union select f.a, e.b from frees f join edge e on e.a = f.b),
  freed as (
    select f.a, sum(l.usd_week) filter (where l.usd_week > 0) as usd, min(l.due) as due from frees f join live l on l.id = f.b where f.a <> f.b group by f.a),
  worked as (
    select l.*, least(l.due, f.due) as by_when, coalesce(f.usd, 0) as usd_freed, (coalesce(l.usd_week, 0) + coalesce(f.usd, 0)) / coalesce(l.hours_left, 4) as usd_hour,
           case when least(l.due, f.due) < now() + interval '1 day' then 0 when f.usd > 0 or least(l.due, f.due) < now() + interval '7 days' then 1 else 2 end as lane
      from live l left join freed f on f.a = l.id),
  by_facts as (
    select w.*, row_number() over (order by lane, case when lane = 0 then by_when end, usd_hour desc, area = 'config-repair', usd_week is null,
                                   people / coalesce(hours_left, 4) desc nulls last, hours_left, created_at, id) as facts_n
      from worked w),
  -- A row without a place of his goes before the first one he agreed to that the facts put behind it. A row he moved by hand draws none along.
  spots as (select r.*, coalesce(r.place, (select min(o.place) from by_facts o where o.placed_by = 'ok' and o.facts_n > r.facts_n)) as spot from by_facts r)
select row_number() over (order by spot nulls last, place is not null, facts_n) as n, facts_n, lane, usd_hour, usd_freed, by_when, spot, id, project, ref, area,
       coalesce(nullif(gh ->> 'title', ''), title) as title, body, gh ->> 'url' as url, coalesce(pick ->> 'member', member) as member,
       people, usd_week, worth, worth_why, hours_left, due, parent,
       said, (select h.words from config.fact h where h.id = s.said) as said_words, (select h.at from config.fact h where h.id = s.said) as said_at, (pick ->> 'until')::timestamptz as until,
       coalesce(nullif(waits_for, ''), pick ->> 'holds', pick ->> 'ask', '') as waits_for, pick ->> 'pick' as pick, status, owner, created_at,
       place, placed_by, placed_at, placed_words,
       array(select coalesce(nullif(a.ref, ''), a.title) from edge e join live a on a.id = e.a where e.b = s.id order by 1) as after,
       array(select coalesce(nullif(b.ref, ''), b.title) from edge e join live b on b.id = e.b where e.a = s.id order by 1) as blocks
  from spots s;
comment on view config.task_ranked is
  'The one list: every open task once, n = 1 goes first. Lane 0 has a date within a day, lane 1 a date within 7 days or money that waits for it, then revenue a week for each hour of work left. His place beats all of it.';

revoke all on config.task_ranked from public;
grant select on config.task_ranked to config_agent, config_hook;
revoke execute on function config.pr_task(), config.task_set(text, text, jsonb), config.task_place(jsonb, text) from public;
grant execute on function config.task_set(text, text, jsonb), config.task_place(jsonb, text) to config_agent;
