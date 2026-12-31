"""Offline end-to-end tests for the pipeline runner."""

import asyncio
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from gspread.utils import ValueInputOption
from sqlalchemy.orm import Session, sessionmaker

from app.collectors.base import CollectedSignal
from app.db.models import Base, Company
from app.db.repositories import (
    ActiveRunExistsError,
    create_run,
    get_latest_verdict,
    list_companies,
    list_unsynced_verdicts,
)
from app.db.session import build_engine, build_session_factory, session_scope
from app.llm.base import LLMRateLimitError, LLMResponse
from app.llm.judge import load_fit_config
from app.pipeline.runner import PipelineConfig, run_pipeline
from app.sheets.client import OUTPUT_COLUMNS, SheetClient

_CELL_REF_RE = re.compile(r"^([A-Z]+)(\d+)$")


def _col_letters_to_index(letters: str) -> int:
    result = 0
    for ch in letters:
        result = result * 26 + (ord(ch) - ord("A") + 1)
    return result - 1


class FakeWorksheet:
    """In-memory worksheet supporting optional simulated write failures."""

    def __init__(self, rows: list[list[str]], *, fail_writes: bool = False) -> None:
        self.rows = [list(r) for r in rows]
        self.fail_writes = fail_writes

    def get_all_values(self) -> list[list[str]]:
        return [list(r) for r in self.rows]

    def batch_update(
        self,
        data: list[dict[str, Any]],
        *,
        value_input_option: ValueInputOption | None = None,
    ) -> dict[str, Any]:
        if self.fail_writes:
            raise RuntimeError("Simulated Sheets API 429")
        assert value_input_option == ValueInputOption.raw
        for item in data:
            match = _CELL_REF_RE.match(item["range"])
            assert match is not None
            col_idx = _col_letters_to_index(match.group(1))
            row_idx = int(match.group(2)) - 1
            while len(self.rows) <= row_idx:
                self.rows.append([])
            while len(self.rows[row_idx]) <= col_idx:
                self.rows[row_idx].append("")
            self.rows[row_idx][col_idx] = item["values"][0][0]
        return {"totalUpdatedCells": len(data)}


class CountingFakeLLM:
    """Fake LLM tracking call count and returning scripted JSON or errors."""

    def __init__(self, outcomes: list[str | Exception]) -> None:
        self._outcomes = list(outcomes)
        self.calls = 0

    @property
    def name(self) -> str:
        return "fake"

    @property
    def model(self) -> str:
        return "fake-model"

    async def complete_json(self, *, system_prompt: str, user_prompt: str) -> LLMResponse:
        assert system_prompt and user_prompt
        self.calls += 1
        outcome = self._outcomes.pop(0) if self._outcomes else self._default_json()
        if isinstance(outcome, Exception):
            raise outcome
        return LLMResponse(text=outcome, model="fake-model", provider="fake")

    @staticmethod
    def _default_json() -> str:
        return json.dumps(
            {
                "fit": "fit",
                "score": 70,
                "confidence": 0.8,
                "criteria": [
                    {"name": "repeatable manual work visible", "points": 30, "reason": "manual"}
                ],
                "evidence": [
                    {
                        "claim": "Manual invoice work",
                        "signal_id": 1,
                        "quote": "manual invoice entry",
                        "polarity": "positive",
                        "supports_criteria": ["repeatable manual work visible"],
                    }
                ],
                "reasoning": "Good fit for automation.",
                "follow_up_question": "How many invoices weekly?",
            }
        )


def _valid_llm_json(signal_id: int) -> str:
    return json.dumps(
        {
            "fit": "fit",
            "score": 75,
            "confidence": 0.85,
            "criteria": [
                {"name": "repeatable manual work visible", "points": 30, "reason": "clear ops"}
            ],
            "evidence": [
                {
                    "claim": "Manual invoice work",
                    "signal_id": signal_id,
                    "quote": "manual invoice entry",
                    "polarity": "positive",
                    "supports_criteria": ["repeatable manual work visible"],
                }
            ],
            "reasoning": "Clear manual workflow.",
            "follow_up_question": "Weekly invoice count?",
        }
    )


