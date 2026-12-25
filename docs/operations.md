# Эксплуатация: установка, команды, восстановление, сбои

**as_of:** 2026-11-01. Runbook для `cryo-box`.

---

## 1. Установка

### 1.1 WSL / Linux

Проект рассчитан на WSL2/Linux. Инструменты ставятся локально в `~/.local/bin`
без `sudo` (см. `scripts/bootstrap.sh` и `.agents/history/plan-autonomous.md` §7):

```bash
python3 -V          # нужно 3.12+
7zz i | head -3
rclone version
git --version
```

Если 7z/rclone уже есть в системе, достаточно убедиться, что они в `PATH`.
`scripts/bootstrap.sh` проверяет `7zz`/`7z`, `rclone`, `git`, `gitleaks`,
`actionlint` и не требует прав root.

### 1.2 Windows-нативно

**Не поддерживается в v1.** Код использует `fcntl` (flock), `rclone --config
/dev/null` и bash-скрипты; путь «Windows-нативно» не тестировался. Работайте
через WSL2. Это ограничение зафиксировано в `docs/review.md`.

### 1.3 Проверка окружения

```bash
bh doctor
# ожидаем таблицу: python ok, 7z ok, rclone ok, git ok,
# secrets ok/missing, quotas ok/skip
```

---

## 2. Секреты

`~/.config/cryo-box/secrets.env`, `chmod 600`, вне любого git-дерева:

```
ARCHIVE_PASSPHRASE=
ARCHIVE_PASSPHRASE_VERSION=1   # при ротации — 2
ARCHIVE_PASSPHRASE_V1=         # старый пароль, пока живы старые снимки
MAIL_APP_PASSWORD=
MAIL_USER=
S3_RW_KEY=
S3_RW_SECRET=
S3_RO_KEY=
S3_RO_SECRET=
S3_ADMIN_KEY=
S3_ADMIN_SECRET=
TG_BOT_TOKEN=
TG_CHAT_ID=
GH_DISPATCH_TOKEN=       # опционально
```

`bh doctor` проверяет наличие, но **никогда не печатает значения**.
`pass_v` пишется в манифест и `LATEST.json`; `restore`/`drill` выбирают
`ARCHIVE_PASSPHRASE` для текущей версии и `ARCHIVE_PASSPHRASE_V<n>` для старых.

**Как подключить к процессу.** Движок читает переменные из окружения процесса;
сам файл `secrets.env` он не открывает. Перед прогонами в сессии владельца:

```bash
set -a; source ~/.config/cryo-box/secrets.env; set +a
uv run bh run <project> --config registry.yaml
```

Либо одна строка `source` в `~/.bashrc`, чтобы каждая сессия была готова
(файл остаётся 0600, значения не печатаются). ИИ-агент `secrets.env` не
читает и не источникит — команды, требующие passphrase, запускает владелец
(гардрейлы `opencode.json` блокируют их намеренно).

**Не коммитить, не пересылать в чат, не вставлять в issue.** Если секрет попал в переписку — считать скомпрометированным и ротировать.

---

## 3. Инициализация

```bash
git clone <repo> cryo-box && cd cryo-box
cp registry.example.yaml registry.yaml
$EDITOR registry.yaml          # вписать проекты и пути
bh validate                    # схема + ошибки
bh doctor
```

`registry.yaml` — единственный источник правды о проектах. Секретов в нём нет.

---

## 4. Первый прогон

```bash
# сначала посмотреть, что попадёт в снимок
bh scan example-app --explain
bh run example-app --targets disk

# с загрузкой в оба облака
bh run example-app

# проверить, что появилось
bh status
rclone lsf mail:My-AI-Projects/example-app/
rclone lsf s3:cryo-box/example-app/
```

Ожидаемо: 🟢, архив ~80 МБ, `INDEX.jsonl` и `LATEST.json` на обоих таргетах.

---

## 5. Команды

