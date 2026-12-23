"""Wave 18. JATS screening only. Source adjudication is a separate manual step."""

import concurrent.futures
import gzip
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
import threading
import time
from collections import Counter
from fractions import Fraction as Q
from itertools import pairwise, product
from pathlib import Path

import numpy as np
import requests
from lxml import etree as ET
from scipy import stats
from scipy.special import stdtr

OUT = Path("data/sweeps/statcheck_continuous_w18")
PMC = re.compile(r"PMC\d+", re.IGNORECASE)
S3 = "https://pmc-oa-opendata.s3.amazonaws.com/"
TOPICS = {
    "Psychiatry": "depression[ti] OR schizophrenia[ti] OR anxiety[ti]",
    "Pain": "pain[ti] OR analgesia[ti]",
    "Neurology": "Alzheimer*[ti] OR dementia[ti] OR Parkinson*[ti] OR stroke[ti]",
    "Cardiology": '"heart failure"[ti] OR coronary[ti] OR myocardial[ti]',
    "Oncology": "cancer[ti] OR carcinoma[ti] OR lymphoma[ti]",
}
cross_lock = threading.Lock()


def files():
    return sorted(
        f
        for f in Path("data").rglob("*")
        if f.name.lower().endswith(
            (".xml", ".nxml", ".jats", ".xml.gz", ".jats.gz", ".nxml.gz")
        )
        and OUT not in f.parents
    )


def xml_bytes(f):
    b = f.read_bytes()
    return gzip.decompress(b) if b.startswith(b"\x1f\x8b") else b


def prior_ids():
    known = {
        m.upper()
        for d, _, fs in os.walk("data")
        for m in PMC.findall(d + " " + " ".join(fs))
    }
    for f in files():
        b = xml_bytes(f)[:30000]
        for idtype, token in re.findall(
            rb"""<article-id[^>]*pub-id-type=['"](doi|pmc|pmcid|pmcaid)['"][^>]*>([^<]+)""",
            b,
        ):
            val = token.decode(errors="ignore").strip()
            known.add(
                val.lower()
                if idtype == b"doi"
                else "PMC" + val.upper().removeprefix("PMC")
            )
    return known


def sha(b):
    return hashlib.sha256(b).hexdigest()


