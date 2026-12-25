# cryo-box: обзор архитектуры и дорожная карта

> Публичный обзор. Здесь нет имён проектов, путей владельца, значений
> реестра, токенов, паролей и других секретов. Документ описывает **как
> устроен cryo-box**, какие задачи он решает и куда развивается.

## 1. Что такое cryo-box

`cryo-box` — автономный сервис резервного копирования для нескольких
проектов. Он делает проверяемые шифрованные снимки, публикует их в два
независимых облачных таргета и, опционально, на локальный диск, ведёт
историю с безопасной ротацией и умеет восстанавливать снимок в карантин.

Название: *cryo* — замороженное состояние, *box* — контейнер снимков.

Ключевая идея: **снимок — это не просто архив, а проверяемый артефакт**.
У каждого объекта есть хеш и sidecar, у снимка — манифест, у истории —
зашифрованный git bundle. Восстановление и drill проверяют цепочку целиком.

## 2. Система целиком

```mermaid
flowchart LR
    Owner["Владелец / CI"] --> CLI["bh CLI"]
    CLI --> Core["Ядро cryo_box"]
    Core --> Registry[("Реестр проектов<br/>вне git")]
    Core --> State[("SQLite state")]
    Core --> Staging["ext4 staging / outbox"]
    Core --> Archive["7z AES-256 архив"]
    Core --> Bundle["Зашифрованный git bundle"]
    Archive --> Transport["rclone"]
    Bundle --> Transport
    Transport --> Mail[("WebDAV / Mail")]
    Transport --> S3[("S3-совместимый bucket")]
    Transport --> Disk[("Локальный disk-таргет")]
    Core --> Logs["JSON-логи"]
```

Что важно в схеме:

- **реестр** — единственный источник путей и таргетов; он не коммитится;
- **staging/outbox** — только ext4: временные архивы и очередь на досыл;
- **два облака** — независимые копии у разных провайдеров;
- **disk-таргет** — быстрый локальный слепок, а не замена внешней копии;
- **state** — SQLite: очередь, lease, история запусков;
- **логи** — JSON с ротацией, без секретов.

## 3. Компоненты

```mermaid
flowchart TB
    subgraph CLI["CLI (Typer)"]
        bh["bh: validate, doctor, scan, run, status,<br/>restore, drill, prune, queue, worker"]
    end
    subgraph Core["Ядро (Python 3.12)"]
        scan["scan: include/exclude,<br/>secret precheck, tree hash"]
        archive["archive: 7z AES-256,<br/>count-check, safe names"]
        gitsnap["gitsnapshot: bundle create/verify"]
        manifest["manifest: sha256/md5,<br/>sidecar, manifest"]
        transport["transport: rclone,<br/>INDEX/LATEST, verify"]
        retention["retention: GFS, guard, _trash"]
        restore["restore: quarantine,<br/>verify, check_cmd"]
        queue["queue/worker: SQLite,<br/>lease, retry"]
        state["state/logs: SQLite, JSON logs"]
    end
    bh --> scan --> archive --> gitsnap --> manifest
    manifest --> transport
    bh --> queue --> transport
    bh --> restore
    bh --> retention
    transport --> state
    restore --> state
    retention --> state
```

| Компонент | Ответственность | Что не делает |
|---|---|---|
| `scan` | отбирает файлы, проверяет секреты, считает `tree_hash` | не читает содержимое архивов |
| `archive` | создаёт 7z AES-256 + `-mhe`, count-check | не решает, куда публиковать |
| `gitsnapshot` | создаёт и проверяет git bundle | не хранит passphrase |
| `manifest` | sha256/md5, sidecar, манифест | не пушит в облака |
| `transport` | rclone, INDEX/LATEST, verify, outbox | не знает имён проектов |
| `retention` | GFS, guard, `_trash`, dry-run | не удаляет без `--apply` |
| `restore` | карантин, проверка цепочки, `check_cmd` | не пишет поверх рабочего дерева |
| `queue/worker` | очередь, lease, retry, backpressure | не запускает два job одного проекта |
| `state/logs` | SQLite, JSON-логи, ротация | не хранит секреты |

## 4. Жизненный цикл снимка

```mermaid
sequenceDiagram
    participant O as Владелец
    participant C as bh run
    participant S as scan
    participant A as archive
    participant G as git bundle
    participant M as manifest
    participant T as transport
    participant R as Таргет

    O->>C: снимок проекта
    C->>S: пути + secret precheck
    S-->>C: список файлов + tree_hash
    C->>A: 7z AES-256, count-check
    A-->>C: архив + sidecar
    C->>G: создать и зашифровать bundle
    G-->>C: repo_&lt;sha7&gt;.bundle.7z
    C->>M: sha256/md5 + manifest
    C->>T: положить в outbox
    T->>R: архив, sidecar, bundle, INDEX, LATEST
    R-->>T: размер и хеши совпали
    T-->>C: статус по таргетам
    C-->>O: green / yellow / red
```

