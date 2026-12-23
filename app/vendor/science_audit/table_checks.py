"""batch_v7 JATS XML table forensics.

Closure checks over diagnostic-accuracy and baseline tables, motivated by the
Secondary Leads of the December 2026 cross-model audit waves:

- youden_mismatch: printed Youden J disagrees with Sens + Spec - 1
- lr_inconsistent: printed LR+/LR- disagrees with Sens/(1-Spec) or (1-Sens)/Spec
- tp_fp_tn_fn_rate_mismatch: printed rates disagree with the printed 2x2 counts
- fraction_pct_mismatch: "k/n (p%)" cells where p != 100k/n, and diagnostic
  percentages above 100%
- arm_sum_mismatch: arm counts do not add to the printed total
- pooled_outside_subgroups: a Total column mean outside both subgroup means, or a
  Total SD far below both subgroup SDs

Every comparison widens printed values by their +/-0.5 ULP rounding interval.
Each detector emits at most one hit per table, aggregating the failing rows.
"""

import itertools
import json
import logging
import re
from pathlib import Path

from lxml import etree
from tools.scanners import statcheck_continuous_pooled_closure_scanner as stats_mod

LOG = logging.getLogger(__name__)

V7_RULES = {
    "youden_mismatch",
    "lr_inconsistent",
    "tp_fp_tn_fn_rate_mismatch",
    "fraction_pct_mismatch",
    "arm_sum_mismatch",
    "pooled_outside_subgroups",
}

NUM = r"(?:\d+(?:\.\d+)?|\.\d+)"
MARK = r"[a-z*†‡§¶#]{0,2}"  # trailing footnote markers
LEAD = re.compile(rf"^([+-]?{NUM})\s*(%?)")
RANGE_ONLY = re.compile(
    rf"^[(\[]?\s*[+-]?{NUM}\s*%?\s*(?:-|to|,|;)\s*[+-]?{NUM}\s*%?\s*[)\]]?{MARK}$"
)
FRACTION_PCT = re.compile(
    rf"^(\d+)\s*/\s*(\d+)\s*[(\[]\s*({NUM})\s*(%?)\s*[)\]]{MARK}$"
)
PCT_FRACTION = re.compile(
    rf"^({NUM})\s*(%?)\s*[(\[]\s*(\d+)\s*/\s*(\d+)\s*[)\]]{MARK}$"
)
COUNT = re.compile(r"^(\d{1,3}(?:,\d{3})+|\d+)" + MARK + "$")
MEAN_SD = re.compile(rf"^([+-]?{NUM})\s*(?:±|\+/-|\+-)\s*({NUM}){MARK}$")
MEAN_PAREN = re.compile(rf"^([+-]?{NUM})\s*\(\s*({NUM})\s*\){MARK}$")