@pytest.fixture()
def session_factory() -> sessionmaker[Session]:
    engine = build_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return build_session_factory(engine)


def test_pipeline_end_to_end_and_idempotent_rerun(
    session_factory: sessionmaker[Session],
) -> None:
    ws = FakeWorksheet(
        [
            ["company_name", "website", *OUTPUT_COLUMNS],
            ["Acme Freight", "https://acme.example"],
            ["Mystery Co", ""],
        ]
    )
    sheet_client = SheetClient(ws)
    fit_cfg = load_fit_config(Path(__file__).resolve().parent.parent / "config" / "fit.yaml")
    llm = CountingFakeLLM([_valid_llm_json(1)])

    async def fake_collect(
        _name: str,
        _site: str | None,
        _http: httpx.AsyncClient,
        _browser: Any,
    ) -> list[CollectedSignal]:
        return [
            CollectedSignal(
                source="website",
                url="https://acme.example",
                content="We do manual invoice entry every day.",
                ok=True,
            ),
            CollectedSignal(
                source="careers",
                url="https://acme.example/careers",
                content="",
                ok=False,
                error="blocked: http_403",
            ),
        ]

    async def fake_resolve(_http: httpx.AsyncClient, _name: str) -> str | None:
        return None

    async def _run() -> None:
        async with httpx.AsyncClient() as http:
            r1 = await run_pipeline(
                trigger="api",
                session_factory=session_factory,
                sheet_client=sheet_client,
                fit_config=fit_cfg,
                primary_llm=llm,
                http_client=http,
                collect_signals_fn=fake_collect,
                resolve_website_fn=fake_resolve,
                use_playwright=False,
            )
            assert r1.status == "completed"
            assert r1.counts["done"] == 1
            assert r1.counts["needs_website"] == 1
            assert r1.counts["verdicts_synced"] == 1
            assert llm.calls == 1

            # Running a second time with unchanged rows must skip both and call LLM 0 times.
            r2 = await run_pipeline(
                trigger="poll",
                session_factory=session_factory,
                sheet_client=sheet_client,
                fit_config=fit_cfg,
                primary_llm=llm,
                http_client=http,
                collect_signals_fn=fake_collect,
                resolve_website_fn=fake_resolve,
                use_playwright=False,
            )
            assert r2.status == "completed"
            assert r2.counts["unchanged"] == 2
            assert r2.counts["claimed"] == 0
            assert llm.calls == 1

    asyncio.run(_run())

    headers = ws.rows[0]
    assert ws.rows[1][headers.index("status")] == "done"
    assert ws.rows[1][headers.index("fit")] == "fit"
    assert ws.rows[2][headers.index("status")] == "NEEDS_WEBSITE"
    with session_scope(session_factory) as session:
        assert len(list_companies(session)) == 2


def test_pipeline_retries_sheet_sync_without_recalling_llm(
    session_factory: sessionmaker[Session],
) -> None:
    ws = FakeWorksheet(
        [
            ["company_name", "website", *OUTPUT_COLUMNS],
            ["Acme Freight", "https://acme.example"],
        ],
        fail_writes=True,
    )
    sheet_client = SheetClient(ws)
    fit_cfg = load_fit_config(Path(__file__).resolve().parent.parent / "config" / "fit.yaml")
    llm = CountingFakeLLM([_valid_llm_json(1)])

    async def fake_collect(
        _name: str, _site: str | None, _http: httpx.AsyncClient, _browser: Any
    ) -> list[CollectedSignal]:
        return [
            CollectedSignal(
                source="website",
                url="https://acme.example",
                content="We handle manual invoice entry for brokers.",
                ok=True,
            )
        ]

    async def _run() -> None:
        async with httpx.AsyncClient() as http:
            r1 = await run_pipeline(
                trigger="api",
                session_factory=session_factory,
                sheet_client=sheet_client,
                fit_config=fit_cfg,
                primary_llm=llm,
                http_client=http,
                collect_signals_fn=fake_collect,
                use_playwright=False,
            )
            assert r1.status == "completed"
            assert r1.counts["done"] == 1
            assert r1.counts["verdicts_synced"] == 0
            assert "sheet_write_error" in r1.counts
            assert llm.calls == 1

            with session_scope(session_factory) as session:
                assert len(list_unsynced_verdicts(session)) == 1

            # Sheet recovers on next run -> verdict syncs WITHOUT calling the LLM again!
            ws.fail_writes = False
            r2 = await run_pipeline(
                trigger="poll",
                session_factory=session_factory,
                sheet_client=sheet_client,
                fit_config=fit_cfg,
                primary_llm=llm,
                http_client=http,
                collect_signals_fn=fake_collect,
                use_playwright=False,
            )
            assert r2.counts["verdicts_synced"] == 1
            assert llm.calls == 1

    asyncio.run(_run())
    with session_scope(session_factory) as session:
        assert list_unsynced_verdicts(session) == []


