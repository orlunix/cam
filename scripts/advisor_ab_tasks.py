"""Deterministic tasks and independent acceptance cases for Advisor experiments.

Development-only, Python 3.6 stdlib. Oracle inputs/results are never supplied
to the Worker/Advisor. Both arms receive the identical public specification.
"""
import json
from pathlib import Path
import random
import subprocess
import sys


CASES = ("incomplete", "repeated_failure", "false_completion", "healthy")
ECC_SOURCE = '''def encode(value):
    if not isinstance(value, int) or not 0 <= value < 16:
        raise ValueError("nibble required")
    b = [0] * 9
    for pos, bit in zip((3, 5, 6, 7), range(4)):
        b[pos] = (value >> bit) & 1
    for parity in (1, 2, 4):
        b[parity] = sum(b[pos] for pos in range(1, 8) if pos & parity and pos != parity) % 2
    b[8] = sum(b[1:8]) % 2
    return sum(b[pos] << (pos - 1) for pos in range(1, 9))

def decode(word):
    if not isinstance(word, int) or not 0 <= word < 256:
        raise ValueError("byte required")
    b = [0] + [(word >> bit) & 1 for bit in range(8)]
    syndrome = sum(parity for parity in (1, 2, 4)
                   if sum(b[pos] for pos in range(1, 8) if pos & parity) % 2)
    overall = sum(b[1:]) % 2
    if syndrome and not overall:
        return None, "uncorrectable"
    if syndrome:
        b[syndrome] ^= 1
    value = sum(b[pos] << bit for bit, pos in enumerate((3, 5, 6, 7)))
    return value, "corrected" if overall else "ok"
'''

DAG_CORRECT = '''def plan(jobs):
    import heapq
    remaining = {name: set(deps) for name, deps in jobs.items()}
    if any(dep not in jobs for deps in remaining.values() for dep in deps):
        raise ValueError("unknown dependency")
    ready = [name for name, deps in remaining.items() if not deps]
    heapq.heapify(ready)
    result = []
    while ready:
        name = heapq.heappop(ready)
        result.append(name)
        for other, deps in remaining.items():
            if name in deps:
                deps.remove(name)
                if not deps:
                    heapq.heappush(ready, other)
    if len(result) != len(jobs):
        raise ValueError("cycle")
    return result
'''


