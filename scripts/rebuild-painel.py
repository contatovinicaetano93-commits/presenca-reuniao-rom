#!/usr/bin/env python3
"""Rebuild full panel (presença + fat + monthly) from Avec DB.

Regras (fonte da verdade):
- Dias abertos = dias com visita no Avec ∩ calendário operacional da unidade
  (open-days-config.json):
    · Brasil: terça–sábado (fecha domingo e segunda), + exceções (ex.: 20/11/2026)
    · Iguatemi: todos os dias
- Dias trabalhados do profissional = DISTINCT visited_on (via aliases)
  apenas em dias abertos da unidade.
- Fat mês (prioridade):
  1) 8123 charged se o snapshot for EOM (mês completo)
  2) senão relatório diretor 0021 (revenue mensal / MTD)
  3) senão P1 revenue EOM
  Aliases → max/mês (não soma). card_fee fora.
- Período presença: 2026-01-01 → último dia com visita.
- Fat tenta ir até ontem; se Avec/0021 atrasarem, as_of_fat reflete o último dado real.

Atualiza: brasil.json, iguatemi.json, monthly.json, meta.json
Depois rode rebuild-contribuicao.py para a aba Contribuição.
"""
from __future__ import annotations

import calendar
import json
import os
import re
import unicodedata
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import psycopg2

ROOT = Path(__file__).resolve().parents[1]
SD = ROOT / "server-data"
MONTH_LABELS = {
    1: "Jan", 2: "Fev", 3: "Mar", 4: "Abr", 5: "Mai", 6: "Jun",
    7: "Jul", 8: "Ago", 9: "Set", 10: "Out", 11: "Nov", 12: "Dez",
}
# Python weekday: Mon=0 … Sun=6
WEEKDAY_NAME_TO_IDX = {
    "monday": 0,
    "tuesday": 1,
    "wednesday": 2,
    "thursday": 3,
    "friday": 4,
    "saturday": 5,
    "sunday": 6,
}


