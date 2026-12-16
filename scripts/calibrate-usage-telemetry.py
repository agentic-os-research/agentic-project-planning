#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
# Copyright (C) 2026 James Morris
"""Model-neutral usage-telemetry analyzer and plan-bound budget calculator.

Ingests call-level or pre-aggregated usage records from CSV, JSONL, or an
arbitrary SQLite table (via configurable `--table` and `--col-*` mappings), or
generates purely synthetic records (`--demo`) from an explicit round-number
rate card to illustrate prompt-cache crossover math.

Key invariants:
- Normalizes `inclusive` vs `exclusive` input-token accounting (`--input-accounting`).
- Reports run-level distributions (`runs`, `p50`/`p90` calls/run & credits/run,
  plus run-length strata `1-5`, `6-30`, `31+` calls) whenever `run_id` exists.
- Supports `--anonymize` (`Model-1..N`) so exported tables never leak internal
  or confidential model identifiers.
- Projects milestone budgets ONLY when given an explicit `--plan-spec` JSON
  mapping milestones and tiers to bound models and estimated runs or calls.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import sqlite3
import sys
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class RawRecord:
    model: str
    run_id: str | None
    calls: int
    priced_calls: int
    raw_input: int
    cache_read: int
    cache_write: int
    output_tokens: int
    credits: float | None


@dataclass
class ModelSummary:
    model: str
    calls: int = 0
    priced_calls: int = 0
    fresh_input: int = 0
    cache_read: int = 0
    cache_write: int = 0
    output_tokens: int = 0
    total_credits: float = 0.0
    run_calls: dict[str, int] = field(default_factory=dict)
    run_credits: dict[str, float] = field(default_factory=dict)
    unpriced_runs: set[str] = field(default_factory=set)

    @property
    def gross_input(self) -> int:
        return self.fresh_input + self.cache_read + self.cache_write

    @property
    def cache_read_pct(self) -> float:
        return (100.0 * self.cache_read / self.gross_input) if self.gross_input else 0.0

    @property
    def cache_write_pct(self) -> float:
        return (100.0 * self.cache_write / self.gross_input) if self.gross_input else 0.0

    @property
    def avg_gross_in_k(self) -> float:
        return (self.gross_input / self.calls / 1000.0) if self.calls else 0.0

    @property
    def avg_out(self) -> float:
        return (self.output_tokens / self.calls) if self.calls else 0.0

    @property
    def avg_credits_per_call(self) -> float | None:
        if self.priced_calls <= 0:
            return None
        return self.total_credits / self.priced_calls

    @property
    def priced_coverage_pct(self) -> float:
        return (100.0 * self.priced_calls / self.calls) if self.calls else 0.0

    @property
    def run_count(self) -> int:
        return len(self.run_calls)

    def run_percentiles_and_mean(self) -> tuple[float | None, float | None, float | None, float | None, float | None]:
        if not self.run_calls:
            return (None, None, None, None, None)
        calls_sorted = sorted(float(v) for v in self.run_calls.values())
        priced_run_vals = sorted(
            v for k, v in self.run_credits.items() if k not in self.unpriced_runs
        )
        c_p50 = percentile(calls_sorted, 0.50)
        c_p90 = percentile(calls_sorted, 0.90)
        cr_mean = (sum(priced_run_vals) / len(priced_run_vals)) if priced_run_vals else None
        cr_p50 = percentile(priced_run_vals, 0.50) if priced_run_vals else None
        cr_p90 = percentile(priced_run_vals, 0.90) if priced_run_vals else None
        return (c_p50, c_p90, cr_mean, cr_p50, cr_p90)

    def run_strata_credits_per_call(self) -> dict[str, float | None]:
        buckets: dict[str, list[tuple[float, int]]] = {"1_5": [], "6_30": [], "31_plus": []}
        for rid, c_cnt in self.run_calls.items():
            if rid in self.unpriced_runs or rid not in self.run_credits:
                continue
            key = "1_5" if c_cnt <= 5 else ("6_30" if c_cnt <= 30 else "31_plus")
            buckets[key].append((self.run_credits[rid], c_cnt))
        out: dict[str, float | None] = {}
        for key, items in buckets.items():
            tot_c = sum(cnt for _, cnt in items)
            out[key] = round(sum(cr for cr, _ in items) / tot_c, 4) if tot_c > 0 else None
        return out


def percentile(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = q * (len(sorted_vals) - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return sorted_vals[lo]
    frac = pos - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def weighted_median(pairs: list[tuple[float, int]]) -> float:
    """Conventional call-weighted median over (value, positive_weight) pairs."""
    valid = sorted((v, w) for v, w in pairs if w > 0)
    if not valid:
        return 0.0
    total_w = sum(w for _, w in valid)
    half = total_w / 2.0
    cum = 0
    for idx, (val, weight) in enumerate(valid):
        cum += weight
        if cum > half:
            return val
        if cum == half and idx + 1 < len(valid):
            return 0.5 * (val + valid[idx + 1][0])
    return valid[-1][0]


def parse_opt_float(val: object) -> float | None:
    if val is None:
        return None
    if isinstance(val, (int, float)):
        f = float(val)
    else:
        s = str(val).strip()
        if s == "":
            return None
        f = float(s)
    if not math.isfinite(f):
        raise ValueError(f"Non-finite numeric value: {val!r}")
    return f


def parse_int(val: object, default: int = 0) -> int:
    f = parse_opt_float(val)
    if f is None:
        return default
    i = int(round(f))
    if abs(f - i) > 1e-6:
        raise ValueError(f"Expected integer value, got {val!r}")
    return i


def spec_count(value: object, where: str) -> int:
    """Parse a plan-spec allocation as a non-negative whole number, never truncating."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{where} must be a non-negative whole number, got {value!r}")
    if isinstance(value, float) and (not math.isfinite(value) or value != int(value)):
        raise ValueError(f"{where} must be a non-negative whole number, got {value!r}")
    count = int(value)
    if count < 0:
        raise ValueError(f"{where} must be a non-negative whole number, got {value!r}")
    return count


