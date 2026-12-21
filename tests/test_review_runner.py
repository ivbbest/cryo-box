"""Tests for the read-only review runner (F3)."""

# ruff: noqa: RUF001

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from cryo_box.delivery import deliver_review
from cryo_box.quotes import QuotesSourceError
from cryo_box.review import (
    AgentOutput,
    ReviewJob,
    clean_review_text,
    cross_check_prices,
    parse_agent_output,
    render_prompt,
    run_due_jobs,
    run_job,
    scrub_env,
    validate_review,
)

NOW = datetime(2026, 12, 4, 16, 0, tzinfo=UTC)  # 19:00 Europe/Moscow

VALID_TEXT = """Экраны
Действий нет.

Итог
Покупок сегодня нет.

Ближайшие отсечки
Нет.

Не делать
Ничего не делать.
ACTIONABLE: no
DATA_STATUS: ok
"""


def _job(
    tmp_path: Path,
    *,
    slots: list[dict[str, Any]] | None = None,
    max_cost_usd: float | None = None,
    tickers: list[str] | None = None,
) -> ReviewJob:
    project = tmp_path / "project"
    project.mkdir(exist_ok=True)
    (project / "state.json").write_text('{"as_of": "2026-12-04"}\n', encoding="utf-8")
    (project / "portfolio_snapshot.md").write_text("snapshot\n", encoding="utf-8")
    (project / "grill-1.md").write_text("grill\n", encoding="utf-8")
    prompt = tmp_path / "prompt.md"
    prompt.write_text(
        "Дата: {{DATE_MSK}}\nTRADE_DATE={{TRADE_DATE}}\n"
        "SOURCE={{QUOTES_SOURCE}} FRESH={{QUOTES_FRESHNESS}}\n"
        "CASH={{CASH_REGULAR_RUB}} NOTE={{CASH_ESTIMATE_NOTE}} AS_OF={{CAPITAL_AS_OF}}\n"
        "{{CONTEXT}}\n{{QUOTES_JSON}}\n",
        encoding="utf-8",
    )
    agent: dict[str, Any] = {
        "command": "market-reviewer",
        "model": "provider/model-name",
        "timeout_min": 1,
        "opencode_bin": str(tmp_path / "opencode"),
    }
    if max_cost_usd is not None:
        agent["max_cost_usd"] = max_cost_usd
    return ReviewJob.model_validate(
        {
            "name": "example-project",
            "project_dir": str(project),
            "prompt_file": str(prompt),
            "context_command": "true",
            "agent": agent,
            "quotes": {
                "source_priority": ["moex_iss"] if tickers else ["none"],
                "ticker_map": {
                    ticker: {"board": "TQBR", "secid": ticker} for ticker in tickers or []
                },
                "timeout_sec": 5,
                "max_age_min": 30,
            },
            "delivery": {"channel": "telegram", "title": "Example review"},
            "schedule": {
                "timezone": "Europe/Moscow",
                "catchup_window_h": 24,
                "slots": slots or [{"at": "19:00", "mode": "full"}],
            },
            "state_dir": str(tmp_path / "state"),
        }
    )


def _events(*texts: tuple[str, str], cost: float = 0.01) -> str:
    events: list[dict[str, Any]] = []
    for message_id, text in texts:
        events.append(
            {
                "type": "text",
                "messageID": message_id,
                "part": {"type": "text", "role": "assistant", "text": text},
            }
        )
    events.append(
        {
            "type": "step_finish",
            "messageID": texts[-1][0] if texts else "m",
            "part": {"reason": "stop", "cost": cost},
        }
    )
    return "\n".join(json.dumps(event, ensure_ascii=False) for event in events)


