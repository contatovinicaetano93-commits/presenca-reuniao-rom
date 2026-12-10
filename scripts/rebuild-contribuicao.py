#!/usr/bin/env python3
"""Rebuild contribution margin (rateio + taxa adm) YTD for Brasil and Iguatemi.

Fonte de fat bruto (por mês):
  1) salon_commissions_daily.charged (8123) — só se snapshot for EOM (mês completo)
  2) salon_director_0021_months.revenue (mensal / MTD)
  3) salon_p1_daily.revenue (MTD no último dia do mês)
Aliases → max/mês (não soma), para não duplicar grafias Avec.
Rateio: house_share 8123 quando o mês for 8123 completo; senão fat × % observada
do profissional (ou mediana da unidade). Taxa adm = fat × admin_pct (BR 5% / IG 7%).
Também corrige fat_meses / fat_bruto_jan_set no JSON do painel da unidade.
"""
from __future__ import annotations

import calendar
import json
import os
import re
import statistics
import unicodedata
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import psycopg2

ROOT = Path(__file__).resolve().parents[1]
SD = ROOT / "server-data"
TODAY = date.today()
YESTERDAY = TODAY - timedelta(days=1)
MONTHS = [f"2026-{m:02d}" for m in range(1, max(TODAY.month, YESTERDAY.month) + 1)]
MONTH_LABELS = {
    "2026-01": "Jan",
    "2026-02": "Fev",
    "2026-03": "Mar",
    "2026-04": "Abr",
    "2026-05": "Mai",
    "2026-06": "Jun",
    "2026-07": "Jul",
    "2026-08": "Ago",
    "2026-09": "Set",
    "2026-10": "Out",
    "2026-11": "Nov",
    "2026-12": "Dez",
}


