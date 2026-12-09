#!/usr/bin/env python3
"""Rebuild contribution margin (rateio + taxa adm) YTD for Brasil and Iguatemi.

Rateio real = house_share do 8123 (disponível a partir de set/2026).
Meses sem 8123: rateio estimado = fat_bruto_mês × % rateio observada do profissional
(média ponderada dos meses reais; fallback = mediana da unidade no último mês real).
Taxa adm = fat_bruto × admin_pct (default BR 5% / IG 7%, com exceções).
Período: jan/2026 até a data atual (mês corrente incluso; usa o último dia 8123 disponível).
"""
from __future__ import annotations

import calendar
import json
import os
import re
import statistics
import unicodedata
from collections import defaultdict
from datetime import date, datetime, timezone
from pathlib import Path

import psycopg2

ROOT = Path(__file__).resolve().parents[1]
SD = ROOT / "server-data"
TODAY = date.today()
MONTHS = [f"2026-{m:02d}" for m in range(1, TODAY.month + 1)]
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


def map_to_canon(raw_by_name: dict[str, dict], aliases: dict[str, set[str]], panel_names: list[str]):
    rev: dict[str, str] = {}
    for canon, names in aliases.items():
        for n in names:
            rev[n] = canon
    for n in panel_names:
        rev.setdefault(norm(n), n)

    by_canon: dict[str, list[dict]] = defaultdict(list)
    for raw, vals in raw_by_name.items():
        canon = rev.get(raw)
        if canon is None:
            continue
        by_canon[canon].append(vals)

    out = {}
    for canon, rows in by_canon.items():
        best = max(rows, key=lambda r: r["charged"])
        out[canon] = best
    return out


def rebuild_unit(unit: str, url: str, panel: dict, config: dict):
    aliases = load_aliases(unit)
    panel_names = [p["nome"] for p in panel["professionals"]]
    for n in panel_names:
        aliases.setdefault(n, {norm(n)})
        aliases[n] = set(aliases[n]) | {norm(n)}

    cat_by_name = {p["nome"]: p.get("categoria") for p in panel["professionals"]}
    fat_meses_panel = {
        p["nome"]: (p.get("fat_meses") or {}) for p in panel["professionals"]
    }

    conn = psycopg2.connect(url)
    cur = conn.cursor()
    months_8123 = {}
    sources = {}
    as_of_days: list[date] = []
    for m in MONTHS:
        day, raw = eom_commissions(cur, m)
        mapped = map_to_canon(raw, aliases, panel_names) if raw else {}
        months_8123[m] = mapped
        partial = False
        if day:
            d = date.fromisoformat(day[:10])
            as_of_days.append(d)
            month_end = date(d.year, d.month, calendar.monthrange(d.year, d.month)[1])
            partial = d < month_end
        sources[m] = {
            "day": day,
            "raw_names": len(raw or {}),
            "matched": len(mapped),
            "has_8123": bool(raw),
            "partial_month": partial,
        }
    conn.close()
    as_of = max(as_of_days) if as_of_days else TODAY
    # Drop trailing months with zero Avec/panel coverage (e.g. Dez ainda sem sync).
    active_months = []
    for m in MONTHS:
        if months_8123[m] or any((fat_meses_panel.get(n) or {}).get(m) for n in panel_names):
            active_months.append(m)
    if not active_months:
        active_months = list(MONTHS)

    # unit fallback rateio % from real months
    unit_real_pcts = []
    for m, mapped in months_8123.items():
        for row in mapped.values():
            if row["charged"] > 0 and row["house_share"] >= 0:
                unit_real_pcts.append(row["house_share"] / row["charged"])
    unit_fallback_pct = statistics.median(unit_real_pcts) if unit_real_pcts else 0.45

    pros_out = []
    for nome in panel_names:
        admin_pct, admin_src = admin_pct_for(config, unit, nome)

        # observed rateio pct from real 8123 months (charged-weighted)
        w_sum = 0.0
        w_pct = 0.0
        for m in active_months:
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
            row = months_8123[m].get(nome)
            fat_panel = fat_meses_panel.get(nome, {}).get(m)

            if row and row["charged"] > 0:
                charged = round(row["charged"], 2)
                house = round(row["house_share"], 2)
                source = "real"
                months_real += 1
            elif fat_panel is not None and float(fat_panel) > 0:
                charged = round(float(fat_panel), 2)
                house = round(charged * rateio_pct_ref, 2)
                source = "estimado"
                months_est += 1
            else:
                continue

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
    partial = [m for m, s in sources.items() if s.get("partial_month")]
    partial_note = (
        f" Corte Avec 8123 até {as_of.strftime('%d/%m/%Y')}"
        + (f" (parcial em {', '.join(MONTH_LABELS[m] for m in partial)})." if partial else ".")
        if as_of < TODAY
        else "."
    )
    return {
        "unidade": "Brasil" if unit == "brasil" else "Iguatemi",
        "unit_key": unit,
        "periodo": periodo,
        "as_of": as_of.isoformat(),
        "generated_for": TODAY.isoformat(),
        "admin_pct_default": ((config.get("defaults") or {}).get(unit) or {}).get("admin_pct"),
        "rule": config.get("rule"),
        "coverage_note": (
            "Rateio REAL nos meses com salon_commissions_daily (8123 house_share). "
            "Demais meses: rateio ESTIMADO pela % observada do profissional "
            "(ou mediana da unidade) × fat bruto do mês. Taxa adm sempre = fat × admin_pct."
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


def main():
    config = json.loads((SD / "contrib-config.json").read_text())
    br_panel = json.loads((SD / "brasil.json").read_text())
    ig_panel = json.loads((SD / "iguatemi.json").read_text())

    print("Building Brasil contribution…")
    br = rebuild_unit("brasil", os.environ["BR_URL"], br_panel, config)
    print(
        "  n", br["n_professionals"],
        "fat", br["fat_bruto_total"],
        "rateio", br["rateio_total"],
        "adm", br["taxa_adm_total"],
        "contrib", br["contribuicao_total"],
        "media", br["media_contribuicao"],
    )

    print("Building Iguatemi contribution…")
    ig = rebuild_unit("iguatemi", os.environ["IG_URL"], ig_panel, config)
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

    meta = json.loads((SD / "meta.json").read_text())
    as_of = max(br.get("as_of") or "", ig.get("as_of") or "") or TODAY.isoformat()
    meta["contribuicao_salao"] = {
        "generated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "periodo": f"2026-01-01 a {as_of}",
        "as_of": as_of,
        "generated_for": TODAY.isoformat(),
        "formula": "contribuicao = rateio(house_share ou estimado) + charged × admin_pct",
        "admin_defaults": config.get("defaults"),
        "brasil": {
            "n": br["n_professionals"],
            "contribuicao_total": br["contribuicao_total"],
            "media": br["media_contribuicao"],
            "as_of": br.get("as_of"),
        },
        "iguatemi": {
            "n": ig["n_professionals"],
            "contribuicao_total": ig["contribuicao_total"],
            "media": ig["media_contribuicao"],
            "as_of": ig.get("as_of"),
        },
    }
    (SD / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("Wrote contribuicao-*.json + meta")


if __name__ == "__main__":
    main()