def _script(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "opencode"
    path.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return path


def _emit(tmp_path: Path, stdout: str, *, extra: str = "", sleep: float = 0.0) -> Path:
    capture = tmp_path / "capture.json"
    return _script(
        tmp_path,
        f"""import json, os, sys, time
from pathlib import Path
Path({str(capture)!r}).write_text(
    json.dumps({{"argv": sys.argv[1:], "env": dict(os.environ)}}),
    encoding="utf-8",
)
{extra}
time.sleep({sleep})
sys.stdout.write({stdout!r})
sys.stdout.flush()
""",
    )


def _agent_runner(responses: list[AgentOutput]) -> Any:
    calls: list[str] = []

    def run(
        job: ReviewJob,
        prompt: str,
        env: dict[str, str],
        title: str,
        timeout_sec: int,
    ) -> AgentOutput:
        calls.append(prompt)
        return responses[min(len(calls) - 1, len(responses) - 1)]

    return run, calls


def test_parse_agent_output_takes_last_assistant_message() -> None:
    stdout = "\n".join(
        [
            json.dumps({"type": "step_start", "messageID": "m1"}),
            json.dumps(
                {
                    "type": "text",
                    "messageID": "m1",
                    "part": {"role": "assistant", "text": "промежуточный"},
                }
            ),
            json.dumps(
                {
                    "type": "text",
                    "messageID": "m2",
                    "part": {"role": "tool", "text": "tool output"},
                }
            ),
            json.dumps(
                {
                    "type": "text",
                    "messageID": "m3",
                    "part": {"role": "assistant", "text": "Финал"},
                }
            ),
            json.dumps({"type": "step_finish", "part": {"reason": "stop", "cost": 0.02}}),
        ]
    )

    output = parse_agent_output(stdout)

    assert output.text == "Финал"
    assert output.cost_usd == 0.02


def test_render_prompt_reads_review_context_json() -> None:
    class Snapshot:
        source = "moex_iss"
        freshness = "ok"
        trade_date = "2026-12-04"

        def to_dict(self) -> dict[str, object]:
            return {"source": self.source}

    context = json.dumps(
        {
            "context": "CTX",
            "cash_regular_rub": 12920,
            "cash_estimate_note": "estimate",
            "capital_as_of": "2026-12-04",
        }
    )
    template = (
        "cash={{CASH_REGULAR_RUB}} note={{CASH_ESTIMATE_NOTE}} "
        "as_of={{CAPITAL_AS_OF}} ctx={{CONTEXT}} src={{QUOTES_SOURCE}} "
        "fr={{QUOTES_FRESHNESS}} date={{DATE_MSK}}"
    )

    rendered = render_prompt(
        template,
        now=NOW,
        snapshot=Snapshot(),
        context_stdout=context,
    )

    assert "cash=12920" in rendered
    assert "note=estimate" in rendered
    assert "as_of=2026-12-04" in rendered
    assert "ctx=CTX" in rendered
    assert "src=moex_iss" in rendered
    assert "fr=ok" in rendered
    assert "{{" not in rendered


def test_validate_review_reports_problems() -> None:
    review = validate_review("слишком коротко")

    assert review.body == "слишком коротко"
    assert review.actionable is None
    assert "missing section: Экраны" in review.problems
    assert "missing ACTIONABLE sentinel" in review.problems


def test_validate_review_accepts_valid_text() -> None:
    review = validate_review(VALID_TEXT)

    assert review.problems == ()
    assert review.actionable is False
    assert review.data_status == "ok"
    assert "ACTIONABLE" not in review.body
    assert "DATA_STATUS" not in review.body


def test_scrub_env_removes_runner_secrets(tmp_path: Path) -> None:
    home = str(tmp_path)
    clean = scrub_env(
        {
            "PATH": "/bin",
            "HOME": home,
            "OPENCODE_API_KEY": "llm-key",
            "TG_BOT_TOKEN": "telegram",
            "TINVEST_TOKEN": "tinvest",
            "S3_RW_KEY": "s3",
            "MAIL_APP_PASSWORD": "mail",
            "UNRELATED": "drop",
        }
    )

    assert clean == {
        "PATH": "/bin",
        "HOME": home,
        "OPENCODE_API_KEY": "llm-key",
    }


def test_clean_review_text_keeps_prices_and_masks_accounts() -> None:
    cleaned = clean_review_text("token=secret\nSBER 283.37\naccount " + "1" * 20)

    assert "secret" not in cleaned
    assert "283.37" in cleaned
    assert "1" * 20 not in cleaned


def test_cross_check_flags_price_for_no_data_ticker() -> None:
    class Quote:
        status = "no_data"

    problems = cross_check_prices("SBER 283.37", {"SBER": Quote()})

    assert problems == ["price for no_data ticker: SBER"]


def test_runner_success_captures_environment_and_ledger(tmp_path: Path) -> None:
    job = _job(tmp_path)
    _emit(tmp_path, _events(("m1", "промежуточный"), ("m2", VALID_TEXT)))
    delivered: list[str] = []

    result = run_job(
        job,
        now=NOW,
        environ={
            "PATH": "/usr/bin:/bin",
            "HOME": str(tmp_path),
            "OPENCODE_API_KEY": "llm-key",
            "TG_BOT_TOKEN": "telegram",
        },
        context_runner=lambda job, env, timeout: "контекст",
        deliver=lambda text: delivered.append(text) or True,
    )

    assert result.exit_code == 0
    assert result.status == "ok"
    assert result.message is not None
    assert "ACTIONABLE" not in result.message
    assert delivered == [result.message]
    capture = json.loads((tmp_path / "capture.json").read_text(encoding="utf-8"))
    assert capture["env"]["OPENCODE_API_KEY"] == "llm-key"
    assert "TG_BOT_TOKEN" not in capture["env"]
    ledger = json.loads((tmp_path / "state" / "20261204T1900.json").read_text(encoding="utf-8"))
    assert ledger["delivered"] is True
    assert ledger["retakes"] == 0
    assert ledger["source"] == "none"
    assert ledger["message_sha256"]


def test_runner_does_not_use_intermediate_text(tmp_path: Path) -> None:
    job = _job(tmp_path)
    _emit(
        tmp_path,
        _events(("m1", "НЕФИНАЛЬНЫЙ ТЕКСТ"), ("m2", VALID_TEXT)),
    )
    delivered: list[str] = []

    run_job(
        job,
        now=NOW,
        context_runner=lambda job, env, timeout: "context",
        deliver=lambda text: delivered.append(text) or True,
    )

    assert "НЕФИНАЛЬНЫЙ" not in delivered[0]


def test_project_change_fails_and_alerts(tmp_path: Path) -> None:
    job = _job(tmp_path)
    _emit(
        tmp_path,
        _events(("m1", VALID_TEXT)),
        extra=(
            f"Path({str(tmp_path / 'project' / 'state.json')!r}).write_text("
            '\'{"changed": true}\', encoding="utf-8")'
        ),
    )
    delivered: list[str] = []

    result = run_job(
        job,
        now=NOW,
        context_runner=lambda job, env, timeout: "context",
        deliver=lambda text: delivered.append(text) or True,
    )

    assert result.exit_code == 2
    assert result.status == "failed"
    assert "project files changed" in (result.error or "")
    assert len(delivered) == 1
    assert "ревью не выполнено" in delivered[0]
    assert "Действий" not in delivered[0]


def test_timeout_kills_agent(tmp_path: Path) -> None:
    job = _job(tmp_path)
    _emit(tmp_path, _events(("m1", VALID_TEXT)), sleep=10)

    result = run_job(
        job,
        now=NOW,
        context_runner=lambda job, env, timeout: "context",
        deliver=lambda text: True,
        timeout_sec=1,
    )

    assert result.exit_code == 2
    assert "timed out" in (result.error or "")


def test_retry_once_on_invalid_text(tmp_path: Path) -> None:
    job = _job(tmp_path)
    runner, calls = _agent_runner(
        [AgentOutput(text="bad", cost_usd=0.01), AgentOutput(text=VALID_TEXT, cost_usd=0.01)]
    )
    delivered: list[str] = []

    result = run_job(
        job,
        now=NOW,
        context_runner=lambda job, env, timeout: "context",
        agent_runner=runner,
        deliver=lambda text: delivered.append(text) or True,
    )

    assert result.exit_code == 0
    assert len(calls) == 2
    assert result.ledger is not None
    assert result.ledger["retakes"] == 1
    assert result.ledger["cost_usd"] == pytest.approx(0.02)


def test_invalid_after_retry_fails(tmp_path: Path) -> None:
    job = _job(tmp_path)
    runner, calls = _agent_runner([AgentOutput(text="bad"), AgentOutput(text="still bad")])

    result = run_job(
        job,
        now=NOW,
        context_runner=lambda job, env, timeout: "context",
        agent_runner=runner,
        deliver=lambda text: True,
    )

    assert result.exit_code == 2
    assert len(calls) == 2
    assert "invalid review text" in (result.error or "")


def test_ledger_prevents_duplicate_and_force_overrides(tmp_path: Path) -> None:
    job = _job(tmp_path)
    runner, calls = _agent_runner([AgentOutput(text=VALID_TEXT)])

    first = run_job(
        job,
        now=NOW,
        context_runner=lambda job, env, timeout: "context",
        agent_runner=runner,
        deliver=lambda text: True,
    )
    second = run_job(
        job,
        now=NOW,
        context_runner=lambda job, env, timeout: "context",
        agent_runner=runner,
        deliver=lambda text: True,
    )
    forced = run_job(
        job,
        now=NOW,
        context_runner=lambda job, env, timeout: "context",
        agent_runner=runner,
        deliver=lambda text: True,
        force=True,
    )

    assert first.exit_code == 0
    assert second.status == "already_delivered"
    assert forced.exit_code == 0
    assert len(calls) == 2


def test_full_without_delivery_exits_four(tmp_path: Path) -> None:
    job = _job(tmp_path)
    runner, _ = _agent_runner([AgentOutput(text=VALID_TEXT)])

    result = run_job(
        job,
        now=NOW,
        context_runner=lambda job, env, timeout: "context",
        agent_runner=runner,
        deliver=None,
    )

    assert result.exit_code == 4
    assert result.status == "not_delivered"


def test_full_without_channel_env_exits_four(tmp_path: Path) -> None:
    job = _job(tmp_path)
    runner, _ = _agent_runner([AgentOutput(text=VALID_TEXT)])

    result = run_job(
        job,
        now=NOW,
        context_runner=lambda job, env, timeout: "context",
        agent_runner=runner,
        deliver=lambda text: (
            deliver_review("telegram", job.delivery.title, text, environ={}).delivered
        ),
    )

    assert result.exit_code == 4
    assert result.status == "not_delivered"


def test_dry_run_returns_text_without_delivery(tmp_path: Path) -> None:
    job = _job(tmp_path)
    runner, _ = _agent_runner([AgentOutput(text=VALID_TEXT)])
    delivered: list[str] = []

    result = run_job(
        job,
        now=NOW,
        context_runner=lambda job, env, timeout: "context",
        agent_runner=runner,
        deliver=lambda text: delivered.append(text) or True,
        dry_run=True,
    )

    assert result.exit_code == 0
    assert result.status == "dry_run"
    assert result.message is not None
    assert delivered == []
    assert result.ledger is not None
    assert result.ledger["dry_run"] is True


def test_failure_alert_not_delivered_exits_four(tmp_path: Path) -> None:
    job = _job(tmp_path)
    runner, _ = _agent_runner([AgentOutput(text="bad"), AgentOutput(text="still bad")])

    result = run_job(
        job,
        now=NOW,
        context_runner=lambda job, env, timeout: "context",
        agent_runner=runner,
        deliver=lambda text: False,
    )

    assert result.exit_code == 4
    assert result.status == "not_delivered"
    assert result.ledger is not None
    assert result.ledger["failure_delivered"] is False


def test_duplicate_message_is_not_sent_twice(tmp_path: Path) -> None:
    job = _job(
        tmp_path,
        slots=[
            {"at": "19:00", "mode": "full"},
            {"at": "19:30", "mode": "full"},
        ],
    )
    runner, _ = _agent_runner([AgentOutput(text=VALID_TEXT)])
    delivered: list[str] = []

    results = run_due_jobs(
        job,
        NOW.replace(hour=16, minute=30),
        context_runner=lambda job, env, timeout: "context",
        agent_runner=runner,
        deliver=lambda text: delivered.append(text) or True,
    )

    assert [result.status for result in results] == ["ok", "duplicate"]
    assert len(delivered) == 1


def test_silent_no_action_needs_no_delivery(tmp_path: Path) -> None:
    job = _job(tmp_path, slots=[{"at": "19:00", "mode": "silent"}])
    runner, _ = _agent_runner([AgentOutput(text=VALID_TEXT)])

    result = run_job(
        job,
        now=NOW,
        context_runner=lambda job, env, timeout: "context",
        agent_runner=runner,
        deliver=None,
    )

    assert result.exit_code == 0
    assert result.status == "silent_skip"
    assert result.ledger is not None
    assert result.ledger["delivered"] is True


def test_cost_limit_fails(tmp_path: Path) -> None:
    job = _job(tmp_path, max_cost_usd=0.1)
    runner, _ = _agent_runner([AgentOutput(text=VALID_TEXT, cost_usd=0.5)])

    result = run_job(
        job,
        now=NOW,
        context_runner=lambda job, env, timeout: "context",
        agent_runner=runner,
        deliver=lambda text: True,
    )

    assert result.exit_code == 2
    assert "cost limit exceeded" in (result.error or "")


class _FailingFetcher:
    def get(self, url: str) -> Any:
        raise QuotesSourceError("tls fail")


def test_cross_check_fails_when_model_invents_price(tmp_path: Path) -> None:
    job = _job(tmp_path, tickers=["SBER"])
    runner, _ = _agent_runner([AgentOutput(text="Экраны\nSBER 283.37\n" + VALID_TEXT)])

    result = run_job(
        job,
        now=NOW,
        context_runner=lambda job, env, timeout: "context",
        agent_runner=runner,
        fetcher=_FailingFetcher(),
        deliver=lambda text: True,
    )

    assert result.exit_code == 2
    assert "cross-check failed" in (result.error or "")
