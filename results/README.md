Saved runs, loaded with `python -m loaders.load import results/chem.json.gz results/biology.json.gz`.

- `chem.json.gz`: 200 openly licensed chemistry papers from arXiv, read in full.
- `biology.json.gz`: 17 Zenodo preprints on open biology problems (some chosen because they claim a solution, some
  because they do not) and one earlier known solution. These preprints are not peer reviewed. "accepted" means a
  second model found the claim stated and a third could not knock the link down. It does not mean the mathematics
  has been checked.

Both hold titles, addresses, short quotes, statements
and verdicts, no paper text. Each quote remains under its paper's licence, given beside it with the paper's address.