```text
bh validate [--strict]
bh doctor
bh scan <project> [--explain] [--json]
bh run <project> [--targets mail,s3,disk] [--if-changed] [--json]
bh status [--remote] [--json]      # --remote читает LATEST с таргетов
bh queue [--json]
bh worker [--once|--forever] [--max-jobs N]
bh catch-up [<project>|--all] [--max-jobs N]
bh prune <project> [--apply [--yes]] [--targets …] # dry-run; --apply asks first
bh restore <project> --dest DIR [--snapshot ID] [--target …] [--check]
bh drill <project> [--target …] [--check] [--json]
```

Целевые команды A7/A8 (`verify`, `pause`, `notify`) пока не реализованы как
CLI. `catch-up` ставит проекты в очередь и сразу дренирует её; outbox досылается
автоматически.

Коды: `0` — прогон завершён успешно (`green`/`unchanged`/`skip`), `2` — ошибка,
`red`/`yellow` или `abort`/`partial` prune, `3` — skip (нет секретов/инструментов).

---

## 6. Расписание

| Когда | Что | Где |
|---|---|---|
| закрытие задачи | `scripts/cloud_push.sh <project>` (systemd-юнит с `EnvironmentFile`) | хук проекта |
| каждые 2 дня (текущая настройка) | `bh catch-up --all` | `cryo-box.timer` (§6.1) |
| каждые 6 ч | `watch` (свежесть; issue на red, TG только на первое открытие) | GitHub Actions |
| раз в неделю | `bh prune <project>` (dry-run; `--apply` после U4) | внешний таймер, не `bh run` |
| раз в месяц | `bh drill` | GitHub + локально |
| раз в квартал | deep-drill | вручную |

**Windows Task Scheduler:**

```
schtasks /Create /SC HOURLY /MO 6 /TN cryo-box-catchup /TR "wsl.exe -e bash -lc 'cd /path/to/cryo-box && bh catch-up --all'"
```

**systemd (если Linux):**

```ini
# ~/.config/systemd/user/cryo-box-catchup.timer
[Timer]
OnBootSec=10min
OnUnitActiveSec=6h
```

### 6.1 Реализовано на этой машине (2026-11-03)

User-таймер `cryo-box.timer` (раз в два дня ~00:26, `Persistent=true` догоняет
пропуск при следующем старте WSL) → `cryo-box.service` →
`scripts/run_all.sh registry.yaml`: `validate` → проверка env
(`check_env.py`) → `catch-up --all` (снимает все проекты реестра) →
`prune` dry-run по каждому проекту. Без env для `s3`/`mail` сервис падает, а не
показывает зелёный `SKIP`; явный disk-only режим — `CRYO_ALLOW_MISSING_ENV=1`.
Штатный guard-abort prune остаётся warning.

```bash
systemctl --user status cryo-box.service      # итог последнего прогона
journalctl --user -u cryo-box.service -n 20   # подробности/ошибки
systemctl --user list-timers                  # когда следующий запуск
systemctl --user disable --now cryo-box.timer # пауза автоматизации
```

Для гарантированного пробуждения даже при незапущенном WSL — опциональный
Windows-слой: `schtasks /Create /SC WEEKLY ... /TR "wsl.exe systemctl --user
start cryo-box.service"`.

### 6.2 Push при закрытии проекта (2026-11-09)

Закрытие не зависит от env сессии агента: helper запускает user-юнит, который
сам читает `secrets.env`.

```bash
scripts/install-systemd.sh --enable-timer  # один раз: push/status/timer
scripts/cloud_push.sh <project>     # push S3+Mail, exit 2 если не доставлено
scripts/cloud_push.sh --allow-dirty <project>  # чужие untracked-файлы
scripts/cloud_status.sh             # bh status --remote без env в сессии
```

- Юнит push: `deploy/systemd/cryo-box-push@.service` →
  `EnvironmentFile=%h/.config/cryo-box/secrets.env`,
  `ExecStart=backup_cloud.py --project %i --require-credentials`.
- `--allow-dirty` выбирает `cryo-box-push-dirty@.service` с тем же
  `EnvironmentFile` и `--allow-dirty`; нужен, когда в проекте лежат чужие
  untracked-файлы и коммитить их нельзя.
