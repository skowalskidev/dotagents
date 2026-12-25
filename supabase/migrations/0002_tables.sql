-- Words, decisions, evidence and readings are only ever added to. Tasks and messages are plain rows with one status.
-- A sender makes the id itself, so sending the same row again after a lost answer adds nothing.

create table config.ask (
  id         uuid primary key default gen_random_uuid(),
  said_at    timestamptz not null,
  words      text not null check (words <> ''),
  session    text not null,
  signature  text not null check (signature <> ''),
  author     text not null default session_user references config.agent,
  created_at timestamptz not null default now()
);
comment on table config.ask is 'The human''s own words, exactly as typed. Only the hook writes them.';

create table config.evidence (
  id         uuid primary key default gen_random_uuid(),
  task_id    uuid,
  commit_sha text not null check (commit_sha ~ '^[0-9a-f]{40}$'),
  check_name text not null check (check_name <> ''),
  result     text not null check (result in ('pass', 'fail')),
  url        text,
  author     text not null default session_user references config.agent,
  created_at timestamptz not null default now(),
  unique (id, commit_sha, result)
);
comment on table config.evidence is 'What one check said about one exact commit. Pictures and videos stay in the pull request.';
comment on column config.evidence.task_id is 'No foreign key: evidence outlives the task when old tasks are cleaned up.';
create index evidence_commit on config.evidence (commit_sha);

create table config.decision (
  id           uuid primary key default gen_random_uuid(),
  kind         text not null default 'choice' check (kind in ('choice', 'merge')),
  context      text not null,
  options      text not null default '',
  choice       text not null check (choice <> ''),
  why          text not null check (why <> ''),
  can_undo     boolean not null,
  certainty    text not null check (certainty in ('sure', 'guess')),
  ask_id       uuid references config.ask,
  task_id      uuid,
  replaces     uuid unique references config.decision,
  evidence_id  uuid references config.evidence,
  commit_sha   text,
  merge_needs  text generated always as (case when kind = 'merge' then 'pass' end) stored,
  level        config.level not null default config.my_level(),
  author       text not null default session_user references config.agent,
  created_at   timestamptz not null default now(),
  constraint human_decision_quotes_an_ask check (level <> 'human' or ask_id is not null),
  constraint merge_names_its_proof check (kind <> 'merge' or (evidence_id is not null and commit_sha is not null)),
  constraint merge_proof_passed_on_that_commit
    foreign key (evidence_id, commit_sha, merge_needs) references config.evidence (id, commit_sha, result)
);
comment on table config.decision is 'What was chosen, why and by whom. Never edited: a new row replaces an old one, once.';
comment on column config.decision.task_id is 'No foreign key: a decision outlives the task when old tasks are cleaned up.';
create index decision_ask on config.decision (ask_id);

create table config.task (
  id          uuid primary key,
  title       text not null check (title <> ''),
  body        text not null default '',
  area        text not null default '',
  priority    smallint not null default 3 check (priority between 1 and 5),
  ask_id      uuid references config.ask,
  status      text not null default 'open' check (status in ('open', 'claimed', 'waiting', 'done', 'dropped')),
  owner       text references config.agent,
  attempt     integer not null default 0,
  lease_until timestamptz,
  not_before  timestamptz not null default now(),
  needs_level config.level,
  question    text,
  outcome     text,
  created_by  text not null default session_user references config.agent,
  created_at  timestamptz not null default now(),
  updated_at  timestamptz not null default now(),
  finished_at timestamptz,
  constraint taken_or_finished_has_an_owner check ((status = 'open') = (owner is null)),
  constraint only_a_claim_has_a_lease check ((status = 'claimed') = (lease_until is not null)),
  constraint waiting_names_who_and_what
    check ((status = 'waiting') = (needs_level is not null) and (needs_level is null) = (question is null)),
  constraint finished_has_time_and_outcome
    check ((status in ('done', 'dropped')) = (finished_at is not null) and (finished_at is null) = (outcome is null))
);
comment on table config.task is 'Open work: one row, one owner, one status. Changed only through the task_ functions.';
comment on column config.task.attempt is 'Goes up with each claim. A result carrying an older number is refused.';
create index task_next on config.task (priority, created_at) where status in ('open', 'claimed');
create index task_ask on config.task (ask_id);

