"""medir_sim.py <i>/<n>: the fixed cases of the i-th of n parts of the simulator's mutants."""
import sys, time
import tools.mutantes_sim as m
from tools import mutantes_riesgo as base
i, n = map(int, sys.argv[1].split("/"))
base.RULES = m.RULES_S
good, bad = 0, []
for u in m.MUTANTS[i - 1 :: n]:
    orig = {e.path: e.path.read_bytes() for e in u.edits}
    t = {p: b.decode() for p, b in orig.items()}
    for e in u.edits:
        assert t[e.path].count(e.old) == 1, u.label
        t[e.path] = t[e.path].replace(e.old, e.new)
    t0 = time.time()
    try:
        for p, x in t.items(): p.write_bytes(x.encode())
        r = base.classify(*m._run(m.FIXED, 300), u.rule, "fijas")
        line = base._line("fijas", u, r)[:500].replace("\n", " ") + f" {time.time()-t0:.0f}s"
        print(line, flush=True)
        if r.outcome == "CAZADO": good += 1
        else: bad.append(line)
    finally:
        for p, b in orig.items(): p.write_bytes(b)
print("\n".join(bad))
print(f"TOTAL {good} cazados, {len(bad)} no")
sys.exit(1 if bad else 0)
