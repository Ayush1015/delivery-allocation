"""Turn bench/results/*.json into the tables used by the README and docs."""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "bench" / "results"
ORDER = ["p1k", "p10k", "p50k"]
LABEL = {
    "p1k": "1,000 partners",
    "p10k": "10,000 partners",
    "p50k": "50,000 partners",
}


def load() -> list[dict]:
    files = sorted(RESULTS.glob("*.json"))
    by_label = {json.loads(f.read_text())["label"]: json.loads(f.read_text()) for f in files}
    return [by_label[label] for label in ORDER if label in by_label]


def fmt(value: float, digits: int = 2) -> str:
    return f"{value:,.{digits}f}"


def dispatch_table(payload: dict) -> str:
    lines = [
        "| strategy | p50 | p95 | p99 | orders/min | assigned | mean pickup distance |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in payload["results"]:
        lines.append(
            "| `{s}` | {p50} ms | {p95} ms | {p99} ms | {rate} | {assigned}% | {dist} m |".format(
                s=row["strategy"],
                p50=fmt(row["p50_ms"]),
                p95=fmt(row["p95_ms"]),
                p99=fmt(row["p99_ms"]),
                rate=fmt(row["orders_per_min"], 0),
                assigned=fmt(row["assigned_pct"], 1),
                dist=fmt(row["avg_distance_m"], 0),
            )
        )
    return "\n".join(lines)


def correctness_table(payload: dict) -> str:
    lines = [
        "| strategy | double assignments | partners over capacity | duplicates attempted | declines re-assigned |",
        "| --- | ---: | ---: | ---: | ---: |",
    ]
    for row in payload["results"]:
        lines.append(
            "| `{s}` | {d} | {c} | {n} | {r}/{t} |".format(
                s=row["strategy"],
                d=row["double_assignments"],
                c=row["capacity_violations"],
                n=row["duplicate_attempts"],
                r=row["reassigned_after_decline"],
                t=row["declines"],
            )
        )
    return "\n".join(lines)


def fairness_table(payload: dict) -> str:
    lines = [
        "| strategy | partners that got work | share taken by busiest 10% of them |",
        "| --- | ---: | ---: |",
    ]
    for row in payload["results"]:
        lines.append(
            "| `{s}` | {a} | {t}% |".format(
                s=row["strategy"],
                a=row["active_partners"],
                t=fmt(row["top_decile_share"] * 100, 1),
            )
        )
    return "\n".join(lines)


def section(payloads: list[dict]) -> str:
    out: list[str] = []
    first = payloads[0]
    env = first["environment"]
    out.append(
        "Measured on {} ({} cores), PostgreSQL {} and Redis {}, both on the same host "
        "as the client. Every number below comes from `bench/results/*.json`, produced by "
        "`bench/simulate.py`; nothing is typed in by hand.".format(
            env["platform"], env["cpu_count"], env["postgres"], env["redis"]
        )
    )
    out.append("")
    for payload in payloads:
        scenario = payload["scenario"]
        out.append(
            f"### {LABEL.get(payload['label'], payload['label'])} "
            f"({scenario['orders']:,} orders, seed {scenario['seed']})"
        )
        out.append("")
        out.append("Dispatch latency, one order at a time:")
        out.append("")
        out.append(dispatch_table(payload))
        out.append("")
        out.append("Correctness under duplicate delivery and declines:")
        out.append("")
        out.append(correctness_table(payload))
        out.append("")
        out.append("Who got the work:")
        out.append("")
        out.append(fairness_table(payload))
        out.append("")
    return "\n".join(out)


def main() -> None:
    payloads = load()
    body = section(payloads)
    docs = ROOT / "docs" / "benchmarks.md"
    docs.parent.mkdir(parents=True, exist_ok=True)
    docs.write_text("# Benchmarks\n\n" + body + "\n")

    readme = ROOT / "README.md"
    if readme.exists():
        text = readme.read_text()
        start, end = "<!-- BENCH:START -->", "<!-- BENCH:END -->"
        if start in text and end in text:
            before, rest = text.split(start, 1)
            _, after = rest.split(end, 1)
            readme.write_text(before + start + "\n" + body + "\n" + end + after)
            print("updated README benchmark section")
    print(f"wrote {docs}")


if __name__ == "__main__":
    main()