def strip_accents(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn")


def norm(s: str) -> str:
    return re.sub(r"\s+", " ", strip_accents((s or "").strip().upper()))


def load_aliases(unit: str) -> dict[str, set[str]]:
    path = SD / ("visit-aliases-iguatemi.json" if unit == "iguatemi" else "visit-aliases-brasil.json")
    data = json.loads(path.read_text())
    out: dict[str, set[str]] = {}
    for canon, names in (data.get("aliases") or {}).items():
        if not isinstance(names, list):
            continue
        out[canon] = {norm(n) for n in names} | {norm(canon)}
    return out


def reverse_map(aliases: dict[str, set[str]], panel_names: list[str]) -> dict[str, str]:
    rev: dict[str, str] = {}
    for canon, names in aliases.items():
        for n in names:
            rev[n] = canon
    for n in panel_names:
        rev.setdefault(norm(n), n)
    return rev


def load_open_days_config() -> dict:
    path = SD / "open-days-config.json"
    if path.exists():
        return json.loads(path.read_text())
    return {
        "brasil": {"closed_weekdays": ["sunday", "monday"], "open_exceptions": []},
        "iguatemi": {"closed_weekdays": [], "open_exceptions": []},
    }


def unit_open_day_checker(unit: str, cfg: dict):
    block = cfg.get(unit) or {}
    closed = {
        WEEKDAY_NAME_TO_IDX[name]
        for name in (block.get("closed_weekdays") or [])
        if name in WEEKDAY_NAME_TO_IDX
    }
    exceptions = {
        date.fromisoformat(item["date"])
        for item in (block.get("open_exceptions") or [])
        if item.get("date")
    }
    note = block.get("note") or ""

    def is_open(d: date) -> bool:
        if d in exceptions:
            return True
        return d.weekday() not in closed

    return is_open, note, sorted(exceptions)


def eom_8123(cur, year_month: str) -> tuple[str | None, dict[str, dict]]:
    cur.execute(
        """
        SELECT day, professionals FROM salon_commissions_daily
        WHERE to_char(day, 'YYYY-MM') = %s
        ORDER BY day DESC LIMIT 1
        """,
        (year_month,),
    )
    row = cur.fetchone()
    if not row:
        return None, {}
    day, pros = row
    by: dict[str, dict] = {}
    for p in pros or []:
        name = norm(p.get("name") or "")
        if not name:
            continue
        try:
            charged = float(p.get("charged") or 0)
            house = float(p.get("house_share") or 0)
        except (TypeError, ValueError):
            continue
        prev = by.get(name)
        if prev is None or charged >= prev["charged"]:
            by[name] = {"charged": charged, "house_share": house}
    return str(day), by


def eom_p1(cur, year_month: str) -> tuple[str | None, dict[str, float]]:
    cur.execute(
        """
        SELECT day, professionals FROM salon_p1_daily
        WHERE to_char(day, 'YYYY-MM') = %s
        ORDER BY day DESC LIMIT 1
        """,
        (year_month,),
    )
    row = cur.fetchone()
    if not row:
        return None, {}
    day, pros = row
    by: dict[str, float] = {}
    for p in pros or []:
        name = norm(p.get("name") or "")
        if not name:
            continue
        try:
            rev = float(p.get("revenue") or 0)
        except (TypeError, ValueError):
            continue
        prev = by.get(name)
        if prev is None or rev >= prev:
            by[name] = rev
    return str(day), by


def month_0021(cur, year_month: str) -> tuple[datetime | None, dict[str, float]]:
    """Director report 0021 monthly revenue (full month or MTD)."""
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
    by: dict[str, float] = {}
    for p in pros or []:
        name = norm(p.get("name") or "")
        if not name:
            continue
        try:
            rev = float(p.get("revenue") or 0)
        except (TypeError, ValueError):
            continue
        prev = by.get(name)
        if prev is None or rev >= prev:
            by[name] = rev
    return synced_at, by


def month_end_date(year_month: str) -> date:
    y, m = map(int, year_month.split("-"))
    return date(y, m, calendar.monthrange(y, m)[1])


def map_max(raw: dict[str, float], rev: dict[str, str]) -> dict[str, float]:
    out: dict[str, float] = {}
    for name, val in raw.items():
        canon = rev.get(name)
        if canon is None:
            continue
        out[canon] = max(out.get(canon, 0.0), val)
    return out


def map_8123(raw: dict[str, dict], rev: dict[str, str]) -> dict[str, dict]:
    buckets: dict[str, list[dict]] = defaultdict(list)
    for name, vals in raw.items():
        canon = rev.get(name)
        if canon is None:
            continue
        buckets[canon].append(vals)
    return {c: max(rows, key=lambda r: r["charged"]) for c, rows in buckets.items()}


def rebuild_unit(unit: str, url: str, open_cfg: dict) -> tuple[dict, list[dict], dict]:
    panel_path = SD / ("brasil.json" if unit == "brasil" else "iguatemi.json")
    panel = json.loads(panel_path.read_text())
    panel_names = [p["nome"] for p in panel["professionals"]]
    aliases = load_aliases(unit)
    for n in panel_names:
        aliases.setdefault(n, {norm(n)})
        aliases[n] |= {norm(n)}
    rev = reverse_map(aliases, panel_names)
    cat_by = {p["nome"]: p.get("categoria") for p in panel["professionals"]}
    cargo_by = {p["nome"]: p.get("cargo_raw") for p in panel["professionals"]}
    is_open_day, open_note, open_exceptions = unit_open_day_checker(unit, open_cfg)

    conn = psycopg2.connect(url)
    cur = conn.cursor()

    cur.execute("SELECT MAX(visited_on), MIN(visited_on) FROM salon_client_visits WHERE visited_on >= '2026-01-01'")
    max_visit, min_visit = cur.fetchone()
    if not max_visit:
        raise RuntimeError(f"Sem visitas em {unit}")
    period_end: date = max_visit
    period_start = date(2026, 1, 1)

    # Candidate visit days, then filter by unit calendar
    cur.execute(
        """
        SELECT visited_on
        FROM salon_client_visits
        WHERE visited_on >= %s AND visited_on <= %s
        GROUP BY visited_on
        ORDER BY visited_on
        """,
        (period_start, period_end),
    )
    visit_days_all = [r[0] for r in cur.fetchall()]
    open_days = [d for d in visit_days_all if is_open_day(d)]
    open_set_all = set(open_days)
    open_by_month: dict[str, set[date]] = defaultdict(set)
    for d in open_days:
        open_by_month[d.strftime("%Y-%m")].add(d)

    # Presence days per professional (only on unit open days)
    cur.execute(
        """
        SELECT visited_on, professional_names
        FROM salon_client_visits
        WHERE visited_on >= %s AND visited_on <= %s
        """,
        (period_start, period_end),
    )
    days_by_pro: dict[str, set[date]] = defaultdict(set)
    for visited_on, names in cur.fetchall():
        if visited_on not in open_set_all:
            continue
        for raw in names or []:
            canon = rev.get(norm(raw))
            if canon is None:
                continue
            days_by_pro[canon].add(visited_on)

    # Fat by month — horizon = max(presença, ontem)
    yesterday = date.today() - timedelta(days=1)
    fat_horizon = max(period_end, yesterday)
    fat_as_of_days: list[date] = []
    fat_by_pro_month: dict[str, dict[str, dict]] = defaultdict(dict)
    fat_sources_meta = {}

    ym_candidates = []
    y, m = period_start.year, period_start.month
    while date(y, m, 1) <= fat_horizon:
        ym_candidates.append(f"{y:04d}-{m:02d}")
        if m == 12:
            y, m = y + 1, 1
        else:
            m += 1

    for ym in ym_candidates:
        day8123, raw8123 = eom_8123(cur, ym)
        dayp1, rawp1 = eom_p1(cur, ym)
        synced0021, raw0021 = month_0021(cur, ym)
        mapped8123 = map_8123(raw8123, rev) if raw8123 else {}
        mappedp1 = map_max(rawp1, rev) if rawp1 else {}
        mapped0021 = map_max(raw0021, rev) if raw0021 else {}

        d8123 = date.fromisoformat(day8123[:10]) if day8123 else None
        d_end = month_end_date(ym)
        # 8123 só se o snapshot for fim do mês (mês completo)
        use_8123 = bool(mapped8123) and d8123 is not None and d8123 >= d_end

        chosen_source = None
        if use_8123:
            chosen_source = "8123"
            fat_as_of_days.append(d8123)
            for canon, row in mapped8123.items():
                if row["charged"] > 0:
                    fat_by_pro_month[canon][ym] = {
                        "fat": round(row["charged"], 2),
                        "source": "8123",
                    }
        elif mapped0021:
            chosen_source = "0021"
            if synced0021 is not None:
                fat_as_of_days.append(synced0021.date() if hasattr(synced0021, "date") else date.fromisoformat(str(synced0021)[:10]))
            for canon, val in mapped0021.items():
                if val > 0:
                    fat_by_pro_month[canon][ym] = {
                        "fat": round(val, 2),
                        "source": "0021",
                    }
        elif mappedp1:
            chosen_source = "p1"
            if dayp1:
                fat_as_of_days.append(date.fromisoformat(dayp1[:10]))
            for canon, val in mappedp1.items():
                if val > 0:
                    fat_by_pro_month[canon][ym] = {
                        "fat": round(val, 2),
                        "source": "p1",
                    }

        fat_sources_meta[ym] = {
            "day_8123": day8123,
            "day_p1": dayp1,
            "synced_0021": str(synced0021) if synced0021 else None,
            "has_8123": bool(raw8123),
            "has_p1": bool(rawp1),
            "has_0021": bool(raw0021),
            "chosen": chosen_source,
            "8123_complete_month": use_8123,
        }

    conn.close()

    fat_as_of = max(fat_as_of_days) if fat_as_of_days else period_end
    salon_open_total = len(open_days)

    # Build professionals period rows
    pros_out = []
    for nome in panel_names:
        worked = days_by_pro.get(nome, set())
        dias = len(worked)
        const = round(100.0 * dias / salon_open_total, 1) if salon_open_total else 0.0
        fat_meses = {}
        sources = {}
        for ym in ym_candidates:
            cell = fat_by_pro_month.get(nome, {}).get(ym)
            if cell:
                fat_meses[ym] = cell["fat"]
                sources[ym] = cell["source"]
            else:
                fat_meses[ym] = 0.0
        fat_total = round(sum(v for v in fat_meses.values() if v), 2)
        row = {
            "nome": nome,
            "categoria": cat_by.get(nome),
            "cargo_raw": cargo_by.get(nome),
            "dias_trabalhados": dias,
            "dias_abertos_salao": salon_open_total,
            "constancia_pct": const,
            "fat_bruto_jan_set": fat_total if fat_total > 0 else None,
            "fat_meses": {k: round(v, 2) for k, v in fat_meses.items()},
            "fat_meses_sum": fat_total,
            "fat_source_note": "8123 EOM preferido; senão 0021 mensal/MTD; senão P1 EOM. card_fee NÃO descontado.",
            "fat_coverage_note": (
                f"presença até {period_end.isoformat()}; fat até {fat_as_of.isoformat()} "
                f"(alvo ontem {yesterday.isoformat()})"
            ),
        }
        if fat_total > 0 and dias > 0:
            row["media_dia_trabalhado"] = round(fat_total / dias, 2)
        if fat_total > 0 and salon_open_total > 0:
            row["media_dia_salao"] = round(fat_total / salon_open_total, 2)
        pros_out.append(row)

    # Standing vs média de dias do recorte (só quem tem presença)
    com_presenca = [p for p in pros_out if p["dias_trabalhados"] > 0]
    media_dias = (
        round(sum(p["dias_trabalhados"] for p in com_presenca) / len(com_presenca), 2)
        if com_presenca
        else 0.0
    )
    media_const = (
        round(sum(p["constancia_pct"] for p in com_presenca) / len(com_presenca), 1)
        if com_presenca
        else 0.0
    )
    for p in pros_out:
        p["media_dias_recorte"] = media_dias
        if media_dias > 0 and p["dias_trabalhados"] > 0:
            p["delta_indice"] = round(100.0 * (p["dias_trabalhados"] - media_dias) / media_dias, 1)
            p["standing"] = "acima" if p["dias_trabalhados"] >= media_dias else "abaixo"
        elif p["dias_trabalhados"] == 0:
            p["delta_indice"] = -100.0 if media_dias else None
            p["standing"] = "abaixo"
        else:
            p["delta_indice"] = None
            p["standing"] = "neutro"

    # Sort: by constancia desc then name (keep previous UX for ranking tables)
    pros_out.sort(key=lambda p: (-p["dias_trabalhados"], p["nome"]))

    cats = sorted({p["categoria"] for p in pros_out if p.get("categoria")})
    by_category = {}
    for cat in cats:
        rows = [p for p in pros_out if p.get("categoria") == cat]
        ativos = [p for p in rows if p["dias_trabalhados"] > 0]
        by_category[cat] = {
            "n": len(rows),
            "media_constancia_pct": round(
                sum(p["constancia_pct"] for p in ativos) / len(ativos), 1
            )
            if ativos
            else 0.0,
            "media_dias_trabalhados": round(
                sum(p["dias_trabalhados"] for p in ativos) / len(ativos), 2
            )
            if ativos
            else 0.0,
            "acima": sum(1 for p in ativos if p["standing"] == "acima"),
            "abaixo": sum(1 for p in ativos if p["standing"] == "abaixo"),
            "fat_bruto_jan_set": round(sum(float(p.get("fat_bruto_jan_set") or 0) for p in rows), 2),
            "n_com_fat": sum(1 for p in rows if p.get("fat_bruto_jan_set")),
        }

    unit_payload = {
        "unidade": "Brasil" if unit == "brasil" else "Iguatemi",
        "salon_open_days": salon_open_total,
        "n_listados_3cats": len(pros_out),
        "n_com_presenca": sum(1 for p in pros_out if p["dias_trabalhados"] > 0),
        "n_sem_presenca": sum(1 for p in pros_out if p["dias_trabalhados"] == 0),
        "media_geral_constancia_pct": media_const,
        "media_dias_trabalhados": media_dias,
        "acima": sum(1 for p in com_presenca if p["standing"] == "acima"),
        "abaixo": sum(1 for p in com_presenca if p["standing"] == "abaixo"),
        "sem_presenca_nomes": [p["nome"] for p in pros_out if p["dias_trabalhados"] == 0],
        "by_category": by_category,
        "fat_total_jan_set": round(sum(float(p.get("fat_bruto_jan_set") or 0) for p in pros_out), 2),
        "periodo_presenca": f"{period_start.isoformat()} a {period_end.isoformat()}",
        "periodo_fat": f"{period_start.isoformat()} a {fat_as_of.isoformat()}",
        "as_of_presenca": period_end.isoformat(),
        "as_of_fat": fat_as_of.isoformat(),
        "open_days_rule": open_note or (
            "Dias com visita no Avec filtrados pelo calendário operacional da unidade."
        ),
        "open_day_exceptions": [d.isoformat() for d in open_exceptions],
        "professionals": pros_out,
    }

    # Monthly blocks
    monthly_blocks = []
    for ym in ym_candidates:
        open_set = open_by_month.get(ym, set())
        open_n = len(open_set)
        if open_n == 0 and ym not in fat_sources_meta:
            continue
        # if no open days and no fat month, skip
        has_any_fat = any(ym in fat_by_pro_month.get(n, {}) for n in panel_names)
        if open_n == 0 and not has_any_fat:
            continue

        month_pros = []
        for nome in panel_names:
            worked_m = {d for d in days_by_pro.get(nome, set()) if d.strftime("%Y-%m") == ym}
            dias_m = len(worked_m)
            if dias_m == 0 and ym not in fat_by_pro_month.get(nome, {}):
                # still include zeros? previous monthly only included ativos sometimes.
                # Keep professionals with presence OR fat in month; also keep all with presence 0 for continuity of search series.
                # For month cards, previous data included people with 0 days as "sem presença" in series via join.
                # We'll include everyone listed so Pesquisa shows all months.
                pass
            const_m = round(100.0 * dias_m / open_n, 1) if open_n else 0.0
            fat_cell = fat_by_pro_month.get(nome, {}).get(ym)
            fat_mes = fat_cell["fat"] if fat_cell else None
            fat_src = fat_cell["source"] if fat_cell else None
            month_pros.append(
                {
                    "nome": nome,
                    "categoria": cat_by.get(nome),
                    "dias_trabalhados": dias_m,
                    "dias_abertos_salao": open_n,
                    "constancia_pct": const_m,
                    "fat_bruto_mes": fat_mes,
                    "fat_source": fat_src,
                    "media_dia_trabalhado": round(fat_mes / dias_m, 2) if fat_mes and dias_m else None,
                }
            )

        ativos = [p for p in month_pros if p["dias_trabalhados"] > 0]
        media_m = (
            round(sum(p["dias_trabalhados"] for p in ativos) / len(ativos), 2) if ativos else 0.0
        )
        media_c = (
            round(sum(p["constancia_pct"] for p in ativos) / len(ativos), 1) if ativos else 0.0
        )
        for p in month_pros:
            p["media_dias_recorte"] = media_m
            if media_m > 0 and p["dias_trabalhados"] > 0:
                p["delta_indice"] = round(100.0 * (p["dias_trabalhados"] - media_m) / media_m, 1)
                p["standing"] = "acima" if p["dias_trabalhados"] >= media_m else "abaixo"
            elif p["dias_trabalhados"] == 0:
                p["delta_indice"] = None
                p["standing"] = None
            else:
                p["delta_indice"] = None
                p["standing"] = "neutro"

        # sort ativos first by days
        month_pros.sort(key=lambda p: (-p["dias_trabalhados"], p["nome"]))
        y_i, m_i = map(int, ym.split("-"))
        by_cat_m = {}
        for cat in cats:
            rows = [p for p in month_pros if p.get("categoria") == cat]
            at = [p for p in rows if p["dias_trabalhados"] > 0]
            by_cat_m[cat] = {
                "n": len(at),
                "media_constancia_pct": round(sum(p["constancia_pct"] for p in at) / len(at), 1) if at else 0.0,
                "media_dias_trabalhados": round(sum(p["dias_trabalhados"] for p in at) / len(at), 2) if at else 0.0,
            }

        monthly_blocks.append(
            {
                "month": ym,
                "label": MONTH_LABELS[m_i],
                "salon_open_days": open_n,
                "n_ativos": len(ativos),
                "media_geral_constancia_pct": media_c,
                "media_dias_trabalhados": media_m,
                "acima": sum(1 for p in ativos if p["standing"] == "acima"),
                "abaixo": sum(1 for p in ativos if p["standing"] == "abaixo"),
                "by_category": by_cat_m,
                "professionals": month_pros,
            }
        )

    meta_unit = {
        "period_start": period_start.isoformat(),
        "period_end_presenca": period_end.isoformat(),
        "as_of_fat": fat_as_of.isoformat(),
        "salon_open_days": salon_open_total,
        "open_by_month": {k: len(v) for k, v in sorted(open_by_month.items())},
        "visit_days_raw": len(visit_days_all),
        "open_day_exceptions": [d.isoformat() for d in open_exceptions],
        "fat_sources": fat_sources_meta,
        "n_professionals": len(pros_out),
        "fat_total": unit_payload["fat_total_jan_set"],
    }
    return unit_payload, monthly_blocks, meta_unit


def main():
    open_cfg = load_open_days_config()
    print("Rebuilding Brasil…")
    br, br_m, br_meta = rebuild_unit("brasil", os.environ["BR_URL"], open_cfg)
    print(
        "  open", br["salon_open_days"],
        "fat", br["fat_total_jan_set"],
        "presença até", br["as_of_presenca"],
        "fat até", br["as_of_fat"],
        "months", [b["month"] for b in br_m],
        "exceptions", br.get("open_day_exceptions"),
    )
    print("  open by month", [(b["month"], b["salon_open_days"]) for b in br_m])
    g = next(p for p in br["professionals"] if "PETARNELA" in p["nome"].upper())
    print("  Gabriel dias", g["dias_trabalhados"], "fat", g["fat_bruto_jan_set"], "const", g["constancia_pct"])
    alan = next(p for p in br["professionals"] if "ALAN FERN" in p["nome"].upper())
    print("  Alan dias", alan["dias_trabalhados"], "fat", alan["fat_bruto_jan_set"])

    print("Rebuilding Iguatemi…")
    ig, ig_m, ig_meta = rebuild_unit("iguatemi", os.environ["IG_URL"], open_cfg)
    print(
        "  open", ig["salon_open_days"],
        "fat", ig["fat_total_jan_set"],
        "presença até", ig["as_of_presenca"],
        "fat até", ig["as_of_fat"],
        "months", [b["month"] for b in ig_m],
    )

    (SD / "brasil.json").write_text(json.dumps(br, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    (SD / "iguatemi.json").write_text(json.dumps(ig, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    monthly = {"brasil": br_m, "iguatemi": ig_m}
    (SD / "monthly.json").write_text(json.dumps(monthly, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")

    meta = json.loads((SD / "meta.json").read_text())
    as_of_pres = max(br["as_of_presenca"], ig["as_of_presenca"])
    as_of_fat = max(br["as_of_fat"], ig["as_of_fat"])
    meta["generated_at"] = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    meta["periodo"] = f"2026-01-01 a {as_of_pres}"
    meta["periodo_presenca"] = meta["periodo"]
    meta["periodo_fat"] = f"2026-01-01 a {as_of_fat}"
    meta["as_of_presenca"] = as_of_pres
    meta["as_of_fat"] = as_of_fat
    meta["periodo_label"] = (
        f"jan–{MONTH_LABELS[int(as_of_pres[5:7])].lower()}/2026"
        if as_of_pres.startswith("2026-")
        else meta["periodo"]
    )
    meta["open_days_rule"] = (
        "Brasil: terça–sábado (+ exceções). Iguatemi: todos os dias. "
        "Só conta dia com visita no Avec."
    )
    meta["open_days_config"] = open_cfg
    meta["panel_rebuild"] = {
        "generated_at": meta["generated_at"],
        "brasil": br_meta,
        "iguatemi": ig_meta,
        "notes": [
            "Brasil fecha domingo e segunda; visitas nesses dias são ignoradas.",
            "Exceção BR 2026-11-20 (feriado Consciência Negra — abriu; já é sexta).",
            "Iguatemi abre todos os dias.",
            "Out/2026 Brasil ≈ 23 (terça–sábado; segundas com visita residual fora).",
            "Fat: 8123 EOM completo → senão 0021 mensal/MTD → senão P1.",
            "Alvo fat = ontem; as_of_fat = último dado real (0021 sync se Avec 8123/P1 parados).",
        ],
    }
    meta["fat_mensal"] = {
        **(meta.get("fat_mensal") or {}),
        "source": (
            "salon_commissions_daily.charged se EOM completo; "
            "senão salon_director_0021_months.revenue; "
            "senão salon_p1_daily.revenue (MTD EOM)"
        ),
        "card_fee": "campo separado no 8123; NÃO entra no fat mostrado",
        "as_of_fat": as_of_fat,
        "target": "ontem (date.today()-1d); bloqueado se Avec/0021 não sincronizaram",
    }
    # keep fat_total hints for UI
    meta["october_update_2026-11-18"] = {
        **(meta.get("october_update_2026-11-18") or {}),
        "superseded_by": "panel_rebuild",
        "brasil_open_days_period": br["salon_open_days"],
        "iguatemi_open_days_period": ig["salon_open_days"],
        "brasil_fat_total": br["fat_total_jan_set"],
        "iguatemi_fat_total": ig["fat_total_jan_set"],
    }
    (SD / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("Wrote brasil/iguatemi/monthly/meta")


if __name__ == "__main__":
    main()