RATES = ("sens", "spec", "ppv", "npv", "acc")
METRIC_RX = {
    "sens": re.compile(r"\b(?:sensitivity|sens|recall|tpr|true[- ]positive rate)\b"),
    "spec": re.compile(r"\b(?:specificity|spec|tnr|true[- ]negative rate)\b"),
    "ppv": re.compile(r"\b(?:ppv|positive predictive values?|precision)\b"),
    "npv": re.compile(r"\b(?:npv|negative predictive values?)\b"),
    "acc": re.compile(r"(?<!balanced )\b(?:accuracy|acc)\b"),
    "youden": re.compile(r"\byouden|\bj[- ]?(?:index|statistic)\b"),
    "lrp": re.compile(
        r"(?:\blr\s*\+|\+\s*lr\b|\bplr\b|\blr\s*\(\s*\+\s*\)|\blr\s*pos(?:itive)?\b|"
        r"positive likelihood ratio|likelihood ratio\s*(?:\(\s*\+\s*\)|\+|positive|for (?:a )?positive))"
    ),
    "lrn": re.compile(
        r"(?:\blr\s*-(?!\s*\d)|-\s*lr\b|\bnlr\b|\blr\s*\(\s*-\s*\)|\blr\s*neg(?:ative)?\b|"
        r"negative likelihood ratio|likelihood ratio\s*(?:\(\s*-\s*\)|-|negative|for (?:a )?negative))"
    ),
}
COUNT_RX = {
    "tp": re.compile(r"^(?:tp|true positives?)(?:\s*\(?n\)?)?$"),
    "fp": re.compile(r"^(?:fp|false positives?)(?:\s*\(?n\)?)?$"),
    "tn": re.compile(r"^(?:tn|true negatives?)(?:\s*\(?n\)?)?$"),
    "fn": re.compile(r"^(?:fn|false negatives?)(?:\s*\(?n\)?)?$"),
}
# Columns or rows holding bounds, p-values, dispersion, thresholds or changes.
EXCLUDE_RX = re.compile(
    r"\b(?:lower|upper|lcl|ucl|lci|uci|ll|ul|p[- ]?values?|sd|se|sem|iqr|cut[- ]?off|"
    r"threshold|criterion|change|difference|diff|delta|increase|decrease|improvement|"
    r"fold|gain|relative|vs|versus|analys[ie]s|insulin|contrast|weighted|adjusted)\b|^p$"
)
LABEL_SKIP_RX = re.compile(
    r"\b(?:p[- ]?values?|95|ci|confidence|sd|se|std|iqr|range|lower|upper|cut[- ]?off|"
    r"threshold|difference|change|mean|average|median|i2|i²|heterogeneity|tau2?|τ2?)\b|^p$|^i\s*2"
)
POOLED_ROW_RX = re.compile(
    r"\b(?:pooled|summary|overall|total|random|fixed|bivariate|combined|average|mean)\b"
)
# Model-based summaries (bivariate/HSROC pooling, leave-one-out) need not close.
POOLED_CTX_RX = re.compile(
    r"\b(?:pooled|meta-?analy|bivariate|random[- ]effects?|hsroc|summary estimates?|"
    r"sensitivity analys|leave[- ]one[- ]out|systematic review)"
)
WEIGHTED_CTX_RX = re.compile(
    r"\b(?:weight(?:ed|s|ing)?|imput\w*|adjusted|estimated)\b|row (?:total|percent)|percentages? of row"
)
# "high / low", "CN/a-MCI", "male/female": k/n is a ratio of two categories.
CATEGORY_RATIO_RX = re.compile(r"(?<![a-z])(?!n\s*/\s*n\b)[a-z][\w-]*\s*/\s*[a-z]")
TOTAL_RX = re.compile(
    r"^(?:total|overall|all|whole|entire|combined)\b|"
    r"\b(?:total|overall|all) (?:patients|participants|subjects|sample|cohort|population|cases|children|women|men)\b"
)
GROUP_EXCLUDE_RX = re.compile(
    r"\b(?:p|p[- ]?values?|smd|std|statistic|test|t|chi|χ2?|difference|diff|ci|or|hr|rr|"
    r"effect|value|missing|excluded|unknown|change|ratio|z|f)\b"
)
MEAN_LABEL_RX = re.compile(r"\bmean\b|\bsd\b|±")
NOT_MEAN_LABEL_RX = re.compile(r"median|iqr|interquartile|range|gmean|geometric")
# Labels of count rows, whose "a (b)" cells are n (%).
COUNT_LABEL_RX = re.compile(r"\bn\s*\(|%|\bno\b|number|count|freq")
MEAN_CTX_RX = re.compile(r"mean\s*(?:\(|±|\+/-)\s*(?:sd|s\.d\.|standard deviation)")
AMBIGUOUS_CTX_RX = re.compile(r"%|median|iqr|interquartile|range")
SE_RX = re.compile(r"\bsem?\b|standard error|s\.e\.?m?\b")
N_RX = re.compile(r"\bn\s*=\s*(\d{1,3}(?:,\d{3})+|\d+)")
FRACTION_ROW_SKIP_RX = re.compile(
    r"\b(?:ratio|date|time|dose|bp|blood pressure|mmhg|score)\b"
)


def _half(token):
    return 0.5 * 10.0 ** -(len(token.partition(".")[2]))


def _clean(cell):
    return stats_mod.norm(cell or "").strip()


