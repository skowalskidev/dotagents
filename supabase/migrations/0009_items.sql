-- State that changes in place: the work queue, promised results, the ask lists, and notes (plans, return points, reports).
-- One row for each item, so two machines that change different items never meet. Two that change the same item do: each write
-- names the revision it read, and a write on an older one changes nothing and gets the newer row back to merge.

create table config.item (
  id         uuid primary key,
  store      text not null check (store in ('queue', 'promise', 'asklist', 'note')),
  home       text not null check (home <> ''),
  project    text not null default '',
  key        text not null check (key <> ''),
  rev        bigint not null default 1 check (rev > 0),
  n          bigint not null check (n > 0),
  body       jsonb not null check (jsonb_typeof(body) = 'object'),
  gone       boolean not null default false,
  author     text not null default session_user references config.agent,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  constraint one_place_in_the_order unique (store, n)
);
comment on table config.item is 'One queue row, promised result, ask list entry or note. Changed only through item_put, never deleted: gone says it was taken out.';
comment on column config.item.home is 'The machine that works on it. Only that machine starts, alerts on or closes it by itself.';
comment on column config.item.rev is 'Goes up with each change. A write that names an older one is refused and gets this row back.';
comment on column config.item.n is 'The place of its newest change in the store''s order: a reader asks for what comes after its last number.';
create index item_home on config.item (store, home) where not gone;
alter table config.item enable row level security;

create table config.item_was (
  id         uuid not null references config.item,
  rev        bigint not null,
  home       text not null,
  body       jsonb not null,
  gone       boolean not null,
  author     text not null references config.agent,
  written_at timestamptz not null,
  primary key (id, rev)
);
comment on table config.item_was is 'What an item was before each change: the way back. The clean-up takes versions older than 30 days.';
alter table config.item_was enable row level security;

create function config.item_put(p_store text, p_items jsonb) returns jsonb
language plpgsql security definer set search_path = '' as $$
declare v_in record; v_now config.item; v_n bigint; v_out jsonb := '[]';
begin
  perform config.caller_level();
  -- One writer at a time for each store, so the order has no late number that a reader would pass over.
  perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended('item ' || p_store, 0));
  select coalesce(max(i.n), 0) into v_n from config.item i where i.store = p_store;
  for v_in in
    select (e ->> 'id')::uuid as id, e ->> 'home' as home, coalesce(e ->> 'project', '') as project, e ->> 'key' as key,
           coalesce((e ->> 'rev')::bigint, 0) as rev, e -> 'body' as body, coalesce((e ->> 'gone')::boolean, false) as gone
      from jsonb_array_elements(p_items) with ordinality as l(e, at) order by l.at
  loop
    select * into v_now from config.item i where i.id = v_in.id;
    if not found then
      v_n := v_n + 1;
      insert into config.item (id, store, home, project, key, n, body, gone)
        values (v_in.id, p_store, v_in.home, v_in.project, v_in.key, v_n, v_in.body, v_in.gone);
      v_out := v_out || jsonb_build_object('id', v_in.id, 'saved', true, 'rev', 1);
    elsif v_now.store <> p_store then
      raise exception 'item % belongs to the store %', v_in.id, v_now.store using errcode = '22023';
    elsif v_now.body = v_in.body and v_now.home = v_in.home and v_now.gone = v_in.gone then
      v_out := v_out || jsonb_build_object('id', v_in.id, 'saved', true, 'rev', v_now.rev);  -- sent again after a lost answer
    elsif v_now.rev <> v_in.rev then
      v_out := v_out || jsonb_build_object('id', v_in.id, 'saved', false, 'rev', v_now.rev, 'home', v_now.home,
                                           'body', v_now.body, 'gone', v_now.gone);
    else
      insert into config.item_was (id, rev, home, body, gone, author, written_at)
        values (v_now.id, v_now.rev, v_now.home, v_now.body, v_now.gone, v_now.author, v_now.updated_at);
      v_n := v_n + 1;
      update config.item i set home = v_in.home, body = v_in.body, gone = v_in.gone, rev = v_now.rev + 1, n = v_n,
        author = session_user, updated_at = clock_timestamp() where i.id = v_in.id;
      v_out := v_out || jsonb_build_object('id', v_in.id, 'saved', true, 'rev', v_now.rev + 1);
    end if;
  end loop;
  return v_out;
end $$;
comment on function config.item_put(text, jsonb) is
  'Writes items ({id, home, project, key, rev, body, gone} each; rev is the one you read, 0 for a new one). One answer each: saved with its new rev, or not saved with the newer row to merge.';

create function config.item_after(p_store text, p_n bigint, p_limit integer default 500)
returns table (n bigint, id uuid, home text, project text, key text, rev bigint, body jsonb, gone boolean, updated_at timestamptz)
language sql stable set search_path = '' as $$
  select i.n, i.id, i.home, i.project, i.key, i.rev, i.body, i.gone, i.updated_at from config.item i
    where i.store = p_store and i.n > p_n order by i.n limit least(p_limit, 1000)
$$;
comment on function config.item_after(text, bigint, integer) is 'The items changed behind a place in the order, at most 1000 at once. Items that were taken out come too.';

revoke all on config.item, config.item_was from public;
revoke execute on function config.item_put(text, jsonb), config.item_after(text, bigint, integer) from public;
grant select on config.item, config.item_was to config_agent, config_hook;
create policy everybody_reads on config.item for select to config_agent, config_hook using (true);
create policy everybody_reads on config.item_was for select to config_agent, config_hook using (true);
grant execute on function config.item_put(text, jsonb), config.item_after(text, bigint, integer) to config_agent, config_hook;
grant select, delete on config.item_was to config_cleanup;
create policy cleanup_reads on config.item_was for select to config_cleanup using (true);
create policy old_versions_go on config.item_was for delete to config_cleanup using (written_at < now() - interval '30 days');
