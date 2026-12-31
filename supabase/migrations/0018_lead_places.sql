-- A lead's own place: it names the row it goes before and the lead's reason, so it is never shown as his. His place beats it.

set local lock_timeout = '5s';  -- behind a long read this file gives up and runs again later, it never holds up every reader of the list
alter table config.task add column before_id uuid references config.task on delete set null;
alter table config.task drop constraint task_placed_by_check;
alter table config.task add constraint task_placed_by_check check (placed_by in ('ok', 'move', 'lead'));
comment on column config.task.place is 'A place among its neighbours. `ok`: he agreed to the list shown. `move`: he put this row there himself. `lead`: a lead put it before `before_id`, for the reason in `placed_words`; it counts among the rows put before that one.';
comment on column config.task.before_id is 'The row a lead put this one before. It keeps the place for it after it ended.';

create or replace function config.task_place(p_rows jsonb, p_words text) returns integer
language plpgsql security definer set search_path = '' as $$
declare v_changed integer;
begin
  perform config.caller_level();
  update config.task t set place = (r ->> 'place')::numeric, placed_by = r ->> 'by', placed_at = clock_timestamp(), placed_words = p_words,
      before_id = case when r ->> 'by' = 'lead' then (r ->> 'before')::uuid end, updated_at = clock_timestamp()
    from jsonb_array_elements(p_rows) r where t.id = (r ->> 'id')::uuid and t.status not in ('done', 'dropped')
      and (r ->> 'by' <> 'lead' or t.placed_by is null or t.placed_by = 'lead');
  get diagnostics v_changed = row_count;
  return v_changed;
end $$;
comment on function config.task_place(jsonb, text) is 'Stores places: {id, place, by} for each row of his order that changes, with the words he gave it in; {id, place, by: lead, before} with a lead''s reason, which changes no row he placed.';

create or replace view config.task_ranked with (security_invoker = true) as
with recursive
  picks as (select distinct on (f.project, f.prs[1]) f.project, f.prs[1] as number, f.data from config.fact f where f.kind = 'pick' order by f.project, f.prs[1], f.at desc),
  live as (
    select t.id, t.project, t.ref, t.area, t.title, t.body, t.said, t.member, t.hours_left, t.waits_for, t.blocked_by, t.status, t.owner, t.created_at,
           t.place, t.placed_by, t.placed_at, t.placed_words, t.before_id, case when t.placed_by <> 'lead' then t.place end as his, w.people, w.usd_week, w.worth, w.worth_why, coalesce(t.due, up.due) as due,
           coalesce(nullif(up.ref, ''), up.title) as parent, p.number, p.data as gh, k.data as pick,
           t.status in ('done', 'dropped') as ended
      from config.task t
      left join config.task up on up.id = t.parent
      left join config.task w on w.id = case when t.usd_week is null and up.usd_week is not null then up.id else t.id end
      left join config.pr p on p.project = t.project and t.ref = '#' || p.number
      left join picks k on k.project = p.project and k.number = p.number
      where t.area not in ('start', 'moved') and (t.status not in ('done', 'dropped')
        -- One that a lead's place names still says where that place is, after it ended.
        or t.id in (select l.before_id from config.task l where l.placed_by = 'lead' and l.status not in ('done', 'dropped')))),
  -- Who stands before whom: as written in the task, and as the newest pick says ("waits for #12").
  edge (a, b) as (
    select a.id, b.id from live b join live a on a.id = any (b.blocked_by) and not a.ended and not b.ended
    union
    select a.id, b.id from live b cross join lateral regexp_matches(b.pick ->> 'holds', '#(\d+)', 'g') m join live a on a.project = b.project and a.number::text = m[1]
      where a.id <> b.id and not a.ended and not b.ended),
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
  spots as (select r.*, coalesce(r.his, (select min(o.his) from by_facts o where o.placed_by = 'ok' and not o.ended and o.facts_n > r.facts_n)) as spot from by_facts r),
  settled as (select r.*, row_number() over (order by spot nulls last, his is not null, facts_n) as own_n from spots r),
  -- A row a lead put before another goes there with it; behind it, when he moved that one himself.
  led as (
    select r.*, a.id as before, coalesce(a.own_n, r.own_n) as next_to, case when a.id is null then 0 when a.placed_by = 'move' then 1 else -1 end as side
      from settled r left join settled a on r.placed_by = 'lead' and a.id = r.before_id and a.placed_by is distinct from 'lead')
select row_number() over (order by next_to, side, case when before is not null then place end, own_n) as n,
       row_number() over (order by facts_n) as facts_n, lane, usd_hour, usd_freed, by_when, spot, id, project, ref, area,
       coalesce(nullif(gh ->> 'title', ''), title) as title, body, gh ->> 'url' as url, coalesce(pick ->> 'member', member) as member,
       people, usd_week, worth, worth_why, hours_left, due, parent,
       said, (select h.words from config.fact h where h.id = s.said) as said_words, (select h.at from config.fact h where h.id = s.said) as said_at, (pick ->> 'until')::timestamptz as until,
       coalesce(nullif(waits_for, ''), pick ->> 'holds', pick ->> 'ask', '') as waits_for, pick ->> 'pick' as pick, status, owner, created_at,
       place, placed_by, placed_at, placed_words,
       array(select coalesce(nullif(a.ref, ''), a.title) from edge e join live a on a.id = e.a where e.b = s.id order by 1) as after,
       array(select coalesce(nullif(b.ref, ''), b.title) from edge e join live b on b.id = e.b where e.a = s.id order by 1) as blocks,
       before,
       array(select distinct m[1] from regexp_matches(coalesce(nullif(waits_for, ''), pick ->> 'holds', pick ->> 'ask', ''), '#\d+', 'g') m
         where exists (select from config.pr q where q.project = s.project and '#' || q.number = m[1] and q.state <> 'OPEN')
            or exists (select from config.task q where q.project = s.project and q.ref = m[1] and q.status in ('done', 'dropped'))) as over
  from led s where not ended;
comment on view config.task_ranked is
  'The one list: every open task once, n = 1 goes first. Lane 0 has a date within a day, lane 1 a date within 7 days or money that waits for it, then revenue a week for each hour of work left. A lead can put a row before another; his own place beats all of it. `over`: what its wait names that has ended.';
