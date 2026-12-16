"""Build the annual chart and population-adjusted map from the public event CSV."""

import argparse
import csv
import json
from collections import Counter, defaultdict
from pathlib import Path
from chain_closures import MULTISTATE, enrollment_bucket

from push_to_gsheet import (
    CONTROL_SHEET_LABELS,
    GRADUATE_CREDENTIAL_LEVELS,
    GRADUATE_SERIES_LABEL,
    PUBLISHED_MAX_YEAR,
    PUBLISHED_MIN_YEAR,
)

SERIES = {
    "non_degree": "Non-degree", "associate": "Associate's", "bachelor": "Bachelor's",
    "masters": "Master's", "doctoral": "Doctoral",
}
CONTROL_LABELS = {**CONTROL_SHEET_LABELS, "public": "Public"}
CONTROL_LABEL_KEYS = {label.casefold(): key for key, label in CONTROL_LABELS.items()}
DEGREE_LABELS = {"Non-degree": "Non-degree-granting", "Doctoral": "Doctorate"}
TABLE_VIEWS = {
    "for_profit": ("Control", CONTROL_LABELS["for-profit"]),
    "nonprofit": ("Control", CONTROL_LABELS["nonprofit"]),
    "public": ("Control", "Public"),
    "non_degree": ("Highest degree offered", DEGREE_LABELS["Non-degree"]),
    "associate": ("Highest degree offered", "Associate's"),
    "bachelor": ("Highest degree offered", "Bachelor's"),
    "masters": ("Highest degree offered", "Master's"),
    "doctoral": ("Highest degree offered", DEGREE_LABELS["Doctoral"]),
}
FIPS_TO_POSTAL = dict(item.split(":") for item in (
    "01:AL 02:AK 04:AZ 05:AR 06:CA 08:CO 09:CT 10:DE 11:DC 12:FL 13:GA 15:HI "
    "16:ID 17:IL 18:IN 19:IA 20:KS 21:KY 22:LA 23:ME 24:MD 25:MA 26:MI 27:MN "
    "28:MS 29:MO 30:MT 31:NE 32:NV 33:NH 34:NJ 35:NM 36:NY 37:NC 38:ND 39:OH "
    "40:OK 41:OR 42:PA 44:RI 45:SC 46:SD 47:TN 48:TX 49:UT 50:VT 51:VA 53:WA "
    "54:WV 55:WI 56:WY 72:PR"
).split())


def read_rows(path: Path, encoding: str = "utf-8-sig") -> list[dict]:
    with path.open(encoding=encoding, newline="") as file:
        return list(csv.DictReader(file))


def control_key(row: dict) -> str:
    label = row["control_label"].strip().casefold()
    return CONTROL_LABEL_KEYS.get(label, label)


