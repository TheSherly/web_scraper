"""Testes unitários e de integração offline do FAPEC Exam PDF Scraper."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from main import build_parser, resolve_config_paths
from src.database import StateDatabase
from src.discovery_fapec import (
    FapecPortalDiscovery,
    decode_fapec_text,
    parse_fapec_concurso_page,
    parse_fapec_concursos_list,
    parse_ufgd_cpta_page,
)
from src.discovery_pci import PciConcursosDiscovery, parse_pci_listing_html
from src.downloader import (
    ExamDownloader,
    InvalidPDFError,
    export_manifest,
    is_valid_pdf_bytes,
    is_valid_pdf_file,
)
from src.models import (
    ExamItem,
    ExamStatus,
    ResolvedLinks,
    ScraperConfig,
    build_exam_id,
    normalize_text,
    slugify,
)
from src.resolver import classify_pdf_links


def test_normalization_and_exam_id() -> None:
    assert normalize_text("Técnico de Tecnologia da Informação") == (
        "tecnico de tecnologia da informacao"
    )
    assert slugify("Pref. Campo Grande/MS") == "pref_campo_grande_ms"
    assert (
        build_exam_id(2022, "UFMS", "Técnico de Tecnologia da Informação")
        == "2022_ufms_tecnico_de_tecnologia_da_informacao"
    )


def test_config_loads_from_yaml() -> None:
    config_path = Path(__file__).resolve().parent.parent / "config.yaml"
    config = ScraperConfig.from_yaml(config_path)
    assert config.organizador_exato == "FAPEC"
    assert config.ano_minimo == 2018
    assert "tecnologia da informação" in config.keywords_cargo
    assert config.delay_entre_requisicoes_seg == (1.5, 3.5)


def test_scope_filtering_excludes_fapec_al_and_old_years() -> None:
    config = ScraperConfig(delay_entre_requisicoes_seg=(0.0, 0.0))

    valid_ti = ExamItem(
        titulo_cargo="Técnico de Tecnologia da Informação",
        ano=2022,
        orgao="UFMS",
        organizadora="FAPEC",
        source_url="https://www.pciconcursos.com.br/provas/download/ufms-ti-2022",
    )
    fapec_al = ExamItem(
        titulo_cargo="Técnico em Informática",
        ano=2023,
        orgao="Prefeitura de Maceió",
        organizadora="FAPEC-AL",
        source_url="https://www.pciconcursos.com.br/provas/download/maceio-2023",
    )
    too_old = ExamItem(
        titulo_cargo="Analista de TI",
        ano=2015,
        orgao="UFMS",
        organizadora="FAPEC",
        source_url="https://www.pciconcursos.com.br/provas/download/ufms-2015",
    )
    other_area = ExamItem(
        titulo_cargo="Assistente Administrativo",
        ano=2022,
        orgao="UFMS",
        organizadora="FAPEC",
        source_url="https://www.pciconcursos.com.br/provas/download/ufms-adm-2022",
    )
    false_substring = ExamItem(
        titulo_cargo="Pintor de Paredes",
        ano=2022,
        orgao="Pref. Campo Grande/MS",
        organizadora="FAPEC",
        source_url="https://www.pciconcursos.com.br/provas/download/pintor-2022",
    )

    assert valid_ti.matches_scope(config, all_areas=False) is True
    assert fapec_al.matches_scope(config, all_areas=False) is False
    assert fapec_al.matches_scope(config, all_areas=True) is False
    assert too_old.matches_scope(config, all_areas=False) is False
    assert other_area.matches_scope(config, all_areas=False) is False
    assert other_area.matches_scope(config, all_areas=True) is True
    assert false_substring.matches_scope(config, all_areas=False) is False


def test_database_crud_and_idempotency(tmp_path: Path) -> None:
    db_path = tmp_path / "data" / "state.db"
    downloads_dir = tmp_path / "data" / "downloads"

    exam = ExamItem(
        titulo_cargo="Técnico de Tecnologia da Informação",
        ano=2022,
        orgao="UFMS",
        organizadora="FAPEC",
        source_url="https://www.pciconcursos.com.br/provas/download/ufms-2022",
        status=ExamStatus.COMPLETED,
    )

    with StateDatabase(db_path) as db:
        db.upsert_exam(exam)
        assert db.is_completed(exam.exam_id) is True
        # Sem arquivos em disco, is_completed com downloads_dir deve ser False
        assert db.is_completed(exam.exam_id, downloads_dir=downloads_dir) is False

        # Cria arquivos válidos > 0 bytes
        exam_dir = downloads_dir / exam.exam_id
        exam_dir.mkdir(parents=True)
        (exam_dir / "prova.pdf").write_bytes(b"%PDF-1.4 prova")
        (exam_dir / "gabarito.pdf").write_bytes(b"%PDF-1.4 gabarito")

        assert db.is_completed(exam.exam_id, downloads_dir=downloads_dir) is True

        # register_discovered não deve sobrescrever um exame já COMPLETED
        rediscovered = exam.model_copy(update={"status": ExamStatus.PENDING})
        db.register_discovered(rediscovered)
        fetched = db.get_exam(exam.exam_id)
        assert fetched is not None
        assert fetched.status == ExamStatus.COMPLETED
        assert len(db.get_all_completed()) == 1

        # clear_failed remove apenas registros FAILED sem afetar COMPLETED
        failed_exam = ExamItem(
            titulo_cargo="Analista de Redes",
            ano=2022,
            orgao="UFMS",
            organizadora="FAPEC",
            source_url="https://www.pciconcursos.com.br/provas/download/ufms-redes-2022",
            status=ExamStatus.FAILED,
            error_message="Erro antigo",
        )
        db.upsert_exam(failed_exam)
        assert db.get_stats() == {"COMPLETED": 1, "FAILED": 1}
        assert db.clear_failed() == 1
        assert db.get_stats() == {"COMPLETED": 1}


def test_pci_parsing_and_pagination() -> None:
    page_1_html = """
    <html><body>
      <table id="lista_provas">
        <tr><th>Prova</th><th>Ano</th><th>Órgão</th><th>Organizadora</th></tr>
        <tr class="lk_link" data-url="/provas/download/tecnico-ti-ufms-2022">
          <td><a href="/provas/download/tecnico-ti-ufms-2022">Técnico de Tecnologia da Informação</a></td>
          <td>2022</td>
          <td>UFMS</td>
          <td>FAPEC</td>
        </tr>
        <tr>
          <td><a href="/provas/download/informatica-al-2022">Técnico em Informática</a></td>
          <td>2022</td>
          <td>Pref. Maceió/AL</td>
          <td>FAPEC-AL</td>
        </tr>
      </table>
      <div id="paginas">
        <a href="/provas/fapec/2">2</a>
      </div>
    </body></html>
    """
    page_2_html = """
    <html><body>
      <table id="lista_provas">
        <tr><th>Prova</th><th>Ano</th><th>Órgão</th><th>Organizadora</th></tr>
        <tr>
          <td><a href="/provas/download/analista-ti-ufgd-2024">Analista de TI</a></td>
          <td>2024</td>
          <td>UFGD</td>
          <td>FAPEC</td>
        </tr>
        <tr>
          <td><a href="/provas/download/redes-ufms-2016">Analista de Redes</a></td>
          <td>2016</td>
          <td>UFMS</td>
          <td>FAPEC</td>
        </tr>
      </table>
    </body></html>
    """

    items_p1, next_pages = parse_pci_listing_html(
        page_1_html, "https://www.pciconcursos.com.br/provas/fapec"
    )
    assert len(items_p1) == 2
    assert next_pages == ["https://www.pciconcursos.com.br/provas/fapec/2"]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.rstrip("/") == "/provas/fapec":
            return httpx.Response(200, text=page_1_html)
        if request.url.path.rstrip("/") == "/provas/fapec/2":
            return httpx.Response(200, text=page_2_html)
        return httpx.Response(404)

    config = ScraperConfig(
        pci_urls=["https://www.pciconcursos.com.br/provas/fapec"],
        delay_entre_requisicoes_seg=(0.0, 0.0),
    )
    client = httpx.Client(transport=httpx.MockTransport(handler))
    with PciConcursosDiscovery(config, client=client) as discovery:
        results = discovery.discover(all_areas=False)

    assert [r.exam_id for r in results] == [
        "2024_ufgd_analista_de_ti",
        "2022_ufms_tecnico_de_tecnologia_da_informacao",
    ]


def test_fapec_portal_parsing_and_pairing() -> None:
    list_html = """
    <html><body>
      <a href="https://fundacaofapec.org.br/concurso/ufgd-2025">Concurso Público UFGD 2025</a>
      <a href="https://portal.fapec.org.br/concurso/alagoas-2025">Concurso Alagoas 2025</a>
    </body></html>
    """
    contests = parse_fapec_concursos_list(
        list_html, "https://fundacaofapec.org.br/concurso"
    )
    assert len(contests) == 1
    assert contests[0]["orgao"] == "UFGD"
    assert contests[0]["ano"] == 2025

    detail_html = """
    <html><body>
      <h1>Concurso Público UFGD 2025</h1>
      <a href="/arquivos/edital_abertura.pdf">Edital de Abertura</a>
      <a href="/arquivos/prova_analista_ti.pdf">Caderno de Prova - Analista de TI</a>
      <a href="/arquivos/gabarito_preliminar.pdf">Gabarito Preliminar</a>
      <a href="/arquivos/gabarito_definitivo.pdf">Gabarito Definitivo</a>
    </body></html>
    """
    exams = parse_fapec_concurso_page(
        detail_html,
        "https://fundacaofapec.org.br/concurso/ufgd-2025",
        contests[0],
    )
    assert len(exams) == 1
    assert exams[0].exam_id == "2025_ufgd_analista_de_ti"
    assert exams[0].prova_pdf_url == "https://fundacaofapec.org.br/arquivos/prova_analista_ti.pdf"
    assert (
        exams[0].gabarito_pdf_url
        == "https://fundacaofapec.org.br/arquivos/gabarito_definitivo.pdf"
    )


def test_fapec_real_html_quirks_and_ufgd_cpta() -> None:
    # Entidades malformadas (%eacute;) e sufixo Tipo: pdf | Tamanho: ...
    assert (
        decode_fapec_text("Prova (T%eacute;cnico Tecnologia da Informação) Tipo: pdf | Tamanho: 841,6 kB")
        == "Prova (Técnico Tecnologia da Informação)"
    )

    ufms_2024_html = """
    <html><body>
      <h1>Técnico-Administrativos UFMS 2024</h1>
      <a href="/uploads/edital/53735/2.pdf">Prova (T%eacute;cnico Tecnologia da Informação) Tipo: pdf | Tamanho: 841,6 kB</a>
      <a href="/uploads/edital/53750/17.pdf">Prova (Analista de Tecnologia da Informação) Tipo: pdf | Tamanho: 748,8 kB</a>
      <a href="/uploads/edital/53756/23.pdf">Edital Progep n° 34 - Retificação do Gabarito Definitivo Tipo: pdf | Tamanho: 371,4 kB</a>
      <a href="/uploads/edital/53765/32.pdf">Edital Progep n° 24 - Divulgação do Resultado Final da Prova Escrita Tipo: pdf | Tamanho: 4,4 MB</a>
    </body></html>
    """
    exams = parse_fapec_concurso_page(
        ufms_2024_html,
        "https://fundacaofapec.org.br/concurso/visualizar/id/1150/?tecnico-administrativos--ufms-2024.html",
        {"title": "Técnico-Administrativos UFMS 2024", "ano": 2024, "orgao": "UFMS"},
    )
    assert [e.exam_id for e in exams] == [
        "2024_ufms_tecnico_tecnologia_da_informacao",
        "2024_ufms_analista_de_tecnologia_da_informacao",
    ]
    assert all(
        e.gabarito_pdf_url == "https://fundacaofapec.org.br/uploads/edital/53756/23.pdf"
        for e in exams
    )

    # Portal novo (DOWNLOAD em <a> e descrição no <p> do .list-group-item)
    new_portal_html = """
    <html><body>
      <h4>VER EDITAL CONCURSO PÚBLICO PREFEITURA DE DOURADOS 001/2025</h4>
      <div class="list-group-item">
        <div class="row">
          <p>CADERNO DE PROVA - ANALISTA DE TI</p>
          <a href="https://concurso.fundacaofapec.org.br/arquivo.php?file=edital/1/99/prova.pdf">DOWNLOAD</a>
        </div>
      </div>
      <div class="list-group-item">
        <div class="row">
          <p>EDITAL Nº 010/2025 - GABARITO DEFINITIVO DA PROVA ESCRITA (OBJETIVA)</p>
          <a href="https://concurso.fundacaofapec.org.br/arquivo.php?file=edital/1/99/gab.pdf">DOWNLOAD</a>
        </div>
      </div>
    </body></html>
    """
    new_exams = parse_fapec_concurso_page(
        new_portal_html,
        "https://portal.concurso.fundacaofapec.org.br/edital/ver/99",
        {"title": "", "ano": None, "orgao": None},
    )
    assert len(new_exams) == 1
    assert new_exams[0].titulo_cargo == "ANALISTA DE TI"
    assert new_exams[0].gabarito_pdf_url.endswith("gab.pdf")

    # UFGD CPTA 2024 oficial (confirma banca FAPEC na página)
    cpta_html = """
    <html><body>
      <a href="https://concurso.fapec.org/single-edital.php?new_id=222">Página FAPEC</a>
      <a href="/vestibular/tecnico-administrativo-em-educacao-cpta/provas-anteriores">Provas Anteriores</a>
      <p><a href="https://files.ufgd.edu.br/arquivos/Edital_Gabarito_Definitivo.pdf">Edital de Homologação - Gabarito Definitivo</a></p>
    </body></html>
    """
    pa_html = """
    <html><body>
      <a href="https://files.ufgd.edu.br/arquivos/Provas 2024.pdf">Provas e Gabaritos</a>
    </body></html>
    """
    ufgd_exams = parse_ufgd_cpta_page(
        cpta_html,
        "https://www.ufgd.edu.br/vestibular/tecnico-administrativo-em-educacao-cpta/cpta-2024",
        pa_html,
        "https://www.ufgd.edu.br/vestibular/tecnico-administrativo-em-educacao-cpta/provas-anteriores",
    )
    assert len(ufgd_exams) == 1
    assert ufgd_exams[0].orgao == "UFGD"
    assert ufgd_exams[0].ano == 2024
    assert ufgd_exams[0].prova_pdf_url == "https://files.ufgd.edu.br/arquivos/Provas 2024.pdf"
    assert ufgd_exams[0].gabarito_pdf_url == "https://files.ufgd.edu.br/arquivos/Edital_Gabarito_Definitivo.pdf"


def test_classify_pdf_links_prioritizes_definitivo_and_cargo() -> None:
    links = [
        ("https://example.com/edital_completo.pdf", "Edital Completo"),
        ("https://example.com/gabarito_preliminar.pdf", "Gabarito Preliminar"),
        ("https://example.com/gabarito-definitivo.pdf", "Gabarito Definitivo"),
        (
            "https://example.com/prova_tecnico_tecnologia_informacao.pdf",
            "Baixar Prova Técnico de Tecnologia da Informação",
        ),
    ]
    prova_url, gab_url = classify_pdf_links(
        links, cargo_title="Técnico de Tecnologia da Informação"
    )
    assert prova_url == "https://example.com/prova_tecnico_tecnologia_informacao.pdf"
    assert gab_url == "https://example.com/gabarito-definitivo.pdf"


def test_downloader_validates_pdf_and_writes_manifest(tmp_path: Path) -> None:
    config = resolve_config_paths(
        ScraperConfig(delay_entre_requisicoes_seg=(0.0, 0.0)),
        tmp_path,
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("prova.pdf"):
            return httpx.Response(200, content=b"%PDF-1.7\nfake exam content")
        if request.url.path.endswith("gabarito.pdf"):
            return httpx.Response(200, content=b"%PDF-1.7\nfake answer key")
        if request.url.path.endswith("html_error.pdf"):
            return httpx.Response(200, content=b"<html><body>Access Denied</body></html>")
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    assert is_valid_pdf_bytes(b"%PDF-1.4") is True
    assert is_valid_pdf_bytes(b"<html>") is False

    with StateDatabase(config.db_path) as db, ExamDownloader(
        config=config,
        db=db,
        client=client,
        base_dir=tmp_path,
    ) as downloader:
        # Caso 1: Download válido de prova + gabarito
        exam_ok = ExamItem(
            titulo_cargo="Técnico de Tecnologia da Informação",
            ano=2022,
            orgao="UFMS",
            organizadora="FAPEC",
            source_url="https://www.pciconcursos.com.br/provas/download/ufms-ti-2022",
        )
        resolved_ok = ResolvedLinks(
            prova_pdf_url="https://cdn.example.com/prova.pdf",
            gabarito_pdf_url="https://cdn.example.com/gabarito.pdf",
            cookies=[{"name": "sid", "value": "abc", "domain": "cdn.example.com", "path": "/"}],
        )
        result_ok = downloader.process_exam(exam_ok, resolved=resolved_ok)
        assert result_ok.status == ExamStatus.COMPLETED
        assert is_valid_pdf_file(
            config.downloads_dir / exam_ok.exam_id / "prova.pdf"
        )
        assert is_valid_pdf_file(
            config.downloads_dir / exam_ok.exam_id / "gabarito.pdf"
        )

        # Caso 2: HTML disfarçado de PDF deve falhar validação %PDF-
        exam_bad = ExamItem(
            titulo_cargo="Analista de Redes",
            ano=2023,
            orgao="UFGD",
            organizadora="FAPEC",
            source_url="https://www.pciconcursos.com.br/provas/download/ufgd-redes-2023",
        )
        result_bad = downloader.process_exam(
            exam_bad,
            resolved=ResolvedLinks(
                prova_pdf_url="https://cdn.example.com/html_error.pdf",
                gabarito_pdf_url="https://cdn.example.com/gabarito.pdf",
            ),
        )
        assert result_bad.status == ExamStatus.FAILED
        assert not (config.downloads_dir / exam_bad.exam_id / "prova.pdf").exists()

        # Caso 3: Prova sem gabarito -> MISSING_GABARITO
        exam_no_gab = ExamItem(
            titulo_cargo="Suporte Técnico",
            ano=2024,
            orgao="UEMS",
            organizadora="FAPEC",
            source_url="https://www.pciconcursos.com.br/provas/download/uems-suporte-2024",
        )
        result_no_gab = downloader.process_exam(
            exam_no_gab,
            resolved=ResolvedLinks(
                prova_pdf_url="https://cdn.example.com/prova.pdf",
                gabarito_pdf_url=None,
            ),
        )
        assert result_no_gab.status == ExamStatus.MISSING_GABARITO

        # Exporta manifesto e valida contrato da seção 6.2
        entries = export_manifest(
            db=db,
            downloads_dir=config.downloads_dir,
            manifest_path=config.manifest_path,
            base_dir=tmp_path,
        )
        assert len(entries) == 2

        manifest_data = json.loads(config.manifest_path.read_text(encoding="utf-8"))
        ok_entry = next(
            e for e in manifest_data if e["exam_id"] == exam_ok.exam_id
        )
        assert ok_entry == {
            "exam_id": "2022_ufms_tecnico_de_tecnologia_da_informacao",
            "banca": "FAPEC",
            "orgao": "UFMS",
            "ano": 2022,
            "cargo": "Técnico de Tecnologia da Informação",
            "source_url": "https://www.pciconcursos.com.br/provas/download/ufms-ti-2022",
            "arquivos": {
                "prova": "data/downloads/2022_ufms_tecnico_de_tecnologia_da_informacao/prova.pdf",
                "gabarito": "data/downloads/2022_ufms_tecnico_de_tecnologia_da_informacao/gabarito.pdf",
            },
            "status": "COMPLETED",
        }


def test_cli_flags() -> None:
    parser = build_parser()
    args = parser.parse_args(
        ["--dry-run", "--headful", "--all-areas", "--source", "pci", "--limit", "5", "--clear-failed"]
    )
    assert args.dry_run is True
    assert args.headful is True
    assert args.all_areas is True
    assert args.source == "pci"
    assert args.limit == 5
    assert args.clear_failed is True


def test_fapec_list_strips_card_metadata_and_skips_old_contests() -> None:
    list_html = """
    <html><body>
      <div class="card">
        Prefeitura Municipal de Ladário/MS 2015 Modalidade: Concurso Situação: Homologado Início: 03/06/2024 Fim: 04/06/2024
        <a href="https://fundacaofapec.org.br/concurso/visualizar/id/1179/?prefeitura-2015.html">Saiba mais</a>
      </div>
      <div class="card">
        Concurso Público MPMS 2024 Modalidade: Concurso Situação: Homologado Início: 01/02/2025 Fim: 02/02/2025
        <a href="https://fundacaofapec.org.br/concurso/visualizar/id/1500/?mpms-2024.html">Saiba mais</a>
      </div>
    </body></html>
    """
    contests = parse_fapec_concursos_list(
        list_html, "https://fundacaofapec.org.br/concurso/id/200/?concurso.html"
    )
    assert [c["ano"] for c in contests] == [2015, 2024]

    requested_urls: list[str] = []
    detail_html = """
    <html><body>
      <h1>Concurso Público MPMS 2024</h1>
      <a href="/uploads/edital/1/prova_direito.pdf">Caderno de Prova - Direito</a>
      <a href="/uploads/edital/1/gabarito_definitivo.pdf">Gabarito Definitivo</a>
    </body></html>
    """

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested_urls.append(url)
        if "concurso/id/200" in url:
            return httpx.Response(200, text=list_html)
        if "id/1500" in url:
            return httpx.Response(200, text=detail_html)
        return httpx.Response(404)

    config = ScraperConfig(
        ano_minimo=2018,
        fapec_portal_url="https://fundacaofapec.org.br/concurso/id/200/?concurso.html",
        fapec_gestor_url="",
        ufgd_cpta_urls=[],
        delay_entre_requisicoes_seg=(0.0, 0.0),
    )
    client = httpx.Client(transport=httpx.MockTransport(handler))
    with FapecPortalDiscovery(config, client=client) as discovery:
        items = discovery.discover(all_areas=True)

    assert len(items) == 1
    assert items[0].exam_id == "2024_mpms_direito"
    assert all("id/1179" not in url for url in requested_urls)