def strip_accents(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn")


def norm(s: str) -> str:
    s = strip_accents((s or "").strip().upper())
    return re.sub(r"\s+", " ", s)


def load_aliases(unit: str) -> dict[str, set[str]]:
    path = SD / ("visit-aliases-iguatemi.json" if unit == "iguatemi" else "visit-aliases-brasil.json")
    data = json.loads(path.read_text())
    aliases = data.get("aliases") or {}
    out: dict[str, set[str]] = {}
    for canon, names in aliases.items():
        if not isinstance(names, list):
            continue
        out[canon] = {norm(n) for n in names} | {norm(canon)}
    return out


def admin_pct_for(config: dict, unit: str, nome: str) -> tuple[float, str]:
    exc = (config.get("exceptions") or {}).get(unit) or {}
    if nome in exc and exc[nome].get("admin_pct") is not None:
        return float(exc[nome]["admin_pct"]), "exception"
    for k, v in exc.items():
        if k.casefold() == nome.casefold() and v.get("admin_pct") is not None:
            return float(v["admin_pct"]), "exception"
    default = ((config.get("defaults") or {}).get(unit) or {}).get("admin_pct")
    return float(default if default is not None else 0), "default"


def reverse_alias_map(aliases: dict[str, set[str]], panel_names: list[str]) -> dict[str, str]:
    rev: dict[str, str] = {}
    for canon, names in aliases.items():
        for n in names:
            rev[n] = canon
    for n in panel_names:
        rev.setdefault(norm(n), n)
    return rev


def eom_commissions(cur, year_month: str):
    cur.execute(
        """
        SELECT day, professionals
        FROM salon_commissions_daily
        WHERE to_char(day, 'YYYY-MM') = %s
        ORDER BY day DESC
        LIMIT 1
        """,
        (year_month,),
    )
    row = cur.fetchone()
    if not row:
        return None, {}
    day, pros = row
    by_name: dict[str, dict] = {}
    for p in pros or []:
        name = norm(p.get("name") or "")
        if not name:
            continue
        charged = p.get("charged")
        house = p.get("house_share")
        if charged is None and house is None:
            continue
        try:
            charged_f = float(charged or 0)
            house_f = float(house or 0)
        except (TypeError, ValueError):
            continue
        prev = by_name.get(name)
        if prev is None or charged_f >= prev["charged"]:
            by_name[name] = {"charged": charged_f, "house_share": house_f, "role": p.get("role")}
    return str(day), by_name


def eom_p1_revenue(cur, year_month: str):
    cur.execute(
        """
        SELECT day, professionals
        FROM salon_p1_daily
        WHERE to_char(day, 'YYYY-MM') = %s
        ORDER BY day DESC
        LIMIT 1
        """,
        (year_month,),
    )
    row = cur.fetchone()
    if not row:
        return None, {}
    day, pros = row
    by_name: dict[str, float] = {}
    for p in pros or []:
        name = norm(p.get("name") or "")
        if not name:
            continue
        try:
            rev = float(p.get("revenue") or 0)
        except (TypeError, ValueError):
            continue
        prev = by_name.get(name)
        if prev is None or rev >= prev:
            by_name[name] = rev
    return str(day), by_name


def month_0021_revenue(cur, year_month: str):
    cur.execute(
        """
        SELECT synced_at, professionals
        FROM salon_director_0021_months
        WHERE month = %s
        """,
        (year_month,),
    )
    row = cur.fetchone()
    if not row:
        return None, {}
    synced_at, pros = row
    if isinstance(pros, str):
        pros = json.loads(pros)
    by_name: dict[str, float] = {}
    for p in pros or []:
        name = norm(p.get("name") or "")
        if not name:
            continue
        try:
            rev = float(p.get("revenue") or 0)
        except (TypeError, ValueError):
            continue
        prev = by_name.get(name)
        if prev is None or rev >= prev:
            by_name[name] = rev
    return synced_at, by_name


def month_end_date(year_month: str) -> date:
    y, m = map(int, year_month.split("-"))
    return date(y, m, calendar.monthrange(y, m)[1])


def map_numeric_to_canon(raw_by_name: dict[str, float], rev: dict[str, str]) -> dict[str, float]:
    """Aliases → max/mês."""
    by_canon: dict[str, float] = {}
    for raw, val in raw_by_name.items():
        canon = rev.get(raw)
        if canon is None:
            continue
        prev = by_canon.get(canon)
        if prev is None or val > prev:
            by_canon[canon] = val
    return by_canon


def map_commissions_to_canon(raw_by_name: dict[str, dict], rev: dict[str, str]) -> dict[str, dict]:
    by_canon: dict[str, list[dict]] = defaultdict(list)
    for raw, vals in raw_by_name.items():
        canon = rev.get(raw)
        if canon is None:
            continue
        by_canon[canon].append(vals)
    out = {}
    for canon, rows in by_canon.items():
        out[canon] = max(rows, key=lambda r: r["charged"])
    return out


def rebuild_unit(unit: str, url: str, panel: dict, config: dict):
    aliases = load_aliases(unit)
    panel_names = [p["nome"] for p in panel["professionals"]]
    for n in panel_names:
        aliases.setdefault(n, {norm(n)})
        aliases[n] = set(aliases[n]) | {norm(n)}
    rev = reverse_alias_map(aliases, panel_names)

    cat_by_name = {p["nome"]: p.get("categoria") for p in panel["professionals"]}

    conn = psycopg2.connect(url)
    cur = conn.cursor()
    months_8123: dict[str, dict] = {}
    months_p1: dict[str, dict[str, float]] = {}
    months_0021: dict[str, dict[str, float]] = {}
    use_8123_month: dict[str, bool] = {}
    chosen_source: dict[str, str | None] = {}
    sources: dict[str, dict] = {}
    as_of_days: list[date] = []

    for m in MONTHS:
        day_8123, raw_8123 = eom_commissions(cur, m)
        day_p1, raw_p1 = eom_p1_revenue(cur, m)
        synced_0021, raw_0021 = month_0021_revenue(cur, m)
        mapped_8123 = map_commissions_to_canon(raw_8123, rev) if raw_8123 else {}
        mapped_p1 = map_numeric_to_canon(raw_p1, rev) if raw_p1 else {}
        mapped_0021 = map_numeric_to_canon(raw_0021, rev) if raw_0021 else {}
        months_8123[m] = mapped_8123
        months_p1[m] = mapped_p1
        months_0021[m] = mapped_0021

        d8123 = date.fromisoformat(day_8123[:10]) if day_8123 else None
        complete_8123 = bool(mapped_8123) and d8123 is not None and d8123 >= month_end_date(m)
        use_8123_month[m] = complete_8123

        chosen = None
        if complete_8123:
            chosen = "8123"
            as_of_days.append(d8123)
        elif mapped_0021:
            chosen = "0021"
            if synced_0021 is not None:
                as_of_days.append(
                    synced_0021.date()
                    if hasattr(synced_0021, "date")
                    else date.fromisoformat(str(synced_0021)[:10])
                )
        elif mapped_p1:
            chosen = "p1"
            if day_p1:
                as_of_days.append(date.fromisoformat(day_p1[:10]))
        chosen_source[m] = chosen

        partial = False
        if chosen == "8123" and d8123:
            partial = d8123 < month_end_date(m)
        elif chosen == "0021":
            # 0021 MTD no mês corrente ainda é parcial até o EOM
            y, mo = map(int, m.split("-"))
            if date(y, mo, 1) <= YESTERDAY <= month_end_date(m):
                partial = True
        elif chosen == "p1" and day_p1:
            d = date.fromisoformat(day_p1[:10])
            partial = d < month_end_date(m)

        sources[m] = {
            "day": day_8123 if complete_8123 else (day_p1 if chosen == "p1" else None),
            "day_8123": day_8123,
            "day_p1": day_p1,
            "synced_0021": str(synced_0021) if synced_0021 else None,
            "raw_names_8123": len(raw_8123 or {}),
            "raw_names_p1": len(raw_p1 or {}),
            "raw_names_0021": len(raw_0021 or {}),
            "matched_8123": len(mapped_8123),
            "matched_p1": len(mapped_p1),
            "matched_0021": len(mapped_0021),
            "has_8123": bool(raw_8123),
            "has_p1": bool(raw_p1),
            "has_0021": bool(raw_0021),
            "chosen": chosen,
            "8123_complete_month": complete_8123,
            "partial_month": partial,
        }
    conn.close()

    as_of = max(as_of_days) if as_of_days else TODAY
    active_months = [
        m for m in MONTHS if (use_8123_month[m] and months_8123[m]) or months_0021[m] or months_p1[m]
    ]
    if not active_months:
        active_months = list(MONTHS)

    unit_real_pcts = []
    for m, mapped in months_8123.items():
        if not use_8123_month.get(m):
            continue
        for row in mapped.values():
            if row["charged"] > 0 and row["house_share"] >= 0:
                unit_real_pcts.append(row["house_share"] / row["charged"])
    unit_fallback_pct = statistics.median(unit_real_pcts) if unit_real_pcts else 0.45

    # Corrected monthly fat for panel write-back (8123 EOM else 0021 else P1).
    corrected_fat: dict[str, dict[str, float]] = {n: {} for n in panel_names}

    pros_out = []
    for nome in panel_names:
        admin_pct, admin_src = admin_pct_for(config, unit, nome)

        w_sum = 0.0
        w_pct = 0.0
        for m in active_months:
            if not use_8123_month.get(m):
                continue
            row = months_8123[m].get(nome)
            if not row or row["charged"] <= 0:
                continue
            w_sum += row["charged"]
            w_pct += row["house_share"]
        observed_pct = (w_pct / w_sum) if w_sum > 0 else None
        rateio_pct_ref = observed_pct if observed_pct is not None else unit_fallback_pct

        meses = {}
        fat = rateio = taxa = contrib = 0.0
        months_with = 0
        months_real = 0
        months_est = 0

        for m in active_months:
            row = months_8123[m].get(nome) if use_8123_month.get(m) else None
            fat_0021 = months_0021[m].get(nome)
            p1_fat = months_p1[m].get(nome)

            if row and row["charged"] > 0:
                charged = round(row["charged"], 2)
                house = round(row["house_share"], 2)
                source = "real"
                fat_source = "8123"
                months_real += 1
            elif fat_0021 is not None and float(fat_0021) > 0:
                charged = round(float(fat_0021), 2)
                house = round(charged * rateio_pct_ref, 2)
                source = "estimado"
                fat_source = "0021"
                months_est += 1
            elif p1_fat is not None and float(p1_fat) > 0:
                charged = round(float(p1_fat), 2)
                house = round(charged * rateio_pct_ref, 2)
                source = "estimado"
                fat_source = "p1"
                months_est += 1
            else:
                continue

            corrected_fat[nome][m] = charged
            adm = round(charged * (admin_pct / 100.0), 2)
            cont = round(house + adm, 2)
            margem = round(100.0 * cont / charged, 1) if charged > 0 else None
            rateio_pct = round(100.0 * house / charged, 1) if charged > 0 else None
            meses[m] = {
                "label": MONTH_LABELS[m],
                "fat_bruto": charged,
                "rateio": house,
                "taxa_adm": adm,
                "contribuicao": cont,
                "margem_pct": margem,
                "rateio_pct": rateio_pct,
                "rateio_source": source,
                "fat_source": fat_source,
            }
            fat += charged
            rateio += house
            taxa += adm
            contrib += cont
            months_with += 1

        if months_with == 0:
            continue

        fat = round(fat, 2)
        rateio = round(rateio, 2)
        taxa = round(taxa, 2)
        contrib = round(contrib, 2)
        pros_out.append(
            {
                "nome": nome,
                "categoria": cat_by_name.get(nome),
                "admin_pct": admin_pct,
                "admin_pct_source": admin_src,
                "rateio_pct_ref": round(100.0 * rateio_pct_ref, 1),
                "rateio_pct_ref_source": "observado" if observed_pct is not None else "mediana_unidade",
                "meses_com_dado": months_with,
                "meses_rateio_real": months_real,
                "meses_rateio_estimado": months_est,
                "fat_bruto": fat,
                "rateio": rateio,
                "taxa_adm": taxa,
                "contribuicao": contrib,
                "margem_pct": round(100.0 * contrib / fat, 1) if fat > 0 else None,
                "rateio_pct": round(100.0 * rateio / fat, 1) if fat > 0 else None,
                "meses": meses,
            }
        )

    media = round(sum(p["contribuicao"] for p in pros_out) / len(pros_out), 2) if pros_out else 0.0
    for p in pros_out:
        p["media_recorte"] = media
        if media > 0:
            p["delta_indice"] = round(100.0 * (p["contribuicao"] - media) / media, 1)
            p["standing"] = "acima" if p["contribuicao"] >= media else "abaixo"
        else:
            p["delta_indice"] = None
            p["standing"] = "neutro"

    pros_out.sort(key=lambda p: (-p["contribuicao"], p["nome"]))

    periodo = f"2026-01-01 a {as_of.isoformat()}"
    partial = [m for m, s in sources.items() if m in active_months and s.get("partial_month")]
    partial_note = (
        f" Corte fat até {as_of.strftime('%d/%m/%Y')}"
        + (f" (parcial em {', '.join(MONTH_LABELS[m] for m in partial)})." if partial else ".")
        if as_of < TODAY
        else "."
    )

    payload = {
        "unidade": "Brasil" if unit == "brasil" else "Iguatemi",
        "unit_key": unit,
        "periodo": periodo,
        "as_of": as_of.isoformat(),
        "generated_for": TODAY.isoformat(),
        "admin_pct_default": ((config.get("defaults") or {}).get(unit) or {}).get("admin_pct"),
        "rule": config.get("rule"),
        "coverage_note": (
            "Fat: 8123 EOM completo senão 0021 mensal/MTD senão P1. "
            "Rateio REAL com house_share 8123; senão ESTIMADO (% observada × fat). "
            "Aliases → max/mês. Taxa adm = fat × admin_pct."
            + partial_note
        ),
        "n_professionals": len(pros_out),
        "fat_bruto_total": round(sum(p["fat_bruto"] for p in pros_out), 2),
        "rateio_total": round(sum(p["rateio"] for p in pros_out), 2),
        "taxa_adm_total": round(sum(p["taxa_adm"] for p in pros_out), 2),
        "contribuicao_total": round(sum(p["contribuicao"] for p in pros_out), 2),
        "media_contribuicao": media,
        "acima": sum(1 for p in pros_out if p["standing"] == "acima"),
        "abaixo": sum(1 for p in pros_out if p["standing"] == "abaixo"),
        "unit_fallback_rateio_pct": round(100.0 * unit_fallback_pct, 1),
        "months": active_months,
        "month_labels": {m: MONTH_LABELS[m] for m in active_months},
        "sources": {m: sources[m] for m in active_months},
        "professionals": pros_out,
    }
    return payload, corrected_fat, active_months


def patch_panel_fat(panel_path: Path, corrected_fat: dict[str, dict[str, float]], active_months: list[str]):
    """Align panel fat_meses with Avec (8123 EOM else 0021 else P1)."""
    panel = json.loads(panel_path.read_text())
    changed = []
    for p in panel["professionals"]:
        nome = p["nome"]
        new_months = corrected_fat.get(nome) or {}
        if not new_months:
            continue
        old = dict(p.get("fat_meses") or {})
        merged = {m: float(old.get(m) or 0) for m in active_months}
        for m, v in new_months.items():
            merged[m] = float(v)
        # keep only active months in order
        fat_meses = {m: round(merged[m], 2) for m in active_months if merged.get(m)}
        # include explicit zeros? prefer omit zero months that never had data; keep months with value
        fat_meses = {m: round(merged.get(m, 0.0), 2) for m in active_months}
        new_total = round(sum(v for v in fat_meses.values() if v), 2)
        old_total = p.get("fat_bruto_jan_set")
        if fat_meses != old or abs(float(old_total or 0) - new_total) > 0.01:
            p["fat_meses"] = fat_meses
            p["fat_bruto_jan_set"] = new_total if new_total > 0 else None
            if new_total > 0 and p.get("dias_trabalhados"):
                p["media_dia_trabalhado"] = round(new_total / p["dias_trabalhados"], 2)
            if new_total > 0 and p.get("dias_abertos_salao"):
                p["media_dia_salao"] = round(new_total / p["dias_abertos_salao"], 2)
            changed.append((nome, old_total, new_total))
    if changed:
        # refresh unit fat total / by_category fat
        fat_total = round(
            sum(float(p.get("fat_bruto_jan_set") or 0) for p in panel["professionals"]), 2
        )
        panel["fat_total_jan_set"] = fat_total
        by_cat = panel.get("by_category") or {}
        for cat, block in by_cat.items():
            cat_pros = [p for p in panel["professionals"] if p.get("categoria") == cat]
            block["fat_bruto_jan_set"] = round(
                sum(float(p.get("fat_bruto_jan_set") or 0) for p in cat_pros), 2
            )
            block["n_com_fat"] = sum(1 for p in cat_pros if p.get("fat_bruto_jan_set"))
        panel_path.write_text(json.dumps(panel, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    return changed


def main():
    config = json.loads((SD / "contrib-config.json").read_text())
    br_path = SD / "brasil.json"
    ig_path = SD / "iguatemi.json"
    br_panel = json.loads(br_path.read_text())
    ig_panel = json.loads(ig_path.read_text())

    print("Building Brasil contribution…")
    br, br_fat, br_months = rebuild_unit("brasil", os.environ["BR_URL"], br_panel, config)
    print(
        "  n", br["n_professionals"],
        "fat", br["fat_bruto_total"],
        "rateio", br["rateio_total"],
        "adm", br["taxa_adm_total"],
        "contrib", br["contribuicao_total"],
        "media", br["media_contribuicao"],
    )
    alan = next((p for p in br["professionals"] if "ALAN FERN" in p["nome"].upper()), None)
    if alan:
        print(
            "  ALAN rank",
            next(i for i, p in enumerate(br["professionals"], 1) if p["nome"] == alan["nome"]),
            "fat", alan["fat_bruto"],
            "contrib", alan["contribuicao"],
            "meses", alan["meses_com_dado"],
        )

    print("Building Iguatemi contribution…")
    ig, ig_fat, ig_months = rebuild_unit("iguatemi", os.environ["IG_URL"], ig_panel, config)
    print(
        "  n", ig["n_professionals"],
        "fat", ig["fat_bruto_total"],
        "rateio", ig["rateio_total"],
        "adm", ig["taxa_adm_total"],
        "contrib", ig["contribuicao_total"],
        "media", ig["media_contribuicao"],
    )

    (SD / "contribuicao-brasil.json").write_text(
        json.dumps(br, ensure_ascii=False, separators=(",", ":")), encoding="utf-8"
    )
    (SD / "contribuicao-iguatemi.json").write_text(
        json.dumps(ig, ensure_ascii=False, separators=(",", ":")), encoding="utf-8"
    )

    br_changed = patch_panel_fat(br_path, br_fat, br_months)
    ig_changed = patch_panel_fat(ig_path, ig_fat, ig_months)
    print(f"Patched panel fat: Brasil {len(br_changed)} · Iguatemi {len(ig_changed)}")
    for nome, old, new in br_changed[:8]:
        print(f"  BR {nome}: {old} → {new}")

    meta = json.loads((SD / "meta.json").read_text())
    as_of = max(br.get("as_of") or "", ig.get("as_of") or "") or TODAY.isoformat()
    meta["contribuicao_salao"] = {
        "generated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "periodo": f"2026-01-01 a {as_of}",
        "as_of": as_of,
        "generated_for": TODAY.isoformat(),
        "formula": "contribuicao = rateio(house_share ou estimado) + fat(8123|0021|P1) × admin_pct",
        "fat_source": "8123 EOM completo; senão 0021 mensal/MTD; senão P1 EOM; aliases → max/mês",
        "admin_defaults": config.get("defaults"),
        "brasil": {
            "n": br["n_professionals"],
            "contribuicao_total": br["contribuicao_total"],
            "media": br["media_contribuicao"],
            "as_of": br.get("as_of"),
            "fat_bruto_total": br["fat_bruto_total"],
        },
        "iguatemi": {
            "n": ig["n_professionals"],
            "contribuicao_total": ig["contribuicao_total"],
            "media": ig["media_contribuicao"],
            "as_of": ig.get("as_of"),
            "fat_bruto_total": ig["fat_bruto_total"],
        },
        "panel_fat_patched": {
            "brasil": len(br_changed),
            "iguatemi": len(ig_changed),
        },
    }
    # Preserve presence period labels from rebuild-painel.py
    br_panel = json.loads((SD / "brasil.json").read_text())
    ig_panel = json.loads((SD / "iguatemi.json").read_text())
    as_of_pres = max(br_panel.get("as_of_presenca") or "", ig_panel.get("as_of_presenca") or "") or as_of
    meta["as_of_presenca"] = as_of_pres
    meta["as_of_fat"] = max(as_of, br_panel.get("as_of_fat") or "", ig_panel.get("as_of_fat") or "")
    meta["periodo"] = f"2026-01-01 a {as_of_pres}"
    meta["periodo_presenca"] = meta["periodo"]
    meta["periodo_fat"] = f"2026-01-01 a {meta['as_of_fat']}"
    if as_of_pres.startswith("2026-"):
        labels = {
            "01": "jan", "02": "fev", "03": "mar", "04": "abr", "05": "mai", "06": "jun",
            "07": "jul", "08": "ago", "09": "set", "10": "out", "11": "nov", "12": "dez",
        }
        meta["periodo_label"] = f"jan–{labels.get(as_of_pres[5:7], as_of_pres[5:7])}/2026"
    if br_panel.get("open_days_rule"):
        meta["open_days_rule"] = br_panel["open_days_rule"]
    (SD / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("Wrote contribuicao-*.json + panel fat + meta")


if __name__ == "__main__":
    main()