def _estimate(cell):
    """Point estimate leading a cell, as (value, half_ulp, has_pct), else None.

    Accepts "85.2", "85.2%", "85.2 (80.1-89.3)" and "69/93 (74.2%)"; rejects
    comparators, pure intervals, bare fractions and comma decimals.
    """
    s = _clean(cell)
    if not s or s[0] in "<>≤≥":
        return None
    if m := FRACTION_PCT.match(s):
        return float(m.group(3)), _half(m.group(3)), bool(m.group(4))
    if RANGE_ONLY.match(s):
        return None
    m = LEAD.match(s)
    if not m:
        return None
    rest = s[m.end() :].lstrip()
    if (
        rest[:1] in ("/", ",", ":", ".", "¦")
        or rest[:1].isdigit()
        or rest.startswith(("e", "×", "x10", "-"))
    ):
        return None
    token = m.group(1).lstrip("+")
    return float(token), _half(token), bool(m.group(2))


def _count(cell):
    m = COUNT.match(_clean(cell))
    return int(m.group(1).replace(",", "")) if m else None


def _metric(header):
    h = header.casefold()
    if EXCLUDE_RX.search(h):
        return None
    found = [k for k, rx in METRIC_RX.items() if rx.search(h)]
    if len(found) == 1:
        return found[0]
    stripped = re.sub(r"[^a-z ]+", " ", h).strip()
    found = [k for k, rx in COUNT_RX.items() if rx.match(stripped)]
    return found[0] if len(found) == 1 else None


def _tables(root):
    record = stats_mod.extract(root)
    for table in record["tables"]:
        grid = table["rows"]
        head = table["head"] or 1
        if len(grid) <= head or table["merged"] or not grid[0]:
            continue
        header_rows = [[_clean(c) for c in r] for r in grid[:head]]
        body = [[_clean(c) for c in r] for r in grid[head:]]
        yield table, header_rows, body


def _records(header_rows, body):
    """Diagnostic records in either orientation.

    Each record is (label, cells, headers): metric -> cell text / header text.
    When several columns (or rows) name the same metric within one header
    group, the one cell that parses as an estimate is used; otherwise none.
    """
    width = len(header_rows[0])
    joined = [
        " ".join(dict.fromkeys(r[j] for r in header_rows if r[j])) for j in range(width)
    ]
    # Normal orientation: metrics in column headers. The header group is the
    # header cells above the row naming the metric (e.g. Training/Validation).
    cols = {}
    for j in range(1, width):
        if EXCLUDE_RX.search(joined[j].casefold()):
            continue
        for depth, header_row in enumerate(header_rows):
            if metric := _metric(header_row[j]):
                key = tuple(r[j] for r in header_rows[:depth])
                cols.setdefault(key, {}).setdefault(metric, []).append(j)
                break
    for key, metrics in cols.items():
        if len(metrics) < 2:
            continue
        for row in body:
            label = row[0]
            if LABEL_SKIP_RX.search(label.casefold()):
                continue
            yield from _pick(label, metrics, lambda j, row=row: row[j], joined)
    # Transposed orientation: metrics as row labels in the first column.
    rows = {}
    for i, row in enumerate(body):
        if metric := _metric(row[0]):
            rows.setdefault(metric, []).append(i)
    if len(rows) >= 2:
        labels = {i: body[i][0] for i in range(len(body))}
        for j in range(1, width):
            if LABEL_SKIP_RX.search(joined[j].casefold()) or LABEL_SKIP_RX.search(
                header_rows[-1][j].casefold()
            ):
                continue
            yield from _pick(joined[j], rows, lambda i, j=j: body[i][j], labels)


def _pick(label, metrics, cell_at, header_at):
    cells, headers = {}, {}
    for metric, positions in metrics.items():
        if metric in COUNT_RX:
            found = [p for p in positions if _count(cell_at(p)) is not None]
        else:
            found = [p for p in positions if _estimate(cell_at(p)) is not None]
        if len(found) == 1:
            cells[metric] = cell_at(found[0])
            headers[metric] = header_at[found[0]]
    if len(cells) >= 2:
        yield label, cells, headers