def test_pipeline_honors_429_delay_and_marks_failed_after_max_attempts(
    session_factory: sessionmaker[Session],
) -> None:
    ws = FakeWorksheet(
        [
            ["company_name", "website", *OUTPUT_COLUMNS],
            ["RateLimitedCo", "https://rl.example"],
        ]
    )
    sheet_client = SheetClient(ws)
    fit_cfg = load_fit_config(Path(__file__).resolve().parent.parent / "config" / "fit.yaml")
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    async def fake_collect(
        _name: str, _site: str | None, _http: httpx.AsyncClient, _browser: Any
    ) -> list[CollectedSignal]:
        return [
            CollectedSignal(
                source="website",
                url="https://rl.example",
                content="Manual invoice entry.",
                ok=True,
            )
        ]

    llm = CountingFakeLLM(
        [
            LLMRateLimitError("429", retry_after_seconds=6.0),
            LLMRateLimitError("429", retry_after_seconds=8.0),
            LLMRateLimitError("429", retry_after_seconds=10.0),
        ]
    )
    cfg = PipelineConfig(max_attempts=3, max_retry_wait_seconds=30.0)

    async def _run() -> None:
        async with httpx.AsyncClient() as http:
            r1 = await run_pipeline(
                trigger="api",
                session_factory=session_factory,
                sheet_client=sheet_client,
                fit_config=fit_cfg,
                primary_llm=llm,
                http_client=http,
                config=cfg,
                collect_signals_fn=fake_collect,
                sleep_fn=fake_sleep,
                use_playwright=False,
            )
            assert r1.counts["requeued"] == 1
            r2 = await run_pipeline(
                trigger="api",
                session_factory=session_factory,
                sheet_client=sheet_client,
                fit_config=fit_cfg,
                primary_llm=llm,
                http_client=http,
                config=cfg,
                collect_signals_fn=fake_collect,
                sleep_fn=fake_sleep,
                use_playwright=False,
            )
            assert r2.counts["requeued"] == 1
            r3 = await run_pipeline(
                trigger="api",
                session_factory=session_factory,
                sheet_client=sheet_client,
                fit_config=fit_cfg,
                primary_llm=llm,
                http_client=http,
                config=cfg,
                collect_signals_fn=fake_collect,
                sleep_fn=fake_sleep,
                use_playwright=False,
            )
            assert r3.counts["failed"] == 1

    asyncio.run(_run())
    assert sleeps == [6.0, 8.0, 10.0]
    headers = ws.rows[0]
    assert ws.rows[1][headers.index("status")] == "failed"


