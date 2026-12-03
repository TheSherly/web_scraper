#!/usr/bin/env python3
"""Orquestrador CLI do FAPEC Exam PDF Scraper."""

from __future__ import annotations

import argparse
import logging
import random
import sys
import time
from pathlib import Path
from typing import Optional

from src.database import StateDatabase
from src.discovery_fapec import FapecPortalDiscovery
from src.discovery_pci import PciConcursosDiscovery
from src.downloader import ExamDownloader
from src.models import ExamItem, ExamStatus, ScraperConfig
from src.resolver import PlaywrightLinkResolver, VerificationRequiredError

logger = logging.getLogger("fapec_scraper")


def resolve_config_paths(config: ScraperConfig, base_dir: Path) -> ScraperConfig:
    """Resolve caminhos relativos da configuração em relação ao diretório base do projeto."""
    def _abs(path: Path) -> Path:
        return path if path.is_absolute() else (base_dir / path)

    return config.model_copy(
        update={
            "data_dir": _abs(config.data_dir),
            "db_path": _abs(config.db_path),
            "downloads_dir": _abs(config.downloads_dir),
            "manifest_path": _abs(config.manifest_path),
            "browser_profile_dir": _abs(config.browser_profile_dir),
        }
    )


def build_parser() -> argparse.ArgumentParser:
    default_config = Path(__file__).resolve().parent / "config.yaml"
    parser = argparse.ArgumentParser(
        prog="fapec-scraper",
        description=(
            "Web scraper modular e idempotente para baixar e parear cadernos de prova "
            "(prova.pdf) e gabaritos definitivos (gabarito.pdf) da banca FAPEC-MS."
        ),
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=default_config,
        help=f"Caminho para o arquivo config.yaml (padrão: {default_config.name}).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Lista todas as provas descobertas e filtradas sem baixar arquivos.",
    )
    parser.add_argument(
        "--headful",
        action="store_true",
        help="Abre o navegador Chromium visível para resolver verificações de segurança manualmente.",
    )
    parser.add_argument(
        "--all-areas",
        action="store_true",
        help=(
            "Ignora o filtro de palavras-chave de TI e inclui provas de todas as áreas "
            "(mantendo Organizadora == FAPEC e ano_minimo)."
        ),
    )
    parser.add_argument(
        "--source",
        choices=("fapec", "pci", "all"),
        default="fapec",
        help="Fonte de descoberta a consultar (padrão: fapec — portais oficiais sem CAPTCHA).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Limita a quantidade máxima de novas provas baixadas nesta execução.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Rebaixa mesmo provas já marcadas como COMPLETED no state.db.",
    )
    parser.add_argument(
        "--clear-failed",
        action="store_true",
        help="Remove registros antigos com status FAILED do state.db antes de executar.",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Exibe logs detalhados (nível DEBUG).",
    )
    return parser


def configure_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    if not verbose:
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)


def discover_exams(
    config: ScraperConfig,
    source: str,
    all_areas: bool,
) -> list[ExamItem]:
    """Executa descoberta nas fontes selecionadas e deduplica por exam_id."""
    merged: dict[str, ExamItem] = {}

    if source in ("all", "pci"):
        with PciConcursosDiscovery(config) as pci:
            for item in pci.discover(all_areas=all_areas):
                merged.setdefault(item.exam_id, item)

    if source in ("all", "fapec"):
        with FapecPortalDiscovery(config) as fapec:
            for item in fapec.discover(all_areas=all_areas):
                existing = merged.get(item.exam_id)
                if existing is None:
                    merged[item.exam_id] = item
                elif not existing.prova_pdf_url and item.prova_pdf_url:
                    # Enriquecimento caso o portal oficial já traga links diretos de PDF
                    existing.prova_pdf_url = item.prova_pdf_url
                    existing.gabarito_pdf_url = (
                        existing.gabarito_pdf_url or item.gabarito_pdf_url
                    )

    return sorted(merged.values(), key=lambda x: (-x.ano, x.exam_id))


def print_dry_run_report(
    exams: list[ExamItem],
    db: StateDatabase,
    downloads_dir: Path,
) -> None:
    """Imprime relatório tabular das provas descobertas no modo --dry-run."""
    already_done = 0
    pending = 0

    print("\n=== DRY-RUN: Provas FAPEC descobertas ===")
    if not exams:
        print("Nenhuma prova encontrada com os filtros configurados.")
        return

    for idx, exam in enumerate(exams, start=1):
        completed = db.is_completed(exam.exam_id, downloads_dir=downloads_dir)
        if completed:
            already_done += 1
            flag = "SKIP (COMPLETED)"
        else:
            pending += 1
            flag = "NEW"
        print(
            f"{idx:03d}. [{flag}] [{exam.source.upper()}] {exam.ano} | "
            f"{exam.orgao} | {exam.titulo_cargo}\n"
            f"     exam_id: {exam.exam_id}\n"
            f"     url:     {exam.source_url}"
        )
        if exam.prova_pdf_url:
            print(f"     prova:   {exam.prova_pdf_url}")
        if exam.gabarito_pdf_url:
            print(f"     gabarit: {exam.gabarito_pdf_url}")

    print(
        f"\nResumo DRY-RUN -> Total: {len(exams)} | "
        f"Já baixadas: {already_done} | Pendentes: {pending}\n"
    )


