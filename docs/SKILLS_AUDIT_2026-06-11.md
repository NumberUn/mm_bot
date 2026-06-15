# Аудит скиллов (.claude/skills) — 2026-06-11

Три скилла: auto-tune-config, run-simulation, compliance-test. Все файлы прочитаны целиком (5 426 строк). Повод: wall-clock бюджет тюнера съеден сном ноутбука; решение Никиты — wall-clock только при явном указании в промпте.

---

## 1. auto-tune-config (SKILL.md 184, PARAMS.md 90, tuner.py 1524)

**Поток:** init → run (propose → write ini → start_sim.sh → poll 60s → score → state.json) → status/best. Сессии изолированы через `--session` (tuning_state_<s>/, .sim_state_<s>/). Резюм корректный: state.json пишется после каждого триала, повторный `run` продолжает.

**Wall-clock механика (предмет правки):**
- `--wall-clock-hours` default **24.0** (tuner.py:1494) — бюджет сессии; проверки на :1146, :1304, :1338. `started = time.time()` (:1137) — сон ноутбука целиком входит в бюджет.
- Отдельно `--max-trial-minutes` default 1440 (:1496) — пер-триальный кап (:558-561, abort `wall_clock_exceeded`, триал скорится как failed). Сон длиннее ~19h (24h капа минус триал ~4-5h) УБЬЁТ и обнулит выигрышный триал — та же болезнь на другом уровне.
- `max_wall_clock_hours: 24` в params_schema*.json (все 5 файлов) — **мёртвое поле**, кодом при run не читается. Вводит в заблуждение.

**Документационный дрейф (опасен для агентских запусков):**
- PARAMS.md:64-72 — устаревшая score-функция (n_factor × pf_bonus); код (tuner.py:275-309) — чистый Calmar; SKILL.md — правильный. Противоречие внутри одного скилла.
- PARAMS.md:80 — «random→coarse при score ≥ 1.0»; код (:1365) — gate по `profit_factor > phase_promotion_pf(=1.0)`. Разные метрики.
- SKILL.md:16-18 описывает OFAT как фазу тюнера — в коде фазы OFAT нет (random/cross_seed/coarse/fine/done); OFAT живёт в scripts/overnight_research.py.
- `phase_promotion_calmar: 5.0` в схеме читается только в cross_seeds (:698), в run-gate — нет.

**Процессы:** сам tuner.py живёт в терминале без tmux (sim — под nohup). Убитый tuner оставляет sim-orphan; следующий `run` отказывает по живому sim_pid — ручной stop_sim.sh. Стагер/3 трека — ручная обвязка, в tuner не встроена.

**Мелочи:** bare `except: pass` в extract_checkpoints (:348); `except Exception: hd=None` в dedup (:1074); START_BALANCE_DEFAULT=100000 хардкод (:98); poll-loop без детектора зависшего сима (висит вечно).

## 2. run-simulation (SKILL.md 145, start/check/stop.sh, final_report.py)

- `start_sim.sh` = nohup, НЕ tmux; tmux — мета-инструкция агенту в SKILL.md:16, скрипт сам не оборачивает. Дефолтный режим — `lite_simulator.py`, при этом SKILL.md секция start про lite/full молчит.
- `stop_sim.sh` не чистит `.sim_state/sim_pid` → редкий ложный «already running» при переиспользовании PID системой.
- `check_sim.sh` грепает весь лог на каждый вызов (O(n), tuner дёргает каждые 60s — на 100MB+ логах заметно) и использует системный python3 вместо venv (несогласованность со start_sim.sh).
- `final_report.py` и `tuner.parse_log_metrics` — **два независимых парсера одного лога** с разными формулами PF (bucket-PF vs trade-level-PF). На score не влияет (score = чистый Calmar), но влияет на PF-gate random→coarse и на отчёты.

## 3. compliance-test (SKILL.md 214, orchestrate.py, scripts 00-08)

- Поток 00→07 через orchestrate, шаг 08 (trace-compare) в orchestrate НЕ включён — только вручную; в README про это ни слова.
- Шаг 03 запускает симулятор **синхронным Popen** без tmux/pid-файла — упавший SSH убивает многочасовой прогон без резюма. Третий независимый путь запуска сима (рядом с start_sim.sh и прямым tuner-путём).
- Хардкоды: prod IP 18.167.90.81 + абсолютный путь SSH-ключа конкретного макбука (orchestrate.py:38-43, 00_collect:58-65); tf-label `1-15-60-240` в имени pred cache (00_collect:128) — другой набор ТФ молча откроет неверный кеш; `150d` в имени master CSV.
- `MATCH_SIZE_EPS = 0.0` (00_collect:169) — точное сравнение размеров; после Decimal-floor унификации желателен eps ~1e-9, иначе возможны ложные unmatched на float-представлении.
- Stub fit_size в 03_run_simulator.py уже патчен на Decimal floor (соответствует v2) — ок.

---

## Топ проблем (сводно, по важности)

1. Wall-clock default 24h в tuner + сон = срезанный бюджет; то же на уровне триала (max-trial-minutes) — обнуление выигрышного триала при длинном сне.
2. tuner без tmux + sim-orphan при смерти tuner'а → ручная расчистка pid.
3. PARAMS.md противоречит коду (score, promotion gate) — агент, читающий скилл, даст неверные объяснения/решения.
4. Три пути запуска симулятора без единого API (run-sim / tuner / compliance-03) — поведение и наблюдаемость расходятся.
5. compliance: шаг 08 вне orchestrate; sync Popen без resume; хардкоды IP/ключа/tf-label.
6. MATCH_SIZE_EPS=0.0 — ложные size-unmatched.
7. Мёртвые поля схемы (max_wall_clock_hours, phase_promotion_calmar в run-gate) — вводят в заблуждение.
8. Дублирование лог-парсеров (final_report vs tuner) с разными PF.
9. stop_sim.sh не чистит sim_pid; check_sim.sh на системном python3.
10. Bare except'ы в tuner (checkpoints, dedup) — тихие потери данных скоринга.

---

## Патч «wall-clock только по явному указанию» (решение Никиты, для Claude Code)

**tuner.py:**
1. `:1494` → `p_run.add_argument("--wall-clock-hours", type=float, default=None, help="Optional session wall-clock budget. OMIT for unlimited (default): tuner runs until phase done / --max-iters / Ctrl-C. Pass a number ONLY when the user explicitly requested a time budget.")`
2. `:1140` → `wall_clock_seconds = args.wall_clock_hours * 3600 if args.wall_clock_hours else None`
3. Все три проверки (:1146, :1304, :1338) → префикс `wall_clock_seconds is not None and ...`.

**SKILL.md:** в секции run (:80, :84, :180) заменить описание: бюджет опционален и ВЫКЛЮЧЕН по умолчанию; инструкция агенту: «не передавай --wall-clock-hours, если пользователь явно не попросил временной бюджет в промпте».

**params_schema*.json (5 файлов):** удалить мёртвое поле `max_wall_clock_hours` (кодом не читается).

**Решение отдельно (НЕ менять без явного ок):** `--max-trial-minutes` 1440 оставлен как есть — он защищает от зависшего сима. Опция на будущее: заменить wall-cap триала на progress-stall детектор (нет роста Progress% N минут → abort) — невосприимчив ко сну.

**Перезапуск текущих треков:** треки a/c доживают свой 23h-бюджет (чистый выход после текущего триала) → после деплоя патча перезапустить `tuner.py run --session <s>` БЕЗ --wall-clock-hours; state.json подхватится, best/история сохранятся. Combo-сим не трогать.