def _averaged(cells):
    """Metrics printed as mean (SD) or mean ± SD across folds or readers do not close exactly."""
    return any(
        MEAN_PAREN.match(_clean(c)) or MEAN_SD.match(_clean(c)) for c in cells.values()
    )


def _rates(cells, headers):
    """Rates on the 0-1 scale as {metric: (value, lo, hi, half_ulp_in_pp)}; None if the scale is ambiguous."""
    parsed = {k: _estimate(cells[k]) for k in RATES if k in cells}
    if not parsed:
        return {}
    values = [v for v, _, _ in parsed.values()]
    pct_hint = any(p for _, _, p in parsed.values()) or any(
        "%" in headers[k] for k in parsed
    )
    if max(values) > 1.0 or pct_hint:
        if any(0 < v <= 1.0 for v in values) or max(values) <= 1.0:
            return None
        scale = 100.0
    else:
        scale = 1.0
    if any(v < 0 for v in values):
        return None
    return {
        k: (v / scale, (v - h) / scale, (v + h) / scale, h * 100.0 / scale)
        for k, (v, h, _) in parsed.items()
    }


def _youden(table, header_rows, body):
    if POOLED_CTX_RX.search(table["ctx"].casefold()):
        return
    failures = []
    for label, cells, headers in _records(header_rows, body):
        if not {"sens", "spec", "youden"} <= cells.keys() or _averaged(cells):
            continue
        rates = _rates(cells, headers)
        j = _estimate(cells["youden"])
        if not rates or j is None or "sens" not in rates or "spec" not in rates:
            continue
        _, s_lo, s_hi, _ = rates["sens"]
        _, c_lo, c_hi, _ = rates["spec"]
        e_lo, e_hi = s_lo + c_lo - 1, s_hi + c_hi - 1
        jv, jh, _ = j
        candidates = [(jv / 100, jh / 100)] + ([(jv, jh)] if abs(jv) <= 1 else [])
        # An inverted test direction prints |J| for a negative Sens + Spec - 1.
        bounds = [(e_lo, e_hi)] + ([(-e_hi, -e_lo)] if e_hi < 0 else [])
        gap = min(
            max(0.0, (v - h) - hi, lo - (v + h))
            for v, h in candidates
            for lo, hi in bounds
        )
        if gap > 0.025:
            failures.append(
                {
                    "row": label[:80],
                    "sensitivity": cells["sens"],
                    "specificity": cells["spec"],
                    "youden": cells["youden"],
                    "expected": round((e_lo + e_hi) / 2, 4),
                    "gap": round(gap, 4),
                }
            )
    if failures:
        yield "youden_mismatch", _aggregate(failures)


def _lr(table, header_rows, body):
    if POOLED_CTX_RX.search(table["ctx"].casefold()):
        return
    failures = []
    for label, cells, headers in _records(header_rows, body):
        if (
            not {"sens", "spec"} <= cells.keys()
            or not cells.keys() & {"lrp", "lrn"}
            or _averaged(cells)
        ):
            continue
        rates = _rates(cells, headers)
        if not rates or "sens" not in rates or "spec" not in rates:
            continue
        sens, s_lo, s_hi, _ = rates["sens"]
        spec, c_lo, c_hi, _ = rates["spec"]
        checks = []
        if "lrp" in cells and spec < 0.99 and c_hi < 1:
            checks.append(
                (
                    "LR+",
                    cells["lrp"],
                    s_lo / (1 - c_lo),
                    s_hi / (1 - c_hi),
                    1 / (1 - c_hi),
                )
            )
        if "lrn" in cells and sens < 0.99 and c_lo > 0:
            checks.append(
                ("LR-", cells["lrn"], (1 - s_hi) / c_hi, (1 - s_lo) / c_lo, 1.5)
            )
        for name, cell, e_lo, e_hi, ceiling in checks:
            lr = _estimate(cell)
            # Above the attainable maximum (LR+ <= 1/(1-Spec); LR- far above 1)
            # the column holds something else, e.g. mislabelled percentages.
            if lr is None or lr[2] or lr[0] < 0 or lr[0] - lr[1] > ceiling:
                continue
            v, h, _ = lr
            if v + h < e_lo:
                diff, rel = e_lo - (v + h), (e_lo - (v + h)) / e_lo
            elif v - h > e_hi:
                diff, rel = (v - h) - e_hi, ((v - h) - e_hi) / (v - h)
            else:
                continue
            if rel >= 0.2 and diff >= 0.15:
                failures.append(
                    {
                        "row": label[:80],
                        "ratio": name,
                        "printed": cell,
                        "sensitivity": cells["sens"],
                        "specificity": cells["spec"],
                        "expected": [round(e_lo, 4), round(e_hi, 4)],
                        "gap": round(rel, 4),
                        "abs_diff": round(diff, 4),
                    }
                )
    if failures:
        yield "lr_inconsistent", _aggregate(failures)


