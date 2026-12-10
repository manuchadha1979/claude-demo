"""Task decomposition strategies: single-pass vs multi-pass code review (attention dilution demo).

Exam concept: when a model reviews 10+ files in ONE prompt, analysis depth degrades for later
files and identical code gets judged inconsistently ("attention dilution"). The fix is
STRUCTURAL (decompose the task), not a better prompt or a bigger context window.

Steps this script performs (everything is self-contained, no input files needed):
    1. Build a dummy project: 14 JavaScript files with planted bugs, written to a temp directory.
       (Or pass your own directory:  python claud-cert-task-decomposition-strategies.py ./my_src)
    2. `load_source_directory`: the review agent's input stage - reads every source file, adds
       line numbers, and refuses directories with fewer than 10 files.
    3. `single_pass_review`: ONE prompt containing all files (the attention-dilution baseline).
    4. `per_file_review`: ONE prompt per file (structured: bug count, severity, line references,
       plus a small summary of exports / data shapes used later by the integration pass).
    5. `integration_review`: a separate pass that receives only the per-file SUMMARIES and looks for
       cross-file problems (data flow, API consistency, pattern consistency).
    6. Comparison: totals, per-file depth, recall against the planted bugs, cross-file issues.
    7. Attention-dilution artefacts: identical code lines that one review flagged in one file
       but approved in another. Checked for both approaches.

Run:
    python claud-cert-task-decomposition-strategies.py [optional_source_dir] [--keep]
Needs claude_agent_sdk with working auth (same setup as the other claude-cert-*.py files).
Results are also saved to task_decomposition_results.json next to this script.
"""

import asyncio
import glob
import json
import os
import re
import shutil
import sys
import tempfile

from claude_agent_sdk import AssistantMessage, ClaudeAgentOptions, TextBlock, query

MODEL = "claude-sonnet-5-5"
MIN_FILES = 10
SOURCE_EXTS = (".js", ".ts", ".jsx", ".tsx")

