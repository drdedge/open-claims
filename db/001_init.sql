create table if not exists paper(
  id text primary key,                       -- 'arxiv:2406.13451' or 'doi:10.5281/zenodo.1'
  source text not null, doi text, title text not null, date text, licence text, url text,
  topics text[] not null default '{}',       -- arXiv category codes, primary first
  openalex_topic text,
  passage_sha256 text not null,
  fulltext_sha256 text,                      -- set when a loader already holds the full paper
  loaded_at timestamptz not null default now());
alter table paper add column if not exists fulltext_sha256 text;
create table if not exists passage(           -- title+abstract, or the full paper (private; see load.py purge)
  sha256 text primary key, text text not null, level text not null default 'abstract' check (level in ('abstract','full')));
create table if not exists claim(
  sha256 text primary key, paper_id text not null references paper(id), passage_sha256 text not null references passage(sha256),
  start_byte int not null, end_byte int not null, quote text not null, kind text not null check (kind in ('result','open_question')),
  statement text not null, settles_by text not null check (settles_by in ('proof','computation','experiment')),
  reader_model text not null, reader_prompt text not null, created_at timestamptz not null default now());
create table if not exists claim_check(       -- blind second reader; append only
  id bigserial primary key, claim_sha256 text not null references claim(sha256),
  verdict text not null check (verdict in ('stated','not_stated','stated_differently')),
  reader_model text not null, reader_prompt text not null, created_at timestamptz not null default now());
create table if not exists problem(
  id text primary key, kind text not null, title text not null, text text not null, fields text[] not null default '{}',
  url text not null, solved boolean not null default false, loaded_at timestamptz not null default now());
create table if not exists problem_term(problem_id text not null references problem(id) on delete cascade, term text not null,
  primary key(problem_id, term));
create index if not exists problem_term_term on problem_term(term);
create table if not exists term_df(term text primary key, df int not null);
create table if not exists link(
  id bigserial primary key, claim_sha256 text not null references claim(sha256), problem_id text not null references problem(id),
  relation text not null check (relation in ('solves','disproves','weaker','mentions','unrelated')),
  reason text not null, judge_model text not null, match_score real not null, created_at timestamptz not null default now(),
  unique(claim_sha256, problem_id));
create table if not exists link_check(
  id bigserial primary key, link_id bigint not null references link(id), verdict text not null check (verdict in ('agree','reject')),
  reason text not null, model text not null, created_at timestamptz not null default now());
create table if not exists human_label(link_id bigint primary key references link(id), correct boolean not null, note text,
  labelled_at timestamptz not null default now());
create table if not exists job(
  id bigserial primary key, kind text not null check (kind in ('audit','disprove','extract','confirm','judge','verify')),
  key text not null, payload jsonb not null, priority real not null default 0,
  status text not null default 'queued' check (status in ('queued','leased','done','failed')),
  attempts int not null default 0, lease_token text, leased_by text, expires_at timestamptz,
  result jsonb, error text, cost_usd real not null default 0, created_at timestamptz not null default now(), done_at timestamptz,
  unique(kind, key));
alter table job drop constraint if exists job_kind_check;      -- audit arrived after the first databases were made
alter table job add constraint job_kind_check check (kind in ('audit','disprove','extract','confirm','judge','verify'));
create table if not exists finding(           -- what an audit noticed; a lead, not a verdict
  id bigserial primary key, paper_id text not null references paper(id), passage_sha256 text not null references passage(sha256),
  start_byte int, end_byte int, quote text not null default '', category text not null,
  severity text not null check (severity in ('high','medium','low')), explanation text not null, detector text not null,
  status text not null default 'unconfirmed' check (status in ('unconfirmed','confirmed','dismissed')), checker text, check_reason text,
  created_at timestamptz not null default now(), unique(paper_id, detector, category, quote));
create table if not exists audit_run(         -- which checks ran: "no findings" is not the same as a sound paper
  paper_id text not null references paper(id), check_name text not null, outcome text not null,
  created_at timestamptz not null default now(), primary key(paper_id, check_name));
create table if not exists dataset(           -- data or code a paper points to; described, never run
  paper_id text not null references paper(id), url text not null, version text not null default '', licence text not null default '',
  bytes bigint not null default 0, status text not null, inventory text not null default '',
  created_at timestamptz not null default now(), primary key(paper_id, url));
-- where each paper is in the stream, and when it got there
alter table paper add column if not exists state text not null default 'collected';
alter table paper add column if not exists state_reason text not null default '';
alter table paper add column if not exists state_at timestamptz not null default now();
create table if not exists paper_state(paper_id text not null references paper(id) on delete cascade, state text not null,
  at timestamptz not null default now());
create or replace function note_state() returns trigger language plpgsql as $$
begin
  if tg_op = 'INSERT' or new.state is distinct from old.state then insert into paper_state values(new.id, new.state); end if;
  return null;
end $$;
drop trigger if exists paper_state_note on paper;
create trigger paper_state_note after insert or update of state on paper for each row execute function note_state();
create table if not exists source_total(      -- how much the source itself holds, and when that was read
  source text primary key, total bigint not null, as_of date not null, note text not null default '');
create table if not exists repair_done(name text primary key);     -- one-off repairs already made
with first as (insert into repair_done values('requeue-disprove-1') on conflict do nothing returning 1)
update job set status='queued', attempts=0, error=null, lease_token=null            -- GPT was handed GPT findings and could not answer
  where kind='disprove' and status in ('queued','failed') and exists(select 1 from first);
create table if not exists provider_gate(provider text primary key, next_at timestamptz not null);
create table if not exists harvest_state(key text primary key, token text, done boolean not null default false);
create table if not exists spend(month text primary key, usd double precision not null default 0);
create index if not exists job_next on job(kind, priority desc, id) where status in ('queued','leased');
create table if not exists event(seq bigserial primary key, at timestamptz not null default now(), kind text not null, ref text not null, data jsonb not null default '{}');
create or replace view link_status as
 select l.*, case
   when l.relation in ('mentions','unrelated') then 'not_a_result'
   when exists(select 1 from link_check v where v.link_id=l.id and v.verdict='reject')
     or exists(select 1 from claim_check c where c.claim_sha256=l.claim_sha256 and c.verdict<>'stated') then 'rejected'
   else case when not exists(select 1 from claim_check c where c.claim_sha256=l.claim_sha256) or not exists(select 1 from link_check v where v.link_id=l.id) then 'pending'
     when (select s.level from claim c join passage s on s.sha256=c.passage_sha256 where c.sha256=l.claim_sha256)='full' then 'accepted'
     else 'abstract_only' end end as status      -- an abstract can shortlist a paper but never settles a match
 from link l;