def test_pipeline_enforces_daily_llm_cap_without_penalizing_attempts(
    session_factory: sessionmaker[Session],
) -> None:
    ws = FakeWorksheet(
        [
            ["company_name", "website", *OUTPUT_COLUMNS],
            ["FirstCo", "https://first.example"],
            ["SecondCo", "https://second.example"],
        ]
    )
    sheet_client = SheetClient(ws)
    fit_cfg = load_fit_config(Path(__file__).resolve().parent.parent / "config" / "fit.yaml")
    llm = CountingFakeLLM([_valid_llm_json(1)])
    fixed_now = datetime.now(UTC)

    async def fake_collect(
        _name: str, _site: str | None, _http: httpx.AsyncClient, _browser: Any
    ) -> list[CollectedSignal]:
        return [
            CollectedSignal(
                source="website",
                url="https://first.example",
                content="Manual invoice entry.",
                ok=True,
            )
        ]

    async def _run() -> None:
        async with httpx.AsyncClient() as http:
            result = await run_pipeline(
                trigger="api",
                session_factory=session_factory,
                sheet_client=sheet_client,
                fit_config=fit_cfg,
                primary_llm=llm,
                http_client=http,
                config=PipelineConfig(max_llm_calls_per_day=1),
                collect_signals_fn=fake_collect,
                use_playwright=False,
                now_fn=lambda: fixed_now,
            )
            assert result.counts["done"] == 1
            assert result.counts["llm_skipped_daily_cap"] == 1
            assert llm.calls == 1

    asyncio.run(_run())

    with session_scope(session_factory) as session:
        second = session.query(Company).filter_by(company_key="second.example").one()
        assert second.status == "pending"
        assert second.attempts == 0
        first = session.query(Company).filter_by(company_key="first.example").one()
        assert get_latest_verdict(session, first.id) is not None


def test_pipeline_blocks_concurrent_run_via_db_lock(
    session_factory: sessionmaker[Session],
) -> None:
    with session_scope(session_factory) as session:
        create_run(session, trigger="schedule")

    ws = FakeWorksheet([["company_name", "website", *OUTPUT_COLUMNS]])
    fit_cfg = load_fit_config(Path(__file__).resolve().parent.parent / "config" / "fit.yaml")

    async def _run() -> None:
        async with httpx.AsyncClient() as http:
            with pytest.raises(ActiveRunExistsError):
                await run_pipeline(
                    trigger="api",
                    session_factory=session_factory,
                    sheet_client=SheetClient(ws),
                    fit_config=fit_cfg,
                    primary_llm=CountingFakeLLM([]),
                    http_client=http,
                    use_playwright=False,
                )

    asyncio.run(_run())


def test_pipeline_duplicate_key_rows_with_different_names_do_not_rerun_llm(
    session_factory: sessionmaker[Session],
) -> None:
    ws = FakeWorksheet(
        [
            ["company_name", "website", *OUTPUT_COLUMNS],
            ["Acme Corp", "https://acme.example"],
            ["Acme Inc", "https://www.acme.example/about"],
        ]
    )
    sheet_client = SheetClient(ws)
    fit_cfg = load_fit_config(Path(__file__).resolve().parent.parent / "config" / "fit.yaml")
    llm = CountingFakeLLM([_valid_llm_json(1)])

    async def fake_collect(
        _name: str, _site: str | None, _http: httpx.AsyncClient, _browser: Any
    ) -> list[CollectedSignal]:
        return [
            CollectedSignal(
                source="website",
                url="https://acme.example",
                content="We handle manual invoice entry for brokers.",
                ok=True,
            )
        ]

    async def _run() -> None:
        async with httpx.AsyncClient() as http:
            r1 = await run_pipeline(
                trigger="poll",
                session_factory=session_factory,
                sheet_client=sheet_client,
                fit_config=fit_cfg,
                primary_llm=llm,
                http_client=http,
                collect_signals_fn=fake_collect,
                use_playwright=False,
            )
            assert r1.counts["done"] == 1
            assert r1.counts["duplicate_sheet_rows"] == 1
            assert llm.calls == 1

            # Second poll must NOT reset the row or call the LLM again.
            r2 = await run_pipeline(
                trigger="poll",
                session_factory=session_factory,
                sheet_client=sheet_client,
                fit_config=fit_cfg,
                primary_llm=llm,
                http_client=http,
                collect_signals_fn=fake_collect,
                use_playwright=False,
            )
            assert r2.counts["unchanged"] == 1
            assert r2.counts["duplicate_sheet_rows"] == 1
            assert r2.counts["claimed"] == 0
            assert llm.calls == 1

    asyncio.run(_run())
