# Полная схема работы: от изменения до восстановления

**as_of:** 2026-11-01. Один сквозной маршрут + очередь, сбои, восстановление, календарь.
Mermaid-блоки рендерятся на GitHub; ASCII — для терминала.

---

## 1. Компоненты

| Компонент | Роль | Где живёт |
|---|---|---|
| **Проект** | репозиторий/папка с данными | машина |
| **Хук** | команда в конце задачи | в проекте |
| **Планировщик** | catch-up: логин + каждые 6 ч | ОС |
| **`bh` CLI** | точка входа | `cryo-box` |
| **Очередь** | SQLite `jobs`/`targets` | машина |
| **`bh worker`** | несколько процессов, claim → run → update | машина |
| **Engine** | scan → archive → verify → publish; prune/restore — отдельные команды | `cryo-box` |
| **7z** | архив, AES-256, `-mhe` | машина |
| **rclone** | S3 / WebDAV | машина |
| **Mail** | история, 1 ТБ | облако |
| **S3** | вторая копия + ETag | Reg.ru |
| **Диск** | опциональная копия 7z | локально |
| **GitHub** | CI, наблюдатель, статус | облако |
| **Telegram** | уведомления | облако |

---

## 2. Полная схема (одна картинка)

```
┌────────────────────────────── МАШИНА (любая ОС) ───────────────────────────────┐
│                                                                                │
│  [0] ИЗМЕНЕНИЕ                                                                 │
│   project-a    project-b    project-c   …                                      │
│       │            │            │                                              │
│       └────────────┴─────┬──────┘   закрытие задачи / логин+6ч / вручную       │
│                          ▼                                                     │
│  [1] ВХОД                                                                      │
│                ┌────────────────────┐                                          │
│                │ bh run <project>   │  единственная точка входа                │
│                └─────────┬──────────┘                                          │
│                          │ INSERT job (priority 10/8/5/3)                     │
│                          ▼                                                     │
│                ┌────────────────────┐        ┌───────────────────────────┐     │
│                │ SQLite: jobs       │◄──────►│ bh worker ×N              │     │
│                │ jobs / targets     │        │ claim → run → update      │     │
│                └────────────────────┘        └─────────────┬─────────────┘     │
│                                                            │                   │
│  [2] PIPELINE (внутри job)                                 ▼                   │
│   lock → registry → scan → secret-precheck → git bundle → 7z AES              │
│        → sha256+md5 → 7z t                                                     │
│                          │                                                     │
│                          ▼                                                     │
│  [3] STAGING      ┌─────────────────────┐   max 1 на проект, удаляется         │
│                   │ outbox/<project>/   │   только после PASS всех таргетов    │
│                   └──────────┬──────────┘                                      │
│                              │                                                 │
│  [4] ТАРГЕТЫ (параллельно)   │                                                 │
│          ┌───────────────────┼────────────────────┐                            │
│          ▼                   ▼                    ▼                            │
│   ┌─────────────┐     ┌─────────────┐      ┌─────────────┐                    │
│   │   MAIL      │     │  S3 REG.RU  │      │  ДИСК       │  enabled: auto     │
│   │   1 ТБ      │     │   50 ГБ     │      │  7z         │  нет диска = skip  │
│   │  PUT        │     │  PUT        │      │  copy       │                    │
│   └──────┬──────┘     └──────┬──────┘      └──────┬──────┘                    │
│          │ size+sha256       │ ETag=MD5           │ sha256                     │
│          └───────────┬───────┴────────────────────┘                            │
│                      ▼                                                         │
│  [5] ИНДЕКС    INDEX.jsonl / LATEST.json  (на каждом таргете)                  │
│                      │                                                         │
│          ┌───────────┴────────────┐                                            │
│          ▼                        ▼                                            │
│  [6] PRUNE (weekly)        [7] NOTIFY                                          │
│   guard 72ч + ≥3 +         TG 🟢/🟡/🔴                                         │
│   verified-INDEX +         + GitHub dispatch (только метаданные)               │
│   dry-run 2 недели              │                                              │
│          │                      │                                              │
│          ▼                      │                                              │
│   _trash → purge 7д             │                                              │
│                                 │                                              │
│  [8] CLEANUP outbox ◄───────────┘   только если все включённые таргеты PASS    │
└─────────────────────────────────┼──────────────────────────────────────────────┘
                                  │
                                  ▼
┌─────────────────────────── GITHUB (0 ₽) ────────────────────────────┐
│  status (issue)   watch (hourly)   drill (monthly)   ci (tests)     │
│       │                │                 │                │         │
│       ▼                ▼                 ▼                ▼         │
│  «Backup status»   Telegram 72/96ч   sha256+size    pytest+MinIO    │
└─────────────────────────────────────────────────────────────────────┘

                        ┌──────────────────────────┐
                        │  ВОССТАНОВЛЕНИЕ (вручную) │
                        │  restore → LATEST →      │
                        │  download → sha256 →     │
                        │  7z x → git bundle →     │
                        │  check_cmd → ✅           │
                        └──────────────────────────┘
```

