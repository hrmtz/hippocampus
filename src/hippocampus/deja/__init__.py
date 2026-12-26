"""deja-code — cross-repo 車輪再発明検出.

"Have we written this before?" — function-level semantic index of allowlisted
repos (schema `code`), queried by the Stop-hook advisor and the `deja search`
CLI (dispatched from hippocampus.cli._MODULE_COMMANDS):
  hippocampus deja index  [--repo NAME] [--dry-run] [--full]
  hippocampus deja search "query text" [-k 5] [--exclude-repo NAME]
  hippocampus deja stats
  hippocampus deja sweep  [--threshold 0.80] [--json] [--out PATH]
  hippocampus deja adoption [--json] [--record-outcomes]
                             [--tally RECORD_ID MARK]
"""
from __future__ import annotations

import argparse
import sys

# Per-section cap for the human `deja sweep` view. The full report is always
# available via --json / --out; this only bounds terminal flooding when a low
# threshold on a large index produces thousands of pairs.
_HUMAN_HIT_CAP = 25


def _cmd_index(args) -> int:
    from .index import run_index
    return run_index(args.repo, args.dry_run, args.full)


def _cmd_search(args) -> int:
    import psycopg2
    from pgvector.psycopg2 import register_vector

    from ..config import Settings
    from ..embed.client import EmbedClient
    from ..temporal_config import apply_dense_recall_floor

    settings = Settings.load()
    conn = psycopg2.connect(settings.pg_url, connect_timeout=10)
    register_vector(conn)
    with conn.cursor() as cur:
        apply_dense_recall_floor(cur)
    conn.commit()
    try:
        vec = EmbedClient().encode(args.query, where="cli.deja-search",
                                   max_length=1024)
        cur = conn.cursor()
        sql = """
            SELECT f.repo_id, f.path, ck.symbol, ck.kind,
                   ck.start_line, -(ck.dense <#> %s::halfvec) AS sim
            FROM code.chunks ck
            JOIN code.files f ON f.file_id = ck.file_id
            WHERE ck.dense IS NOT NULL
        """
        params: list = [vec]
        if args.exclude_repo:
            sql += " AND f.repo_id <> %s"
            params.append(args.exclude_repo)
        sql += " ORDER BY ck.dense <#> %s::halfvec LIMIT %s"
        params.extend([vec, args.k])
        cur.execute(sql, params)
        rows = cur.fetchall()
        if not rows:
            print("no hits (is the index populated? try: hippocampus deja stats)")
            return 0
        for repo, path, symbol, kind, line, sim in rows:
            print(f"  {sim:.4f}  {repo} {path}:{line}  {symbol} ({kind})")
        return 0
    finally:
        conn.close()