def _exact_rates(tp, fp, tn, fn):
    pairs = {
        "sens": (tp, tp + fn),
        "spec": (tn, tn + fp),
        "ppv": (tp, tp + fp),
        "npv": (tn, tn + fn),
        "acc": (tp + tn, tp + fp + tn + fn),
    }
    return {k: (num, den) for k, (num, den) in pairs.items() if den > 0}


def _count_gaps(counts, rates):
    """Percentage-point gap beyond rounding between each printed rate and the counts.

    A continuity-corrected rate ((x+0.5)/(n+1), common in meta-analyses with
    zero cells) is accepted as an alternative.
    """
    exact = _exact_rates(*counts)
    gaps = {}
    for k, (frac, _, _, half_pct) in rates.items():
        if k in exact:
            num, den = exact[k]
            pct = 100.0 * frac
            gaps[k] = min(
                max(0.0, abs(pct - 100.0 * num / den) - half_pct),
                max(0.0, abs(pct - 100.0 * (num + 0.5) / (den + 1)) - half_pct),
            )
    return gaps


def _sections(body):
    """Body rows split at full-width spanning label rows (all cells identical)."""
    section = []
    for row in body:
        if len(row) > 2 and len(set(row)) == 1:
            if section:
                yield section
            section = []
        else:
            section.append(row)
    if section:
        yield section


COUNT_ORDERS = tuple(itertools.permutations(("tp", "fp", "tn", "fn")))
RATE_SWAPS = ({}, {"ppv": "npv", "npv": "ppv"}, {"sens": "spec", "spec": "sens"})


def _tp_counts(table, header_rows, body):
    failures, checked_total = [], 0
    for section in _sections(body):
        checked = []
        for label, cells, headers in _records(header_rows, section):
            if not set(COUNT_RX) <= cells.keys() or not cells.keys() & set(RATES):
                continue
            if POOLED_ROW_RX.search(label.casefold()) or LABEL_SKIP_RX.search(
                label.casefold()
            ):
                continue
            rates = _rates(cells, headers)
            if not rates:
                continue
            counts = dict(zip(COUNT_RX, (_count(cells[k]) for k in COUNT_RX)))
            checked.append((label, cells, counts, rates))
        checked_total += len(checked)

        def failing(order, swap, checked=checked):
            out = []
            for label, cells, counts, rates in checked:
                relabelled = {swap.get(k, k): v for k, v in rates.items()}
                gaps = _count_gaps(tuple(counts[k] for k in order), relabelled)
                if bad := {k: g for k, g in gaps.items() if g >= 2.0}:
                    out.append((label, cells, counts, bad))
            return out

        identity = COUNT_ORDERS[0]
        fails = failing(identity, {})
        # Columns consistently permuted or swapped in the header (TP/FN/TN/FP
        # order, PPV<->NPV) explain every row: a labelling slip, not arithmetic.
        if not fails or any(
            not failing(order, swap)
            for order in COUNT_ORDERS
            for swap in RATE_SWAPS
            if (order, swap) != (identity, {})
        ):
            continue
        for label, cells, counts, bad in fails:
            exact = _exact_rates(*(counts[k] for k in identity))
            worst = max(bad, key=bad.get)
            num, den = exact[worst]
            failures.append(
                {
                    "row": label[:80],
                    "counts": counts,
                    "metric": worst,
                    "printed": cells[worst],
                    "exact_pct": round(100.0 * num / den, 2),
                    "failing_metrics": sorted(bad),
                    "gap": round(bad[worst], 3),
                }
            )
    if failures:
        yield (
            "tp_fp_tn_fn_rate_mismatch",
            dict(_aggregate(failures), rows_checked=checked_total),
        )