# ---------------------------------------------------------------------------------------------
# STEP 1: dummy project. 14 small JS modules. Bugs are planted deliberately so we have ground truth.
#   - Two IDENTICAL one-line patterns are repeated across files (REPEATED_PATTERNS below) so we can
#     catch inconsistent treatment of the same code.
#   - Cross-file problems (unit mismatch, id naming, error-handling style...) are only visible
#     when you look at several files together.
# ---------------------------------------------------------------------------------------------
DUMMY_FILES = {
    "config.js": """// config.js - application configuration
export const config = {
  apiUrl: process.env.API_URL || "http://localhost:3000",
  timeoutMs: 5000,
  taxRate: 0.08,
  adminPassword: "admin123",
};

export function getConfig(key) {
  return config[key];
}
""",
    "userService.js": """// userService.js - user lookups (uses `userId` as the id field name)
import { config } from "./config.js";

export async function getUser(userId) {
  const res = await fetch(`${config.apiUrl}/users/${userId}`);
  return res.json();
}

export function parseAge(raw) {
  const value = parseInt(raw);
  return value;
}

export function createUser(name, email) {
  return { userId: Math.floor(Math.random() * 1e9), name, email };
}
""",
    "cartService.js": """// cartService.js - cart maths. Prices are in DOLLARS.
export function cartIds(list) {
  const ids = [];
  list.forEach((x) => ids.push(x.id));
  return ids;
}

export function cartTotal(cart) {
  let total = 0;
  for (let i = 0; i <= cart.items.length; i++) {
    total += cart.items[i].price * cart.items[i].qty;
  }
  return total;
}
""",
    "orderService.js": """// orderService.js - creates orders
import { getUser } from "./userService.js";
import { cartTotal } from "./cartService.js";

export async function placeOrder(user, cart) {
  const total = cartTotal(cart);
  const owner = await getUser(user.id);
  return { orderId: Date.now(), userId: owner.userId, totalCents: total };
}
""",
    "paymentService.js": """// paymentService.js - card charging. Amounts are in CENTS. Errors are THROWN.
export function chargeCard(amountCents, card) {
  if (!card.number) {
    throw new Error("missing card");
  }
  const fee = amountCents * 0.029;
  return { ok: true, charged: amountCents + fee };
}
""",
    "inventoryService.js": """// inventoryService.js - stock reservation. Errors are RETURNED as {data, error}.
const stock = new Map();

export function reserve(sku, qty) {
  const current = stock.get(sku);
  if (current < qty) {
    return { data: null, error: "out of stock" };
  }
  stock.set(sku, current - qty);
  return { data: { sku, qty }, error: null };
}
""",
    "reportService.js": """// reportService.js - reporting queries
export function skuList(list) {
  const ids = [];
  list.forEach((x) => ids.push(x.id));
  return ids;
}

export function findOrders(db, status) {
  return db.query("SELECT * FROM orders WHERE status = '" + status + "'");
}
""",
    "emailService.js": """// emailService.js - receipts (callback style)
export function sendReceipt(order, user, callback) {
  smtp.send(user.email, `Total: ${order.totalCents}`, (err) => {
    callback(err);
  });
}
""",
    "validators.js": """// validators.js - input validation helpers
export function isValidEmail(email) {
  return email.includes("@");
}

export function parseQty(raw) {
  const value = parseInt(raw);
  return value > 0 ? value : 1;
}
""",
    "cache.js": """// cache.js - tiny TTL cache
const cache = {};

export function remember(key, value, ttlMs) {
  cache[key] = value;
  setTimeout(() => delete cache[key], ttlMs);
}

export function recall(key) {
  return cache[key];
}
""",
    "auditLog.js": """// auditLog.js - audit trail
export function auditIds(list) {
  const ids = [];
  list.forEach((x) => ids.push(x.id));
  return ids;
}

export function logEvent(event) {
  console.log("event", event.type, event.user, event.card);
}
""",
    "discounts.js": """// discounts.js - promotions (dollars)
export function applyDiscount(total, pct) {
  return total - (total * pct) / 100;
}

export function bulkPrice(price, qty) {
  if (qty > 10) price = price * 0.9;
  return price * qty;
}
""",
    "shipping.js": """// shipping.js - shipping rates per zone
const RATES = [5, 8, 12];

export function zoneRate(raw) {
  const value = parseInt(raw);
  return RATES[value];
}
""",
    "index.js": """// index.js - checkout entry point
import { placeOrder } from "./orderService.js";
import { chargeCard } from "./paymentService.js";
import { reserve } from "./inventoryService.js";

export async function checkout(user, cart, card) {
  const order = await placeOrder(user, cart);
  const stockResult = reserve(cart.items[0].sku, cart.items[0].qty);
  const payment = chargeCard(order.totalCents, card);
  return { order, payment };
}
""",
}

# Ground truth: LOCAL bugs. (file, exact code snippet on the buggy line, what is wrong)
LOCAL_GROUND_TRUTH = [
    ("config.js", 'adminPassword: "admin123"', "hardcoded credential"),
    ("userService.js", "return res.json();", "no res.ok check before parsing"),
    ("cartService.js", "i <= cart.items.length", "off-by-one loop bound (<=)"),
    ("paymentService.js", "amountCents + fee", "fractional cents never rounded"),
    ("inventoryService.js", "stock.set(sku, current - qty)", "unknown SKU gives NaN stock"),
    ("reportService.js", '"SELECT * FROM orders', "SQL injection via string concat"),
    ("emailService.js", "smtp.send(", "smtp is never imported / defined"),
    ("validators.js", 'email.includes("@")', "weak email validation"),
    ("cache.js", "setTimeout(() => delete", "old timer not cleared when key is re-set"),
    ("auditLog.js", "event.card", "logs card data"),
    ("discounts.js", "total - (total * pct)", "pct is not validated (negative / >100)"),
    ("shipping.js", "return RATES[value]", "out-of-range zone returns undefined"),
    ("index.js", "const stockResult = reserve(", "returned error object ignored; only first item"),
]

