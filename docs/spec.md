# Спецификация (implement-ready, абстрактная)

**as_of:** 2026-11-01. Приложение к `architecture.md`.

---

## 1. Репозиторий `cryo-box`

```
cryo-box/
  src/cryo_box/            # scan, archive, transport, queue, retention, run, cli
  tests/                   # T1–T22
  scripts/                 # check.sh, bootstrap.sh, watch/drill/canary
  docs/                    # эта документация
  registry.example.yaml    # пример единственного реестра
  AGENTS.md  .agents/      # контекст и память ИИ
  .opencode/skills/        # локальные регламенты
  .github/workflows/       # ci, watch, drill, status, divergence, report
```

**Секреты в репозитории не живут.** Локально — `~/.config/cryo-box/secrets.env` (0600), в CI — Actions secrets. Подробно — `security.md`.

---

## 2. Реестр (`registry.yaml`)

Один `registry.yaml` — единственный источник правды о проектах и таргетах.
`registry.example.yaml` коммитится как шаблон, реальный файл — вне git.
Секретов в нём нет, только **имена** env-переменных.

```yaml
# Один файл; в репозитории лежит только registry.example.yaml.
version: 1
defaults:
  mode: single              # single | layered
  format: 7z                # AES-256 + -mhe
  exclude:                  # hard-list, не эвристика
    - "**/node_modules/**"
    - "**/__pycache__/**"
    - "**/.cache/**"
    - "**/*.log"
  secret_patterns:          # попадание в include → ABORT
    - "**/.env"
    - "**/.env.*"
    - "**/.certs/**"
    - "**/*.pem"
    - "**/*.key"
    - "**/id_rsa*"
    - "**/id_ed25519*"
    - "**/id_ecdsa*"
    - "**/id_dsa*"
  retention:
    mail: {daily: 14, weekly: 8, monthly: 12, prune: true}
    s3:   {daily: 7,  weekly: 4, monthly: 6,  prune: true}
    disk: {daily: 3,  weekly: 2, monthly: 2,  prune: true}
  guard: {max_age_hours: 72, keep_min: 3}
  prune_schedule: weekly    # daily | weekly | off
  dry_run_until: 2026-11-15
  bundle_encryption: encrypt        # encrypt | plain (plain = rollback only)
  verify_download_bytes: 2147483648  # > this -> rclone check --download; 0 = off

targets:
  mail:
    type: webdav
    url: https://webdav.example.com/
    user: <email>
    password_env: MAIL_APP_PASSWORD
    root: /My-AI-Projects
  s3:
    type: s3
    provider: Other
    endpoint: <endpoint>
    region: <region>
    bucket: <bucket>
    upload_key_env: S3_RW_KEY       # без DeleteObject; secret: S3_RW_SECRET
    prune_key_env: S3_ADMIN_KEY     # только prune; secret: S3_ADMIN_SECRET
    root: cryo-box
  disk:
    type: local
    path: /mnt/d/My-AI-Projects/cryo-box
    enabled: auto

projects:
  example-app:
    path: /workspace/example-app
    # group: group-a          # необязательно: один уровень вложенности на всех таргетах
    include:
      - "src/**"
      - "docs/**"
      - "data/raw/**"
      - ".git"                 # через git bundle
    exclude_extra: ["data/tmp/**"]
    targets: [mail, s3, disk]
    mode: single

  project-a:
    path: /workspace/project-a
    include: ["source/**", "notes/**", ".git"]
    targets: [mail, s3, disk]
    mode: layered
    layers:
      state: ["notes/**", "config/**", ".git"]
      source: ["source/**"]
      corpus: ["index/**"]     # опционально, только диск
```

Добавление проекта = новая секция `projects` в `registry.yaml`; код не меняется.

`group` (необязательно) — одна папка-родитель на всех таргетах:
`<root>/group-a/<project>` вместо `<root>/<project>`. Имя проекта остаётся
ключом реестра (CLI, state, имя снимка), меняется только путь хранения.
Слэши, ведущая точка и пустое имя в `group` запрещены.

---

## 3. Раскладка на таргетах