COUNT_PCT = re.compile(rf"^(\d+)\s*\(\s*({NUM})\s*(%?)\s*\){MARK}$")
FLOW = re.compile(
    r"\b(?:consort|participant flow|randomi[sz]ed|allocated|completed|discontinued|withdrawn|lost to follow.up)\b"
)


def _number_cell(cell):
    return re.sub(r"(?<=\d),(?=\d{3}\b)", "", cell)


def _arm_sums(table, header_rows, body):
    headers = [" ".join(col).strip().casefold() for col in zip(*header_rows)]
    totals = [i for i, h in enumerate(headers) if i and TOTAL_RX.search(h)]
    if len(totals) != 1 or WEIGHTED_CTX_RX.search(table["ctx"].casefold()):
        return
    total = totals[0]
    cols = [total] + [
        i
        for i, h in enumerate(headers)
        if i and i != total and not GROUP_EXCLUDE_RX.search(h)
    ]
    if len(cols) < 3:
        return
    sizes = [
        int(m[1].replace(",", "")) if (m := N_RX.search(headers[i])) else None
        for i in cols
    ]
    partition = all(sizes) and sizes[0] == sum(sizes[1:])
    failures = []
    for row in body:
        label = row[0].casefold()
        if (
            len(row) <= max(cols)
            or LABEL_SKIP_RX.search(label)
            or CATEGORY_RATIO_RX.search(label)
        ):
            continue
        cells = [_number_cell(row[i]) for i in cols]
        fractions = [FRACTION_PCT.match(c) for c in cells]
        if all(fractions):
            den = [int(m[2]) for m in fractions]
            if den[0] != sum(den[1:]) or any(
                int(m[1]) > n for m, n in zip(fractions, den)
            ):
                continue
            counts = [int(m[1]) for m in fractions]
        elif partition or (not any(sizes) and FLOW.search(label)):
            if all(COUNT.fullmatch(c) for c in cells) and (
                FLOW.search(label)
                or re.search(r"\b(?:number|count|no|n)\b", label)
                and "%" not in label
            ):
                counts = [int(COUNT.fullmatch(c)[1]) for c in cells]
            elif all(COUNT_PCT.match(c) for c in cells) and (
                "%" in label or all("%" in c for c in cells)
            ):
                counts = [int(COUNT_PCT.match(c)[1]) for c in cells]
            else:
                continue
        else:
            continue
        gap = abs(counts[0] - sum(counts[1:]))
        if gap:
            failures.append(
                {
                    "row": row[0],
                    "total": counts[0],
                    "arms": counts[1:],
                    "columns": [headers[i] for i in cols],
                    "gap": gap,
                }
            )
    if failures:
        yield "arm_sum_mismatch", _aggregate(failures)


def _row_percentages(row, headers):
    pairs = [
        m
        for cell, h in zip(row[1:], headers[1:])
        if not TOTAL_RX.search(h) and (m := COUNT_PCT.match(_number_cell(cell)))
    ]
    total = sum(int(m[1]) for m in pairs)
    return (
        len(pairs) > 1
        and total
        and all(
            abs(100 * int(m[1]) / total - float(m[2])) <= _half(m[2]) + 1e-8
            for m in pairs
        )
    )