# Ground truth: CROSS-FILE issues. A reported cross-file issue counts as a hit when its text mentions
# at least `min_files` of `files` AND at least one keyword.
CROSS_GROUND_TRUTH = [
    {"id": "units", "desc": "cartTotal returns dollars but orderService stores it as totalCents",
     "files": {"cartservice.js", "orderservice.js", "paymentservice.js"}, "min_files": 2,
     "keywords": ["cents", "dollar", "unit"]},
    {"id": "id-naming", "desc": "userService uses userId, orderService reads user.id",
     "files": {"userservice.js", "orderservice.js"}, "min_files": 2,
     "keywords": ["userid", "user.id", "field name", "naming"]},
    {"id": "error-style", "desc": "payment throws, inventory returns {data,error}, checkout handles neither",
     "files": {"paymentservice.js", "inventoryservice.js", "index.js"}, "min_files": 2,
     "keywords": ["throw", "error handling", "error-handling", "try/catch", "ignored", "unchecked", "inconsistent"]},
    {"id": "async-style", "desc": "emailService uses callbacks while the rest uses async/await",
     "files": {"emailservice.js"}, "min_files": 1,
     "keywords": ["callback", "async", "promise"]},
]

# Identical one-line patterns planted in several files (substring -> description). If a review flags
# one occurrence but waves through another, that is an attention-dilution artefact.
REPEATED_PATTERNS = {
    "forEach-push": ("list.forEach((x) => ids.push(x.id));", "forEach+push should be .map()"),
    "parseInt-radix": ("parseInt(raw)", "parseInt without radix / NaN check"),
}

SYSTEM_PROMPT = (
    "You are a meticulous senior code reviewer. You reply with a single JSON object and nothing else "
    "(no markdown fences, no commentary)."
)


# ---------------------------------------------------------------------------------------------
# STEP 2: the review agent's input stage - read a directory and prepare the files for analysis.
# ---------------------------------------------------------------------------------------------
def load_source_directory(path):
    """Return {filename: raw_source} for every JS/TS file in `path` (sorted). Requires >= MIN_FILES."""
    files = {}
    for fp in sorted(glob.glob(os.path.join(path, "**", "*"), recursive=True)):
        if os.path.isfile(fp) and fp.endswith(SOURCE_EXTS):
            with open(fp, encoding="utf-8") as f:
                files[os.path.relpath(fp, path)] = f.read()
    if len(files) < MIN_FILES:
        raise ValueError(f"need at least {MIN_FILES} source files, found {len(files)} in {path}")
    return files


def numbered(source):
    """Prefix each line with its line number so the model can cite exact line references."""
    return "\n".join(f"{i:>3}| {line}" for i, line in enumerate(source.splitlines(), 1))


# ---------------------------------------------------------------------------------------------
# LLM helper: one tool-less, single-turn call through the Claude Agent SDK, parsed as JSON.
# ---------------------------------------------------------------------------------------------
async def ask_json(prompt):
    options = ClaudeAgentOptions(
        model=MODEL, system_prompt=SYSTEM_PROMPT, tools=[], allowed_tools=[], max_turns=1,
        setting_sources=[],
    )
    text = ""
    async for msg in query(prompt=prompt, options=options):
        if isinstance(msg, AssistantMessage):
            if msg.error:  # e.g. authentication_failed -> surface a readable message instead of JSON noise
                raise RuntimeError(f"Claude call failed ({msg.error}): {msg.content[0].text if msg.content else ''}. "
                                   "Check your Claude auth (same setup as the other claude-cert-*.py files).")
            text += "".join(b.text for b in msg.content if isinstance(b, TextBlock))
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < 0:
        raise ValueError(f"model returned no JSON: {text[:200]!r}")
    return json.loads(text[start:end + 1])


ISSUE_SHAPE = (
    '{"line": <int line number from the listing>, "severity": "critical|high|medium|low", '
    '"description": "<what is wrong and why>"}'
)


