# cryo-box

**Шифрованные проверяемые снимки для проектов, которые нельзя потерять.**

[![ci](https://github.com/ivbbest/cryo-box/actions/workflows/ci.yml/badge.svg)](https://github.com/ivbbest/cryo-box/actions/workflows/ci.yml)
[![license](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![python](https://img.shields.io/badge/python-3.12%2B-blue.svg)](pyproject.toml)

**Сайт:** https://ivbbest.github.io/cryo-box/ · **Документация:** [docs/overview.md](docs/overview.md) · **English:** [README.md](README.md)

`cryo-box` делает снимок проекта, шифрует его (7z AES-256, имена файлов тоже
скрыты), публикует в два независимых облака и, опционально, на внешний диск,
а потом доказывает, что снимок цел. *cryo* — замороженное состояние, *box* —
контейнер, в котором живут снимки.

Бэкап, из которого никогда не восстанавливались, — это надежда. Здесь каждый
снимок — проверяемый артефакт: хеш шифротекста, sidecar, якорь в манифесте,
зашифрованный git bundle и drill восстановления.

## Зачем

- **Бэкапы ломаются тихо.** Опасен не красный лог, а зелёный — при том, что
  три недели ничего не загружалось.
- **Размер файла — не доказательство.** Бит-рот, обрезанная загрузка и
  подменённый объект выглядят нормально до первой попытки восстановления.
- **Удаление опаснее загрузки.** Одно неверное удаление в бакете может унести
  единственную хорошую копию.

`cryo-box` построен вокруг этих трёх предложений.

## Что умеет

- **Сканирует** проект по include/exclude и пре-проверке секретов: `.env`,
  ключи и сертификаты останавливают снимок.
- **Шифрует** в один самодостаточный `.7z` (AES-256, `-mhe=on` — скрыты даже
  имена файлов) и сверяет количество файлов после упаковки.
- **Публикует** в WebDAV (ёмкость и история) и S3-совместимый бакет (строгая
  проверка через ETag), плюс опциональный локальный disk-таргет.
- **Проверяет** каждый объект по `sha256` из sidecar и по якорю `LATEST.json`;
  для больших объектов — побайтовая проверка загрузки.
- **Хранит историю** по GFS (день/неделя/месяц) с `keep_min`, guard свежести,
  `_trash` и dry-run по умолчанию.
- **Восстанавливает** в карантин, проверяет имена и хеши, затем запускает ваш
  `check_cmd` на распакованном дереве.
- **Держит очередь** проектов в SQLite, разгружает несколькими `bh worker`,
  повторяет временные сбои и пишет heartbeat.

## Демо за 60 секунд

Без облачного аккаунта и без Docker: лаборатория поднимает локальные S3 и
WebDAV через `rclone serve`.

```bash
git clone https://github.com/ivbbest/cryo-box.git
cd cryo-box
uv sync --locked --all-groups

export CRYO_BOX_CACHE=/tmp/cryo-box-demo   # демо не трогает ваше реальное состояние
./scripts/lab-local.sh
./scripts/lab-canary.sh
./scripts/lab-demo.sh
./scripts/lab-down.sh
```

`lab-canary.sh` проходит полный путь и печатает одну строку:

```json
{"status": "green", "target": "s3", "snapshot": "canary_20261116T114703Z_g0000000",
 "prune": "dry-run", "deleted": true, "cleanup_errors": []}
```

Это загрузка → сверка `sha256` → проверка якоря → dry-run prune → удаление
своего же canary-объекта. Реальные проекты не затрагиваются.

`lab-demo.sh` повторяет путь на читаемом объекте: `lab/demo-project/` — маленький
репозиторий, собранный с ИИ-ассистентом (бриф, `AGENTS.md`, один модуль, свои
тесты). Скрипт делает снимок, читает `LATEST.json` с таргета, затем прогоняет
drill: восстановление в карантин и `check_cmd` проекта — его unit-тесты — уже на
восстановленном дереве.

Требования: Linux или WSL2, Python 3.12+, `uv`, `7z`, `rclone`, `git`.

## Подключить свой проект

```bash
cp registry.example.yaml registry.yaml
# заполнить: путь проекта, include/exclude, таргеты
uv run bh doctor  --config registry.yaml
uv run bh scan    my-app --config registry.yaml --explain
uv run bh run     my-app --config registry.yaml
uv run bh status  --config registry.yaml
```

Секреты лежат в env-файле `0600` вне репозитория (`~/.config/cryo-box/`);
движок проверяет их наличие и никогда не печатает значения. Имена переменных
и полный runbook — в [docs/operations.md](docs/operations.md).

## Как это устроено

```mermaid
flowchart LR
    CLI["bh CLI"] --> Core["ядро cryo_box"]
    Core --> Registry[("реестр<br/>вне git")]
    Core --> State[("SQLite state")]
    Core --> Staging["ext4 staging / outbox"]
    Core --> Archive["7z AES-256<br/>+ скрытые имена"]
    Core --> Bundle["шифрованный git bundle"]
    Archive --> Transport["rclone"]
    Bundle --> Transport
    Transport --> Mail[("WebDAV")]
    Transport --> S3[("S3 bucket")]
    Transport --> Disk[("внешний диск")]
    Core --> Logs["JSON-логи"]
```

Каждый снимок даёт архив, sidecar, запись в манифесте и (для git-проектов)
шифрованный `repo_<sha7>.bundle.7z`. `LATEST.json` указывает на последний
проверенный снимок, `INDEX.jsonl` хранит полный список.

## Гарантии и чем они проверяются

| Гарантия | Механизм |
|---|---|
| Содержимое зашифровано | 7z AES-256 + `-mhe=on`; пароль передаётся только через stdin |
| Объект цел | `sha256` из sidecar при загрузке; якорь `LATEST` при каждом status/drill |
| Ничего не подменено | список таргета сверяется с `INDEX` (divergence) |
| Удаление не уходит вразнос | план GFS, `keep_min`, guard свежести, `_trash`, `--apply` с подтверждением |
| Восстановление работает | карантин на ext4 + ваш `check_cmd`; light drill в CI, deep drill локально |
| Нет ключей — нет порчи | сбой таргета деградирует прогон: `skip`/`retry`, досыл из outbox |

## CLI

| Команда | Назначение |
|---|---|
| `bh doctor` | окружение, инструменты, наличие секретов, типы таргетов |
| `bh validate` | схема реестра и проверки таргетов |
| `bh scan` | что попадёт в архив и почему; пре-проверка секретов |
| `bh run` | снимок одного проекта и публикация в его таргеты |
| `bh status` | последние прогоны и очередь (`--remote` читает таргеты) |
| `bh restore` | скачать, проверить и распаковать в карантин |
| `bh drill` | перепроверка снимков (`--deep` — полное восстановление) |
| `bh prune` | план GFS; dry-run, пока нет `--apply --yes` |
| `bh catch-up` | поставить в очередь все изменившиеся проекты |
| `bh queue` / `bh worker` | посмотреть и разобрать очередь SQLite |

## Чем это не является

- **Не синхронизация.** Это снимки на момент времени, а не зеркало правок.
- **Не дедупликация.** Никаких чанков в стиле restic: снимок — самодостаточный
  архив. Компромисс сознательный для проектов до сотен МБ.
- **Не Windows-нативно.** Нужны `fcntl`, ext4-staging и bash-хелперы: WSL2 или
  Linux.
- **Не кластер.** Один писатель на таргет; шардинг и распределённые локи вне
  рамок.
- **Без авто-починки агентом.** Сбой таргета репортится и повторяется, история
  никогда не «чинится» удалением.

## Статус

v0.2.0, рано, но пригодно: ядро, транспорт, retention, restore, очередь и
workflows покрыты 344 тестами, включая сквозные прогоны против локальной
S3/WebDAV-лаборатории. Интерфейсы могут меняться до v1.0. Заметки о релизах (EN):
[docs/releases.md](docs/releases.md).

## Документация

Ключевые документы есть по-английски: [docs/en/overview.md](docs/en/overview.md),
[docs/en/security.md](docs/en/security.md), [docs/en/operations.md](docs/en/operations.md)
и [docs/en/owner-guide.md](docs/en/owner-guide.md) — настройка с нуля.

- [docs/overview.md](docs/overview.md) — архитектура, компоненты, дорожная карта
- [docs/architecture.md](docs/architecture.md) — принципы и решения
- [docs/spec.md](docs/spec.md) — реестр, пайплайн, retention, restore
- [docs/operations.md](docs/operations.md) — установка, команды, drill, траблшутинг
- [docs/security.md](docs/security.md) — модель угроз и жёсткие правила
- [docs/options.md](docs/options.md) — альтернативы и цены

## Участие, безопасность, лицензия

См. [CONTRIBUTING.md](CONTRIBUTING.md) и [SECURITY.md](SECURITY.md).
MIT — [LICENSE](LICENSE).
