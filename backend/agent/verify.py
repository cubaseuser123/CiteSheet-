"""Deterministic claim and citation verifier."""

import logging
from pathlib import Path

import duckdb

from backend.agent.state import Claim, SourceTag
from backend.tools.sql_tool import run_sql

logger = logging.getLogger(__name__)


def normalize_number_text(raw: str) -> float | None:
    """Parse formatted numbers like '$142.5k' or '14.3%' into a float."""
    text = raw.strip().lower()
    if text == "":
        return None

    is_percent = False
    if text.endswith("%"):
        is_percent = True
        text = text[:-1].strip()

    # Strip common currency symbols and thousand separators
    text = text.replace("$", "").replace(",", "").strip()
    if text == "":
        return None

    multiplier = 1.0
    if text.endswith("k"):
        multiplier = 1000.0
        text = text[:-1].strip()
    elif text.endswith("m"):
        multiplier = 1000000.0
        text = text[:-1].strip()
    elif text.endswith("b"):
        multiplier = 1000000000.0
        text = text[:-1].strip()

    try:
        value = float(text) * multiplier
    except ValueError:
        return None

    if is_percent:
        return value / 100.0
    return value


def extract_result_values(rows: list[dict]) -> tuple[list[float], list[str]]:
    """Collect every numeric and lowercase text value from SQL result rows."""
    numbers: list[float] = []
    texts: list[str] = []

    for row in rows:
        for val in row.values():
            if val is None:
                continue
            if isinstance(val, bool):
                texts.append(str(val).lower())
            elif isinstance(val, (int, float)):
                numbers.append(float(val))
            else:
                text = str(val).strip()
                if text != "":
                    texts.append(text.lower())
                    parsed = normalize_number_text(text)
                    if parsed is not None:
                        numbers.append(parsed)

    return numbers, texts


def value_matches_result(claimed: str, numbers: list[float], texts: list[str]) -> bool:
    """Return True when one claimed value matches any SQL result number or label."""
    cleaned = claimed.strip()
    if cleaned == "":
        return False

    claimed_num = normalize_number_text(cleaned)
    if claimed_num is not None:
        candidates = [claimed_num]
        # SQL queries often return percentages as 14.3 rather than 0.143
        if cleaned.endswith("%"):
            candidates.append(claimed_num * 100.0)

        for target in candidates:
            for actual in numbers:
                tolerance = abs(actual) * 0.015
                if tolerance < 0.01:
                    tolerance = 0.01
                if abs(target - actual) <= tolerance:
                    return True

    lower_claimed = cleaned.lower()
    for actual_text in texts:
        if lower_claimed == actual_text or lower_claimed in actual_text:
            return True

    return False


def verify_claims(
    db_path: Path,
    claims: list[Claim],
    source_tags: list[SourceTag],
    is_repair: bool = False,
    python_outputs: dict[str, list[dict]] | None = None,
) -> tuple[list[Claim], list[str]]:
    """Re-run SQL tags in DuckDB or read Python tag artifacts to verify every claim."""
    tags_by_id: dict[str, SourceTag] = {}
    for tag in source_tags:
        tags_by_id[tag.tag_id] = tag

    recorded_python: dict[str, list[dict]] = {}
    if python_outputs is not None:
        recorded_python = python_outputs

    cached_results: dict[str, tuple[list[float], list[str]]] = {}
    checked_claims: list[Claim] = []
    failures: list[str] = []

    for claim in claims:
        if len(claim.tag_ids) == 0:
            failures.append(f"Claim '{claim.text}' has no tag_ids.")
            checked_claims.append(
                Claim(
                    text=claim.text,
                    values=claim.values,
                    tag_ids=claim.tag_ids,
                    status="unverified",
                )
            )
            continue

        all_numbers: list[float] = []
        all_texts: list[str] = []
        missing_tag = False

        for tid in claim.tag_ids:
            if tid not in tags_by_id:
                missing_tag = True
                failures.append(f"Claim '{claim.text}' references unknown tag_id '{tid}'.")
                continue

            if tid not in cached_results:
                tag = tags_by_id[tid]
                if tag.code_type == "sql":
                    try:
                        result = run_sql(db_path, tag.code, row_limit=500)
                        cached_results[tid] = extract_result_values(result["rows"])
                    except (ValueError, duckdb.Error, FileNotFoundError) as exc:
                        failures.append(f"Re-running tag '{tid}' failed: {exc}")
                        cached_results[tid] = ([], [])
                elif tag.code_type == "python":
                    if tid in recorded_python:
                        cached_results[tid] = extract_result_values(recorded_python[tid])
                    else:
                        failures.append(
                            f"No recorded sandbox output found for Python tag '{tid}'."
                        )
                        cached_results[tid] = ([], [])
                else:
                    cached_results[tid] = ([], [])

            cached_numbers, cached_texts = cached_results[tid]
            all_numbers.extend(cached_numbers)
            all_texts.extend(cached_texts)

        all_matched = True
        for val in claim.values:
            if not value_matches_result(val, all_numbers, all_texts):
                all_matched = False
                failures.append(
                    f"Claim '{claim.text}' value '{val}' did not match cited SQL results."
                )

        if missing_tag or not all_matched:
            status = "unverified"
        elif is_repair:
            status = "revised"
        else:
            status = "verified"

        checked_claims.append(
            Claim(
                text=claim.text,
                values=claim.values,
                tag_ids=claim.tag_ids,
                status=status,
            )
        )

    logger.info("Verified %d claims with %d failures", len(checked_claims), len(failures))
    return checked_claims, failures