def _cmd_stats(args) -> int:
    import json
    import os

    # `--source --json` is the machine-readable, file-local measurement path:
    # emit ONLY the isolated pretool aggregation as standalone JSON — no PG
    # query, no Stop-surface read — so consumers get valid JSON and the path
    # stays isolated even when PG/Stop are unavailable (§9).
    if getattr(args, "source", False) and getattr(args, "json", False):
        from . import pretool_stats
        print(json.dumps(pretool_stats.collect(), ensure_ascii=False, indent=2))
        return 0

    import psycopg2

    from ..config import Settings

    settings = Settings.load()
    conn = psycopg2.connect(settings.pg_url, connect_timeout=10)
    try:
        cur = conn.cursor()
        cur.execute("""
            SELECT r.repo_id, r.file_count, r.chunk_count, r.indexed_at
            FROM code.repos r ORDER BY r.repo_id""")
        rows = cur.fetchall()
        if not rows:
            print("index empty — run: hippocampus deja index")
        else:
            print(f"{'repo':<28} {'files':>6} {'chunks':>7}  indexed_at")
            for repo, files, chunks, ts in rows:
                print(f"{repo:<28} {files:>6} {chunks:>7}  {ts}")
        cur.execute("SELECT COUNT(*) FROM code.chunks WHERE dense IS NULL")
        nulls = cur.fetchone()[0]
        print(f"dense NULL: {nulls}" + ("  (!! embed gap)" if nulls else ""))
    finally:
        conn.close()

    log_path = os.path.expanduser("~/.local/state/deja_code/advisor.jsonl")
    fired = near = 0
    try:
        with open(log_path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if rec.get("fired"):
                    fired += 1
                else:
                    near += 1
        print(f"advisor log (Stop surface): fired={fired} near-miss={near} ({log_path})")
    except OSError:
        print("advisor log (Stop surface): none yet (Phase 1 hook not active or no events)")

    if getattr(args, "source", False):
        _print_pretool_stats(args)
    return 0


def _print_pretool_stats(args) -> None:
    """Source×outcome breakdown of the PreTool/PostTool advisory logs (§9).

    Separate from the Stop `advisor.jsonl` totals above — the pretool logs are a
    distinct, versioned, source-tagged surface, so Stop stats are uncontaminated.
    The `--json` variant is handled earlier in `_cmd_stats` as a file-local path;
    this human view is reached only for `--source` without `--json`.
    """
    from . import pretool_stats

    report = pretool_stats.collect()
    print()
    print(f"pretool advisory logs (source×outcome, "
          f"{report['completion_total']} invocations across rotations):")
    if not report["by_source"]:
        print("  none yet (PreTool/PostTool advisory hook not active or no events)")
    for source, st in report["by_source"].items():
        lat = st["latency"]
        print(f"  [{source}] invocations={st['invocations']} "
              f"fired={st['fired_invocations']} zero-eligible={st['zero_eligible']} "
              f"timed_out={st['timed_out']} "
              f"latency(p50/p95/max ms)={lat['p50_ms']}/{lat['p95_ms']}/{lat['max_ms']}")
        for reason, count in st["outcomes"].items():
            print(f"       {reason:28} {count}")
    adv = report["advisory"]
    print(f"  candidate hits: {report['advisory_total']}  "
          f"fired={adv['fired_total']} (probe={adv['probe_fired']} "
          f"organic={adv['organic_fired']}, distinct organic={adv['organic_fired_distinct']})")
    print(f"  sim(min/p50/max)={adv['sim']['min']}/{adv['sim']['p50']}/{adv['sim']['max']}")
    if adv["organic_fired"] == 0 and adv["fired_total"] > 0:
        print("  ⚠ all fired advisories are probe-file artifacts — "
              "no organic demand signal yet (activation gate: HOLD)")


def _cmd_doctor(args) -> int:
    import json

    from . import doctor

    def display(value: str) -> str:
        """Quote untrusted git/allowlist text for control-safe terminals."""
        return json.dumps(value, ensure_ascii=True)

    report = doctor.run()
    if getattr(args, "json", False):
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    icon = {"ok": "✓", "insufficient_data": "·", "warn": "!", "crit": "✗"}
    print(f"deja doctor — overall: {report['overall']}  "
          f"({report['completion_total']} invocations across rotations)")
    print(f"  hook health: {report['hook_overall']}")
    if not report["sources"]:
        print("  no completion records yet (hook inactive or no events)")
    else:
        for source, diag in report["sources"].items():
            print(f"  [{source}] {diag['overall']}  "
                  f"({diag['invocations']} invocations)")
            for name, chk in diag["checks"].items():
                print(f"    {icon.get(chk['status'], '?')} {name:20} "
                      f"{chk['status']:18} {chk['detail']}")

    untracked = report["untracked"]
    if untracked["complete"]:
        total_label = str(untracked["total"])
    else:
        total_label = f"at least {untracked['observed_total']} (scan incomplete)"
    print(f"  {icon.get(untracked['status'], '?')} untracked visibility: "
          f"{total_label} UNLANDED / not indexed")
    if untracked["allowlist"]["status"] != "ok":
        print("    ! allowlist scan failed — "
              f"{untracked['allowlist']['status']}")
    for repo in untracked["repos"]:
        if repo["status"] != "ok":
            suffix = (f" (git rc={repo['git_returncode']})"
                      if "git_returncode" in repo else "")
            print(f"    ! {display(repo['repo'])}: scan failed — "
                  f"{repo['status']}{suffix}")
            continue
        print(f"    [{display(repo['repo'])}] {repo['count']} "
              "UNLANDED / not indexed")
        for discovered in repo["paths"]:
            print(f"      {display(discovered['path'])} "
                  f"({discovered['discovery_kind']})")
        if repo["truncated"]:
            print(f"      … {repo['truncated']} more "
                  "(JSON is also bounded per repo)")
    return 0


def _cmd_adoption(args) -> int:
    import json

    from . import adoption

    if args.tally:
        identity, mark = args.tally
        path = adoption.record_tally(args.state_dir, identity, mark)
        print(f"recorded {identity}={mark} → {path}")
        return 0

    if args.record_outcomes:
        result = adoption.materialize_outcomes(
            state_dir=args.state_dir,
            worksheet_final=args.worksheet,
        )
        if not args.json:
            print(f"outcomes: appended={result['appended_n']} "
                  f"eligible={result['eligible_n']} → {result['path']}")

    report = adoption.collect(
        state_dir=args.state_dir,
        worksheet_final=args.worksheet,
    )
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    gate = report["adoption"]
    print(f"deja adoption — classified={report['n_classified']} "
          f"excluded-probe={report['n_excluded_probe']} "
          f"organic-pretool={report['organic_pretool_n']}")
    if gate is None:
        print("  gate metric: unavailable (no adjudication worksheet)")
    else:
        print(f"  P(acted|fired,reusable): {gate['rate']} "
              f"Wilson-95={gate['wilson95']} "
              f"decided={gate['n_decided']}/{gate['n_total']} "
              f"coverage={gate['coverage']}")
    complement = report["unconditional_complement"]
    print(f"  P(acted|fired), non-gate: {complement['rate']} "
          f"decided={complement['n_decided']}/{complement['n_total']}")
    tally = report["tally"]
    if tally["decided_n"]:
        print(f"  tally: rate={tally['rate']} n={tally['decided_n']} "
              f"detector-agreement={tally['agreement']} "
              f"overlap-n={tally['agreement_n']}")
    for note in report["notes"]:
        print(f"  ! {note}")
    return 0


def _cmd_sweep(args) -> int:
    import json

    from . import sweep

    report = sweep.run(threshold=args.threshold)
    wrote_file = False
    if getattr(args, "out", None):
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=2)
        wrote_file = True
    if getattr(args, "json", False):
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    # --out is the "give me the full report as a file" path; the complete data
    # lives there, so don't ALSO flood stdout — a one-line receipt is enough.
    if wrote_file:
        print(f"deja sweep — chunks={report['n_chunks']} "
              f"exact-pairs={report['exact']['pair_count']} "
              f"semantic-pairs={report['semantic']['pair_count']} "
              f"→ {args.out}")
        return 0

    ex, sem = report["exact"], report["semantic"]
    print(f"deja sweep — chunks={report['n_chunks']} threshold={args.threshold} "
          f"exact-pairs={ex['pair_count']} semantic-pairs={sem['pair_count']}")

    # Human view caps each section (the full/unbounded report is --json / --out).
    # A low threshold on a large index yields thousands of semantic pairs, so an
    # uncapped dump would flood the terminal — mirror the cluster [:N] cap.
    def _print_capped(hits, fmt):
        for h in hits[:_HUMAN_HIT_CAP]:
            print(fmt(h))
        extra = len(hits) - _HUMAN_HIT_CAP
        if extra > 0:
            print(f"  … and {extra} more (use --json / --out for the full list)")

    # EXACT and SEMANTIC printed as SEPARATE sections — literal copies are safe
    # to consolidate; semantic-near must be grep-verified first (#89 rail).
    print("\n== EXACT CROSS-REPO COPIES (literal copy-paste, safe to consolidate) ==")
    if not ex["hits"]:
        print("  none")
    _print_capped(ex["hits"], lambda h:
                  f"[{h['lines']:4d} ln | occ={h['occurrences_in_repos']}] "
                  f"{h['repo_a']}:{h['path_a']}:{h['symbol_a']}  ==  "
                  f"{h['repo_b']}:{h['path_b']}:{h['symbol_b']}")

    print("\n== SEMANTIC NEAR-MATCHES (grep-verify before acting) ==")
    if not sem["hits"]:
        print("  none")
    _print_capped(sem["hits"], lambda h:
                  f"[sim={h['sim']:.2f} | ~{h['lines']:4d} ln | "
                  f"occ={h['occurrences_in_repos']}] "
                  f"{h['repo_a']}:{h['path_a']}:{h['symbol_a']}  ~~  "
                  f"{h['repo_b']}:{h['path_b']}:{h['symbol_b']}")

    print(f"\n== CROSS-REPO CLUSTERS ({len(report['clusters'])}) ==")
    for c in report["clusters"][:_HUMAN_HIT_CAP]:
        head = c["members"][0]
        print(f"[{c['size']:2d} chunks | {c['total_lines']:4d} ln | "
              f"exact={c['exact_copies']:2d} | sim={c['max_sim']:.2f}] "
              f"{'+'.join(c['repos'])} :: {head['symbol']} ({head['path']})")
    if len(report["clusters"]) > _HUMAN_HIT_CAP:
        print(f"  … and {len(report['clusters']) - _HUMAN_HIT_CAP} more "
              f"(use --json / --out for the full list)")
    return 0


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="hippocampus deja",
                                 description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_index = sub.add_parser("index", help="incremental index of allowlisted repos")
    p_index.add_argument("--repo", help="single repo (must be allowlisted)")
    p_index.add_argument("--dry-run", action="store_true")
    p_index.add_argument("--full", action="store_true",
                         help="re-chunk every file even if file_sha unchanged")
    p_index.set_defaults(fn=_cmd_index)

    p_search = sub.add_parser("search", help="semantic top-k over the index")
    p_search.add_argument("query")
    p_search.add_argument("-k", type=int, default=5)
    p_search.add_argument("--exclude-repo")
    p_search.set_defaults(fn=_cmd_search)

    p_stats = sub.add_parser("stats", help="index + advisor-log summary")
    p_stats.add_argument("--source", action="store_true",
                         help="add PreTool/PostTool source×outcome breakdown (§9)")
    p_stats.add_argument("--json", action="store_true",
                         help="emit the --source breakdown as JSON")
    p_stats.set_defaults(fn=_cmd_stats)

    p_doctor = sub.add_parser("doctor",
                              help="zero-eligible / excessive-timeout canary (§9)")
    p_doctor.add_argument("--json", action="store_true",
                          help="emit the health summary as JSON")
    p_doctor.set_defaults(fn=_cmd_doctor)

    p_sweep = sub.add_parser(
        "sweep", help="batch cross-repo duplication audit (exact vs semantic)")
    p_sweep.add_argument("--threshold", type=float, default=0.80,
                         help="cosine threshold for a semantic-near pair (default 0.80)")
    p_sweep.add_argument("--json", action="store_true",
                         help="emit the full sweep report as JSON")
    p_sweep.add_argument("--out",
                         help="also write the full JSON report to this path")
    p_sweep.set_defaults(fn=_cmd_sweep)

    from .pretool_stats import DEFAULT_STATE_DIR

    p_adoption = sub.add_parser(
        "adoption", help="offline adoption detector + adjudication join (§7)")
    p_adoption.add_argument("--json", action="store_true",
                            help="emit the adoption report as JSON")
    p_adoption.add_argument("--state-dir", default=DEFAULT_STATE_DIR,
                            help="advisory/tally state directory")
    p_adoption.add_argument("--worksheet",
                            help="worksheet.final.jsonl override")
    p_adoption.add_argument(
        "--record-outcomes", action="store_true",
        help="append definitive E1/E2/manual decisions to adoption_outcomes.jsonl")
    p_adoption.add_argument(
        "--tally", nargs=2, metavar=("IDENTITY", "MARK"),
        choices=None,
        help="append legacy record-id or sha256 advisory-id mark "
             "(accepted, ignored, or na)")
    p_adoption.set_defaults(fn=_cmd_adoption)

    args = ap.parse_args(argv)
    try:
        return args.fn(args)
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print(f"deja: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
