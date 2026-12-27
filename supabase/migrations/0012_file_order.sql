-- When a folder is switched on, its file is the record, so the order of its lines counts, also where an earlier trial had sent some of them in
-- another one. They get places below 0, before every line that came by itself; no line changes and none goes.
alter table config.record drop constraint record_n_check;
comment on column config.record.n is 'The place in its file''s order. Below 0: the lines a folder was switched on with, in the order of its file (record_lay). From 1 on without gaps: a reader that asks for what comes after its last number, and looks whether the lowest is still the same, misses nothing.';
comment on table config.record is 'Each line of a project''s record files, once, in one order. Added only through record_add; record_lay changes places, nothing changes a line.';

create function config.record_lay(p_project text, p_store text, p_machine text, p_ids jsonb) returns integer
language plpgsql security definer set search_path = '' as $$
declare v_moved integer; v_low bigint;
begin
  if config.caller_level() <> 'human' then
    raise exception 'only the hook lays out a record' using errcode = 'CF003';
  end if;
  perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(p_project || ' ' || p_store, 0));
  select least(coalesce(min(r.n), 0), 0) into v_low from config.record r where r.project = p_project and r.store = p_store;
  with asked as (
    select i.value::uuid as id, min(i.ordinality) as at from jsonb_array_elements_text(p_ids) with ordinality i group by 1),
  ours as (
    select r.id, row_number() over (order by a.at) as at, count(*) over () as many from asked a
      join config.record r on r.project = p_project and r.store = p_store and r.id = a.id and r.machine = p_machine)
  update config.record r set n = v_low - o.many + o.at - 1 from ours o where r.project = p_project and r.store = p_store and r.id = o.id;
  get diagnostics v_moved = row_count;
  return v_moved;
end $$;
comment on function config.record_lay(text, text, text, jsonb) is
  'Gives this machine''s lines with these ids places before all others, in the order given. How many moved. Only by the hook.';
revoke execute on function config.record_lay(text, text, text, jsonb) from public;
grant execute on function config.record_lay(text, text, text, jsonb) to config_hook;
