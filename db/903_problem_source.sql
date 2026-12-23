create table if not exists problem_source(     -- where each problem is listed; one problem can be on several lists
  source text not null, source_id text not null, problem_id text not null, title text not null, url text not null,
  status text not null, seen_at timestamptz not null default now(), primary key(source, source_id));
create index if not exists problem_source_problem on problem_source(problem_id);