Пояснения:

- **`tree_hash`** защищает от изменений между scan и archive: если дерево
  изменилось, публикации нет;
- **count-check** сравнивает число файлов в архиве с pre-scan;
- **sidecar** — хеш объекта; **LATEST** — якорь снимка; **INDEX** — история;
- **outbox** хранит недопубликованное и досылает при следующем запуске;
- **один писатель на таргет** — требование, а не пожелание: INDEX
  перечитывается после записи, чужой snapshot не перетирается.

## 5. Восстановление и drill

```mermaid
sequenceDiagram
    participant O as Владелец
    participant D as restore / drill
    participant R as Таргет
    participant Q as Карантин

    O->>D: restore или drill
    D->>R: LATEST.json
    D->>R: архив + sidecar
    D->>Q: sha256 verify
    alt light drill
        D->>Q: проверить метаданные и sidecar
    else deep restore
        D->>Q: 7z test/extract (AES-256)
        D->>R: bundle + sidecar
        D->>Q: расшифровать bundle
        D->>Q: git bundle verify
        D->>Q: check_cmd в очищенном env
    end
    D-->>O: green + snapshot id
```

Правила:

- restore — **только в пустой карантин**, не поверх рабочего дерева;
- принимаются только полностью зашифрованные 7z (`7zAES` + `Encrypted=+`);
- каждый объект сверяется по sidecar, основной архив — ещё и по `sha256`
  из `LATEST`;
- `check_cmd` получает очищенное окружение без облачных ключей, passphrase
  и токенов;
- deep restore/drill с passphrase выполняется локально; в CI — light drill.

## 6. Retention и prune

```mermaid
flowchart TD
    P["prune запрошен"] --> D{"dry_run_until?"}
    D -->|да| PLAN["показать план, ничего не удалять"]
    D -->|нет| V["прочитать INDEX, LATEST, sidecar"]
    V --> G{"guard: keep_min,<br/>max_age, verified?"}
    G -->|нет| ABORT["abort: удаление запрещено"]
    G -->|да| TRASH["перенести старые объекты в _trash/run_id"]
    TRASH --> W{"прошло 7 дней?"}
    W -->|нет| KEEP["оставить в _trash"]
    W -->|да| DEL["удалить"]
    PLAN --> END["отчёт"]
    ABORT --> END
    KEEP --> END
    DEL --> END
```

- по умолчанию prune — **dry-run**;
- `--apply` — только с владельцем и после drill с каждого таргета;
- guard: `keep_min`, максимальный возраст, проверенный INDEX;
- удаление обратимо через `_trash`, purge — не раньше 7 дней.

## 7. Очередь и конкурентность

```mermaid
stateDiagram-v2
    [*] --> queued
    queued --> running: worker claim, lease 30 мин
    running --> ok: все таргеты ok
    running --> red: ошибка или частичная доставка
    red --> queued: retry < 3
    red --> dead: retry >= 3
    running --> queued: lease истёк
    ok --> [*]
    dead --> [*]
```

- SQLite WAL + `BEGIN IMMEDIATE`;
- один `running` на проект;
- приоритеты: закрытие выше регулярного снимка;
- backpressure и `dead` не теряют задачу молча;
- без worker есть inline fallback.

## 8. Границы безопасности

```mermaid
flowchart LR
    subgraph Public["Публичный репозиторий"]
        Code["код, тесты, docs"]
        Clean["без секретов, реестра,<br/>путей владельца и приватных имён"]
    end
    subgraph Private["Приватная среда"]
        Env["приватное окружение 0600 /<br/>systemd EnvironmentFile"]
        Reg[("реестр проектов<br/>вне git")]
        State[("state / logs / outbox")]
    end
    subgraph Targets["Таргеты"]
        Mail[("WebDAV / Mail")]
        S3[("S3")]
        Disk[("внешний диск")]
    end
    Code --> CLI["bh"]
    Env --> CLI
    Reg --> CLI
    CLI --> State
    CLI -->|"AES-256 + sidecar"| Targets
```

Барьеры:

| Барьер | Правило |
|---|---|
| Секреты | не читать, не логировать, не коммитить; только env/PM |
| Реестр | вне git, в снимок не попадает |
| Архив | только AES-256 + `-mhe`; plain-архивы не принимаются |
| Passphrase | только stdin-prompt, не в argv и не в логах |
| Restore | только карантин, только проверенная цепочка |
| `check_cmd` | очищенный env без облачных ключей и токенов |
| Публикация | один писатель на таргет, INDEX read-back |
| Retention | dry-run по умолчанию, guard, `_trash` |
| Публичный экспорт | whitelist + guard: без приватных имён и секретов |

## 9. Технологии

