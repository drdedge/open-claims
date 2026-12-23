-- The reader lists candidates; the checker sets how much each one matters. Only the top two levels are surfaced.
alter table finding add column if not exists level text;              -- changes_outcome, undermines_key_figure or minor
alter table finding add column if not exists same_family_level text;
alter table finding add column if not exists script text;             -- the reader's own recomputation; stored, never run by the server