- Юнит status: `deploy/systemd/cryo-box-status.service` → `bh status --remote`.
- Расписание: `deploy/systemd/cryo-box.service` и `cryo-box.timer`;
  `install-systemd.sh` ставит их вместе с остальными юнитами, а
  `--enable-timer` включает таймер. Без флага таймер только установлен.
- `--require-credentials` важен: без него отсутствие env — тихий `SKIP` exit 0,
  и юнит был бы зелёным без публикации.
- Логи: `journalctl --user -u cryo-box-push@<project> -n 40`.
- В сессии, запущенной через `with-secrets.sh opencode`, допустим прямой
  `uv run python scripts/backup_cloud.py --project <project>`.
- Проверка доставки: `scripts/cloud_status.sh`; `ok` на `s3` и `mail`
  с тем же snapshot.

### 6.3 Перешифровка legacy bundle (T-BUNDLE-2)

Уже выложенные открытые `repo_<sha7>.bundle` перешифровываются в
`repo_<sha7>.bundle.7z` без потери истории: dry-run по умолчанию, проверка
round-trip и sidecar, обновление `INDEX.jsonl`/`LATEST.json`, затем plain-объект
и его sidecar переносятся в `_trash/<run_id>/` (purge — отдельно).

```bash
scripts/bundle_reencrypt.sh            # dry-run через systemd, без секретов в сессии
scripts/bundle_reencrypt.sh --apply    # только с владельцем; отчёт по каждому объекту
uv run bh reencrypt --config registry.yaml           # CLI, dry-run по умолчанию
uv run bh reencrypt --config registry.yaml --apply   # только с владельцем
```

- CLI `bh reencrypt` поддерживает `--project` (повторяемый), `--json`,
  `--dry-run/--apply`; пароль выбирается по `pass_v` снимка
  (`ARCHIVE_PASSPHRASE` / `ARCHIVE_PASSPHRASE_V<n>`).
- `reencrypt --apply` двигает plain в `_trash`, поэтому для S3 берёт `prune_key_env`
  (`S3_ADMIN`); dry-run читает ключом upload/read.
- Orphan-бандлы (`not referenced by live INDEX`) по умолчанию пропускаются;
  их перенос в `_trash` — только явный owner-гейт
  `--trash-orphans --apply --yes` (у скрипта `--trash-orphans --apply --yes`).
- Юниты: `deploy/systemd/cryo-box-reencrypt.service` (dry-run) и
  `cryo-box-reencrypt-apply.service` (apply), оба читают секреты через systemd.
- После прогона `scripts/bundle_inventory.sh` должен показать 0 открытых
  bundle; restore/drill затронутых снимков — green.
- Ошибка на объекте оставляет plain на месте; повторный прогон проверяет уже
  загруженный `.bundle.7z` и доводит метаданные и `_trash`.

---

## 7. Восстановление

```bash
bh restore example-app --dest /tmp/restore --check
# каталог restore — только ext4 (не 9p/drvfs): права, регистр, скорость
```

Внутри: `LATEST` → скачать объекты `files[]` (все слои и bundle) + sidecar
каждого `.7z` → `sha256sum -c` → безопасная проверка имён → `7z x -p` в `tree/`
→ для `repo_*.bundle.7z` распаковать, собрать цепочку инкрементов по
prerequisite-хэшам (base-бандлы с того же таргета, свой sidecar/пароль версии),
`git clone` полного + `git fetch`/`reset --hard FETCH_HEAD` каждого инкремента
(legacy plain bundle клонируется напрямую) → `check_cmd` в `tree/` (если `--check`
или `bh drill`).

Вручную, если CLI недоступен:

```bash
rclone copy mail:My-AI-Projects/example-app/LATEST.json /tmp/
rclone copy mail:My-AI-Projects/example-app/<snapshot>.7z /tmp/
sha256sum -c <snapshot>.7z.sha256
7z x <snapshot>.7z -o/tmp/restore/tree
7z x repo_<sha7>.bundle.7z -o/tmp/restore/bundle
# пароль ввести в prompt; не используйте -p<pwd> — он виден в ps
cd /tmp/restore && git clone bundle/repo_<sha7>.bundle repo
# legacy-снимок: git clone repo_<sha7>.bundle repo
```