```
/My-AI-Projects/<project>/
  <project>_<UTC>_g<sha7>.7z            # single
  <project>_<UTC>_g<sha7>.7z.sha256
  repo_<sha7>.bundle.7z                  # git history, AES-256 + -mhe
  repo_<sha7>.bundle.7z.sha256
  INDEX.jsonl                            # append-only, verified-записи
  LATEST.json
  RETENTION.json                         # последнее решение prune
  RESTORE.md
  _trash/<run_id>/
```

`repo_<sha7>.bundle.7z` — git-история, упакованная тем же passphrase, что и
дерево (AES-256, `-mhe=on`). Первый снимок (или fallback при не-предке/ошибке)
несёт полную историю; следующие — инкремент `base..HEAD` от head предыдущего
доставленного снимка, с base-хэшем в `LATEST.bundle_base`/`INDEX.bundle_base`
и цепочкой в заголовках bundle. Restore идёт по цепочке (clone полного,
затем `fetch`+`reset` инкрементов), prune защищает всю цепочку base-бандлов,
legacy-полные bundle читаются как раньше. Новый снимок не содержит открытого
`repo_<sha7>.bundle`; читатели (restore/drill/prune) принимают оба имени.
Снимки до T-BUNDLE-1 остаются восстановимыми через legacy-имя.
Целостность проверяется по собственному `.sha256`; для текущего снимка
дополнительно сверяется `sha256` из `LATEST.json`.

`layered`: плоские `<snapshot>_<layer>.7z` (например `..._source.7z`), список
файлов пишется в `LATEST.files`/манифест.

`disk`: та же структура и тот же 7z (копия файла). Отдельного `last/` в v1 нет:
последний снимок определяется по `LATEST.json`.

**Индекс:** в v1 `INDEX.jsonl` одинаковый на всех таржетах (имя/размер/hash +
tombstone-записи `deleted: true`). «Минимальный индекс только в облаках» —
будущая оптимизация, не текущее поведение.

**S3-lifecycle (вторая линия, не замена prune):** abort multipart 7 дней · noncurrent-expire 90 дней · current-expire **400 дней** (safety-net против runaway-бага). **Object Lock включается только при создании bucket** — задним числом нельзя; lock 7 дней (T0/T1) / 90 (T2, месячные).

---

## 4. Имена и форматы

```
<project>_<YYYYMMDDTHHMMSSZ>_g<git-sha7>.7z
example-app_20261101T101530Z_g1a2b3c4.7z
```

| Куда | Формат | Пароль |
|---|---|---|
| Mail | `7z -t7z -mx=5 -mhe=on -p` (пароль со stdin) | да |
| S3 | то же | да |
| Диск | копия того же 7z | да (тот же) |
| git bundle | `repo_<sha7>.bundle.7z`, тот же 7z-профиль | да (тот же) |

`-mhe=on` скрывает **имена файлов** внутри архива; снаружи видно только имя снимка (проект + дата + sha) — это осознанно.

---

## 5. Манифест и индекс

**Манифест снимка:**
```json
{"snapshot":"example-app_20261101T101530Z_g1a2b3c4","project":"example-app",
 "created_at":"2026-11-01T10:15:30Z","git_head":"1a2b3c4","git_dirty":false,
 "mode":"single","bytes_raw":41234567,"bytes_arch":8123456,
 "sha256":"…","md5":"…","format":"7z","pass_v":1,
 "prune":[],"drill_ok":false,"tool":"cryo-box/4.0"}
```

**INDEX.jsonl (на каждом таржете):**
```json
{"snapshot":"…","target":"s3","status":"ok",
 "verified_at":"2026-11-01T10:16:02Z","sha256":"…","bytes":8123456,"deleted":false}
```
Guard считает свежесть по `verified_at`, не по имени файла.

**LATEST.json:** `{project, snapshot, verified_at, targets[], files[], bundle, bundle_base, git, bytes}` — то, что читают restore и watch. `files` перечисляет все объекты снимка (включая слои и git bundle), поэтому restore не угадывает имена. `bundle` хранит фактическое имя объекта: `repo_<sha7>.bundle.7z` для новых снимков или legacy `repo_<sha7>.bundle`; `bundle_base` — полный base-хэш инкремента (для полного bundle отсутствует). В манифесте `extras[].kind` равен `git-bundle-encrypted` или `git-bundle`, `extras[].base_head` — base инкремента.

