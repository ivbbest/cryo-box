# Лаборатория cryo-box

Только локальные тестовые креды, не реальные секреты.

## Docker

```bash
./scripts/lab-up.sh
./scripts/lab-canary.sh
./scripts/lab-down.sh
```

- MinIO: `http://127.0.0.1:19010`, console `:19011`, ключи `minioadmin/minioadmin`.
- WebDAV: `http://127.0.0.1:18090`, `lab/lab`.
- WebDAV-мок — контейнер `rclone/rclone`; данные в `lab/data/` (ignored).

Если Docker-образ недоступен (нет сети/registry), используйте fallback:

```bash
./scripts/lab-local.sh
./scripts/lab-canary.sh
./scripts/lab-demo.sh
./scripts/lab-down.sh
```

Fallback поднимает `rclone serve s3` и `rclone serve webdav` на тех же портах
без Docker. Это тот же S3/WebDAV API, канарейка проходит локально.

## Канарейка

`lab-canary.sh` запускает `scripts/canary.py` для `--target s3`:
upload → verify → prune dry-run → удаление только своих canary-объектов в
`_trash`. Реальные проекты и `prune --apply` не затрагиваются.

## Демо-проект

`lab/demo-project/` — небольшой проект «сделанный с ИИ-ассистентом»: короткий
бриф, `AGENTS.md` с рабочими правилами, один модуль и свой набор тестов.
`lab-demo.sh` проходит полный путь на этом проекте:

```bash
./scripts/lab-local.sh
./scripts/lab-demo.sh
./scripts/lab-down.sh
```

Что происходит: `bh run demo-app` собирает шифрованный снимок и загружает его в
локальный S3, `bh status --remote` читает `LATEST.json` с таргета, затем
`bh drill demo-app` скачивает снимок в карантин, сверяет `sha256`, распаковывает
и запускает `check_cmd` проекта — `python3 -m unittest discover -s tests -q` на
восстановленном дереве. Проект попадает в архив целиком, включая `tasks.txt`,
`src/` и `tests/`, так что drill проверяет именно восстановленную копию.

## Реестр

`lab/registry.lab.yaml` — тестовый реестр с тестовыми env-именами.
`lab/fixture/hello.txt` — синтетический проект для проверок.
`lab/demo-project/` — демо-проект для `bh run` и `bh drill`.