def spec_number(value: object, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{where} must be a number, got {value!r}")
    return float(value)


def safe_text(value: object) -> str:
    """Escape control and invisible characters so untrusted labels cannot rewrite the terminal."""
    out = []
    for ch in str(value):
        if ch.isprintable():
            out.append(ch)
        else:
            out.append(f"\\x{ord(ch):02x}" if ord(ch) < 0x100 else f"\\u{ord(ch):04x}")
    return "".join(out)


def row_to_raw(row: dict[str, object], cost_scale: float) -> RawRecord:
    model_val = row.get("model") or row.get("model_id")
    if not model_val or not str(model_val).strip():
        raise ValueError("Missing required 'model' (or 'model_id') field")
    calls = parse_int(row.get("calls"), 1)
    if calls <= 0:
        raise ValueError(f"'calls' must be positive, got {calls}")
    raw_credits = parse_opt_float(row.get("credits"))
    if raw_credits is None:
        priced_calls = 0
        credits = None
    else:
        priced_calls = parse_int(row.get("priced_calls"), calls)
        if priced_calls < 0 or priced_calls > calls:
            raise ValueError(f"'priced_calls' ({priced_calls}) outside 0..calls ({calls})")
        credits = raw_credits / cost_scale
        if credits < 0:
            raise ValueError(f"'credits' cannot be negative: {credits}")
        if priced_calls == 0 and credits > 0:
            raise ValueError(
                f"'credits' ({credits}) reported with priced_calls = 0; credits must be "
                "attributed to at least one priced call"
            )

    raw_in = parse_int(row.get("input_tokens"), 0)
    c_read = parse_int(row.get("cache_read_tokens"), 0)
    c_write = parse_int(row.get("cache_write_tokens"), 0)
    out_tok = parse_int(row.get("output_tokens"), 0)
    if min(raw_in, c_read, c_write, out_tok) < 0:
        raise ValueError("Token counts cannot be negative")

    run_raw = row.get("run_id")
    run_id = str(run_raw).strip() if run_raw not in (None, "") else None
    return RawRecord(
        model=str(model_val).strip(),
        run_id=run_id,
        calls=calls,
        priced_calls=priced_calls,
        raw_input=raw_in,
        cache_read=c_read,
        cache_write=c_write,
        output_tokens=out_tok,
        credits=credits,
    )


def load_csv(path: Path, cost_scale: float) -> list[RawRecord]:
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        return [row_to_raw(r, cost_scale) for r in reader]


def load_jsonl(path: Path, cost_scale: float) -> list[RawRecord]:
    records: list[RawRecord] = []
    with path.open("r", encoding="utf-8-sig") as fh:
        for lineno, line in enumerate(fh, start=1):
            s = line.strip()
            if not s:
                continue
            obj = json.loads(s)
            if not isinstance(obj, dict):
                raise ValueError(f"Line {lineno}: expected JSON object")
            records.append(row_to_raw(obj, cost_scale))
    return records


def quote_ident(ident: str) -> str:
    if not ident or any(ch in ident for ch in ('"', "\x00", ";")):
        raise ValueError(f"Unsafe SQL identifier: {ident!r}")
    return f'"{ident}"'


def load_sqlite(args: argparse.Namespace) -> list[RawRecord]:
    if args.since and not args.col_timestamp:
        raise ValueError("--since requires --col-timestamp to be specified")
    uri = f"{args.sqlite.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    tbl = quote_ident(args.table)
    c_model = quote_ident(args.col_model)
    c_in = quote_ident(args.col_input)
    c_read = quote_ident(args.col_cache_read)
    c_write = quote_ident(args.col_cache_write)
    c_out = quote_ident(args.col_output)
    c_cost = quote_ident(args.col_credits)
    run_expr = quote_ident(args.col_run_id) if args.col_run_id else "NULL"
    calls_expr = quote_ident(args.col_calls) if args.col_calls else "1"
    pcalls_expr = (
        quote_ident(args.col_priced_calls)
        if args.col_priced_calls
        else f"CASE WHEN {c_cost} IS NOT NULL THEN {calls_expr} ELSE 0 END"
    )
    # SQLite quietly reads a quoted name that matches no column as a string constant,
    # so a mistyped column option would otherwise produce plausible but wrong numbers.
    known = {row[1] for row in conn.execute(f"PRAGMA table_info({tbl})")}
    if not known:
        conn.close()
        raise ValueError(f"Table {args.table!r} not found in {args.sqlite}")
    wanted = [
        args.col_model, args.col_input, args.col_cache_read, args.col_cache_write, args.col_output,
        args.col_credits, args.col_run_id, args.col_calls, args.col_priced_calls, args.col_timestamp,
    ]
    missing = sorted({col for col in wanted if col and col not in known})
    if missing:
        conn.close()
        raise ValueError(f"Column(s) {missing} not found in table {args.table!r}")

    where_sql = ""
    params: tuple[object, ...] = ()
    if args.since and args.col_timestamp:
        where_sql = f"WHERE {quote_ident(args.col_timestamp)} >= ?"
        params = (args.since,)

    query = f"""
        SELECT
            {c_model} AS model,
            {run_expr} AS run_id,
            {calls_expr} AS calls,
            {pcalls_expr} AS priced_calls,
            COALESCE({c_in}, 0) AS input_tokens,
            COALESCE({c_read}, 0) AS cache_read_tokens,
            COALESCE({c_write}, 0) AS cache_write_tokens,
            COALESCE({c_out}, 0) AS output_tokens,
            {c_cost} AS credits
        FROM {tbl}
        {where_sql}
    """
    rows = conn.execute(query, params).fetchall()
    conn.close()
    return [row_to_raw(dict(r), args.cost_scale) for r in rows]


def build_demo_records() -> list[RawRecord]:
    """Generate synthetic runs from an explicit round-number rate card.

    Illustrates three core effects:
    1. Cache crossover: `synth-high-cache-tier` (sticker 100 cr/1M fresh, 10 cr/1M
       cache-read) beats `synth-low-cache-tier` (sticker 60 cr/1M fresh, 30 cr/1M
       cache-read) once runs amortize prompt cache (`3.650` vs `10.260` cr/call at
       25-call steady state).
    2. Run-length variance (`p50` vs `p90` credits/run across 4-, 20-, and 45-call runs).
    3. Mechanical tier: `synth-mechanical-tier` runs deterministic chores at ~0.09 cr/call.
    """
    specs = [
        # (name, run_lengths, gross_in, base_read_frac, write_frac, out_tok, p_in, p_read, p_write, p_out)
        ("synth-high-cache-tier", [4, 15, 20, 25, 30, 45] * 5, 200_000, 0.95, 0.03, 1_200, 100.0, 10.0, 125.0, 500.0),
        ("synth-low-cache-tier", [4, 15, 20, 25, 30, 45] * 5, 200_000, 0.35, 0.05, 1_200, 60.0, 30.0, 60.0, 300.0),
        ("synth-parallel-impl-tier", [5, 12, 18, 24, 36] * 8, 150_000, 0.90, 0.05, 1_500, 50.0, 5.0, 60.0, 250.0),
        ("synth-checkpoint-synth", [3, 6, 8, 12, 15] * 2, 250_000, 0.70, 0.15, 2_000, 100.0, 20.0, 120.0, 500.0),
        ("synth-uncached-outlier", [4, 10, 15, 20, 25] * 2, 180_000, 0.00, 0.00, 1_500, 250.0, 250.0, 250.0, 800.0),
        ("synth-mechanical-tier", [3, 6, 10, 12, 18] * 12, 25_000, 0.85, 0.10, 600, 10.0, 1.0, 12.0, 40.0),
    ]
    out: list[RawRecord] = []
    for name, run_lengths, gross, r_frac, w_frac, out_tok, p_in, p_read, p_write, p_out in specs:
        for r_idx, cpr in enumerate(run_lengths):
            # Short 1-5 call runs experience lower cache-read reuse and higher cache-write share.
            eff_r = r_frac * 0.55 if cpr <= 5 else r_frac
            eff_w = min(1.0 - eff_r, w_frac * 3.0 if cpr <= 5 else w_frac)
            c_read = int(gross * eff_r)
            c_write = int(gross * eff_w)
            fresh = gross - c_read - c_write
            call_cost = (
                fresh * p_in + c_read * p_read + c_write * p_write + out_tok * p_out
            ) / 1_000_000.0
            out.append(
                RawRecord(
                    model=name,
                    run_id=f"{name}:run-{r_idx}",
                    calls=cpr,
                    priced_calls=cpr,
                    raw_input=gross * cpr,
                    cache_read=c_read * cpr,
                    cache_write=c_write * cpr,
                    output_tokens=out_tok * cpr,
                    credits=round(call_cost * cpr, 6),
                )
            )
    return out


def aggregate(
    records: list[RawRecord],
    accounting: str,
    anonymize: bool = False,
) -> tuple[list[ModelSummary], str, dict[str, str]]:
    if not records:
        return ([], accounting, {})

    resolved_mode = accounting
    mode_label = accounting
    if accounting == "auto":
        any_exceeds = any(r.cache_read + r.cache_write > r.raw_input for r in records)
        if any_exceeds:
            resolved_mode = "exclusive"
            mode_label = "auto_detected_exclusive"
        else:
            resolved_mode = "inclusive"
            has_cache = any(r.cache_read + r.cache_write > 0 for r in records)
            mode_label = "auto_assumed_inclusive" if has_cache else "inclusive"

    by_model: dict[str, ModelSummary] = {}
    for rec in records:
        if resolved_mode == "inclusive":
            fresh = rec.raw_input - rec.cache_read - rec.cache_write
            if fresh < 0:
                label = "<anonymized-model>" if anonymize else rec.model
                raise ValueError(
                    f"Model '{label}': cache_read ({rec.cache_read}) + cache_write "
                    f"({rec.cache_write}) exceeds inclusive input_tokens ({rec.raw_input}). "
                    "Pass --input-accounting exclusive if input_tokens excludes cached tokens."
                )
        else:
            fresh = rec.raw_input

        st = by_model.setdefault(rec.model, ModelSummary(model=rec.model))
        st.calls += rec.calls
        st.priced_calls += rec.priced_calls
        st.fresh_input += fresh
        st.cache_read += rec.cache_read
        st.cache_write += rec.cache_write
        st.output_tokens += rec.output_tokens
        if rec.credits is not None:
            st.total_credits += rec.credits

        if rec.run_id is not None:
            st.run_calls[rec.run_id] = st.run_calls.get(rec.run_id, 0) + rec.calls
            if rec.credits is not None and rec.priced_calls == rec.calls:
                st.run_credits[rec.run_id] = st.run_credits.get(rec.run_id, 0.0) + rec.credits
            else:
                st.unpriced_runs.add(rec.run_id)

    ordered = sorted(
        by_model.values(),
        key=lambda s: (s.total_credits, s.calls),
        reverse=True,
    )
    alias_map = apply_anonymization(ordered) if anonymize else {}
    return (ordered, mode_label, alias_map)


def apply_anonymization(summaries: list[ModelSummary]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for idx, st in enumerate(summaries, start=1):
        alias = f"Model-{idx}"
        mapping[st.model] = alias
        st.model = alias
    return mapping


def diagnostic_for(st: ModelSummary, w_median: float) -> str:
    if st.priced_calls == 0:
        return "UNPRICED (token-only; supply rate card)"
    if st.priced_calls < 10:
        return "LOW_SAMPLE (<10 priced calls)"
    avg = st.avg_credits_per_call or 0.0
    if w_median > 0 and avg > w_median * 3.0:
        return "HIGH_COST_OUTLIER (avoid in tight loops)"
    if w_median > 0 and avg < w_median * 0.20:
        return "MECHANICAL_TIER_CANDIDATE"
    if st.cache_read_pct >= 90.0:
        return "HIGH_CACHE_REUSE"
    return "MODERATE_CACHE_CHECKPOINT_TIER"


def compute_plan_projection(
    spec_path: Path,
    summaries: list[ModelSummary],
    alias_map: dict[str, str],
    allow_unpriced: bool,
) -> dict[str, object]:
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    if not isinstance(spec, dict):
        raise ValueError("plan spec must be a JSON object")
    tier_bindings = spec.get("tier_models")
    if not isinstance(tier_bindings, dict) or not all(
        isinstance(k, str) and isinstance(v, str) and v for k, v in tier_bindings.items()
    ):
        raise ValueError("tier_models must map tier names to non-empty model names")
    contingency = spec_number(spec.get("contingency_multiplier", 1.25), "contingency_multiplier")
    if not math.isfinite(contingency) or contingency < 1.0:
        raise ValueError("contingency_multiplier must be finite and >= 1.0")

    milestones = spec.get("milestones")
    if not isinstance(milestones, list) or not all(
        isinstance(ms, dict) and isinstance(ms.get("id"), str) and ms["id"] for ms in milestones
    ):
        raise ValueError("milestones must be a list of objects with a non-empty string id")
    defined_ms_ids = {ms["id"] for ms in milestones}
    if len(defined_ms_ids) != len(milestones):
        raise ValueError("milestones contains duplicate ids")
    mvp_list = spec.get("mvp_milestones", [])
    if not isinstance(mvp_list, list) or not all(isinstance(m, str) for m in mvp_list):
        raise ValueError("mvp_milestones must be a list of milestone ids")
    mvp_milestones = set(mvp_list)
    unknown_mvp = mvp_milestones - defined_ms_ids
    if unknown_mvp:
        raise ValueError(f"mvp_milestones references undefined milestone IDs: {sorted(unknown_mvp)}")

    by_name = {s.model: s for s in summaries}
    milestone_rows = []
    base_total = 0.0
    mvp_total = 0.0
    any_incomplete = False
    mvp_incomplete = False

    for ms in milestones:
        ms_id = ms["id"]
        ms_credits = 0.0
        ms_direct_calls = 0
        ms_est_calls_from_runs = 0
        ms_runs = 0
        missing_tiers: list[str] = []
        alloc_map = ms.get("tier_allocations") or ms.get("tier_calls") or {}
        if not isinstance(alloc_map, dict):
            raise ValueError(f"tier_allocations must be an object in {ms_id}")
        for tier, alloc in alloc_map.items():
            raw_model = tier_bindings.get(tier)
            if not raw_model:
                raise ValueError(f"Tier '{tier}' missing from tier_models")
            lookup = alias_map.get(raw_model, raw_model)
            st = by_name.get(lookup)
            mult = (
                spec_number(alloc.get("multiplier", 1.0), f"multiplier in {ms_id}/{tier}")
                if isinstance(alloc, dict)
                else 1.0
            )
            if not math.isfinite(mult) or mult < 1.0:
                raise ValueError(f"multiplier must be finite and >= 1.0 in {ms_id}/{tier}")

            if isinstance(alloc, dict) and "runs" in alloc:
                runs = spec_count(alloc["runs"], f"runs in {ms_id}/{tier}")
                ms_runs += runs
                if st and st.run_count > 0:
                    ms_est_calls_from_runs += int(round(runs * (sum(st.run_calls.values()) / st.run_count)))
                _, _, cr_mean, _, cr_p90 = st.run_percentiles_and_mean() if st else (None, None, None, None, None)
                use_p90 = alloc.get("use_p90", False)
                if not isinstance(use_p90, bool):
                    raise ValueError(f"use_p90 must be true or false in {ms_id}/{tier}")
                unit_run_cr = cr_p90 if use_p90 else cr_mean
                if unit_run_cr is None:
                    missing_tiers.append(tier)
                else:
                    ms_credits += runs * unit_run_cr * mult
            else:
                if isinstance(alloc, dict) and "calls" not in alloc:
                    raise ValueError(f"Allocation in {ms_id}/{tier} needs 'runs' or 'calls'")
                calls = spec_count(
                    alloc["calls"] if isinstance(alloc, dict) else alloc, f"calls in {ms_id}/{tier}"
                )
                ms_direct_calls += calls
                if st is None or st.avg_credits_per_call is None:
                    missing_tiers.append(tier)
                else:
                    ms_credits += calls * st.avg_credits_per_call * mult

        if missing_tiers:
            if not allow_unpriced:
                raise ValueError(
                    f"Milestone '{ms_id}' has unpriceable tiers {missing_tiers} "
                    "(missing model, unpriced calls, or no run_id for run-based allocation). "
                    "Supply complete telemetry or pass --allow-unpriced."
                )
            any_incomplete = True
            if ms_id in mvp_milestones:
                mvp_incomplete = True

        base_total += ms_credits
        if ms_id in mvp_milestones:
            mvp_total += ms_credits
        milestone_rows.append(
            {
                "id": ms_id,
                "runs": ms_runs,
                "direct_calls": ms_direct_calls,
                "estimated_calls_from_runs": ms_est_calls_from_runs,
                "known_base_credits": round(ms_credits, 2),
                "base_credits": None if missing_tiers else round(ms_credits, 2),
                "buffered_credits": None if missing_tiers else round(ms_credits * contingency, 2),
                "unpriced_tiers": missing_tiers,
                "complete": len(missing_tiers) == 0,
            }
        )

    return {
        "contingency_multiplier": contingency,
        "complete": not any_incomplete,
        "milestones": milestone_rows,
        "known_mvp_base_credits": round(mvp_total, 2),
        "mvp_base_credits": None if mvp_incomplete else round(mvp_total, 2),
        "mvp_buffered_credits": None if mvp_incomplete else round(mvp_total * contingency, 2),
        "known_total_base_credits": round(base_total, 2),
        "total_base_credits": None if any_incomplete else round(base_total, 2),
        "total_buffered_credits": None if any_incomplete else round(base_total * contingency, 2),
    }


def build_report_dict(
    summaries: list[ModelSummary],
    accounting_mode: str,
    projection: dict[str, object] | None,
) -> dict[str, object]:
    w_median = weighted_median(
        [
            (s.avg_credits_per_call, s.priced_calls)
            for s in summaries
            if s.avg_credits_per_call is not None and s.priced_calls >= 10
        ]
    )
    models_out = []
    for st in summaries:
        c_p50, c_p90, cr_mean, cr_p50, cr_p90 = st.run_percentiles_and_mean()
        models_out.append(
            {
                "model": st.model,
                "calls": st.calls,
                "priced_calls": st.priced_calls,
                "priced_coverage_pct": round(st.priced_coverage_pct, 1),
                "runs": st.run_count,
                "cache_read_pct": round(st.cache_read_pct, 1),
                "cache_write_pct": round(st.cache_write_pct, 1),
                "avg_gross_input_k": round(st.avg_gross_in_k, 1),
                "avg_output_tokens": round(st.avg_out, 0),
                "avg_credits_per_call": (
                    round(st.avg_credits_per_call, 4)
                    if st.avg_credits_per_call is not None
                    else None
                ),
                "run_calls_p50": round(c_p50, 1) if c_p50 is not None else None,
                "run_calls_p90": round(c_p90, 1) if c_p90 is not None else None,
                "run_credits_mean": round(cr_mean, 2) if cr_mean is not None else None,
                "run_credits_p50": round(cr_p50, 2) if cr_p50 is not None else None,
                "run_credits_p90": round(cr_p90, 2) if cr_p90 is not None else None,
                "strata_credits_per_call": st.run_strata_credits_per_call(),
                "diagnostic": diagnostic_for(st, w_median),
            }
        )
    return {
        "input_accounting_mode": accounting_mode,
        "call_weighted_median_credits_per_call": round(w_median, 4),
        "models": models_out,
        "plan_projection": projection,
    }


def render_text(report: dict[str, object]) -> None:
    print(
        f"=== Empirical Model Telemetry Calibration "
        f"(accounting={report['input_accounting_mode']}, "
        f"weighted_median={report['call_weighted_median_credits_per_call']:.3f} cr/call) ==="
    )
    hdr = (
        f"{'Model':<26} {'Calls':>7} {'Runs':>5} {'CacheR%':>7} {'CacheW%':>7} "
        f"{'AvgInK':>7} {'Cr/Call':>9} {'RunCr(mean/p50/p90)':>21}  {'Diagnostic'}"
    )
    print(hdr)
    print("-" * len(hdr))
    for m in report["models"]:
        cpc = f"{m['avg_credits_per_call']:.3f}" if m["avg_credits_per_call"] is not None else "N/A"
        if m["run_credits_mean"] is not None:
            rcr = f"{m['run_credits_mean']:.1f}/{m['run_credits_p50']:.1f}/{m['run_credits_p90']:.1f}"
        else:
            rcr = "N/A"
        print(
            f"{safe_text(m['model']):<26} {m['calls']:>7} {m['runs']:>5} "
            f"{m['cache_read_pct']:>6.1f}% {m['cache_write_pct']:>6.1f}% "
            f"{m['avg_gross_input_k']:>7.1f} {cpc:>9} {rcr:>21}  {m['diagnostic']}"
        )

    proj = report.get("plan_projection")
    if isinstance(proj, dict):
        print(f"\n=== Plan-Bound Milestone Budget (contingency={proj['contingency_multiplier']:.2f}x) ===")
        for ms in proj["milestones"]:
            tot_calls = ms["direct_calls"] + ms["estimated_calls_from_runs"]
            if ms["complete"]:
                b_str = f"base={ms['base_credits']:>10,.1f}  buffered={ms['buffered_credits']:>10,.1f}"
            else:
                unpriced = ",".join(safe_text(t) for t in ms["unpriced_tiers"])
                b_str = f"base=INCOMPLETE (known={ms['known_base_credits']:,.1f}) [UNPRICED: {unpriced}]"
            print(f"  {safe_text(ms['id']):<8} runs={ms['runs']:>4} est_calls={tot_calls:>6}  {b_str}")
        if proj["mvp_base_credits"] is not None and proj["known_mvp_base_credits"] > 0:
            print(
                f"  MVP Subtotal                      base={proj['mvp_base_credits']:>10,.1f}  "
                f"buffered={proj['mvp_buffered_credits']:>10,.1f}"
            )
        elif proj["mvp_base_credits"] is None:
            print(f"  MVP Subtotal                      INCOMPLETE (known={proj['known_mvp_base_credits']:,.1f})")
        if proj["total_base_credits"] is not None:
            print(
                f"  Project Total                     base={proj['total_base_credits']:>10,.1f}  "
                f"buffered={proj['total_buffered_credits']:>10,.1f}"
            )
        else:
            print(f"  Project Total                     INCOMPLETE (known={proj['known_total_base_credits']:,.1f})")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Calibrate empirical model usage telemetry & plan-bound milestone budgets.",
        epilog=(
            "Normalized CSV/JSONL fields: model (required), calls (default 1), "
            "priced_calls (default calls when credits present), credits, "
            "input_tokens, cache_read_tokens, cache_write_tokens, output_tokens, run_id."
        ),
    )
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument("--csv", type=Path, help="CSV usage export")
    src.add_argument("--jsonl", type=Path, help="JSONL usage export")
    src.add_argument("--sqlite", type=Path, help="SQLite usage database")
    src.add_argument("--demo", action="store_true", help="Run synthetic rate-card cache-crossover demo")

    parser.add_argument("--table", default="usage_events", help="SQLite table name (with --sqlite)")
    parser.add_argument("--col-model", default="model", help="SQLite model column")
    parser.add_argument("--col-run-id", default="", help="Optional SQLite run/agent ID column")
    parser.add_argument("--col-calls", default="", help="Optional SQLite call-count column for pre-aggregated tables")
    parser.add_argument("--col-priced-calls", default="", help="Optional SQLite priced-calls column for pre-aggregated tables")
    parser.add_argument("--col-input", default="input_tokens", help="SQLite input tokens column")
    parser.add_argument("--col-cache-read", default="cache_read_tokens", help="SQLite cache-read column")
    parser.add_argument("--col-cache-write", default="cache_write_tokens", help="SQLite cache-write column")
    parser.add_argument("--col-output", default="output_tokens", help="SQLite output tokens column")
    parser.add_argument("--col-credits", default="credits", help="SQLite credits column")
    parser.add_argument("--col-timestamp", default="", help="Optional SQLite timestamp column for --since")
    parser.add_argument("--since", default="", help="ISO timestamp lower bound (requires --col-timestamp)")
    parser.add_argument("--cost-scale", type=float, default=1.0, help="Divisor converting raw cost units to credits (e.g. 1e9 for nano-units)")
    parser.add_argument(
        "--input-accounting",
        choices=["auto", "inclusive", "exclusive"],
        default="auto",
        help="Whether input_tokens includes cache_read+cache_write (inclusive) or only fresh tokens (exclusive)",
    )
    parser.add_argument("--anonymize", action="store_true", help="Replace model identifiers with Model-1..N")
    parser.add_argument("--plan-spec", type=Path, help="Optional JSON milestone/tier allocation spec for budget projection")
    parser.add_argument("--allow-unpriced", action="store_true", help="Permit incomplete projections when a tier has no priced history")
    parser.add_argument("--json", action="store_true", help="Emit structured JSON report")

    args = parser.parse_args()
    if not math.isfinite(args.cost_scale) or args.cost_scale <= 0:
        raise SystemExit("--cost-scale must be finite and positive")

    try:
        if args.demo:
            raw = build_demo_records()
        elif args.csv:
            raw = load_csv(args.csv, args.cost_scale)
        elif args.jsonl:
            raw = load_jsonl(args.jsonl, args.cost_scale)
        else:
            raw = load_sqlite(args)

        summaries, mode, alias_map = aggregate(raw, args.input_accounting, args.anonymize)
        projection = (
            compute_plan_projection(args.plan_spec, summaries, alias_map, args.allow_unpriced)
            if args.plan_spec
            else None
        )
    except (ValueError, KeyError, TypeError, OSError, sqlite3.Error) as exc:
        raise SystemExit(f"error: {exc}") from exc
    report = build_report_dict(summaries, mode, projection)

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        render_text(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
