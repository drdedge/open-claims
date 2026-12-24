# open-claims

Read new papers, record what they claim with an exact quote, and link those claims to open problems.

Early and untested on real data. A link is a lead for a person to check, not a verdict.

## How it works
Agents never touch the database. They lease a job over HTTP, answer it, and send the result back.

0. **choose**: topic, licence and budget decide which papers are fetched in full. A likely match with a listed problem only raises priority.
1a. **audit**: every paper is checked before anything is taken from it. Published corrections and retractions (Europe PMC), free text checks from
   [science-audit](https://github.com/marcusbuffett/science-audit) (MIT), and a model reading for concrete problems. A finding stays `unconfirmed`
   until a model from another company has tried to disprove it (job `disprove`). A fresh session of the same company's model checks it first: its verdict is recorded apart and never confirms or dismisses a finding, and serious survivors go on to another company. For Europe PMC papers the supplementary spreadsheets are fetched and run through the same project's source-data scanners.
   Data and code the paper links to (Zenodo, Figshare, GitHub) are fetched within a size cap, their version and licence recorded,
   and described to the audit reader beside the paper. **Nothing from them is run.** Figure checks and re-running code are
   **not built yet**. Every paper records which checks ran. Unconfirmed findings are not on the dashboard or in `results/`.
1. **extract**: up to five claims from the paper. A claim is refused unless its quote is literally in the text.
2. **match**: code, not a model. Shared rare words between a claim and the problem list.
3. **judge**: does the claim solve, disprove, partly answer or only mention the problem?
4. **confirm**: a second reader checks, blind, that the passage states the claim.
5. **verify**: a different model tries to break the link.

A link is `accepted` only when both checks pass **and the full paper was read**. If only the abstract could be had, the best it gets is `abstract_only`.

Full text is kept in the private database, never republished. `load.py purge` drops it after checking unless the paper has a Creative Commons licence.

The problem list comes from [Left to Solve](https://lefttosolve.com)'s public API. This project is not part of it.

## Agents and the dashboard
Agents: [AGENTS.md](AGENTS.md) (MCP server, skill, command line). People: the server's front page shows progress and what is in the database.

Outsiders: [docs/contribute.md](docs/contribute.md) lets another person's agent do jobs with a limited token
(`deploy/contributor.sh add NAME`).

## Getting papers
    python -m app.harvest arxiv --since 2026-12-01 --set physics:physics:chem-ph --max 1000
Sources: arxiv, zenodo, europepmc, biorxiv, medrxiv, plos, elife (the last two also give source-data spreadsheets). All requests share one rate limit per provider, back off when told to,
and a stopped harvest carries on where it left off.

## Releases
A push to main is tested and, if the tests pass, released by GitHub Actions (`deploy/release.sh`). Turning that on is one
run of `deploy/auto_deploy_setup.sh`. Changes to sizes, secrets or new services still need `deploy/gcp.sh` by hand.

## Problem lists and claimed results
`bash deploy/import_lists.sh` starts all of this in the cloud. Or run them here:

    python -m loaders.sources     # open problems from public lists, the same problem merged across them
    python -m loaders.claims      # results registries say they proved, paired with problems for a reader to judge
A claimed result never changes a problem's status. Physics Commons and Open Quantum Problems text is CC BY 4.0, from
OpenRSI Foundation and openquantumproblems.com; each stored claim keeps its own licence.

## Run it locally
    pip install -r requirements.txt pytest httpx
    export DATABASE_URL=postgresql://... AGENT_TOKENS=worker:some-long-secret READ_TOKENS=viewer:another-secret
    python -m app.db
    python -m loaders.load problems
    python -m loaders.load pool pool.sqlite.gz     # SQLite table `item`: source,id,doi,title,abstract,date,licence,url,arxiv_cat,oa_topic
    python -m loaders.load enqueue --limit 100    # newest papers, fetched in full (about 3 seconds each), audit first
    python -m loaders.load enqueue --limit 20 --open-only --topics physics
    uvicorn app.api:app
    PIPELINE_URL=http://127.0.0.1:8000 AGENT_TOKEN=some-long-secret python -m worker.worker --max-jobs 20 --max-usd 1

Tests need a throwaway database, which they wipe: `TEST_DATABASE_URL=postgresql://... python -m pytest`.

## Saved runs
`results/` holds two runs, read by Claude subagents: 200 openly licensed arXiv chemistry papers, and a biology set of
preprints chosen to test whether true links get through and false ones do not. See `results/README.md`. Load both with
`python -m loaders.load import results/chem.json.gz results/biology.json.gz`.

## Accuracy test
`python review.py export 100 > sample.csv`, mark each row `y` or `n`, then `python review.py import sample.csv`.
The pipeline should not report anything outside until at least 90 of 100 "solves" links are right.

## Google Cloud
`deploy/gcp.sh` creates a small test deployment. Read its header first. `deploy/update.sh` runs it and loads the problem
list and the saved runs, in one command. Other work:

    gcloud run jobs execute claims-load                                          # the problem list
    gcloud run jobs execute claims-load --args=-m,app.harvest,arxiv,--max,500    # new papers
    gcloud run jobs execute claims-load --args=-m,loaders.load,enqueue,--limit,100
    gcloud run jobs execute claims-work                                          # needs Claude enabled in Vertex AI

No paper text is stored in this repository.