def build_feeds(published: list[dict], census: list[dict]) -> tuple[list[dict], list[dict]]:
    if not published:
        raise ValueError("The public closure feed is empty.")
    annual = defaultdict(list)
    states = Counter()
    for row in published:
        year = int(row["closed_year"])
        if row["closure_scope"] != "institution" or not PUBLISHED_MIN_YEAR <= year <= PUBLISHED_MAX_YEAR:
            raise ValueError(f"Unexpected row in public feed: {row['closure_event_id']}")
        annual[year].append(row)
        if row["state"] == MULTISTATE and not row.get("chain_closure_id"):
            raise ValueError(f"Missing chain evidence for {row['closure_event_id']}")
        states[row["state"]] += 1

    line = []
    for year in range(PUBLISHED_MIN_YEAR, PUBLISHED_MAX_YEAR + 1):
        rows = annual[year]
        control = Counter(control_key(r) for r in rows)
        degree = Counter(r["credential_level"] for r in rows)
        line.append({
            "year": year, "total": len(rows), "for_profit": control["for-profit"],
            "multistate_closures": sum(r["state"] == MULTISTATE for r in rows),
            "nonprofit": control["nonprofit"], "public": control["public"],
            **{key: degree[value] for key, value in SERIES.items()},
            GRADUATE_SERIES_LABEL: sum(degree[value] for value in GRADUATE_CREDENTIAL_LEVELS),
            "bachelor_or_higher_unspecified": degree["Bachelor's or above"],
            "unknown_control": len(rows) - sum(control[k] for k in ("for-profit", "nonprofit", "public")),
            "unknown_degree": len(rows) - sum(degree[v] for v in SERIES.values()) - degree["Bachelor's or above"],
        })

    population = {}
    for row in census:
        fips = row["STATE"].zfill(2)
        if row["SUMLEV"].zfill(3) == "040" and fips in FIPS_TO_POSTAL:
            if fips in population or int(row["POPESTIMATE2025"]) <= 0:
                raise ValueError(f"Invalid or duplicate population for {fips}")
            population[fips] = row
    if set(population) != set(FIPS_TO_POSTAL):
        raise ValueError(f"Missing July 2025 populations: {sorted(set(FIPS_TO_POSTAL) - population.keys())}")
    if missing := sorted(states.keys() - set(FIPS_TO_POSTAL.values()) - {MULTISTATE}):
        raise ValueError(f"Closures outside the map geography require review: {missing}")

    mapped = []
    for fips, postal in FIPS_TO_POSTAL.items():
        source = population[fips]
        pop = int(source["POPESTIMATE2025"])
        mapped.append({
            "state_fips": fips, "state": postal, "name": source["NAME"],
            "institution_closures": states[postal], "population_2025": pop,
            "closures_per_million": round(states[postal] * 1_000_000 / pop, 4),
        })
    return line, mapped


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--published", type=Path, required=True)
    parser.add_argument("--census", type=Path, required=True)
    parser.add_argument("--out-dir", type=Path, required=True)
    args = parser.parse_args()
    published = read_rows(args.published)
    line, mapped = build_feeds(published, read_rows(args.census, "latin-1"))
    multistate = sum(row["multistate_closures"] for row in line)
    if len(published) != multistate + sum(row["institution_closures"] for row in mapped):
        raise ValueError("National and state closure totals do not reconcile")
    table = [{
        "School name": r["school_name"], "City": r["city"], "State": r["state"],
        "Control": CONTROL_LABELS.get(control_key(r), ""),
        "Program level": r["program_level"],
        "Highest degree offered": DEGREE_LABELS.get(r["credential_level"], r["credential_level"]),
        "Enrollment before closure": enrollment_bucket(r["enrollment_headcount_total"]),
        "Enrollment source year": r.get("enrollment_source_year") or r.get("enrollment_ipeds_year", ""),
        "Enrollment measure": {
            "active_students": "Active students around closure",
            "sum_of_ipeds_headcounts": "Sum of IPEDS reporting institutions’ 12-month headcounts",
            "unduplicated_12_month": "12-month unduplicated headcount",
        }.get(r.get("enrollment_measure") or (
            "unduplicated_12_month" if r["enrollment_headcount_total"] else ""
        ), ""),
        "Enrollment source": r.get("enrollment_source_url", ""),
        "Closure date": r["closed_date_iso"],
    } for r in published]
    args.out_dir.mkdir(parents=True, exist_ok=True)
    (args.out_dir / "datawrapper_summary.json").write_text(json.dumps({
        "national_institution_closures": len(published),
        "mapped_institution_closures": len(published) - multistate,
        "multistate_institution_closures": multistate,
        "map_note": (
            f"Multistate shutdowns are included in the national total ({multistate}) "
            "and excluded from individual state rates."
        ) if multistate else "",
    }, indent=2) + "\n", encoding="utf-8")
    table_outputs = [
        (f"datawrapper_table_{view}.csv", [row for row in table if row[field] == label])
        for view, (field, label) in TABLE_VIEWS.items()
    ]
    for name, rows in (
        ("datawrapper_table.csv", table), ("datawrapper_line.csv", line), ("datawrapper_map.csv", mapped),
        *table_outputs,
    ):
        with (args.out_dir / name).open("w", encoding="utf-8", newline="") as file:
            header = list(table[0]) if name.startswith("datawrapper_table") else list(rows[0])
            writer = csv.DictWriter(file, fieldnames=header)
            writer.writeheader()
            writer.writerows(rows)


if __name__ == "__main__":
    main()
