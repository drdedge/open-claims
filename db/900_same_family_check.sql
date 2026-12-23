-- A check by the same company's model that wrote the finding. It never confirms or dismisses a finding,
-- so it is kept apart from the independent check in checker and check_reason.
alter table finding add column if not exists same_family_verdict text;
alter table finding add column if not exists same_family_checker text;
alter table finding add column if not exists same_family_reason text;