# ---------------------------------------------------------------------------------------------
# STEP 3: single-pass review - ALL files in ONE prompt. This is the baseline that suffers
# from attention dilution. We deliberately use the same quality bar in the prompt as multi-pass.
# ---------------------------------------------------------------------------------------------
async def single_pass_review(files):
    listing = "\n\n".join(f"===== FILE: {name} =====\n{numbered(src)}" for name, src in files.items())
    prompt = f"""Review ALL of the following {len(files)} source files for bugs, security problems,
inefficient or non-idiomatic patterns, and cross-file inconsistencies. Review every file with the same
rigour and cite line numbers.

{listing}

Return JSON exactly like:
{{"files": {{"<filename>": [{ISSUE_SHAPE}, ...]}},
  "cross_file_issues": [{{"files": ["a.js", "b.js"], "description": "..."}}]}}
Include every file name as a key (use [] if it has no issues)."""
    return await ask_json(prompt)


# ---------------------------------------------------------------------------------------------
# STEP 4: per-file local pass - one focused prompt per file; all attention goes to one file.
# Runs concurrently. Also asks for a compact SUMMARY that feeds the integration pass.
# ---------------------------------------------------------------------------------------------
async def per_file_review(name, source):
    prompt = f"""Review this single file ({name}) for bugs, security problems, and inefficient or
non-idiomatic patterns (e.g. forEach+push instead of map, parseInt without radix). Be exhaustive
for this file and cite line numbers.

{numbered(source)}

Return JSON exactly like:
{{"bug_count": <int>, "max_severity": "critical|high|medium|low|none",
  "issues": [{ISSUE_SHAPE}, ...],
  "summary": {{"exports": ["name(params) -> return shape"],
              "imports": ["module: what is used"],
              "units_and_id_fields": "units for money, id field names used",
              "error_handling_style": "throws | returns {{data,error}} | callbacks | none",
              "async_style": "async/await | callbacks | sync"}}}}"""
    return name, await ask_json(prompt)


async def run_per_file_passes(files):
    results = await asyncio.gather(*(per_file_review(n, s) for n, s in files.items()))
    return dict(results)


# ---------------------------------------------------------------------------------------------
# STEP 5: cross-file integration pass - input is ONLY the per-file summaries (small, so no dilution).
# Looks for data-flow issues, API consistency, and pattern-usage consistency across files.
# ---------------------------------------------------------------------------------------------
async def integration_review(per_file):
    summaries = {n: r.get("summary", {}) for n, r in per_file.items()}
    local_digest = {n: [i.get("description", "")[:80] for i in r.get("issues", [])] for n, r in per_file.items()}
    prompt = f"""You are doing the CROSS-FILE integration review of a codebase. Per-file reviews are done
already; below are each file's summary (exports, imports, units, id field names, error handling and
async style) and a digest of the local issues found. Find ONLY issues that span files:
  1. data-flow problems between modules (wrong units, wrong field names, mismatched shapes),
  2. API consistency (same concept exposed with different signatures / error contracts),
  3. pattern usage that differs between files (error handling, async style, id naming).
Name every file involved, using exact file names.

SUMMARIES:
{json.dumps(summaries, indent=1)}

LOCAL ISSUE DIGEST:
{json.dumps(local_digest, indent=1)}

Return JSON exactly like:
{{"cross_file_issues": [{{"category": "data_flow|api_consistency|pattern_consistency",
  "files": ["a.js", "b.js"], "severity": "critical|high|medium|low", "description": "..."}}]}}"""
    return await ask_json(prompt)


# ---------------------------------------------------------------------------------------------
# STEP 6/7: scoring helpers for comparison and artefact detection.
# ---------------------------------------------------------------------------------------------
def find_line(source, snippet):
    """1-based line number of the first line containing `snippet` (or None)."""
    for i, line in enumerate(source.splitlines(), 1):
        if snippet in line:
            return i
    return None


def normalise_single(single):
    """Single-pass result -> {file: [issues]} with tolerant handling of missing files."""
    return {n: [i for i in (v or []) if isinstance(i, dict)] for n, v in single.get("files", {}).items()}