def save(name, x):
    (OUT / name).write_text(
        json.dumps(x, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    )


def fetch(url, **params):
    for attempt in range(4):
        try:
            r = requests.get(url, params=params, timeout=25)
            r.raise_for_status()
            return r
        except requests.RequestException as e:
            if attempt == 3 or (
                e.response is not None and e.response.status_code in (403, 404)
            ):
                raise
            time.sleep(2**attempt)


def eutils(method, **params):
    time.sleep(0.45)
    return fetch(
        f"https://eutils.ncbi.nlm.nih.gov/entrez/eutils/{method}.fcgi",
        db="pubmed",
        retmode="json",
        **params,
    ).json()


def parse(b):
    return ET.fromstring(b, ET.XMLParser(resolve_entities=False, no_network=True))


def plain(e):
    return " ".join("".join(e.itertext()).split()) if e is not None else ""


def download(r):
    try:
        version = r["pmcid"] + ".1"
        url = S3 + version + "/" + version + ".xml"
        b = fetch(url).content
        root = parse(b)
        if root.get("article-type") != "research-article" or not root.findall("body"):
            return
        ids = {
            a.get("pub-id-type"): plain(a).lower()
            for a in root.findall("front/article-meta/article-id")
        }
        if ids.get("doi") != r["doi"].lower() or ids.get("pmid") != r["pmid"]:
            return
        with cross_lock:
            time.sleep(0.65)
            cr = fetch("https://api.crossref.org/works/" + r["doi"]).json()["message"]
        if cr["DOI"].lower() != r["doi"].lower() or cr["is-referenced-by-count"] < 40:
            return
        return dict(
            r,
            url=url,
            sha256=sha(b),
            citations=cr["is-referenced-by-count"],
            indexed=cr["indexed"]["date-time"],
        ), b
    except (requests.RequestException, ET.Error, KeyError, ValueError) as e:
        print(r["pmcid"], str(e)[:140], flush=True)


def discover():
    OUT.mkdir(exist_ok=True)
    dest = OUT / "fresh"
    dest.mkdir(exist_ok=True)
    prior = OUT / "prior.json"
    if not prior.exists():
        known = prior_ids()
        with sqlite3.connect("file:audit.db?mode=ro", uri=True) as c:
            for field, t in [
                ("pmcid", "papers"),
                ("pmcid", "mission_queue"),
                ("paper_id", "scanner_hits"),
            ]:
                for key, doi in c.execute(f"select {field},doi from {t}"):
                    known.update(PMC.findall(str(key).upper()))
                    if doi:
                        known.add(doi.lower())
        save("prior.json", sorted(known))
    known = set(json.loads(prior.read_text()))
    selected = [json.loads(f.read_text()) for f in sorted(dest.glob("*/metadata.json"))]
    for r in selected + [
        json.loads(f.read_text()) for f in OUT.glob("excluded/*/metadata.json")
    ]:
        known.update([r["pmcid"], r["doi"].lower()])
    for goal in (16, 80):
        for topic, query in TOPICS.items():

            def enough(topic=topic, goal=goal):
                return (
                    len(selected) >= 80
                    or sum(x["topic"] == topic for x in selected) >= goal
                )

            if enough():
                continue
            term = f'({query}) AND (randomized[ti] OR randomised[ti]) AND randomized controlled trial[pt] AND "pubmed pmc"[sb] AND 2005:2021[dp]'
            ids = eutils("esearch", term=term, retmax=1200, sort="relevance")[
                "esearchresult"
            ]["idlist"]
            print(topic, len(ids), flush=True)
            for start in range(0, len(ids), 80):
                if enough():
                    break
                batch = ids[start : start + 80]
                info = eutils("esummary", id=",".join(batch))["result"]
                records = []
                for uid in batch:
                    meta = info[uid]
                    a = {d["idtype"]: d["value"] for d in meta["articleids"]}
                    if (
                        a.get("pmc")
                        and a["pmc"] not in known
                        and a.get("doi")
                        and a["doi"].lower() not in known
                        and "Randomized Controlled Trial" in meta["pubtype"]
                        and not re.search(
                            r"protocol|secondary analysis|post.hoc|pooled analysis|substudy|systematic review|meta.analysis|pilot study|subgroup analysis",
                            meta["title"],
                            re.IGNORECASE,
                        )
                        and not re.search(r"Retract|Erratum", str(meta["pubtype"]))
                    ):
                        records.append(
                            {
                                "pmid": uid,
                                "pmcid": a["pmc"],
                                "doi": a["doi"],
                                "title": meta["title"],
                                "topic": topic,
                                "query": term,
                                "journal": meta["source"],
                                "year": meta["pubdate"][:4],
                                "pubtype": meta["pubtype"],
                            }
                        )
                links = {}
                for i in range(0, len(records), 30):
                    data = eutils(
                        "elink",
                        dbfrom="pubmed",
                        linkname="pubmed_pubmed_citedin",
                        id=[x["pmid"] for x in records[i : i + 30]],
                    )
                    for link in data["linksets"]:
                        links[link["ids"][0]] = sum(
                            len(d["links"]) for d in link.get("linksetdbs", [])
                        )
                for r in records:
                    r["citedin"] = links.get(r["pmid"], 0)
                candidates = sorted(
                    [r for r in records if r["citedin"] >= 12],
                    key=lambda r: -r["citedin"],
                )
                print(start, len(records), len(candidates), flush=True)
                with concurrent.futures.ThreadPoolExecutor(4) as pool:
                    for i in range(0, len(candidates), 5):
                        if enough():
                            break
                        for result in pool.map(download, candidates[i : i + 5]):
                            if not result:
                                continue
                            r, b = result
                            if r["pmcid"] in known or r["doi"].lower() in known:
                                continue
                            folder = dest / r["pmcid"]
                            folder.mkdir(exist_ok=True)
                            (folder / Path(r["url"]).name).write_bytes(b)
                            save(folder.relative_to(OUT) / "metadata.json", r)
                            known.update([r["pmcid"], r["doi"].lower()])
                            selected.append(r)
                            print(len(selected), r["pmcid"], r["citations"], flush=True)
                            if enough():
                                break
    save("discovery.json", sorted(selected, key=lambda r: r["pmcid"]))


def grid(table):
    """Logical 1-based coordinates after expanding JATS spans, retaining source rows."""
    cells = {}
    head = 0
    rows = table.findall(".//tr")
    for i, row in enumerate(rows):
        col = 0
        if row.getparent().tag == "thead" or all(x.tag == "th" for x in row):
            head = i + 1
        for x in row:
            if x.tag not in ("th", "td"):
                continue
            while (i, col) in cells:
                col += 1
            value = plain(x)
            try:
                h, w = int(x.get("rowspan", "1")), int(x.get("colspan", "1"))
            except ValueError:
                return [], 0
            if not (1 <= w <= 128 and 1 <= h <= len(rows) and col + w <= 256):
                return [], 0
            for y in range(i, i + h):
                for z in range(col, col + w):
                    if (y, z) in cells:
                        return [], 0
                    cells[y, z] = value
            col += w
    size = max((z + 1 for _, z in cells), default=0)
    if any((i, z) not in cells for i in range(head) for z in range(size)):
        return [], 0
    return [
        [cells.get((i, z), "") for z in range(size)] for i in range(len(rows))
    ], head


def norm(s):
    return " ".join(s.translate(str.maketrans("−–—‐‑﹣＝＜＞", "------=<>")).split())


def prose(p):
    yield p.text or ""
    for child in p:
        if child.tag in {"p", "table-wrap", "fig", "table", "list", "boxed-text"}:
            yield " | "
        else:
            yield from prose(child)
        yield child.tail or ""


def extract(r):
    if r.tag.startswith("{"):
        ns = r.tag.split("}")[0] + "}"
        for e in r.iter():
            if isinstance(e.tag, str):
                e.tag = e.tag.removeprefix(ns)
    ids = {
        x.get("pub-id-type"): plain(x)
        for x in r.findall("front/article-meta/article-id")
    }
    pid = ids.get("pmc") or ids.get("pmcid") or ids.get("pmcaid", "")
    if pid.isdigit():
        pid = "PMC" + pid
    tree = r.getroottree()
    tables = []
    for table in r.iter("table"):
        wrap = next(table.iterancestors("table-wrap"), table)
        ctx = " ".join(
            plain(wrap.find(tag)) for tag in ("label", "caption", "table-wrap-foot")
        )
        rows, head = grid(table)
        tables.append(
            {
                "xpath": tree.getpath(table),
                "id": wrap.get("id"),
                "ctx": norm(ctx),
                "merged": any(
                    c.get("rowspan", "1") != "1" for c in table.findall(".//tbody//td")
                ),
                "rows": rows,
                "head": head,
            }
        )
    paras = []
    for p in r.iter("p", "title", "abstract", "caption", "list-item", "statement"):
        if (
            p.tag != "p" and next(p.iterdescendants("p", "table"), None) is not None
        ) or next(p.iterancestors("td", "th", "ref-list"), None) is not None:
            continue
        s = norm("".join(prose(p)))
        if re.search(r"[pP]\s*[=<>≤≥]", s):
            wrap = next(p.iterancestors("table-wrap", "fig"), None)
            context = (
                " ".join(
                    plain(wrap.find(tag)) for tag in ("caption", "table-wrap-foot")
                )
                if wrap is not None
                else ""
            )
            paras.append((tree.getpath(p), s, context))
    return {
        "pid": pid,
        "doi": ids.get("doi", "").lower(),
        "pmid": ids.get("pmid"),
        "title": plain(r.find(".//article-title")),
        "tables": tables,
        "paras": paras,
    }


def read_file(path):
    e = {"path": path}
    try:
        b = xml_bytes(Path(path))
        e["sha256"] = sha(b)
        root = parse(b)
        tag = ET.QName(root).localname
        if tag not in ("article", "pmc-articleset"):
            return dict(e, status="other:" + tag), []
        docs = [
            extract(r)
            for r in ([root] if tag == "article" else root.findall("{*}article"))
        ]
        return dict(e, status="article", ids=[a["pid"] for a in docs]), docs
    except (ET.Error, OSError, EOFError, ValueError) as exc:
        return dict(e, status="error", error=str(exc)[:180]), []


def read(name):
    return json.loads((OUT / (name + ".json")).read_text())


def prepare(part, replay=False, frozen=False):
    start = time.time()
    paths = (
        [e["path"] for e in read(part)]
        if replay or frozen
        else [
            str(f)
            for f in (files() if part == "cache" else sorted(OUT.glob("fresh/*/*.xml")))
        ]
    )
    seen = set()
    ids = set()
    tables = docs = 0
    inv = []
    h = hashlib.sha256()
    name = part + ("-replay" if replay else "")
    with (
        concurrent.futures.ProcessPoolExecutor(6) as pool,
        gzip.open(OUT / (name + ".gz"), "wb", compresslevel=2) as out,
    ):
        for e, articles in pool.map(read_file, paths, chunksize=15):
            inv.append(e)
            if e["status"] != "article":
                continue
            if e["sha256"] in seen:
                e["status"] = "duplicate"
                continue
            seen.add(e["sha256"])
            for a in articles:
                docs += 1
                ids.add(a["pid"] or a["doi"] or e["sha256"])
                tables += len(a["tables"])
                line = (
                    json.dumps(
                        dict(a, path=e["path"], sha256=e["sha256"]),
                        ensure_ascii=False,
                        sort_keys=True,
                    ).encode()
                    + b"\n"
                )
                h.update(line)
                out.write(line)
    stats = {
        "start": start,
        "seconds": time.time() - start,
        "status": Counter(e["status"] for e in inv),
        "papers": len(ids),
        "documents": docs,
        "tables": tables,
        "sha256": h.hexdigest(),
    }
    save(name + "-stats.json", stats)
    print(stats)
    if replay:
        assert inv == read(part) and read(part + "-stats")["sha256"] == h.hexdigest()
    else:
        save(part + ".json", inv)


NUM = r"(?:\d{1,9}(?:\.\d{1,10})?|\.\d{1,10})"
OP = r"(?:<=|>=|[=<>≤≥])"
BAD = r"kolmogorov|smirnov|voxels|peak mni|normality|bonfer|holm\b|hochberg|benjamini|false.discovery|\bfdr\b|tukey|dunnett|permut|bootstrap|greenhouse|geisser|huynh|feldt|sphericity|multiplic|adjust|corrected|correction|post.hoc|sidak|scheff|monte carlo|one.(?:tailed|sided)|exact test|spearman|kendall|fisher.s exact"
MISSING = r"\bsubgroup|\bsubsets?|\bsuccessful |\bfor .*population|\b(?:female|male|men|women)$|missing|imput|incomplete|available (?:case|data)|unknown|subset|denominator|exclud|not (?:available|recorded)|lost to follow|weighted|median|interquartile|\biqr\b|\bsem\b|\bse\b|standard error|geometric|least.square|transformed|logarith|log[- ]|\bpaired\b|matched|crossover|cross.over|repeated measures|cluster|within.group|within.arm"
BAD2 = r"ancova|anova|covariat|regression|mixed.effect|non.parametric|nonparametric|mann|whitney|wilcoxon|kruskal|rank|friedman|interaction|trend|baseline.change|model|generalized|longitudinal|multivaria|\bgee\b"
STAT = rf"(?<![\w.])(?:(t|r|f|χ\s*(?:²|\^?2)|chi[- ]?square[d]?|x²)\s*\(\s*(\d{{1,7}})\s*(?:[,;]\s*(\d{{1,7}})\s*)?\)|(z))\s*=\s*([+-]?{NUM})\s*[,;:]?\s*\bP\s*({OP})\s*({NUM})(?![\w×]|\.\d|\s*[×x]\s*10)"
RX = re.compile(STAT, re.IGNORECASE)


def rounded(token):
    v = Q(token)
    e = Q(1, 2 * 10 ** len(token.partition(".")[2]))
    return v - e, v + e


def printed(op, token):
    p = Q(token)
    if not 0 <= p <= 1:
        return None
    if op in ("<", "≤", "<="):
        return (Q(0), p) if p > 0 else None
    if op in (">", "≥", ">="):
        return p, Q(1)
    l, h = rounded(token)
    return max(Q(0), l), min(Q(1), h)


def abs_bounds(l, h):
    return max(l, -h, 0), max(abs(l), abs(h))


def statcheck(s, context="", counts=None):
    if not re.search(r"[pP]\s*[=<>≤≥]", s):
        return
    for m in RX.finditer(norm(s)):
        k, d, e, z, x, op, y = m.groups()
        k = (k or z).lower()
        if k not in ("t", "r", "f", "z"):
            k = "chi2"
        if (
            bool(e) != (k == "f")
            or d == "0"
            or e == "0"
            or re.search(BAD, s + " " + context, re.IGNORECASE)
        ):
            continue
        df = [int(i) for i in (d, e) if i]
        if 0 in df:
            continue
        interval = printed(op, y)
        if interval is None:
            continue
        l, h = rounded(x)
        if k in ("chi2", "f"):
            if Q(x) < 0:
                continue
            l = max(l, 0)
            sf = stats.f.sf if k == "f" else stats.chi2.sf

            def tail(v, sf=sf, df=df):
                return float(sf(float(v), *df))

            one = two = [tail(h), tail(l)]
            center = tail(Q(x))
        else:
            if k == "r":
                if abs(Q(x)) > 1:
                    continue
                l, h = max(-1, l), min(1, h)

            def tail(v, k=k, df=df):
                if k == "z":
                    return float(stats.norm.sf(float(v)))
                if k == "r":
                    if v == 1:
                        return 0.0
                    v = math.sqrt(df[0] * v * v / (1 - v * v))
                return float(stats.t.sf(float(v), df[0]))

            a, b = abs_bounds(l, h)
            one = [tail(b), tail(a)]
            two = [2 * v for v in one]
            center = 2 * tail(abs(Q(x)))
        if counts is not None:
            counts["P1_" + k] += 1
        lo, hi = interval
        if ((hi < Q(1, 20) or (hi == Q(1, 20) and op == "<")) and one[0] >= 0.1) or (
            lo >= Q(1, 10) and two[1] <= 0.01
        ):
            yield {
                "rule": "P1",
                "test": k,
                "df": df,
                "span": m.span(),
                "match": m.group(),
                "stat": list(map(float, (l, h))),
                "printed": list(map(float, interval)),
                "one": one,
                "two": two,
                "center": center,
            }


def welch_df(a, b, n, m):
    q = a / (a + b)
    return 1 / (q * q / (n - 1) + (1 - q) ** 2 / (m - 1))


def welch_extreme(a, b, n, m, difference, upper):
    """Optimize over r = a/b, where a,b are squared standard errors.

    At fixed r the p-extreme uses the largest (smallest) feasible a+b.
    This is a monotone edge on either side of the corresponding corner.
    Split there and at the Satterthwaite maximum. Both df and variance
    have extrema at the ends of each segment, possibly at opposite ends.
    Refine until the outer bound and an attainable p differ by <= 1e-12.
    """
    if not difference:
        return 1.0
    j = int(upper)
    r0, r1 = a[0] / b[1], a[1] / b[0]
    points = {r0, r1, a[j] / b[j], max(r0, min(r1, Q(n - 1, m - 1)))}
    r = np.array(sorted(map(float, points)))
    choose = np.maximum if upper else np.minimum
    opposite = np.minimum if upper else np.maximum

    def values(x):
        v = opposite(float(a[j]) * (1 + 1 / x), float(b[j]) * (1 + x))
        df = (1 + x) ** 2 / (x * x / (n - 1) + 1 / (m - 1))
        return v, df

    def prob(v, d):
        return 2 * stdtr(d, -float(difference) / np.sqrt(v))

    best = choose.reduce(prob(*values(r)))
    left, right = r[:-1], r[1:]
    while True:
        (v, d), (w, e) = values(left), values(right)
        bounds = prob(choose(v, w), opposite(d, e))
        outer = choose(best, choose.reduce(bounds))
        if abs(outer - best) <= 1e-12:
            return float(outer)
        keep = choose(bounds, best) != best
        left, right = left[keep], right[keep]
        mid = (left + right) / 2
        if np.any((left == mid) | (right == mid)):
            return float(outer)
        best = choose(best, choose.reduce(prob(*values(mid))))
        left, right = np.concatenate([left, mid]), np.concatenate([mid, right])


def two_sample(ns, pairs, *, refine=True):
    """Enclose Welch p via variance and Satterthwaite df extrema.
    Include the interior maximum of df when attainable. Correlation between
    t and df can only narrow the resulting conservative enclosure.
    """
    n, m = ns
    (u, s), (v, t) = pairs
    x, y = rounded(u), rounded(v)
    dif = abs_bounds(x[0] - y[1], x[1] - y[0])
    ans = {}
    for sem in (False, True):
        # Squared SE of each mean, exact rationals
        a, b = [
            [w * w / (1 if sem else size) for w in (*rounded(sd), Q(sd))]
            for sd, size in [(s, n), (t, m)]
        ]
        for welch in (False, True):
            if welch:
                var = [i + j for i, j in zip(a, b)]
                dfs = [welch_df(a[0], b[1], n, m), welch_df(a[1], b[0], n, m)]
                if a[0] * (m - 1) <= b[1] * (n - 1) and a[1] * (m - 1) >= b[0] * (
                    n - 1
                ):
                    dfs.append(n + m - 2)
                df = welch_df(a[2], b[2], n, m)
            else:
                var = [
                    (n * (n - 1) * i + m * (m - 1) * j)
                    * (n + m)
                    / (n * m * (n + m - 2))
                    for i, j in zip(a, b)
                ]
                df = n + m - 2
                dfs = [df]
            low = math.sqrt(dif[0] ** 2 / var[1])
            high = math.sqrt(dif[1] ** 2 / var[0])
            mid = math.sqrt((Q(u) - Q(v)) ** 2 / var[2])

            def p(x, d):
                return float(2 * stdtr(float(d), -x))

            name = ("Welch" if welch else "Student") + ("-SEM" if sem else "-SD")
            ans[name] = {
                "t": [low, high],
                "df": [float(min(dfs)), float(max(dfs))],
                "p": [p(high, max(dfs)), p(low, min(dfs))],
                "center": p(mid, df),
            }
            if welch and refine:
                ans[name]["p"] = [
                    welch_extreme(a, b, n, m, dif[1], False),
                    welch_extreme(a, b, n, m, dif[0], True),
                ]
    return ans


def pooled(ns, pairs, total):
    N = sum(ns)
    means, sds = zip(*pairs)
    a, b = zip(*(rounded(x) for x in means))

    def avg(vals):
        return sum(n * x for n, x in zip(ns, vals)) / N

    l, h = avg(a), avg(b)
    L, H = rounded(total[0])
    if l > H or h < L:
        yield {
            "rule": "P3a",
            "bounds": [float(l), float(h)],
            "printed": list(map(float, (L, H))),
            "gap": float(max(l - H, L - h)),
            "center": float(avg(list(map(Q, means)))),
        }

    # Minimize sum n_i dist(c, interval_i)^2 piecewise on its breakpoints.
    def ss(xs):
        mu = avg(xs)
        return sum(n * (x - mu) ** 2 for n, x in zip(ns, xs))

    points = sorted(set(a + b))
    for left, right in pairwise(points):
        mid = (left + right) / 2
        active = [
            (n, min(max(mid, x), y)) for n, x, y in zip(ns, a, b) if not x <= mid <= y
        ]
        c = sum(n * z for n, z in active) / sum(n for n, _ in active) if active else mid
        if left <= c <= right:
            minimum = ss([min(max(c, x), y) for x, y in zip(a, b)])
            break
    else:
        raise ArithmeticError("no variance minimum")
    maximum = max(map(ss, product(*zip(a, b))))
    lo = (
        minimum + sum((n - 1) * max(0, rounded(s)[0]) ** 2 for n, s in zip(ns, sds))
    ) / N
    hi = (maximum + sum(n * rounded(s)[1] ** 2 for n, s in zip(ns, sds))) / (N - 1)
    L, H = rounded(total[1])
    L = max(0, L)
    # Require >10% measured against the larger SD, or >0.5 absolute.
    if (
        lo > (H + Q(1, 2)) ** 2
        or lo * 81 > 100 * H**2
        or (L > Q(1, 2) and hi < (L - Q(1, 2)) ** 2)
        or hi * 100 < 81 * L**2
    ):
        center = math.sqrt(
            (
                ss(list(map(Q, means)))
                + sum((n - 1) * Q(s) ** 2 for n, s in zip(ns, sds))
            )
            / (N - 1)
        )
        yield {
            "rule": "P3b",
            "bounds": [math.sqrt(lo), math.sqrt(hi)],
            "printed": list(map(float, (L, H))),
            "gap": max(math.sqrt(lo) - float(H), float(L) - math.sqrt(hi)),
            "center": center,
            "variance_exact": [str(lo), str(hi)],
        }


SIZE = r"\bn\s*[:=]\s*(\d{1,3}(?:[, ]\d{3})+|\d{1,7})(?![\d.,-]|\s*[-–\d])"
SD = r"\b(?:s\.?\s*d\.?|standard deviations?)\b"
PAIR = rf"([+-]?{NUM})\s*±\s*({NUM})"
PHEAD = r"p(?:[ -]?values?)?\s*[*†‡]?"


def screen_table(t, counts):
    rows = t["rows"]
    if not rows:
        return
    head = t["head"] or 1
    headers = [norm(" ".join(dict.fromkeys(col))) for col in zip(*rows[:head])]
    ctx = norm(t["ctx"] + " " + " ".join(headers))
    pc = [i for i, s in enumerate(headers) if re.fullmatch(PHEAD, s, re.IGNORECASE)]
    tests = [
        i
        for i, s in enumerate(headers)
        if re.fullmatch(
            r"(?:[trf]|χ²|χ2|x²)\s*\(\d+(?:\s*,\s*\d+)?\)|z", s, re.IGNORECASE
        )
    ]

    def loc(ri, row, h, cols):
        return dict(
            h,
            xpath=t["xpath"],
            table=t["id"],
            row=ri,
            cols=[c + 1 for c in cols],
            cells=row,
            headers=headers,
            context=t["ctx"],
        )

    for ri, row in enumerate(rows, 1):
        for j, cell in enumerate(row):
            if "p" in cell.lower():
                for hit in statcheck(cell, ctx, counts):
                    yield loc(ri, row, hit, [j])
        if ri > head and len(pc) == 1 and pc[0] > 0:
            j = pc[0]
            if "=" in row[j - 1] and re.fullmatch(rf"(?:{OP})?\s*{NUM}", row[j]):
                op = "=" if re.fullmatch(NUM, row[j]) else ""
                for hit in statcheck(
                    f"{row[j - 1]}, p {op}{row[j]}", ctx + " " + row[0], counts
                ):
                    yield loc(ri, row, hit, [j - 1, j])
        if ri > head and len(tests) == len(pc) == 1:
            i, j = tests[0], pc[0]
            op = "=" if re.fullmatch(NUM, row[j]) else ""
            for hit in statcheck(
                f"{headers[i]} = {row[i]}, p {op}{row[j]}", ctx + " " + row[0], counts
            ):
                yield loc(ri, row, hit, [i, j])
    if (
        t.get("merged")
        or "±" not in str(rows)
        or re.search(MISSING + r"|\bs\.e\.|\bn\s*[=:]", t["ctx"], re.IGNORECASE)
        or re.search(MISSING, ctx, re.IGNORECASE)
    ):
        return
    sizes = {}
    for j, s in enumerate(headers):
        nums = re.findall(SIZE, s, re.IGNORECASE)
        if len(nums) == 1:
            sizes[j] = int(nums[0].replace(",", "").replace(" ", ""))
        elif nums:
            return
    totals = [
        i
        for i in sizes
        if re.search(r"\b(?:overall|total|all|combined)\b", headers[i], re.IGNORECASE)
    ]
    groups = [i for i in sizes if i not in totals]
    ns = [sizes[j] for j in groups]
    if (
        len(totals) > 1
        or not 2 <= len(ns) <= 10
        or min(ns) < 2
        or (totals and sizes[totals[0]] != sum(ns))
        or len({headers[j] for j in groups}) != len(groups)
    ):
        return
    cols = groups + totals
    for ri, row in enumerate(rows[head:], head + 1):
        if any(re.search(SIZE, s, re.IGNORECASE) for s in row):
            break
        label = " ".join(s for i, s in enumerate(row) if i not in cols)
        if (
            re.fullmatch(r"(male|female|men|women|Q[1-4].*)", row[0], re.IGNORECASE)
            or any(
                re.fullmatch(r"\d+", s)
                for j, s in enumerate(row)
                if j not in cols + pc and j > 0
            )
            or re.search(MISSING, label, re.IGNORECASE)
            or not re.search(SD, ctx + " " + label, re.IGNORECASE)
        ):
            continue
        matches = [re.fullmatch(PAIR, norm(row[i])) for i in cols]
        if not all(matches):
            continue
        pairs = [m.groups() for m in matches]
        args = {"ns": ns, "groups": pairs[: len(ns)]}
        if totals:
            counts.update(["P3a", "P3b"])
            for hit in pooled(ns, args["groups"], pairs[-1]):
                yield loc(ri, row, dict(hit, **args, total=pairs[-1]), cols)
        if (
            len(ns) != 2
            or len(pc) != 1
            or re.search(BAD + "|" + BAD2, ctx + " " + label, re.IGNORECASE)
        ):
            continue
        pm = re.fullmatch(rf"({OP})?\s*({NUM})", norm(row[pc[0]]))
        if not pm or min(Q(d) for _, d in args["groups"]) <= 0:
            continue
        pr = printed(pm[1], pm[2])
        if not pr:
            continue
        counts["P2"] += 1
        tests4 = two_sample(ns, args["groups"], refine=False)
        centers = [v["center"] for v in tests4.values()]
        if not (
            (pr[0] >= Q(15, 100) and max(centers) <= 0.005)
            or (pr[1] <= Q(1, 100) and min(centers) >= 0.2)
        ):
            continue
        tests4 = two_sample(ns, args["groups"])
        lo = min(v["p"][0] for v in tests4.values())
        hi = max(v["p"][1] for v in tests4.values())
        if (pr[0] >= Q(15, 100) and hi <= 0.005) or (pr[1] <= Q(1, 100) and lo >= 0.2):
            yield loc(
                ri,
                row,
                dict(
                    rule="P2",
                    **args,
                    printed=list(map(float, pr)),
                    tests=tests4,
                    bounds=[lo, hi],
                ),
                groups + pc,
            )


def prior(db):
    return {
        v.lower()
        for row in db.execute(
            "select paper_id,doi from scanner_hits union select p.pmcid,p.doi from findings f join papers p on p.id=f.paper_id union select paper_id,null from findings"
        )
        for v in row
        if v
    }


def screen(replay=False, pilot=False):
    start = time.time()
    if replay:
        known = set(read("logged"))
    else:
        with sqlite3.connect("file:audit.db?mode=ro", uri=True) as db:
            known = prior(db)
        if not pilot:
            save("logged.json", sorted(known))
    counts = Counter()
    raw = []
    seen = set()
    papers = set()
    for part in ["cache"] if pilot else ["cache", "fresh"]:
        name = part + ("-replay" if replay else "")
        with gzip.open(OUT / (name + ".gz")) as source:
            for line in source:
                a = json.loads(line)
                pid = a["pid"] or a["doi"] or a["sha256"]
                if part == "fresh":
                    assert pid not in papers
                papers.add(pid)

                def emit(h, pid=pid, a=a, part=part):
                    key = (
                        pid,
                        h["rule"],
                        h["xpath"],
                        h.get("row"),
                        str(h.get("cols")),
                        h.get("match"),
                        str(h.get("cells")),
                    )
                    if key in seen:
                        return
                    seen.add(key)
                    logged = bool({pid.lower(), a["doi"]} & known)
                    raw.append(dict(a, **h, logged=logged, part=part))

                tables = a.pop("tables")
                for path, s, ctx in a.pop("paras"):
                    for h in statcheck(s, ctx, counts=counts):
                        emit(dict(h, xpath=path, paragraph=s))
                for t in tables:
                    for h in screen_table(t, counts):
                        emit(h)
    name = "pilot" if pilot else "screen" + ("-replay" if replay else "")
    save(name + ".json", raw)
    metrics = {
        "papers": len(papers),
        "seconds": time.time() - start,
        "checks": counts,
        "raw": Counter(x["rule"] for x in raw),
        "novel": Counter(x["rule"] for x in raw if not x["logged"]),
        "sha256": sha((OUT / (name + ".json")).read_bytes()),
    }
    save(name + "-stats.json", metrics)
    print(metrics)
    if replay:
        assert (
            metrics["sha256"] == read("screen-stats")["sha256"]
            and counts == read("screen-stats")["checks"]
        )


def verify(pid):
    import pymupdf

    dest = OUT / "verification"
    dest.mkdir(exist_ok=True)
    rec = next(
        x
        for x in read("cache")
        + (read("fresh") if (OUT / "fresh.json").exists() else [])
        if pid in x.get("ids", []) and x["status"] == "article"
    )
    b = xml_bytes(Path(rec["path"]))
    root = parse(b)
    ids = {
        n.get("pub-id-type"): plain(n)
        for n in root.findall("front/article-meta/article-id")
    }
    assert sha(b) == rec["sha256"]
    meta = {
        "xml": rec["path"],
        "sha256": sha(b),
        "ids": ids,
        "title": plain(root.find(".//article-title")),
    }
    for ext, url in [
        ("pdf", f"{S3}{pid}.1/{pid}.1.pdf"),
        (
            "pubmed.xml",
            f"https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi?db=pubmed&id={ids['pmid']}&retmode=xml",
        ),
        ("crossref.json", "https://api.crossref.org/works/" + ids["doi"]),
    ]:
        f = dest / (pid + "." + ext)
        if not f.exists():
            time.sleep(0.55)
            f.write_bytes(fetch(url).content)
        meta[ext] = {"url": url, "sha256": sha(f.read_bytes())}
    pub = parse((dest / (pid + ".pubmed.xml")).read_bytes())
    assert plain(pub.find(".//MedlineCitation/PMID")) == ids["pmid"]
    meta["related"] = [
        (n.get("RefType"), plain(n)) for n in pub.findall(".//CommentsCorrections")
    ]
    meta["pubtype"] = [plain(n) for n in pub.findall(".//PublicationType")]
    meta["xml_related"] = [dict(n.attrib) for n in root.findall(".//related-article")]
    cr = json.loads((dest / (pid + ".crossref.json")).read_text())["message"]
    assert cr["DOI"].lower() == ids["doi"].lower()
    meta["citations"] = cr["is-referenced-by-count"]
    meta["updates"] = {
        k: v for k, v in cr.items() if k in ["update-to", "updated-by", "relation"]
    }
    with pymupdf.open(dest / (pid + ".pdf")) as doc:
        (dest / (pid + ".txt")).write_text(
            "\n".join(
                f"PAGE {i}\n{p.get_text('text', sort=True)}"
                for i, p in enumerate(doc, 1)
            )
        )
    (dest / (pid + ".json")).write_text(json.dumps(meta, indent=2))
    print(
        pid,
        meta["title"],
        meta["related"],
        meta["updates"],
        meta["citations"],
        flush=True,
    )


def sources(ids):
    for pid in dict.fromkeys(ids):
        try:
            verify(pid)
        except (
            requests.RequestException,
            OSError,
            ValueError,
            KeyError,
            AssertionError,
        ) as e:
            print(pid, repr(e), flush=True)


if __name__ == "__main__":
    action, *args = sys.argv[1:]
    if action == "discover":
        discover()
    elif action == "prepare":
        for part in ("cache", "fresh"):
            prepare(part, frozen=(OUT / (part + ".json")).exists())
    elif action == "screen":
        screen()
    elif action == "verify":
        sources(args)
    elif action == "replay":
        for part in ("cache", "fresh"):
            prepare(part, replay=True)
        screen(replay=True)
    else:
        raise SystemExit("discover | prepare | screen | verify PMC... | replay")