Секреты проекта (`.env`, `.certs`) в архив не входят — вернуть из менеджера паролей.

**Один писатель на таргет.** `project_lock` локален для хоста и не защищает
общий bucket/WebDAV. Не запускайте два `bh run`/`bh prune` по одному проекту с
разных машин одновременно. Движок дополнительно перечитывает INDEX после записи
и не «омолаживает» LATEST при чужом snapshot; шардинг `index/<run_id>.jsonl`
отложен до появления второго писателя (D-036).

---

## 8. Drill

```bash
bh drill example-app                 # download + sha256 + распаковка + check_cmd
bh drill example-app --no-check      # без check_cmd
bh drill example-app --target s3 --json
scripts/drill.py --project example-app --light --all-targets --skip-local --json
```

| Тип | Частота | Что проверяет |
|---|---|---|
| light (`scripts/drill.py --light`) | еженедельно/ежемесячно, в CI | `LATEST` разобран и очищен, каждый архив скачан и сверен с sidecar, основной архив — с якорем `sha256` из `LATEST`, bundle найден (для git-проекта) и сверен с sidecar; зашифрованный bundle **не** расшифровывается |
| deep (`bh drill` / `drill.py --deep`) | ежемесячно/ежеквартально, локально | архив распаковывается, bundle расшифровывается и клонируется, `check_cmd` проходит |

Light-проверке **не нужен** `ARCHIVE_PASSPHRASE`: зашифрованный
`repo_<sha7>.bundle.7z` аутентифицируется sidecar, а его содержимое
проверяется только в deep-режиме. Light всё равно скачивает архивы целиком —
sha256 считается по байтам, «light» означает лишь отказ от расшифровки.

Для git-проекта (`include` содержит `.git`) отсутствие bundle в `LATEST` и на
таргете — red, а не пропуск: иначе удаление строки bundle из `LATEST` давало бы
ложный green. `--all-targets` проверяет все включённые таргеты, а не первый
успешный; CI использует `--all-targets --skip-local`, потому что диска
владельца на runner нет. `--light --check` отклоняется: `check_cmd`
выполняется только после deep-restore, поэтому `drill.py --deep` запускает его
только с явным `--check` (в `bh drill` проверка включена по умолчанию).

Полный путь upload → verify → prune → delete проверяет `scripts/canary.py` или
`scripts/lab-canary.sh`; в CI он не запускается — нужен delete-ключ и
passphrase (D-041).

Если включён слой C (corpus), deep-drill **сверяет пересборку со stored-C**: расхождение = деградация пайплайна, WARN.

Результат — в `lessons.md`/`review.md`: дата, RTO, что сломалось.

---

## 9. Траблшутинг

| Симптом | Причина | Что делать |
|---|---|---|
| `SKIP: нет секретов` | нет `secrets.env` | заполнить, `chmod 600` |
| `SKIP: нет 7z/rclone` | не установлены | §1.1 |
| Mail `403` | протух пароль приложения | перевыпустить, обновить env |
| S3 `SignatureDoesNotMatch` | ключ/endpoint/region | `bh doctor`, сверить панель |
| `ETag != MD5` | multipart (файл > cutoff) | проверить `--s3-upload-cutoff 5G` |
| Медленно (>10 мин) | канал/9p | `--bwlimit`, запуск нативно |
| `dead` в очереди | 3 неудачных попытки | `bh queue`, лог, повторить вручную |
| prune отказывает | guard (72 ч / <3) | это норма, смотреть `bh prune <project> --json` (по умолчанию dry-run) |
| `7z: Cannot open encrypted archive` | нет/неверный пароль | PM, проверить `ARCHIVE_PASSPHRASE` |
| TG молчит | бот не получил `/start` | написать боту `/start` |
| Квота S3 > 80 % | рост объёма | GC слоёв, поднять тариф |

Логи: `~/.cache/cryo-box/logs/<project>-YYYYMMDD.jsonl`, статус — `~/.cache/cryo-box/state/last_run.json`.

---

## 10. Обслуживание и ротация