create table config.message (
  id          uuid primary key,
  from_agent  text not null default session_user references config.agent,
  to_agent    text not null references config.agent,
  body        text not null check (body <> ''),
  task_id     uuid,
  reply_to    uuid references config.message on delete set null,
  attempt     integer not null default 0,
  taken_until timestamptz,
  read_at     timestamptz,
  created_at  timestamptz not null default now()
);
comment on table config.message is 'Messages between agents. Answered means another row replies to it. Changed only through the message_ functions.';
create index message_unread on config.message (to_agent, created_at) where read_at is null;
create index message_reply on config.message (reply_to);

create table config.trial (
  slug       text primary key check (slug ~ '^[a-z0-9][a-z0-9-]{2,60}$'),
  commit_sha text not null check (commit_sha ~ '^[0-9a-f]{40}$'),
  ends_at    timestamptz not null,
  outcome    text check (outcome in ('kept', 'taken_back')),
  ended_at   timestamptz,
  author     text not null default session_user references config.agent,
  created_at timestamptz not null default now(),
  check (ends_at > created_at),
  check ((outcome is null) = (ended_at is null))
);
comment on table config.trial is 'Points at a trial file in the repo at one commit. The question, variants and way back live in that file.';
create unique index trial_one_at_a_time on config.trial ((true)) where outcome is null;

create table config.kpi_reading (
  id          uuid primary key default gen_random_uuid(),
  kpi         text not null check (kpi <> ''),
  value       numeric not null,
  cases       integer not null check (cases > 0),
  trial       text references config.trial,
  variant     text,
  measured_at timestamptz not null,
  author      text not null default session_user references config.agent,
  created_at  timestamptz not null default now(),
  check ((trial is null) = (variant is null))
);
comment on table config.kpi_reading is 'One measured value and how many cases it rests on.';
create index kpi_reading_trial on config.kpi_reading (trial);

-- Refuses mistakes by the owner too, whom row rules do not stop.
create function config.refuse_change() returns trigger
language plpgsql set search_path = '' as $$
begin
  raise exception '% on config.% refused: rows are only added', tg_op, tg_table_name using errcode = 'CF003';
end $$;
comment on function config.refuse_change() is 'Trigger: keeps a table append-only.';

create trigger only_added before update or delete or truncate on config.ask
  for each statement execute function config.refuse_change();
create trigger only_added before update or delete or truncate on config.evidence
  for each statement execute function config.refuse_change();
create trigger only_added before update or delete or truncate on config.decision
  for each statement execute function config.refuse_change();
create trigger only_added before update or delete or truncate on config.kpi_reading
  for each statement execute function config.refuse_change();

-- After the insert, so a restore that loads many rows in one statement sees the row being replaced.
create function config.refuse_lower_level() returns trigger
language plpgsql security definer set search_path = '' as $$
begin
  if (select d.level from config.decision d where d.id = new.replaces) > new.level then
    raise exception 'decision % was made at a higher level', new.replaces using errcode = 'CF002';
  end if;
  return null;
end $$;
comment on function config.refuse_lower_level() is 'Trigger: a decision is replaced only from its own level or above.';
create trigger same_level_or_above after insert on config.decision
  for each row when (new.replaces is not null) execute function config.refuse_lower_level();

create view config.decision_now with (security_invoker = true) as
  select d.* from config.decision d
  where not exists (select from config.decision newer where newer.replaces = d.id);
comment on view config.decision_now is 'Decisions that nothing has replaced.';

create view config.ask_open with (security_invoker = true) as
  select a.* from config.ask a
  where exists (select from config.task t where t.ask_id = a.id and t.status not in ('done', 'dropped'))
     or not (exists (select from config.task t where t.ask_id = a.id and t.status = 'done')
          or exists (select from config.decision d where d.ask_id = a.id));
comment on view config.ask_open is
  'Words still owed an outcome: a task is unfinished, or there is neither a finished task nor a decision. Dropping every task leaves the ask open.';
