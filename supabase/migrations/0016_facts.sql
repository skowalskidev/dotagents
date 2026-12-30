-- What GitHub says about each pull request: one row, overwritten. GitHub keeps the history, so none is kept here.
create table config.pr (
  project  text not null check (project ~ '^[a-z0-9][a-z0-9._/-]{0,199}$'),
  number   integer not null check (number > 0),
  state    text not null check (state in ('OPEN', 'MERGED', 'CLOSED')),
  head     text not null,
  data     jsonb not null check (jsonb_typeof(data) = 'object'),
  seen_at  timestamptz not null,
  machine  text not null check (machine <> ''),
  primary key (project, number)
);
comment on table config.pr is 'What GitHub said about a pull request at seen_at. One row each, overwritten by a newer reading through pr_put.';
comment on column config.pr.data is 'title, url, draft, checks, conflict, landing, before_after (rows of its text), pictures (links), effect.';
create index pr_open on config.pr (project) where state = 'OPEN';

-- What people and agents said or did. One row when it happens, never changed.
create table config.fact (
  id         uuid primary key,
  kind       text not null check (kind in ('said', 'replied', 'asked', 'pick', 'work', 'about')),
  at         timestamptz not null,
  project    text not null check (project ~ '^[a-z0-9][a-z0-9._/-]{0,199}$'),
  prs        integer[] not null default '{}',
  session    text not null default '',
  machine    text not null check (machine <> ''),
  reply_to   uuid,
  words      text not null default '',
  data       jsonb not null default '{}' check (jsonb_typeof(data) = 'object'),
  author     text not null default session_user references config.agent,
  created_at timestamptz not null default now(),
  constraint words_are_there check (kind not in ('said', 'replied', 'asked') or words <> ''),
  constraint a_pick_is_whole check (kind <> 'pick' or (cardinality(prs) = 1 and (data ->> 'pick') in ('merge', 'wait', 'close', 'his')
    and coalesce(data ->> 'member', '') <> '' and coalesce(data ->> 'why', '') <> '' and coalesce(data ->> 'head', '') <> '')),
  constraint about_names_both check (kind <> 'about' or (reply_to is not null and cardinality(prs) > 0))
);
comment on table config.fact is 'One raw fact, written once by whoever it happened to. No row says open, late or waiting: the reader works that out.';
comment on column config.fact.reply_to is 'said: the reply he answered. replied: the message it answers. asked: the reply it stood in. about: the message it ties to a pull request.';
create index fact_prs on config.fact using gin (prs);
create index fact_reply on config.fact (reply_to) where reply_to is not null;
create trigger only_added before update or delete or truncate on config.fact for each statement execute function config.refuse_change();

alter table config.pr enable row level security;
alter table config.fact enable row level security;
revoke all on config.pr, config.fact from public;
grant select on config.pr, config.fact to config_agent, config_hook;
create policy everybody_reads on config.pr for select to config_agent, config_hook using (true);
create policy everybody_reads on config.fact for select to config_agent, config_hook using (true);
-- His words and the answers come from the hook's login alone; an agent's login cannot write them.
grant insert (id, kind, at, project, prs, session, machine, reply_to, words, data) on config.fact to config_agent, config_hook;
create policy hook_adds on config.fact for insert to config_hook with check (author = session_user);
create policy agent_adds on config.fact for insert to config_agent with check (author = session_user and kind not in ('said', 'replied'));

create function config.pr_put(p_project text, p_machine text, p_rows jsonb, p_all boolean default false) returns json
language plpgsql security definer set search_path = '' as $$
declare v_changed integer; v_left json;
begin
  perform config.caller_level();
  insert into config.pr as old (project, number, state, head, data, seen_at, machine)
    select p_project, (r ->> 'number')::integer, r ->> 'state', r ->> 'head', r -> 'data', (r ->> 'seen_at')::timestamptz, p_machine
      from jsonb_array_elements(p_rows) r order by 2
    on conflict (project, number) do update
      set state = excluded.state, head = excluded.head, seen_at = excluded.seen_at, machine = excluded.machine,
          data = case when old.data = excluded.data then old.data else excluded.data end  -- the same text is not stored a second time
      where old.seen_at < excluded.seen_at;
  get diagnostics v_changed = row_count;
  if p_all then
    select json_agg(p.number order by p.number) into v_left from config.pr p
      where p.project = p_project and p.state = 'OPEN'
        and not exists (select from jsonb_array_elements(p_rows) r where (r ->> 'number')::integer = p.number);
  end if;
  return json_build_object('changed', v_changed, 'left', coalesce(v_left, '[]'));
end $$;
comment on function config.pr_put(text, text, jsonb, boolean) is 'Writes what GitHub said; an older reading never replaces a newer one. With p_all the rows are the whole list of open ones, and `left` names those open here that it lacks: read them once more.';

create function config.overview(p_project text) returns json
language sql stable security invoker set search_path = '' as $$
  with open_pr as materialized (select * from config.pr p where p.project = p_project and p.state = 'OPEN'),
  numbers as materialized (select coalesce(array_agg(number), '{}') as all_open from open_pr),
  named as materialized (select f.* from config.fact f, numbers where f.project = p_project and f.prs && numbers.all_open),
  his as materialized (
    select f.* from named f where f.kind = 'said'
    union select f.* from config.fact f join named a on a.kind = 'about' and f.id = a.reply_to where f.kind = 'said'
    union select f.* from config.fact f join named q on q.kind = 'asked' and f.reply_to = q.reply_to where f.kind = 'said'),
  answers as (select f.* from config.fact f where f.kind = 'replied' and f.reply_to in (select id from his)),
  picks as (select distinct on (f.prs[1]) f.* from named f where f.kind = 'pick' order by f.prs[1], f.at desc)
  select json_build_object(
    'project', p_project, 'at', now(),
    'prs', (select json_agg(json_build_object('number', number, 'head', head, 'seen_at', seen_at, 'data', data) order by number) from open_pr),
    'said', (select json_agg(json_build_object('id', id, 'at', at, 'prs', prs, 'session', session, 'reply_to', reply_to, 'words', words) order by at) from his),
    'replied', (select json_agg(json_build_object('to', reply_to, 'at', at, 'words', words) order by at) from answers),
    'asked', (select json_agg(json_build_object('id', id, 'at', at, 'prs', prs, 'reply', reply_to, 'words', words, 'data', data) order by at) from named where kind = 'asked'),
    'about', (select json_agg(json_build_object('said', reply_to, 'prs', prs)) from named where kind = 'about'),
    'picks', (select json_agg(json_build_object('pr', prs[1], 'at', at, 'by', session, 'machine', machine, 'data', data)) from picks),
    'work', (select json_agg(json_build_object('at', at, 'prs', prs, 'session', session, 'machine', machine, 'data', data) order by at)
             from named where kind = 'work' and at > now() - interval '3 days'))
$$;
comment on function config.overview(text) is 'Every raw fact about the open pull requests of a project, in one answer. It names no group and no state.';
revoke execute on function config.pr_put(text, text, jsonb, boolean), config.overview(text) from public;
grant execute on function config.pr_put(text, text, jsonb, boolean), config.overview(text) to config_agent, config_hook;