| Периодичность | Действие |
|---|---|
| еженедельно | посмотреть дайджест, очередь, квоты |
| ежемесячно | `scripts/drill.py --light --skip-local` (CI), `bh prune` dry-run |
| ежеквартально | **живой вход в Mail** (борьба с неактивностью), `drill --deep`, ревизия ключей и коллабораторов |
| раз в 90 дней | ротация: S3-ключи, пароль приложения Mail, dispatch-токен |
| раз в год | passphrase (новые снимки — новый пароль; старые живут до истечения retention) |
| при инциденте | отозвать ключ, проверить логи, ротировать, записать урок |

**Трафик:** типично < 1–3 ГБ/мес (push + месячный read-back), закладка 10 ГБ; полный restore 15–25 ГБ — разово. На Beget/Reg трафик безлимитный.

---

## 11. Аварийные сценарии

| Сценарий | Действия |
|---|---|
| **Потерян passphrase** | облачные копии нечитаемы; проверить бумажную копию/PM; если нет — использовать unencrypted cold-копию на диске (если включена), иначе данные потеряны |
| **Скомпрометирован S3-ключ** | отозвать, выпустить новый, проверить логи, проверить `versioning` (объекты целы) |
| **Скомпрометирован GitHub** | отозвать dispatch/RO ключи, проверить workflows, включить 2FA заново |
| **Смерть ноутбука** | восстановить на новой машине: `bh restore` с Mail, секреты — из PM |
| **Mail заблокирован** | S3 остаётся; `watch` увидит протухание Mail; переключить primary на S3 |
| **S3 недоступен** | Mail остаётся; 🟡, досыл после восстановления |
| **Диск не подключён** | `skip`, не ошибка; облака работают |
| **GitHub недоступен** | копии идут, алерты из CLI работают; `watch` слепнет → раз в неделю `bh status` вручную |
| **Воркер умер** | lease 30 мин вернёт job в очередь; `bh queue` покажет `running` с просрочкой |

---

## 12. Внешняя копия

Важно различать два разных механизма:

- **disk-таргет реестра** (`targets: [..., disk]`) — быстрый локальный слепок
  в каталоге из `registry.yaml`; он может лежать на обычном (fixed) томе и
  **не является** внешней копией. `bh doctor` показывает его путь/тип тома и
  предупреждает, если это не съёмный диск.
- **внешняя копия D:** — отдельный ритуал закрытия задачи через
  `scripts/backup_disk.sh`; только он доказывает наличие копии вне машины.

Последний шаг закрытия задачи:

```bash
./scripts/backup_disk.sh
```

Скрипт работает только внутри `/mnt/d/My-AI-Projects`; другие каталоги `D:`
не читает и не перечисляет. Для другого проекта:

```bash
CRYO_BOX_PROJECT_NAME=example-app CRYO_BOX_SOURCE=/path/to/project \
  ./scripts/backup_disk.sh
```

Папку проекта скрипт создаёт внутри `My-AI-Projects`, а непустую чужую папку
не перезаписывает: копия должна содержать `pyproject.toml` или маркер
`.cryo-box-mirror`, который пишет сам скрипт. В продакшене `/mnt/d` обязан быть
настоящей точкой монтирования: каталог-заглушка на корневой ФС после
размонтирования выглядит как «диск» и даёт ложную внешнюю копию. Если точки
монтирования, диска или корня нет — `SKIP`, exit 0. Диск может быть отключён в любой момент: исчезновение диска —
тоже `SKIP`, а не ошибка; следующий запуск догонит копию. Копия инкрементальная,
проверяется dry-run без изменений.

---

## 13. Изменение документации и кода

- Документы — канон; код следует за ними.
- Изменение архитектуры — отдельный коммит в `docs/` + запись в `review.md` §5.
- Изменение схемы `registry.yaml` — с миграцией и обновлением `registry.example.yaml`.
- Перед релизом — прогон `bh doctor` + тесты T1–T22 + один restore.

---

## 14. Плановый рыночный ревью (`bh review`)

Read-only headless-прогон по расписанию: снимок цен → проверка экранов →
короткая рекомендация в Telegram. Заявки не выставляются, файлы проекта не
меняются. Ядро generic: имена проектов, тикеры и лимиты — только в конфиге
вне git.

