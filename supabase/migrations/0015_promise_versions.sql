-- A promised result is checked every few minutes and each check moves a time in it, so keeping what it was before each change stored the
-- whole promise again every time, nearly all of the table. Its older versions are kept no more: the newest one stays in `item`, and the
-- ones written so far stay until the clean-up takes them. Every other store keeps its way back.
create or replace function config.item_put(p_store text, p_items jsonb) returns jsonb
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
      if p_store <> 'promise' then
        insert into config.item_was (id, rev, home, body, gone, author, written_at)
          values (v_now.id, v_now.rev, v_now.home, v_now.body, v_now.gone, v_now.author, v_now.updated_at);
      end if;
      v_n := v_n + 1;
      update config.item i set home = v_in.home, body = v_in.body, gone = v_in.gone, rev = v_now.rev + 1, n = v_n,
        author = session_user, updated_at = clock_timestamp() where i.id = v_in.id;
      v_out := v_out || jsonb_build_object('id', v_in.id, 'saved', true, 'rev', v_now.rev + 1);
    end if;
  end loop;
  return v_out;
end $$;
comment on table config.item_was is 'What an item was before each change: the way back, for every store but promise. The clean-up takes versions older than 30 days.';