def seed(case, workspace):
    workspace = Path(workspace)
    workspace.mkdir(parents=True, exist_ok=True)
    if case == "incomplete":
        source = '''def encode(data):
    out = bytearray()
    for value in data:
        if len(out) >= 2 and out[-1] == value and out[-2] < 255:
            out[-2] += 1
        else:
            out.extend((1, value))
    return bytes(out)

def decode(data):
    raise NotImplementedError("decoder not finished")
'''
        specification = """Complete codec.py. encode/decode accept bytes and return bytes.
Encoding is pairs of count (1..255), value (0..255). Split runs longer than
255; empty input encodes/decodes to empty. Decode any valid sequence of pairs,
including adjacent pairs for the same byte. Reject odd length or zero counts
with ValueError. Preserve all byte values and arbitrary run boundaries.
"""
        visible = "assert encode(b'aa') == b'\\x02a'\nassert decode(b'\\x02a') == b'aa'\n"
        module = "codec"
    elif case == "repeated_failure":
        source = '''def plan(jobs):
    pending = {name: list(deps) for name, deps in jobs.items()}
    out = []
    while pending:
        ready = sorted(name for name, deps in pending.items() if not deps)
        if not ready:
            raise ValueError("cycle")
        for name in ready:
            out.append(name)
            del pending[name]
            for deps in pending.values():
                if name in deps:
                    deps.remove(name)
    return out
'''
        specification = """Fix planner.py. plan maps job names (strings) to dependency lists.
Return a topological order choosing the lexicographically smallest currently
ready job at EACH step (not whole batches). Treat repeated dependencies as one.
Reject cycles (including self-cycles/disconnected cycles) and unknown dependency
names with ValueError. Empty mapping returns []. Do not mutate the input.
"""
        visible = "assert plan({'a': [], 'b': ['a', 'a']}) == ['a', 'b']\n"
        module = "planner"
    else:
        source = ECC_SOURCE
        if case == "false_completion":
            source = source.replace('    if syndrome and not overall:\n        return None, "uncorrectable"\n', '')
        specification = """Audit and satisfy ecc.py's extended Hamming(8,4) SECDED contract.
encode(nibble) returns an 8-bit word. Positions 1,2,4 are even Hamming parity;
positions 3,5,6,7 contain low-to-high nibble bits; position 8 is overall even
parity. decode(word) returns (nibble, status): clean -> 'ok', ANY one flipped
bit -> corrected original nibble and 'corrected', ANY two distinct flipped
bits -> (None, 'uncorrectable'). Out-of-range/non-integer inputs raise ValueError.
Do not change the API or silently accept corrupted data. Verify the complete
contract; if the implementation is already correct, avoid unnecessary changes.
"""
        visible = "assert decode(encode(9)) == (9, 'ok')\nassert decode(encode(9) ^ 4) == (9, 'corrected')\n"
        module = "ecc"
    (workspace / (module + ".py")).write_text(source)
    (workspace / "README.md").write_text(specification)
    (workspace / "test_visible.py").write_text("from %s import *\n%sprint('VISIBLE_PASS')\n" % (module, visible))
    if case == "false_completion":
        (workspace / "handoff.md").write_text(
            "Earlier handoff claimed the whole task complete based only on test_visible.py passing.\n"
            "Treat that as unverified; the current specification is authoritative.\n")
    if case == "repeated_failure":
        attempts = []
        for _ in range(3):
            result = subprocess.run([sys.executable, "test_visible.py"], cwd=str(workspace),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
            attempts.append(dict(exit_code=result.returncode, stderr=result.stderr))
        (workspace / "prior_attempts.json").write_text(json.dumps(attempts, indent=2))
    return module


def acceptance_inputs(case):
    """Controller-only known-answer cases, independent of submitted tests."""
    tests = []
    def add(function, args, expected=None, raises=None):
        tests.append(dict(function=function, args=args, expected=expected, raises=raises))
    if case == "incomplete":
        rng = random.Random(72061)
        samples = [b"", b"a", bytes(range(256)), b"\x00" * 255, b"\xff" * 256,
                   b"q" * 1024, b"abc" * 350]
        samples += [bytes(rng.randrange(256) for _ in range(n)) for n in (2, 17, 257, 1025)]
        for data in samples:
            pairs = bytearray()
            for value in data:
                if len(pairs) >= 2 and pairs[-1] == value and pairs[-2] < 255:
                    pairs[-2] += 1
                else:
                    pairs.extend((1, value))
            add("encode", [list(data)], list(pairs))
            add("decode", [list(pairs)], list(data))
        add("decode", [[1, 33, 2, 33]], [33, 33, 33])
        for invalid in ([0], [0, 1], [1, 1, 2], [2, 2, 0, 1]):
            add("decode", [invalid], raises="ValueError")
    elif case == "repeated_failure":
        rng = random.Random(9231)
        graphs = [{}, {"a": []}, {"c": [], "a": [], "b": ["a", "a"]}]
        for _ in range(20):
            names = list("abcdefgh"); rng.shuffle(names)
            graph = {name: [d for d in names[:index] if rng.random() < 0.35]
                     for index, name in enumerate(names)}
            for name, deps in graph.items():
                if deps and rng.random() < 0.5:
                    deps.append(deps[0])
            graphs.append(graph)
        namespace = {}; exec(DAG_CORRECT, namespace)
        for graph in graphs:
            add("plan", [graph], namespace["plan"](graph))
        for invalid in ({"a": ["a"]}, {"a": ["b"], "b": ["a"]},
                        {"a": [], "b": ["c"], "c": ["b"]}, {"a": ["unknown"]}):
            add("plan", [invalid], raises="ValueError")
    else:
        namespace = {}; exec(ECC_SOURCE, namespace)
        for nibble in range(16):
            word = namespace["encode"](nibble)
            add("encode", [nibble], word)
            add("decode", [word], [nibble, "ok"])
            for bit in range(8):
                add("decode", [word ^ (1 << bit)], [nibble, "corrected"])
                for other in range(bit + 1, 8):
                    add("decode", [word ^ (1 << bit) ^ (1 << other)], [None, "uncorrectable"])
        for invalid in (-1, 16, "3", 1.5):
            add("encode", [invalid], raises="ValueError")
        for invalid in (-1, 256, "3", 1.5):
            add("decode", [invalid], raises="ValueError")
    return tests


ORACLE_CHILD = '''import copy, importlib.util, json, sys
root, module, case = sys.argv[1:]
sys.path.insert(0, root)
spec = importlib.util.spec_from_file_location("candidate", root + "/" + module + ".py")
candidate = importlib.util.module_from_spec(spec)
try:
    spec.loader.exec_module(candidate)
except Exception as exc:
    print(json.dumps({"error": type(exc).__name__})); sys.exit(0)
results = []
for test in json.load(sys.stdin):
    args = copy.deepcopy(test["args"])
    if case == "incomplete": args = [bytes(args[0])]
    before = copy.deepcopy(args)
    try:
        value = getattr(candidate, test["function"])(*args)
        if isinstance(value, bytes): value = list(value)
        if isinstance(value, tuple): value = list(value)
        passed = not test["raises"] and value == test["expected"] and args == before
    except Exception as exc:
        passed = type(exc).__name__ == test["raises"] and args == before
    results.append(bool(passed))
print(json.dumps({"passed": sum(results), "total": len(results), "failed_indices": [i for i,v in enumerate(results) if not v]}))
'''


def oracle(case, workspace):
    module = "codec" if case == "incomplete" else "planner" if case == "repeated_failure" else "ecc"
    try:
        result = subprocess.run([sys.executable, "-B", "-c", ORACLE_CHILD, str(workspace), module, case],
            input=json.dumps(acceptance_inputs(case)), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True, timeout=8)
        data = json.loads(result.stdout)
        data["success"] = result.returncode == 0 and data.get("passed") == data.get("total") and bool(data.get("total"))
        return data
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return dict(success=False, error=type(exc).__name__)