def _fraction_pct(table, header_rows, body):
    ctx = table["ctx"].casefold()
    width = len(header_rows[0])
    joined = [
        " ".join(dict.fromkeys(r[j] for r in header_rows if r[j])).casefold()
        for j in range(width)
    ]
    failures = []
    if not WEIGHTED_CTX_RX.search(ctx) and not any(
        WEIGHTED_CTX_RX.search(h) for h in joined
    ):
        for row in body:
            label = row[0].casefold()
            if FRACTION_ROW_SKIP_RX.search(label) or CATEGORY_RATIO_RX.search(label):
                continue
            row_percentages = _row_percentages(row, joined)
            for j in range(1, min(width, len(row))):
                if CATEGORY_RATIO_RX.search(joined[j]):
                    continue
                s = _number_cell(row[j])
                col_n = N_RX.search(joined[j])
                header_n = int(col_n[1].replace(",", "")) if col_n else None
                if m := FRACTION_PCT.match(s):
                    k, n, p_tok, sign = (
                        int(m.group(1)),
                        int(m.group(2)),
                        m.group(3),
                        m.group(4),
                    )
                elif m := PCT_FRACTION.match(s):
                    p_tok, sign, k, n = (
                        m.group(1),
                        m.group(2),
                        int(m.group(3)),
                        int(m.group(4)),
                    )
                elif (m := COUNT_PCT.match(s)) and header_n and not row_percentages:
                    # A smaller available-case denominator can raise a percentage.
                    # Only a percentage below the full-arm minimum is impossible.
                    if re.search(
                        r"missing|available|subset|person.year|kaplan|cumulative",
                        ctx + " " + label,
                    ):
                        continue
                    k, n, p_tok, sign = int(m[1]), header_n, m[2], m[3]
                    if (
                        not (sign or "%" in label or "%" in joined[j])
                        or float(p_tok) >= 100 * k / n
                    ):
                        continue
                else:
                    continue
                if not (
                    sign
                    or "%" in joined[j]
                    or "%" in label
                    or re.search(r"n\s*/\s*n\s*\(%\)", ctx)
                ):
                    continue
                if not (0 <= k <= n and n >= 5):
                    continue
                p = float(p_tok)
                gap = abs(100.0 * k / n - p) - _half(p_tok)
                # Percent of the column total (n = N in the header), not of the printed denominator.
                if header_n and abs(100.0 * k / header_n - p) <= _half(p_tok) + 0.05:
                    continue
                if gap >= 1.5:
                    failures.append(
                        {
                            "kind": "fraction_percent",
                            "row": row[0][:80],
                            "column": joined[j][:80],
                            "cell": s,
                            "exact_pct": round(100.0 * k / n, 2),
                            "gap": round(gap, 3),
                        }
                    )
    for label, cells, headers in _records(header_rows, body):
        present = [k for k in RATES if k in cells]
        if len(present) < 2:
            continue
        for k in present:
            v, h, sign = _estimate(cells[k])
            if (sign or "%" in headers[k]) and v - h > 100.5:
                failures.append(
                    {
                        "kind": "impossible_percentage",
                        "row": label[:80],
                        "metric": k,
                        "cell": cells[k],
                        "gap": round(v - 100.0, 3),
                    }
                )
    if failures:
        yield "fraction_pct_mismatch", _aggregate(failures)


def _mean_sd(cell, row_label, ctx_mean):
    s = _clean(cell)
    if m := MEAN_SD.match(s):
        return m.group(1), m.group(2)
    if (
        (m := MEAN_PAREN.match(s))
        and not COUNT_LABEL_RX.search(row_label)
        and (MEAN_LABEL_RX.search(row_label) or ctx_mean)
    ):
        return m.group(1), m.group(2)
    return None