---

## 3. Очередь и воркеры (как живём с 5 проектами)

```
  5 хуков в 10:15
        │
        ▼
  ┌─────────────── SQLite ───────────────┐
  │ queued: A(10) B(10) C(10) D(10) E(10)│
  └───────┬──────────────────────────────┘
          │ claim (BEGIN IMMEDIATE)
          ▼
   worker-1 ──▶ job A            worker-2 ──▶ job B
   compress → upload ∥ upload    compress → upload ∥ upload
          │                             │
          ▼                             ▼
     A done → берёт C              B done → берёт D
          │                             │
          └──────────► E ◄──────────────┘

  приоритет: closing 10 > manual 8 > catch-up 5 > drill 3
  один job на проект (unique index)
  backpressure: очередь > 50 → отказ фоновым
  retry: 3 попытки (30с/2м/10м) → dead + 🔴
  без воркера: bh run работает inline с flock + слотами
```

**Узкое место — канал, а не число задач.** 5 × 150 МБ × 2 = 1,5 ГБ:
~2–3 мин при 100 Мбит/с, ~10 мин при 20 Мбит/с. Воркеров 2, не 20.

---

## 4. Последовательность успешного прогона

```mermaid
sequenceDiagram
    autonumber
    participant P as Проект
    participant H as Хук/Планировщик
    participant Q as Очередь
    participant W as Worker
    participant X as 7z/rclone
    participant M as Mail
    participant S as S3
    participant D as Диск
    participant G as GitHub
    participant T as Telegram

    P->>H: задача закрыта
    H->>Q: bh run project-a
    Q->>W: claim job
    W->>W: lock + registry + scan + precheck
    alt найден секрет
        W-->>T: 🔴 ABORT
    else чисто
        W->>X: git bundle + 7z AES
        X-->>W: archive + sha256
        W->>X: 7z t
        W->>D: копия 7z (если подключён)
        par параллельно
            W->>M: PUT archive + sidecar
            M-->>W: size ok
        and
            W->>S: PUT archive
            S-->>W: ETag == MD5
        end
        W->>M: INDEX + LATEST
        W->>S: INDEX + LATEST
        W->>W: publish INDEX/LATEST
        W->>G: dispatch (метаданные)
        W->>T: 🟢 project-a · 81 МБ · mail ✓ s3 ✓
    end
```

---

## 5. Состояния job'а

```mermaid
stateDiagram-v2
    [*] --> Queued
    Queued --> Running: claim
    Running --> Skip: нет секретов/инструментов
    Running --> Aborted: секрет в include
    Running --> Unchanged: хеш не изменился
    Running --> LocalFail: 7z t упал
    Running --> Uploading: локальный тест ok
    Uploading --> Green: Mail ok + S3 ok
    Uploading --> Partial: один ok
    Uploading --> Failed: оба fail
    Partial --> Queued: catch-up (priority 5)
    Failed --> Queued: retry 1..3
    Failed --> Dead: попытки исчерпаны
    Green --> Pruned: weekly prune
    Pruned --> [*]
    Unchanged --> [*]
    Skip --> [*]
    Aborted --> [*]
    LocalFail --> [*]
    Dead --> [*]
```

---

## 6. Ветки сбоев