| Слой | Технология | Почему |
|---|---|---|
| Язык | Python 3.12 | stdlib-first, читаемость, тесты |
| Пакеты | `uv`, `pyproject.toml`, `uv.lock` | воспроизводимая среда |
| CLI | Typer | простые команды и help |
| Модели | Pydantic v2 | валидация реестра и конфигов |
| Конфиг | PyYAML | один реестр проектов |
| Архив | 7z (`7zz`) | AES-256, `-mhe`, стабильный формат |
| История | `git bundle` | самодостаточная история без рабочего дерева |
| Транспорт | `rclone` | S3/WebDAV без SDK и лишних зависимостей |
| Состояние | SQLite | очередь, lease, история запусков |
| Тесты | pytest, coverage | локальный и CI-гейт |
| Линт/типы | ruff, mypy | единый стиль и проверка типов |
| CI | GitHub Actions | проверки, watch, drill, отчёты |
| Планировщик | systemd user units | регулярные снимки и закрытие задач |

Runtime-зависимости — ровно три: `typer`, `pydantic`, `pyyaml`. Всё
остальное — стандартная библиотека и внешние CLI (`7z`, `rclone`, `git`).

## 10. Что уже сделано

- Этапы 0–6: фундамент, ядро снимка, транспорт, очередь и retention,
  workflows, документация, локальная лаборатория.
- Git-история шифруется в `repo_<sha7>.bundle.7z`: первый снимок полный,
  следующие — инкремент от head прошлого доставленного снимка; restore
  собирает цепочку, prune держит base-бандлы. Новые снимки больше не
  выкладывают открытый bundle. Для уже выложенных legacy-bundle реализована
  перешифровка: dry-run по умолчанию, проверка round-trip и sidecar, затем
  plain-объект уносится в обратимое `_trash`; применение — с владельцем
  (T-BUNDLE-2).
- Версии passphrase: номер версии (`pass_v`) пишется в манифест и
  `LATEST.json`; restore/drill выбирают старый пароль по версии снимка.
- Проверяемая доставка: sidecar, `sha256`, INDEX read-back, ETag/размер.
- Безопасный restore/drill в карантине, `check_cmd` в очищенном env.
- Retention с guard и `_trash`; prune по умолчанию dry-run.
- Локальная лаборатория: S3-совместимый сервер + WebDAV-мок.

## 11. Текущие задачи и планы

| Направление | Что делаем | Статус |
|---|---|---|
| GitHub hardening | защита веток, Dependabot, secret scanning, шаблоны | готово |
| Public export | публичный репозиторий собирается по тегам из private | готово |
| Release automation | Conventional Commits → release PR → тег → экспорт | готово |
| Free-plan | без environments на private; light drill; watch 6 ч | готово |
| Legacy bundles | перешифровка 120 открытых bundle (dry-run, verify/sidecar, `_trash`) | инструмент готов, прогон — с владельцем |
| Passphrase | версии `pass_v`, выбор старого ключа в restore/drill | готово |
| External disk | копия на `D:` (robocopy без mountpoint) | ждёт подключения диска |
| Prune | первый `--apply` после drill с каждого таргета | ждёт владельца |
| Alerting | уведомления о падении плановых прогонов | готово |
| Supply chain | CodeQL, dependency review, аудит зависимостей | готово |

## 12. Дорожная карта

```mermaid
flowchart LR
    Done["Сделано:<br/>ядро, транспорт,<br/>retention, workflows, lab,<br/>public export, CodeQL,<br/>passphrase, incremental bundle"] --> Now["Сейчас:<br/>release v0.2.0,<br/>T-BUNDLE-2 на таргетах,<br/>внешний диск"]
    Now --> Next["Дальше:<br/>prune --apply после drill,<br/>мониторинг и ротация ключей"]
    Next --> Later["Позже:<br/>index sharding,<br/>container packaging"]
```

## 13. Как изучать код

1. `docs/spec.md` — контракт: конфиг, пайплайн, prune, restore.
2. `docs/architecture.md` — принципы и решения.
3. `docs/diagram.md` — полные схемы процессов.
4. `src/cryo_box/` — модули в порядке пайплайна:
   `scan → archive → gitsnapshot → manifest → transport → retention → restore`.
5. `tests/` — приёмочные сценарии и фикстуры.
6. `docs/operations.md` — команды, drill, ротация, траблшутинг.

## 14. Что сознательно не входит

- VDS, Kafka, Redis, Postgres, Kubernetes, Vault — не на этом масштабе.
- Дедупликация уровня restic — не окупается на текущих объёмах.
- Автоматическая «починка» данных агентом — у агента нет прав на запись.
- Холодные классы S3 — штрафы за короткое хранение.
- Windows-нативный запуск — v1 работает через WSL2/Linux.

---

Если ты читаешь это впервые: начни с §2 и §4, затем §5–§8. Этого достаточно,
чтобы понять, как снимок создаётся, проверяется, восстанавливается и
удаляется.