def _pooled(table, header_rows, body):
    ctx = table["ctx"].casefold()
    width = len(header_rows[0])
    joined = [
        " ".join(dict.fromkeys(r[j] for r in header_rows if r[j])).casefold()
        for j in range(width)
    ]
    totals = [
        j
        for j in range(1, width)
        if TOTAL_RX.search(joined[j]) and not GROUP_EXCLUDE_RX.search(joined[j])
    ]
    if len(totals) != 1 or any(
        re.search(r"\b(?:missing|excluded|unknown|not reported)\b", h) for h in joined
    ):
        return
    t = totals[0]
    groups = [
        j
        for j in range(1, width)
        if j != t and joined[j] and not GROUP_EXCLUDE_RX.search(joined[j])
    ]
    if len(groups) != 2:
        return
    ns = [N_RX.search(joined[j]) for j in (t, *groups)]
    if all(ns):
        n_t, n_a, n_b = (int(m.group(1).replace(",", "")) for m in ns)
        if n_a + n_b != n_t or min(n_a, n_b) < 2:
            return
    ctx_mean = bool(MEAN_CTX_RX.search(ctx)) and not AMBIGUOUS_CTX_RX.search(ctx)
    se_table = bool(SE_RX.search(ctx))
    failures = []
    for row in body:
        label = row[0].casefold()
        if NOT_MEAN_LABEL_RX.search(label):
            continue
        parsed = [_mean_sd(row[j], label, ctx_mean) for j in (t, *groups)]
        if not all(parsed):
            continue
        (mt, st), (ma, sa), (mb, sb) = parsed
        vt, va, vb = float(mt), float(ma), float(mb)
        lo_tok, hi_tok = (ma, mb) if va <= vb else (mb, ma)
        lo = float(lo_tok) - _half(lo_tok)
        hi = float(hi_tok) + _half(hi_tok)
        outside = max(lo - (vt + _half(mt)), (vt - _half(mt)) - hi)
        margin = 0.5 + 0.02 * abs(va - vb)
        if outside > margin:
            failures.append(
                {
                    "kind": "mean_outside",
                    "row": row[0][:80],
                    "total": row[t],
                    "groups": [row[groups[0]], row[groups[1]]],
                    "gap": round(outside - margin, 4),
                }
            )
            continue
        if se_table or SE_RX.search(label):
            continue
        sd_t_hi = float(st) + _half(st)
        sd_min_lo = min(float(sa) - _half(sa), float(sb) - _half(sb))
        if sd_min_lo > 0 and sd_t_hi < 0.8 * sd_min_lo:
            failures.append(
                {
                    "kind": "sd_below_groups",
                    "row": row[0][:80],
                    "total": row[t],
                    "groups": [row[groups[0]], row[groups[1]]],
                    "gap": round(1 - sd_t_hi / sd_min_lo, 4),
                }
            )
    if failures:
        yield (
            "pooled_outside_subgroups",
            dict(
                _aggregate(failures),
                columns={
                    "total": joined[t][:80],
                    "groups": [joined[g][:80] for g in groups],
                },
            ),
        )


def _aggregate(failures):
    worst = sorted(failures, key=lambda f: -f["gap"])
    return {"n_failed": len(failures), "worst_gap": worst[0]["gap"], "rows": worst[:10]}


DETECTORS = (_youden, _lr, _tp_counts, _fraction_pct, _arm_sums, _pooled)


def scan_xml(xml_path) -> list[dict]:
    path = Path(xml_path)
    try:
        root = stats_mod.parse(path.read_bytes())
    except etree.XMLSyntaxError:
        return []
    # plain() concatenates text across <break/> and stacked <p> in one cell;
    # keep stacked values apart so they never parse as one number.
    for br in root.iter("{*}break"):
        br.tail = " ¦ " + (br.tail or "")
    for cell in root.iter("{*}td", "{*}th"):
        for para in list(cell.iterfind("{*}p"))[1:]:
            para.text = " ¦ " + (para.text or "")
    hits = []
    for table, header_rows, body in _tables(root):
        for detector in DETECTORS:
            try:
                for rule, evidence in detector(table, header_rows, body):
                    evidence = dict(
                        evidence,
                        xpath=table["xpath"],
                        table_id=table["id"],
                        caption=table["ctx"][:300],
                    )
                    json.dumps(evidence, allow_nan=False)
                    hits.append(
                        {
                            "rule": rule,
                            "module": "xml_v7",
                            "asset": path.name,
                            "score": 0.97,
                            "evidence": evidence,
                        }
                    )
            except Exception as exc:  # noqa: BLE001 -- isolate each detector and table
                LOG.warning(
                    "Skipping v7 %s at %s (%s)",
                    detector.__name__,
                    table["xpath"],
                    type(exc).__name__,
                )
    return hits
