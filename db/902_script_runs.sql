-- what happened when the reader's script was run in the sandbox
alter table finding add column if not exists script_outcome text;   -- ran, error, too long
alter table finding add column if not exists script_output text;