def run_pipeline(args: argparse.Namespace) -> int:
    config_path = args.config.resolve()
    if not config_path.is_file():
        logger.error("Arquivo de configuração não encontrado: %s", config_path)
        return 1

    base_dir = config_path.parent
    raw_config = ScraperConfig.from_yaml(config_path)
    config = resolve_config_paths(raw_config, base_dir)

    logger.info(
        "Iniciando FAPEC Scraper | organizadora=%s | ano_minimo=%d | all_areas=%s | source=%s",
        config.organizador_exato,
        config.ano_minimo,
        args.all_areas,
        args.source,
    )

    exams = discover_exams(
        config=config,
        source=args.source,
        all_areas=args.all_areas,
    )

    with StateDatabase(config.db_path) as db:
        if args.clear_failed:
            removed = db.clear_failed()
            logger.info("Removidos %d registro(s) FAILED antigos do state.db.", removed)

        if args.dry_run:
            print_dry_run_report(exams, db, Path(config.downloads_dir))
            return 0

        pending_exams: list[ExamItem] = []
        skipped_count = 0
        for exam in exams:
            if not args.force and db.is_completed(
                exam.exam_id, downloads_dir=Path(config.downloads_dir)
            ):
                skipped_count += 1
                continue
            db.register_discovered(exam)
            pending_exams.append(exam)

        if args.limit is not None and args.limit >= 0:
            pending_exams = pending_exams[: args.limit]

        logger.info(
            "Provas elegíveis: %d | Puladas (idempotência): %d | A processar: %d",
            len(exams),
            skipped_count,
            len(pending_exams),
        )

        resolver: Optional[PlaywrightLinkResolver] = None
        processed = 0
        completed_now = 0
        missing_gab_now = 0
        failed_now = 0

        try:
            with ExamDownloader(config=config, db=db, base_dir=base_dir) as downloader:
                for idx, exam in enumerate(pending_exams, start=1):
                    if idx > 1:
                        low, high = config.delay_entre_requisicoes_seg
                        if high > 0:
                            time.sleep(random.uniform(low, high))

                    logger.info(
                        "[%d/%d] Processando %s (%s - %d)",
                        idx,
                        len(pending_exams),
                        exam.exam_id,
                        exam.orgao,
                        exam.ano,
                    )

                    resolved = None
                    if not exam.prova_pdf_url:
                        if resolver is None:
                            resolver = PlaywrightLinkResolver(
                                config=config,
                                headful=args.headful,
                            )
                        try:
                            resolved = resolver.resolve(
                                exam.source_url,
                                cargo_title=exam.titulo_cargo,
                            )
                        except VerificationRequiredError as exc:
                            logger.error("%s", exc)
                            exam.status = ExamStatus.FAILED
                            exam.error_message = str(exc)
                            db.upsert_exam(exam)
                            failed_now += 1
                            logger.error(
                                "Execução interrompida: reexecute com --headful para "
                                "concluir a verificação no navegador."
                            )
                            break
                        except Exception as exc:
                            err_text = str(exc)
                            if "has been closed" in err_text:
                                logger.error(
                                    "Navegador fechado durante a execução; interrompendo a fila para evitar falhas em cascata."
                                )
                                break
                            logger.warning(
                                "Erro ao resolver links de %s: %s", exam.exam_id, exc
                            )
                            exam.status = ExamStatus.FAILED
                            exam.error_message = f"Erro no resolver Playwright: {exc}"
                            db.upsert_exam(exam)
                            failed_now += 1
                            continue

                    updated = downloader.process_exam(exam, resolved=resolved)
                    processed += 1
                    if updated.status == ExamStatus.COMPLETED:
                        completed_now += 1
                        downloader.export_manifest()
                    elif updated.status == ExamStatus.MISSING_GABARITO:
                        missing_gab_now += 1
                        downloader.export_manifest()
                    else:
                        failed_now += 1
                        logger.warning(
                            "Falha em %s: %s",
                            updated.exam_id,
                            updated.error_message,
                        )

                # Garante manifesto atualizado ao término da execução
                downloader.export_manifest()
        finally:
            if resolver is not None:
                resolver.close()

        stats = db.get_stats()
        logger.info(
            "Execução finalizada | Processadas agora: %d (OK=%d, Sem gabarito=%d, Falhas=%d) | "
            "Totais no banco: %s",
            processed,
            completed_now,
            missing_gab_now,
            failed_now,
            stats,
        )

    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    configure_logging(args.verbose)
    try:
        return run_pipeline(args)
    except KeyboardInterrupt:
        logger.warning("Execução interrompida pelo usuário (Ctrl+C).")
        return 130


if __name__ == "__main__":
    sys.exit(main())