---

## 6. Пайплайн

```
0. lock (flock на проект); второй запуск = no-op
1. preflight: 7z/git проверяются при старте (`bh doctor` — отдельная команда; `bh run` не вызывает его автоматически)
2. scan по include/exclude → список файлов
3. pre-check секретов: путь матчит secret_patterns → ABORT (exit 2)
4. git bundle: первый/fallback — `create --all`; если head предыдущего
   доставленного снимка — предок текущего, `create <base>..HEAD` (инкремент);
   затем encrypt → `repo_<sha7>.bundle.7z` (plain удаляется из outbox);
   `bundle_encryption: plain` — только откат
5. 7z по списку @files.txt → outbox/
6. локальный тест: 7z t + sha256 + md5 + **count-check** (файлов в архиве == pre-scan)
7. TOCTOU: повторный scan после архивации; расхождение `tree_hash` → red, outbox
   сохраняется, публикации нет
8. по таргетам: rclone copy → verify (для объектов > `verify_download_bytes` —
   `rclone check --download`) → INDEX/LATEST; `LATEST.files` включает архивы и bundle
9. prune — **не внутри `bh run`**: отдельный запуск `bh prune` по таймеру (v1)
10. outbox: удалить, если PASS по всем включённым таржетам (только `green`)
11. TG + state/last_run.json + JSONL; `repository_dispatch` — опция workflows
```

**rclone:** `copy --checksum --retries 5 --low-level-retries 20 --transfers 4`. Для S3 — `--s3-upload-cutoff 5G`, чтобы файлы ≤5 ГБ шли single-part и `ETag == MD5`.

---

## 7. Prune

```python
if now < dry_run_until: return
for target in enabled_targets:
    # dry-run: имена/INDEX + локальные sidecar; --apply: скачать kept-снимки,
    # проверить sidecar и primary sha256 до переноса старых в _trash
    entries = INDEX(target, project, verified_only=True)  # dedupe by snapshot
    if not entries: continue
    if now - max(e.verified_at) > 72h: continue      # guard
    if len(entries) < keep_min: continue             # guard
    keep = all(age<=daily) | newest_per_week(weekly) | newest_per_month(monthly)
    deep_verify(newest 3)   # локально: sha256; облако: наличие объекта в листинге
    for e in entries - keep:
        if not name_matches(e.snapshot): continue    # чужие файлы не трогаем
        move(e → _trash/<run_id>/)                   # tombstone deleted:true в INDEX
purge _trash, у которого возраст run_id > 7 дней
```

**Почему раз в неделю:** ежедневная чистка увеличивает число опасных операций без выгоды; GFS всё равно измеряется днями/неделями/месяцами.

`RETENTION.json` пишется и в dry-run: это план/аудит, а не удаление. `bh prune`
без `--apply` не перемещает и не удаляет объекты. Для снимка в `_trash`
переносится пара `repo_<sha7>.bundle.7z` + sidecar (или legacy `.bundle` +
sidecar), если тот же head не нужен оставленным снимкам; base-бандлы цепочки
инкрементов оставленных снимков защищаются рекурсивно, а missing base —
fail-closed abort. `prune_schedule` в v1 —
справочное поле: расписание задаёт внешний таймер, `bh run` prune не вызывает.

---

## 8. Outbox и catch-up

- `outbox/<project>/` — на **ext4** (`~/.cache/cryo-box/outbox`), не на 9p/drvfs; максимум 1.
- Удаляется только после PASS по всем включённым таржетам (статус `green`); `skip` одного из таржетов оставляет outbox и даёт 🟡, чтобы досыл произошёл при появлении диска.
- `catch-up` (`bh catch-up --all`): ставит проекты в очередь и дренирует её; запускается логином/каждые 6 ч через Task Scheduler/systemd.
- Изменения определяются хешем: `tree_hash` по (path,size,mtime,ctime) для source и по содержимому для knowledge. `ctime` ловит перезапись с сохранённым `mtime`.

---

## 9. Восстановление

```bash
bh restore example-app --dest /tmp/restore
```