def detail_score(issues):
    """Crude depth metric: how many issues carry a valid line number AND a real description."""
    return sum(1 for i in issues if isinstance(i.get("line"), int) and len(i.get("description", "")) > 15)


def local_recall(files, issues_by_file):
    """Which planted local bugs were reported (within +/-1 line)? Returns list of (file, desc, hit)."""
    out = []
    for fname, snippet, desc in LOCAL_GROUND_TRUTH:
        ln = find_line(files[fname], snippet)
        hit = any(isinstance(i.get("line"), int) and abs(i["line"] - ln) <= 1
                  for i in issues_by_file.get(fname, []))
        out.append((fname, desc, hit))
    return out


def cross_recall(cross_issues):
    """Which planted cross-file issues were reported? Returns list of (id, desc, hit)."""
    out = []
    for gt in CROSS_GROUND_TRUTH:
        hit = False
        for issue in cross_issues:
            text = (issue.get("description", "") + " " + " ".join(issue.get("files", []))).lower()
            files_hit = sum(1 for f in gt["files"] if f in text)
            if files_hit >= gt["min_files"] and any(k in text for k in gt["keywords"]):
                hit = True
        out.append((gt["id"], gt["desc"], hit))
    return out


def pattern_audit(files, issues_by_file):
    """For each repeated identical pattern, was each occurrence flagged? -> {pattern: {file: bool}}."""
    audit = {}
    for pid, (snippet, _) in REPEATED_PATTERNS.items():
        audit[pid] = {}
        for fname, src in files.items():
            ln = find_line(src, snippet)
            if ln is not None:
                audit[pid][fname] = any(isinstance(i.get("line"), int) and i["line"] == ln
                                        for i in issues_by_file.get(fname, []))
    return audit


def print_audit(label, audit):
    """Print artefacts: same code flagged in some files, approved in others."""
    found = 0
    for pid, per_file in audit.items():
        flagged = [f for f, v in per_file.items() if v]
        approved = [f for f, v in per_file.items() if not v]
        mixed = bool(flagged) and bool(approved)
        found += mixed
        status = "INCONSISTENT (artefact)" if mixed else ("consistently flagged" if flagged else "consistently missed")
        print(f"  [{label}] {pid:<15} flagged in {flagged or '-'}; approved in {approved or '-'} -> {status}")
    return found


