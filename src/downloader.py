"""Download binário de PDFs, validação %PDF- e geração do manifest.json."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Optional

import httpx
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from src.database import StateDatabase
from src.models import (
    ExamItem,
    ExamStatus,
    ManifestEntry,
    ManifestFiles,
    ResolvedLinks,
    ScraperConfig,
)

logger = logging.getLogger(__name__)

PDF_MAGIC_BYTES = b"%PDF-"

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


class InvalidPDFError(ValueError):
    """Lançada quando o conteúdo baixado não possui assinatura válida %PDF-."""


class RetryableDownloadError(Exception):
    """Erro HTTP transitório durante download de PDF (429 ou 5xx)."""


def is_valid_pdf_bytes(data: bytes) -> bool:
    """Valida a assinatura mágica (%PDF-) nos primeiros 5 bytes."""
    return len(data) >= len(PDF_MAGIC_BYTES) and data[:5] == PDF_MAGIC_BYTES


def is_valid_pdf_file(path: Path) -> bool:
    """Verifica se o arquivo existe, tem tamanho > 0 e começa com %PDF-."""
    if not path.is_file() or path.stat().st_size < len(PDF_MAGIC_BYTES):
        return False
    with path.open("rb") as fh:
        header = fh.read(len(PDF_MAGIC_BYTES))
    return header == PDF_MAGIC_BYTES


def _build_cookie_jar(cookies: list[dict]) -> httpx.Cookies:
    jar = httpx.Cookies()
    for cookie in cookies:
        name = cookie.get("name")
        value = cookie.get("value")
        if not name or value is None:
            continue
        domain = cookie.get("domain") or ""
        path = cookie.get("path") or "/"
        jar.set(name, value, domain=domain, path=path)
    return jar


class ExamDownloader:
    """Baixa, valida integridade (%PDF-) e organiza prova.pdf e gabarito.pdf."""

    def __init__(
        self,
        config: ScraperConfig,
        db: StateDatabase,
        client: Optional[httpx.Client] = None,
        base_dir: Optional[Path] = None,
    ) -> None:
        self.config = config
        self.db = db
        self.base_dir = base_dir
        self._external_client = client is not None
        self.client = client or httpx.Client(
            http2=True,
            timeout=httpx.Timeout(config.http_timeout_seg),
            follow_redirects=True,
        )

    def close(self) -> None:
        if not self._external_client:
            self.client.close()

    def __enter__(self) -> "ExamDownloader":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    @retry(
        retry=retry_if_exception_type((httpx.RequestError, RetryableDownloadError)),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1.5, min=2, max=15),
        reraise=True,
    )
    def download_pdf(
        self,
        url: str,
        destination: Path,
        referer: Optional[str] = None,
        resolved: Optional[ResolvedLinks] = None,
    ) -> Path:
        """Baixa um arquivo binário, valida os magic bytes %PDF- e salva atomicamente."""
        destination.parent.mkdir(parents=True, exist_ok=True)
        temp_path = destination.with_suffix(destination.suffix + ".part")

        headers = {
            "User-Agent": (
                resolved.user_agent
                if resolved and resolved.user_agent
                else DEFAULT_USER_AGENT
            ),
            "Accept": "application/pdf,application/octet-stream;q=0.9,*/*;q=0.8",
        }
        if referer:
            headers["Referer"] = referer

        cookies = _build_cookie_jar(resolved.cookies) if resolved and resolved.cookies else None

        try:
            with self.client.stream("GET", url, headers=headers, cookies=cookies) as resp:
                if resp.status_code in (429, 500, 502, 503, 504):
                    raise RetryableDownloadError(
                        f"HTTP {resp.status_code} ao baixar {url}"
                    )
                resp.raise_for_status()

                first_chunk_checked = False
                header_buffer = bytearray()

                with temp_path.open("wb") as fh:
                    for chunk in resp.iter_bytes(chunk_size=16384):
                        if not chunk:
                            continue
                        if not first_chunk_checked:
                            header_buffer.extend(chunk)
                            if len(header_buffer) >= len(PDF_MAGIC_BYTES):
                                if not is_valid_pdf_bytes(bytes(header_buffer)):
                                    raise InvalidPDFError(
                                        f"Assinatura inválida em {url}: esperado %PDF-, "
                                        f"recebido {bytes(header_buffer[:16])!r}"
                                    )
                                first_chunk_checked = True
                        fh.write(chunk)

                if not first_chunk_checked and not is_valid_pdf_bytes(bytes(header_buffer)):
                    raise InvalidPDFError(
                        f"Arquivo muito pequeno ou inválido em {url}"
                    )

            if not is_valid_pdf_file(temp_path):
                raise InvalidPDFError(f"Falha na validação %PDF- para {url}")

            temp_path.replace(destination)
            logger.info("PDF validado e salvo em: %s", destination)
            return destination
        except Exception:
            if temp_path.exists():
                temp_path.unlink(missing_ok=True)
            raise

    def process_exam(
        self,
        exam: ExamItem,
        resolved: Optional[ResolvedLinks] = None,
    ) -> ExamItem:
        """Baixa prova.pdf e gabarito.pdf de um exame e atualiza o estado no SQLite."""
        prova_url = (resolved.prova_pdf_url if resolved else None) or exam.prova_pdf_url
        gabarito_url = (
            (resolved.gabarito_pdf_url if resolved else None)
            or exam.gabarito_pdf_url
        )

        exam.prova_pdf_url = prova_url
        exam.gabarito_pdf_url = gabarito_url

        if not prova_url:
            exam.status = ExamStatus.FAILED
            exam.error_message = "URL do caderno de prova (.pdf) não encontrada."
            self.db.upsert_exam(exam)
            return exam

        exam_dir = Path(self.config.downloads_dir) / exam.exam_id
        prova_path = exam_dir / "prova.pdf"
        gabarito_path = exam_dir / "gabarito.pdf"

        try:
            self.download_pdf(
                url=prova_url,
                destination=prova_path,
                referer=exam.source_url,
                resolved=resolved,
            )
        except Exception as exc:
            exam.status = ExamStatus.FAILED
            exam.error_message = f"Falha ao baixar prova.pdf: {exc}"
            self.db.upsert_exam(exam)
            return exam

        if not gabarito_url:
            exam.status = ExamStatus.MISSING_GABARITO
            exam.error_message = "Caderno baixado, porém gabarito não encontrado."
            self.db.upsert_exam(exam)
            return exam

        try:
            self.download_pdf(
                url=gabarito_url,
                destination=gabarito_path,
                referer=exam.source_url,
                resolved=resolved,
            )
        except Exception as exc:
            exam.status = ExamStatus.MISSING_GABARITO
            exam.error_message = f"Prova baixada, falha ao baixar gabarito.pdf: {exc}"
            self.db.upsert_exam(exam)
            return exam

        exam.status = ExamStatus.COMPLETED
        exam.error_message = None
        self.db.upsert_exam(exam)
        return exam

    def export_manifest(self) -> list[ManifestEntry]:
        """Gera e grava data/downloads/manifest.json a partir dos registros do SQLite."""
        return export_manifest(
            db=self.db,
            downloads_dir=Path(self.config.downloads_dir),
            manifest_path=Path(self.config.manifest_path),
            base_dir=self.base_dir,
        )


def _format_manifest_path(path: Path, base_dir: Optional[Path]) -> str:
    if base_dir is not None:
        try:
            return path.resolve().relative_to(base_dir.resolve()).as_posix()
        except ValueError:
            pass
    return path.as_posix()


def export_manifest(
    db: StateDatabase,
    downloads_dir: Path,
    manifest_path: Path,
    base_dir: Optional[Path] = None,
) -> list[ManifestEntry]:
    """Exporta o manifesto JSON consolidado com os exames baixados e validados."""
    entries: list[ManifestEntry] = []

    for exam in db.get_all_downloaded():
        exam_dir = downloads_dir / exam.exam_id
        prova_path = exam_dir / "prova.pdf"
        gabarito_path = exam_dir / "gabarito.pdf"

        has_prova = is_valid_pdf_file(prova_path)
        has_gabarito = is_valid_pdf_file(gabarito_path)

        if not has_prova:
            continue

        entry = ManifestEntry(
            exam_id=exam.exam_id,
            banca=exam.organizadora,
            orgao=exam.orgao,
            ano=exam.ano,
            cargo=exam.titulo_cargo,
            source_url=exam.source_url,
            arquivos=ManifestFiles(
                prova=_format_manifest_path(prova_path, base_dir),
                gabarito=(
                    _format_manifest_path(gabarito_path, base_dir)
                    if has_gabarito
                    else None
                ),
            ),
            status=exam.status.value,
        )
        entries.append(entry)

    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    temp_manifest = manifest_path.with_suffix(".json.tmp")
    payload = [entry.model_dump() for entry in entries]
    temp_manifest.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    temp_manifest.replace(manifest_path)
    logger.info(
        "Manifesto atualizado em %s (%d registro(s)).",
        manifest_path,
        len(entries),
    )
    return entries
