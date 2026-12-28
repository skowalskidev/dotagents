-- What a merge reads (which check passed, failed or was left open on which commit) is a third store of a project's record. Like a decision
-- it is added by the hook's login alone: a line says which machine wrote it, and a merge goes by that.
alter table config.record drop constraint record_store_check;
alter table config.record add constraint record_store_check check (store in ('decisions', 'obligations', 'receipts'));
comment on column config.record.store is 'decisions: what the human ordered. obligations: open work and its end. receipts: the checks a merge reads.';

create or replace function config.record_add(p_project text, p_store text, p_machine text, p_lines jsonb) returns integer
language plpgsql security definer set search_path = '' as $$
declare v_added integer; v_last bigint;
begin
  if config.caller_level() <> 'human' and p_store in ('decisions', 'receipts') then
    raise exception 'only the hook adds the human''s decisions and the receipts of a merge' using errcode = 'CF003';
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
  'Adds lines ({id, line} each) behind the last one, in the order given; a line that is there already is passed over. How many were new. Decisions and receipts only by the hook.';