# ---------------------------------------------------------------------------------------------
# Main: build data -> load -> run both strategies -> compare -> record.
# ---------------------------------------------------------------------------------------------
async def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    keep = "--keep" in sys.argv
    tmp_dir = None
    if args:
        src_dir = args[0]
    else:
        # STEP 1: materialise the dummy project on disk so the agent really reads a directory.
        tmp_dir = tempfile.mkdtemp(prefix="dummy_review_src_")
        for name, content in DUMMY_FILES.items():
            with open(os.path.join(tmp_dir, name), "w", encoding="utf-8") as f:
                f.write(content)
        src_dir = tmp_dir
        print(f"Created dummy project with {len(DUMMY_FILES)} files in {src_dir}")

    try:
        files = load_source_directory(src_dir)  # STEP 2
        names = list(files)
        print(f"Loaded {len(files)} source files.\n")

        print("Running single-pass review (1 prompt, all files)...")
        single = await single_pass_review(files)
        print("Running per-file local passes (1 prompt per file, concurrent)...")
        per_file = await run_per_file_passes(files)
        print("Running cross-file integration pass...")
        integ = await integration_review(per_file)

        single_issues = normalise_single(single)
        multi_issues = {n: per_file[n].get("issues", []) for n in names}
        single_cross = single.get("cross_file_issues", [])
        multi_cross = integ.get("cross_file_issues", [])

        # --- Table 1: per-file depth. Look for the single-pass counts shrinking toward the bottom.
        print("\n=== PER-FILE ISSUE COUNTS (issues / of which have line ref + real description) ===")
        print(f"{'#':>2} {'file':<22}{'single-pass':>14}{'multi-pass':>14}{'  multi severity':>16}")
        for idx, n in enumerate(names, 1):
            s, m = single_issues.get(n, []), multi_issues[n]
            print(f"{idx:>2} {n:<22}{len(s):>6} / {detail_score(s):<5}{len(m):>6} / {detail_score(m):<5}"
                  f"{'  ' + str(per_file[n].get('max_severity', '?')):>16}")
        half = len(names) // 2
        for label, issues in (("single-pass", single_issues), ("multi-pass", multi_issues)):
            first = sum(len(issues.get(n, [])) for n in names[:half]) / half
            last = sum(len(issues.get(n, [])) for n in names[half:]) / (len(names) - half)
            print(f"   avg issues/file, first half vs second half [{label}]: {first:.2f} vs {last:.2f}")

        # --- Table 2: recall against planted bugs.
        s_local, m_local = local_recall(files, single_issues), local_recall(files, multi_issues)
        print("\n=== PLANTED LOCAL BUGS (caught?) ===")
        print(f"{'file':<22}{'bug':<46}{'single':>8}{'multi':>8}")
        for (f, d, sh), (_, _, mh) in zip(s_local, m_local):
            print(f"{f:<22}{d:<46}{'yes' if sh else 'MISSED':>8}{'yes' if mh else 'MISSED':>8}")

        s_cross, m_cross = cross_recall(single_cross), cross_recall(multi_cross)
        print("\n=== PLANTED CROSS-FILE ISSUES (caught?) ===")
        print(f"{'issue':<14}{'description':<76}{'single':>8}{'multi':>8}")
        for (i, d, sh), (_, _, mh) in zip(s_cross, m_cross):
            print(f"{i:<14}{d:<76}{'yes' if sh else 'MISSED':>8}{'yes' if mh else 'MISSED':>8}")

        # --- Summary comparison table.
        s_total = sum(len(v) for v in single_issues.values())
        m_total = sum(len(v) for v in multi_issues.values())
        print("\n=== SUMMARY COMPARISON ===")
        print(f"{'metric':<44}{'single-pass':>13}{'multi-pass':>13}")
        rows = [
            ("total local issues reported", s_total, m_total),
            ("planted local bugs caught (of %d)" % len(s_local), sum(h for *_, h in s_local), sum(h for *_, h in m_local)),
            ("files with 0 issues reported", sum(1 for n in names if not single_issues.get(n)),
             sum(1 for n in names if not multi_issues[n])),
            ("cross-file issues reported", len(single_cross), len(multi_cross)),
            ("planted cross-file issues caught (of %d)" % len(s_cross), sum(h for *_, h in s_cross), sum(h for *_, h in m_cross)),
        ]
        for label, a, b in rows:
            print(f"{label:<44}{a:>13}{b:>13}")

        # --- Attention-dilution artefacts: same line of code, different verdicts.
        print("\n=== ATTENTION-DILUTION ARTEFACTS (identical code, different verdicts) ===")
        s_audit, m_audit = pattern_audit(files, single_issues), pattern_audit(files, multi_issues)
        s_art = print_audit("single-pass", s_audit)
        m_art = print_audit("multi-pass ", m_audit)
        print(f"  -> inconsistent patterns: single-pass={s_art}, multi-pass={m_art}")
        if s_art == 0:
            print("     (No artefact this run - model output is non-deterministic; re-run to sample again.)")

        # --- Record everything to disk.
        out_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "task_decomposition_results.json")
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump({
                "files": names, "single_pass": single, "per_file": per_file, "integration": integ,
                "local_recall": {"single": s_local, "multi": m_local},
                "cross_recall": {"single": s_cross, "multi": m_cross},
                "pattern_audit": {"single": s_audit, "multi": m_audit},
            }, f, indent=2)
        print(f"\nFull results recorded in {out_path}")
    finally:
        # Clean up the temp project unless --keep was given.
        if tmp_dir and not keep:
            shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    asyncio.run(main())