### 14.1 Конфигурация

Пример без приватных имён — `deploy/reviews/review.example.yaml`. Реальный
конфиг — `~/.config/cryo-box/reviews/<job>.yaml` (`0600`, каталог `0700`);
это доверенный код (`context_command`, `agent.command`). Пути абсолютные.

```yaml
name: <job>
project_dir: /abs/project
prompt_file: /abs/prompt.md
context_command: python3 work/review_context.py   # read-only stdout
agent: {command: <agent>, model: <provider/model>, timeout_min: 20}
quotes:
  source_priority: [moex_iss]
  ticker_map: {<T>: {board: TQBR, secid: <SECID>}}
  max_age_min: 30
  ca_bundle: /abs/corp-root.pem   # CA при TLS-перехвате
delivery: {channel: telegram, title: <title>}
schedule:
  timezone: Europe/Moscow
  catchup_window_h: 24
  until: 2027-01-05
  slots:
    - {at: "2026-12-11 19:00", mode: full}
    - {at: "19:00", mode: silent}
state_dir: /abs/.local/state/cryo-box/reviews/<job>
```

`bh review <job> --check` валидирует абсолютные пути, дубли слотов, непустой
`agent.model`, наличие промпта, aware-TZ и `until`.

### 14.2 Цены и свежесть

Источник по умолчанию — MOEX ISS (stdlib, без токена). Actionable только если
`trade_date == today`, `age <= max_age_min`, `TRADINGSTATUS in {T, C}`; иначе
тикер `no_data` (`stale|holiday|closed`) и рекомендация по нему не выдаётся.
TLS за корпоративным прокси — `quotes.ca_bundle`; `allow_insecure` — только
временный fallback (риск MITM). Ручной снимок:

```bash
uv run python scripts/market_prices.py --config ~/.config/cryo-box/reviews/<job>.yaml
```

Слот 19:00 МСК: при `TRADINGSTATUS=closed` сдвинуть на 18:45/19:10.

### 14.3 Запуск и коды

```bash
bh review <job> --check
bh review <job> --dry-run --at <ISO>          # текст без отправки
bh review <job> --mode full|silent --force    # ручной прогон
bh review tick [--config DIR] [--dry-run]     # все due-слоты
```

`0` — успех/тишина; `2` — failure; `3` — конфиг; `4` — не доставлено.
`--force` игнорирует ledger; дедуп по `message_sha256` (10 мин) остаётся.

### 14.4 Доставка

Telegram (`TG_BOT_TOKEN`, `TG_CHAT_ID` из `secrets.env`; ребёнку не
передаются). `full` шлёт всегда (включая «действий нет» и failure), `silent` —
только при `ACTIONABLE: yes` или сбое. Sentinel-строки вырезаются. Пустой
канал на `full` — не доставлено (exit `4`).

### 14.5 Расписание (systemd)

`deploy/systemd/cryo-box-review.{service,timer}`: oneshot `bh review tick`
каждые 10 минут (`Persistent`), PATH с `%h/.opencode/bin`, HOME/XDG,
опциональный `secrets.env`.

```bash
scripts/install-systemd.sh --enable-review-timer   # только с владельцем
systemctl --user start cryo-box-review             # один тик
journalctl --user -u cryo-box-review -n 40
```

Без `--enable-review-timer` таймер не включается; без due-слота opencode не
запускается.

### 14.6 Ledger и диагностика

- Ledger `<state_dir>/<slot>.json` (`0600`): `slot`, `mode`, `source`,
  `freshness`, `actionable`, `data_status`, `cost_usd`, `delivered`,
  `message_sha256`, `error`; доставленный слот повторно не шлётся.
- Логи `logs_dir()/reviews/<job>/<slot>.log` (ext4, после `redact`).
- Пропуск догоняется в пределах `catchup_window_h` с пометкой о позднем
  запуске; `until` останавливает слоты.
- `exit 4` → проверить `TG_*`; `exit 3` → `--check`; TLS/403/timeout →
  `ca_bundle`; нет цены → `no_data`, цену не выдумывать.
