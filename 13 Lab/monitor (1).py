"""
Лабораторная работа №14. Вариант 12: «Курсы» (ключ course_id, операция: чтение курса).

Что делает скрипт:
  1. Создаёт 500 синтетических курсов в базе lab14_monitoring (коллекция courses).
  2. Фаза no_index: 3 запуска по 200 чтений (+ прогрев) БЕЗ индекса.
  3. Создаёт индекс {source: 1, course_id: 1}.
  4. Фаза with_index: 3 запуска по 200 чтений С индексом.
  5. Пишет metrics.csv, summary.csv, explain.json, server_status.json.
  6. Строит 3 графика в charts/ и печатает таблицу P50/P95/P99, error rate, throughput.

Запуск:
  pip install pymongo matplotlib
  export MONGO_URI="mongodb://localhost:27017"     # Windows: set MONGO_URI=...
  python monitor.py

Только для учебной БД lab14_monitoring. Удаляются лишь документы source="lab14".
"""
import csv
import json
import os
import random
import time
from datetime import datetime, timezone
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from pymongo import MongoClient

# ---------- Параметры варианта 12 ----------
DB_NAME = "lab14_monitoring"
COLL_NAME = "courses"
KEY = "course_id"
N_DOCS = 500        # 300–1000 по заданию
N_READS = 200       # 120–300 по заданию
WARMUP = 20         # прогревочные запросы (не пишутся в CSV)
RUNS = 3            # повторных запусков в каждой фазе
SLO_P95_MS = 200.0  # учебное SLO: P95 <= 200 мс
SLO_ERR_PCT = 1.0   # учебное SLO: error rate < 1 %
SEED = 14

OUT = Path(".")
CHARTS = OUT / "charts"


def pct(values, q):
    """Дискретная оценка процентиля (как в методичке). values должен быть отсортирован."""
    if not values:
        return None
    return values[min(len(values) - 1, max(0, int((len(values) - 1) * q + 0.5)))]


def stage_chain(plan):
    """Цепочка стадий плана запроса, например FETCH -> IXSCAN."""
    names = []
    while isinstance(plan, dict):
        names.append(plan.get("stage", "?"))
        plan = plan.get("inputStage")
    return " -> ".join(names)


def explain_find(db, key_value):
    cmd = {
        "explain": {"find": COLL_NAME, "filter": {"source": "lab14", KEY: key_value}},
        "verbosity": "executionStats",
    }
    res = db.command(cmd)
    st = res["executionStats"]
    return {
        "plan": stage_chain(res["queryPlanner"]["winningPlan"]),
        "totalDocsExamined": st["totalDocsExamined"],
        "totalKeysExamined": st["totalKeysExamined"],
        "nReturned": st["nReturned"],
        "executionTimeMillis": st["executionTimeMillis"],
    }


def run_phase(coll, phase, run_no, writer):
    """Один запуск: прогрев + N_READS измеряемых чтений. Возвращает (кол-во успехов, ошибок, секунд)."""
    for _ in range(WARMUP):
        coll.find_one({"source": "lab14", KEY: random.randrange(N_DOCS)})

    ok = err = 0
    t0 = time.perf_counter()
    for _ in range(N_READS):
        cid = random.randrange(N_DOCS)
        started = time.perf_counter()
        success = 1
        try:
            coll.find_one({"source": "lab14", KEY: cid})
        except Exception:
            success = 0
        elapsed_ms = (time.perf_counter() - started) * 1000
        writer.writerow([
            phase, run_no, datetime.now(timezone.utc).isoformat(),
            round(elapsed_ms, 3), success,
        ])
        if success:
            ok += 1
        else:
            err += 1
    duration = time.perf_counter() - t0
    return ok, err, duration