```mermaid
flowchart TD
    A[Job] --> B{Mail ok?}
    B -- да --> C{S3 ok?}
    B -- нет --> D{S3 ok?}
    C -- да --> E[🟢 Green<br/>outbox очищен<br/>prune разрешён]
    C -- нет --> F[🟡 Partial<br/>outbox жив<br/>prune S3 запрещён]
    D -- да --> F2[🟡 Partial<br/>outbox жив<br/>prune Mail запрещён]
    D -- нет --> G[🔴 Failed<br/>outbox жив<br/>prune везде запрещён]
    F --> H[catch-up 6 ч]
    F2 --> H
    G --> H
    H --> A
```

**Правило:** закрытие задачи не падает ни при каком статусе; 🔴 пишется в state и отчёт.

---

## 7. Восстановление

```mermaid
sequenceDiagram
    autonumber
    participant U as Пользователь
    participant C as bh CLI
    participant M as Mail
    participant S as S3
    participant T as /tmp/restore
    participant P as Проект

    U->>C: bh restore project-a --dest /tmp/restore
    C->>M: GET LATEST.json
    alt Mail недоступен
        C->>S: GET LATEST.json
    end
    C->>M: GET archive + .sha256
    C->>C: sha256sum -c
    alt хеш не совпал
        C->>S: fallback GET archive
    end
    C->>T: 7z x -p (пароль локально)
    C->>T: 7z x repo_<sha>.bundle.7z -> git clone
    C->>P: check_cmd (pytest / npm test / …)
    P-->>U: ✅ проект работает
```

---

## 8. Календарь

| Когда | Что | Кто |
|---|---|---|
| закрытие задачи | `bh run <project>` | хук проекта |
| логин + каждые 6 ч | `bh catch-up --all` (ставить в очередь + дренировать) | планировщик ОС |
| каждые 6 ч | `watch`: свежесть, heartbeat, TG/issue | GitHub Actions |
| раз в неделю | prune по GFS + guard | `bh prune` (отдельный таймер) |
| раз в месяц | `drill`: скачать, sha256, отчёт | GitHub + локально |
| раз в квартал | deep-drill: restore + `check_cmd` | вручную |
| раз в 90 дней | ротация ключей | вручную |

---

## 9. Что где лежит

| Данные | Локально | Mail | S3 | Диск | GitHub |
|---|---|---|---|---|---|
| Архив | outbox (до PASS) | 7z | 7z | 7z | — |
| `INDEX`/`LATEST` | state/ | да | да (min) | да | — |
| `RESTORE.md` | репо | да | — | да | docs |
| Код движка | репо | — | — | — | да |
| Метаданные | state/ | — | — | — | issue |
| Секреты | `~/.config` | **нет** | **нет** | **нет** | Actions secrets |

---

## 10. Сквозной пример (10:15–10:18)

| Время | Событие | Результат |
|---|---|---|
| 10:15:00 | 5 проектов закрыты | 5 job'ов в очереди |
| 10:15:01 | worker ×2 | A и B в работе |
| 10:15:02 | scan + precheck | 1 234 файла, 412 МБ, чисто |
| 10:15:04 | `git bundle` | 1,5 МБ |
| 10:15:20 | `7z` AES | 81,2 МБ |
| 10:15:22 | `7z t` | ok |
| 10:15:24 | диск (7z) | 84 МБ |
| 10:15:25 | Mail PUT | 41 с |
| 10:15:25 | S3 PUT | 22 с, ETag=MD5 |
| 10:16:27 | INDEX/LATEST | оба таргета |
| 10:16:28 | prune | не неделя → пропуск |
| 10:16:29 | dispatch | issue обновлён |
| 10:16:30 | TG | 🟢 project-a |
| 10:16:31 | outbox | очищен |
| 10:17:30 | A готов → worker берёт C | конвейер |

---

## 11. Инварианты

1. Ничего не удаляется до подтверждения копии на всех включённых таржетах.
2. GitHub не участвует в передаче данных — только метаданные.
3. Пароль не покидает машину (в CI его нет).
4. Prune невозможен без verified-записи и свежей копии ≤72 ч.
5. Ядро работает без GitHub и без воркера (inline + flock).
6. Один упавший таргет — 🟡, не 🔴; он чинится сам или шумит.