1. `LATEST.json` с таргета (Mail → fallback S3).
2. Скачать архив, bundle и все sidecar.
3. `sha256sum -c` для каждого объекта; для текущего снимка сверить `LATEST.sha256`.
4. `7z x -p` для дерева (пароль — stdin-prompt, не argv).
5. Распаковать `repo_<sha7>.bundle.7z` тем же `7z x`; собрать цепочку по
   prerequisite-хэшам в заголовках (base-бандлы качаются с того же таргета и
   проверяются своими sidecar, пароль — по `pass_v` из INDEX), выполнить
   `git clone` полного bundle и `fetch`+`reset --hard FETCH_HEAD` каждого
   инкремента (legacy plain `repo_<sha7>.bundle` клонируется напрямую).
   **Никогда не распаковывать поверх рабочего каталога** — только в пустой карантин.
6. Проверки проекта (тесты, линтеры, сборка — задаются в реестре как `check_cmd`).

`check_cmd` — ключевая идея: у каждого проекта в реестре есть команда «доказать, что восстановленное работает» (например, `pytest -q`, `npm test`, `make check`). `bh restore --check` и `bh drill` запускают именно её в распакованном карантине.

---

## 10. CLI

**Реализовано в v1 (этапы 0–6):**

```
bh validate [--strict]
bh doctor
bh scan <project> [--explain] [--json]
bh run <project> [--targets mail,s3] [--if-changed] [--json]
bh status [--remote] [--json]
bh queue [--json]
bh worker [--once|--forever] [--max-jobs N]
bh catch-up [<project>|--all] [--max-jobs N]
bh prune <project> [--apply] [--targets …] [--json]
bh restore <project> --dest DIR [--snapshot ID] [--target …] [--check]
bh drill <project> [--target …] [--check] [--json]
```

**Целевой интерфейс A7/A8 (пока не реализован):**

```
bh verify [--deep] [--target …]
bh pause --until YYYY-MM-DD | --resume
bh notify --test
```

`bh drill` выполняет полный путь: LATEST → download → sha256 → безопасная
распаковка в карантин → `git bundle` clone → `check_cmd`. `scripts/drill.py`
(--deep) и `scripts/watch.py`/`divergence.py`/`notify.py` остаются тонкими
обёртками для workflows.

| Код | Значение |
|---|---|
| 0 | завершено; статус в JSON (`green/unchanged/skip`) |
| 2 | внутренняя ошибка, `red`/`yellow`, abort/partial prune |
| 3 | skip: нет конфига/секретов/инструментов |

Закрытие задачи не падает из-за бэкапа; 🔴/🟡 попадают в отчёт и state, и
возвращают exit 2, чтобы планировщик это заметил.

---

## 11. Идемпотентность

- Имена уникальны (UTC + sha) → перезаписи нет.
- `--if-changed`: хеш совпал и outbox пуст → `unchanged`, без сети.
- `rclone copy` идемпотентен по имени/размеру.
- Прерванный прогон: outbox остаётся, следующий досылает.

---

## 12. Живые БД (v2)

> **Статус v1:** поля `databases` принимаются схемой, но дамп **не выполняется**;
> `bh validate` печатает предупреждение. SQLite-файл попадает в архив как
> обычный файл. До реализации v2 делайте согласованный дамп внешним скриптом
> до `bh run`.

Копировать файл БД с `-wal/-shm` нельзя. В реестре:

```yaml
projects:
  project-b:
    databases:
      - path: data/app.sqlite
        type: sqlite
```

Движок делает `sqlite3 .backup()` (или `VACUUM INTO`) во временный файл и кладёт его в архив. Для Postgres — `pg_dump` в `pre_archive`-хук.

---

## 13. Хуки проекта (v2)

> **Статус v1:** `hooks.pre_archive`/`post_archive` принимаются схемой, но не
> исполняются; `bh validate` предупреждает. `check_cmd` — **поле уровня
> проекта** (не внутри `hooks`), его читают `bh restore`/`bh drill`;
> `hooks.check_cmd` игнорируется и тоже попадает в предупреждение `validate`.

```yaml
projects:
  project-b:
    # ...path/include/targets...
    check_cmd: "pytest -q"   # чем доказываем, что restore рабочий
    hooks:
      pre_archive:  []      # например, pg_dump, экспорт конфигов
      post_archive: []
```

Хуки — единственное место, где допустим код под конкретный проект. Движок остаётся универсальным.
