"""Which records are the same problem.

Two records are merged only on something that names one problem: an entry's own address cited by another list, a
shared identifier, or the same title. Records that merely read alike are returned for someone to judge."""
import math, re, urllib.parse
from collections import Counter, defaultdict
from .match import terms

# new lists go on the end, so an entry already loaded keeps standing for its problem
ORDER = ('lts', 'cs', 'tcs500', 'isitsolved', 'topp', 'aixiv', 'bbchallenge', 'chemistry', 'oqp', 'physics')   # whose record stands for the group

# an address that points at one problem, not at a list or a paper
ENTRY = re.compile(r'^(topp\.openproblem\.net/p\d+|aixiv\.online/problems/[^/]+|isitsolved\.com/open/[^/]+|'
                   r'erdosproblems\.com/\d+|openproblemgarden\.org/op/[^/]+|openquantumproblems\.com/p/\w+|wiki\.bbchallenge\.org/wiki/[0-9a-z_-]{20,}|'
                   r'vaclavrozhon\.github\.io/tcs500/#tcs-\d+)$')
GENERIC = {'open problem', 'conjecture'}

def address(url):
    u = urllib.parse.urlsplit(url.strip())
    a = (u.netloc.removeprefix('www.') + u.path).rstrip('/').lower()
    return a + '#' + u.fragment.lower() if u.fragment else a

def title_key(title):
    words = re.findall(r'[a-z0-9]+', title.lower())
    words = [w for w in words if w not in ('the', 'a', 'an', 'of', 'for', 'problem', 'conjecture')]
    key = ' '.join(sorted(w.removesuffix('s') if len(w) > 4 else w for w in words))      # "equivalence of X" is "X equivalence"
    return key if len(words) >= 2 and key not in GENERIC else ''

def keys_of(r):
    out = {'id:' + k.lower() for k in r['keys']}
    for u in [r['url'], *r['refs']]:
        a = address(u)
        if not ENTRY.match(a): continue
        out.add('url:' + a)
        if m := re.match(r'topp\.openproblem\.net/p(\d+)$', a): out.add(f'id:topp-{m[1]}')
        if m := re.match(r'wiki\.bbchallenge\.org/wiki/([0-9a-z_-]+)$', a): out.add('id:' + m[1])
        if m := re.search(r'#(tcs-\d+)$', a): out.add('id:' + m[1])
        if m := re.match(r'erdosproblems\.com/(\d+)$', a): out.add(f'id:erdos-{m[1]}')
    if m := re.fullmatch(r'(erdos)[-_](\d+)', r['id'].lower()): out.add(f'id:erdos-{m[2]}')
    if t := title_key(r['title']): out.add('title:' + t)
    return out

def match(records, alike=0.5):
    """(same, possible). same maps (source, id) to the (source, id) that stands for it. possible lists pairs from
    different lists whose words are alike, each with its score, for a reader to decide."""
    ids = [(r['source'], r['id']) for r in records]
    parent = list(range(len(records)))
    def find(i):
        while parent[i] != i: parent[i] = parent[parent[i]]; i = parent[i]
        return i
    rank = lambda i: (ORDER.index(records[i]['source']) if records[i]['source'] in ORDER else len(ORDER), records[i]['id'])
    holds, shared_address = [{r['source']} for r in records], []
    def join(i, j):
        a, b = find(i), find(j)
        if a == b: return
        if holds[a] & holds[b]:       # it would put two entries of one list together: a reader decides
            shared_address.append([list(ids[i]), list(ids[j]), 1.0])
            return
        if rank(b) < rank(a): a, b = b, a
        parent[b] = a; holds[a] |= holds[b]
    by_key = defaultdict(list)
    for i, r in enumerate(records):
        for k in keys_of(r): by_key[k].append(i)
    for key, group in sorted(by_key.items(), key=lambda kv: (kv[0].startswith('title:'), kv[0])):      # addresses first
        # a list's own two entries are two problems, even when they share a paper or a heading
        first = {}
        for i in sorted(group, key=rank):
            first.setdefault(records[i]['source'], i)
        members = list(first.values())
        for i in members[1:]: join(members[0], i)
    same = {ids[i]: ids[find(i)] for i in range(len(records))}

    docs = [terms(r['title'] + ' ' + r['statement']) for r in records]
    df = Counter(t for d in docs for t in d)
    n = max(len(records), 2)
    weights = [{t: math.log(n / df[t]) for t in d} for d in docs]
    norms = [math.sqrt(sum(v * v for v in w.values())) or 1 for w in weights]
    index = defaultdict(list)
    for i, r in enumerate(records):
        if r['source'] == 'bbchallenge': continue          # machines differ by one character; only the string counts
        for t in docs[i]:
            if df[t] <= max(50, n // 200): index[t].append(i)
    possible = [p for p in shared_address]
    for i, r in enumerate(records):
        if r['source'] in ('lts', 'bbchallenge'): continue  # compare what is new with everything, not the catalogue with itself
        shared = Counter()
        for t in docs[i]:
            for j in index.get(t, ()):
                if records[j]['source'] != r['source']: shared[j] += 1
        best = []
        for j, c in shared.items():
            if c < 3 or find(i) == find(j): continue
            dot = sum(v * weights[j].get(t, 0) for t, v in weights[i].items())
            score = dot / (norms[i] * norms[j])
            if score >= alike: best.append((round(score, 3), j))
        for score, j in sorted(best, reverse=True)[:3]:
            possible.append([list(ids[i]), list(ids[j]), score])
    return same, possible
