"""Gerenciamento de estado e idempotência via SQLite (state.db)."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Optional

from src.models import ExamItem, ExamStatus

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS exams (
    exam_id TEXT PRIMARY KEY,
    titulo_cargo TEXT NOT NULL,
    ano INTEGER NOT NULL,
    orgao TEXT NOT NULL,
    organizadora TEXT NOT NULL,
    source_url TEXT NOT NULL,
    prova_pdf_url TEXT,
    gabarito_pdf_url TEXT,
    status TEXT NOT NULL,
    error_message TEXT,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
"""


class StateDatabase:
    """Camada de persistência SQLite para controle de downloads."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._conn:
            self._conn.executescript(SCHEMA_SQL)

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "StateDatabase":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    @staticmethod
    def _row_to_exam(row: sqlite3.Row) -> ExamItem:
        return ExamItem(
            exam_id=row["exam_id"],
            titulo_cargo=row["titulo_cargo"],
            ano=row["ano"],
            orgao=row["orgao"],
            organizadora=row["organizadora"],
            source_url=row["source_url"],
            prova_pdf_url=row["prova_pdf_url"],
            gabarito_pdf_url=row["gabarito_pdf_url"],
            status=ExamStatus(row["status"]),
            error_message=row["error_message"],
        )

    def register_discovered(self, exam: ExamItem) -> None:
        """Insere um exame recém-descoberto sem sobrescrever registros já existentes."""
        with self._conn:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO exams (
                    exam_id, titulo_cargo, ano, orgao, organizadora,
                    source_url, prova_pdf_url, gabarito_pdf_url,
                    status, error_message, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                """,
                (
                    exam.exam_id,
                    exam.titulo_cargo,
                    exam.ano,
                    exam.orgao,
                    exam.organizadora,
                    exam.source_url,
                    exam.prova_pdf_url,
                    exam.gabarito_pdf_url,
                    exam.status.value,
                    exam.error_message,
                ),
            )

    def upsert_exam(self, exam: ExamItem) -> None:
        """Insere ou atualiza completamente um registro de prova no banco."""
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO exams (
                    exam_id, titulo_cargo, ano, orgao, organizadora,
                    source_url, prova_pdf_url, gabarito_pdf_url,
                    status, error_message, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(exam_id) DO UPDATE SET
                    titulo_cargo = excluded.titulo_cargo,
                    ano = excluded.ano,
                    orgao = excluded.orgao,
                    organizadora = excluded.organizadora,
                    source_url = excluded.source_url,
                    prova_pdf_url = COALESCE(excluded.prova_pdf_url, exams.prova_pdf_url),
                    gabarito_pdf_url = COALESCE(excluded.gabarito_pdf_url, exams.gabarito_pdf_url),
                    status = excluded.status,
                    error_message = excluded.error_message,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (
                    exam.exam_id,
                    exam.titulo_cargo,
                    exam.ano,
                    exam.orgao,
                    exam.organizadora,
                    exam.source_url,
                    exam.prova_pdf_url,
                    exam.gabarito_pdf_url,
                    exam.status.value,
                    exam.error_message,
                ),
            )

    def get_exam(self, exam_id: str) -> Optional[ExamItem]:
        cur = self._conn.execute("SELECT * FROM exams WHERE exam_id = ?", (exam_id,))
        row = cur.fetchone()
        return self._row_to_exam(row) if row else None

    def is_completed(
        self,
        exam_id: str,
        downloads_dir: Optional[Path] = None,
    ) -> bool:
        """Verifica se o exame já está COMPLETED e com PDFs íntegros (> 0 bytes) em disco."""
        exam = self.get_exam(exam_id)
        if not exam or exam.status != ExamStatus.COMPLETED:
            return False

        if downloads_dir is not None:
            exam_dir = downloads_dir / exam_id
            prova_path = exam_dir / "prova.pdf"
            gabarito_path = exam_dir / "gabarito.pdf"
            if not (
                prova_path.is_file()
                and prova_path.stat().st_size > 0
                and gabarito_path.is_file()
                and gabarito_path.stat().st_size > 0
            ):
                return False

        return True

    def get_all_completed(self) -> list[ExamItem]:
        """Retorna todos os exames com status COMPLETED ordenados por ano desc e exam_id."""
        cur = self._conn.execute(
            """
            SELECT * FROM exams
            WHERE status = ?
            ORDER BY ano DESC, exam_id ASC
            """,
            (ExamStatus.COMPLETED.value,),
        )
        return [self._row_to_exam(row) for row in cur.fetchall()]

    def get_all_downloaded(self) -> list[ExamItem]:
        """Retorna exames COMPLETED e MISSING_GABARITO para composição do manifesto."""
        cur = self._conn.execute(
            """
            SELECT * FROM exams
            WHERE status IN (?, ?)
            ORDER BY ano DESC, exam_id ASC
            """,
            (ExamStatus.COMPLETED.value, ExamStatus.MISSING_GABARITO.value),
        )
        return [self._row_to_exam(row) for row in cur.fetchall()]

    def get_stats(self) -> dict[str, int]:
        cur = self._conn.execute(
            "SELECT status, COUNT(*) AS total FROM exams GROUP BY status"
        )
        return {row["status"]: int(row["total"]) for row in cur.fetchall()}

    def clear_failed(self) -> int:
        """Remove registros antigos com status FAILED do banco de estado."""
        with self._conn:
            cur = self._conn.execute(
                "DELETE FROM exams WHERE status = ?",
                (ExamStatus.FAILED.value,),
            )
            return cur.rowcount
