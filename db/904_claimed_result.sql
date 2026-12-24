create table if not exists claimed_result(    -- something a registry says was proved; nothing here has been checked by us
  source text not null, source_id text not null, title text not null, summary text not null, url text not null,
  refs text[] not null default '{}', licence text not null default '', dated text not null default '',
  seen_at timestamptz not null default now(), primary key(source, source_id));
create table if not exists claim_candidate(   -- a problem a claimed result may bear on, for a reader to judge
  source text not null, source_id text not null, problem_id text not null,
  why text not null check (why in ('cited','alike')), score real not null, primary key(source, source_id, problem_id));
create index if not exists claim_candidate_problem on claim_candidate(problem_id);