def main():
    random.seed(SEED)
    CHARTS.mkdir(exist_ok=True)

    uri = os.getenv("MONGO_URI", "mongodb://localhost:27017")
    client = MongoClient(uri, serverSelectionTimeoutMS=3000)
    client.admin.command("ping")
    db = client[DB_NAME]
    coll = db[COLL_NAME]

    # --- Подготовка данных (синтетика, без персональных сведений) ---
    coll.delete_many({"source": "lab14"})
    coll.drop_indexes()  # оставляет только _id; учебная база
    coll.insert_many([
        {
            "source": "lab14",
            KEY: i,
            "title": f"Course {i}",
            "credits": random.choice([2, 3, 4, 5]),
            "status": "ok",
        }
        for i in range(N_DOCS)
    ])

    explain = {}
    summary_rows = []

    with open(OUT / "metrics.csv", "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["phase", "run", "timestamp", "latency_ms", "success"])

        for phase in ("no_index", "with_index"):
            if phase == "with_index":
                coll.create_index([("source", 1), (KEY, 1)])
            explain[phase] = explain_find(db, 25)
            for run_no in range(1, RUNS + 1):
                ok, err, dur = run_phase(coll, phase, run_no, writer)
                summary_rows.append({
                    "phase": phase, "run": run_no, "ok": ok, "errors": err,
                    "duration_s": dur,
                })

    # --- Серверные счётчики (могут требовать привилегий) ---
    try:
        ss = db.command("serverStatus")
        server = {"connections": ss.get("connections"), "opcounters": ss.get("opcounters")}
    except Exception as e:  # noqa: BLE001
        server = {"error": f"serverStatus недоступен: {e}"}
    client.close()

    with open(OUT / "explain.json", "w", encoding="utf-8") as f:
        json.dump(explain, f, ensure_ascii=False, indent=2)
    with open(OUT / "server_status.json", "w", encoding="utf-8") as f:
        json.dump(server, f, ensure_ascii=False, indent=2, default=str)

    # --- Анализ ---
    with open(OUT / "metrics.csv", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    def lat_of(phase, run_no=None):
        return sorted(
            float(r["latency_ms"]) for r in rows
            if r["phase"] == phase and r["success"] == "1"
            and (run_no is None or int(r["run"]) == run_no)
        )

    out_rows = []
    for s in summary_rows:
        lat = lat_of(s["phase"], s["run"])
        total = s["ok"] + s["errors"]
        out_rows.append({
            "phase": s["phase"], "run": s["run"], "requests": total,
            "errors": s["errors"],
            "error_rate_pct": round(s["errors"] / total * 100, 3),
            "P50_ms": pct(lat, .50), "P95_ms": pct(lat, .95), "P99_ms": pct(lat, .99),
            "throughput_ops_s": round(s["ok"] / s["duration_s"], 1),
            "duration_s": round(s["duration_s"], 3),
        })
    # Сводка по фазе (все запуски вместе)
    for phase in ("no_index", "with_index"):
        lat = lat_of(phase)
        sub = [s for s in summary_rows if s["phase"] == phase]
        ok = sum(s["ok"] for s in sub)
        er = sum(s["errors"] for s in sub)
        dur = sum(s["duration_s"] for s in sub)
        out_rows.append({
            "phase": phase, "run": "all", "requests": ok + er, "errors": er,
            "error_rate_pct": round(er / (ok + er) * 100, 3),
            "P50_ms": pct(lat, .50), "P95_ms": pct(lat, .95), "P99_ms": pct(lat, .99),
            "throughput_ops_s": round(ok / dur, 1), "duration_s": round(dur, 3),
        })

    with open(OUT / "summary.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(out_rows[0].keys()))
        w.writeheader()
        w.writerows(out_rows)

    # --- Печать таблицы ---
    print(f"{'phase':<11}{'run':<5}{'req':>5}{'err':>5}{'err%':>7}"
          f"{'P50':>9}{'P95':>9}{'P99':>9}{'ops/s':>9}")
    for r in out_rows:
        print(f"{r['phase']:<11}{str(r['run']):<5}{r['requests']:>5}{r['errors']:>5}"
              f"{r['error_rate_pct']:>7}{r['P50_ms']!s:>9}{r['P95_ms']!s:>9}"
              f"{r['P99_ms']!s:>9}{r['throughput_ops_s']:>9}")
    print("\nexplain (id=25):")
    for phase, e in explain.items():
        print(f"  {phase}: {e}")
    for phase in ("no_index", "with_index"):
        p95 = next(r["P95_ms"] for r in out_rows if r["phase"] == phase and r["run"] == "all")
        er = next(r["error_rate_pct"] for r in out_rows if r["phase"] == phase and r["run"] == "all")
        verdict = "SLO выполнено" if (p95 is not None and p95 <= SLO_P95_MS and er < SLO_ERR_PCT) else "SLO нарушено"
        print(f"  {phase}: P95={p95} мс, error rate={er} % -> {verdict}")

    # --- График 1: задержка по номеру запроса (обе фазы) ---
    plt.figure(figsize=(8, 4))
    for phase, label in (("no_index", "Без индекса"), ("with_index", "С индексом")):
        ys = [float(r["latency_ms"]) for r in rows
              if r["phase"] == phase and r["success"] == "1"]
        plt.plot(range(1, len(ys) + 1), ys, label=label, linewidth=0.8)
    plt.xlabel("Номер запроса (все запуски подряд)")
    plt.ylabel("Latency, мс")
    plt.title("Задержка успешных запросов (курсы)")
    plt.legend()
    plt.tight_layout()
    plt.savefig(CHARTS / "latency.png", dpi=160)
    plt.close()

    # --- График 2: гистограмма ---
    plt.figure(figsize=(8, 4))
    for phase, label in (("no_index", "Без индекса"), ("with_index", "С индексом")):
        plt.hist(lat_of(phase), bins=20, alpha=0.6, label=label)
    plt.xlabel("Latency, мс")
    plt.ylabel("Число запросов")
    plt.title("Распределение задержек")
    plt.legend()
    plt.tight_layout()
    plt.savefig(CHARTS / "histogram.png", dpi=160)
    plt.close()

    # --- График 3: успех / ошибка ---
    ok_total = sum(1 for r in rows if r["success"] == "1")
    err_total = len(rows) - ok_total
    plt.figure(figsize=(6, 4))
    plt.bar(["Успех", "Ошибка"], [ok_total, err_total])
    plt.ylabel("Запросы")
    plt.title("Результаты запросов")
    plt.tight_layout()
    plt.savefig(CHARTS / "results.png", dpi=160)
    plt.close()

    print("\nГотово: metrics.csv, summary.csv, explain.json, server_status.json, charts/*.png")


if __name__ == "__main__":
    main()
