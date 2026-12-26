-- The lines of a project's record files (decisions, obligations), whole and in one order for every machine. The files stay
-- each machine's own fast copy; this is the record they are rebuilt from.

create table config.record (
  project    text not null check (project ~ '^[a-z0-9][a-z0-9._/-]{0,199}$'),
  store      text not null check (store in ('decisions', 'obligations')),
  n          bigint not null check (n > 0),
  id         uuid not null,
  machine    text not null check (machine <> ''),
  line       text not null check (line <> ''),
  author     text not null default session_user references config.agent,
  created_at timestamptz not null default now(),
  primary key (project, store, n),
  constraint a_line_is_kept_once unique (project, store, id)
);
comment on table config.record is 'Each line of a project''s record files, once, in one order. Added only through record_add, never changed.';
comment on column config.record.n is 'The place in its file''s order, without gaps: a reader that asks for what comes after its last number misses nothing.';
comment on column config.record.id is 'Made from the line itself, so a second copy of the same line is passed over.';
comment on column config.record.machine is 'Where the line was written.';
alter table config.record enable row level security;

create function config.record_add(p_project text, p_store text, p_machine text, p_lines jsonb) returns integer
language plpgsql security definer set search_path = '' as $$
declare v_added integer; v_last bigint;
begin
  if config.caller_level() <> 'human' and p_store = 'decisions' then
    raise exception 'only the hook adds the human''s decisions' using errcode = 'CF003';
  end if;
  -- One writer at a time for each file: numbers handed out by a sequence can show up out of order, and a reader would pass over the late one.
  perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(p_project || ' ' || p_store, 0));
  select coalesce(max(r.n), 0) into v_last from config.record r where r.project = p_project and r.store = p_store;
  with fresh as (
    select distinct on (l.value ->> 'id') (l.value ->> 'id')::uuid as id, l.value ->> 'line' as line, l.ordinality as at
      from jsonb_array_elements(p_lines) with ordinality l
      where not exists (select from config.record r where r.project = p_project and r.store = p_store and r.id = (l.value ->> 'id')::uuid)
      order by l.value ->> 'id', l.ordinality)
  insert into config.record (project, store, n, id, machine, line, author)
    select p_project, p_store, v_last + row_number() over (order by f.at), f.id, p_machine, f.line, session_user from fresh f;
  get diagnostics v_added = row_count;
  return v_added;
end $$;
comment on function config.record_add(text, text, text, jsonb) is
  'Adds lines ({id, line} each) behind the last one, in the order given; a line that is there already is passed over. How many were new. Decisions only by the hook.';

create function config.record_after(p_project text, p_store text, p_n bigint, p_limit integer default 500)
returns table (n bigint, id uuid, machine text, line text)
language sql stable set search_path = '' as $$
  select r.n, r.id, r.machine, r.line from config.record r
    where r.project = p_project and r.store = p_store and r.n > p_n order by r.n limit least(p_limit, 1000)
$$;
comment on function config.record_after(text, text, bigint, integer) is 'The lines behind a place in the order, at most 1000 at once.';

revoke all on config.record from public;
revoke execute on function config.record_add(text, text, text, jsonb), config.record_after(text, text, bigint, integer) from public;
grant select on config.record to config_agent, config_hook;
create policy everybody_reads on config.record for select to config_agent, config_hook using (true);
grant execute on function config.record_add(text, text, text, jsonb), config.record_after(text, text, bigint, integer) to config_agent, config_hook;
