# FAPEC Exam PDF Scraper

Web scraper modular e idempotente em Python para localizar, filtrar, baixar e parear automaticamente cadernos de prova (`prova.pdf`) e gabaritos definitivos (`gabarito.pdf`) de concursos públicos organizados pela **FAPEC-MS** (Fundação de Apoio à Pesquisa, ao Ensino e à Cultura), com foco padrão na área de **Tecnologia da Informação**.

## Finalidade
Construir e manter um acervo local estruturado e validado (`%PDF-`) de provas e gabaritos da banca FAPEC-MS, garantindo:
1. **Idempotência:** controle de estado em SQLite (`data/state.db`) para evitar downloads duplicados.
2. **Desambiguação estrita:** aceita apenas registros onde `Organizadora == "FAPEC"` (excluindo `FAPEC-AL`).
3. **Prontidão para extração:** gera um índice consolidado (`data/downloads/manifest.json`) com metadados e caminhos locais para alimentar pipelines posteriores de extração de questões.

> **Nota sobre fontes:** Por padrão (`--source fapec`), o scraper coleta diretamente dos **portais oficiais da FAPEC-MS** e do **acervo oficial UFGD/FAPEC** (download direto em HTTP/2, sem CAPTCHA). O agregador **PCI Concursos** permanece disponível opcionalmente via `--source pci` ou `--source all` (sujeito à verificação anti-bot nas páginas de download).

---

## Arquitetura do Sistema

```mermaid
flowchart TD
    A["1. Discovery (Crawlers)"] --> B["2. Filter & Normalizer"]
    B --> C{"3. State Check (SQLite)"}
    C -->|"COMPLETED + PDFs OK"| D["SKIP"]
    C -->|"Novo / Pendente"| E{"URL direta de PDF?"}
    E -->|"Sim (FAPEC / UFGD)"| G["5. Downloader & Validator (%PDF-)"]
    E -->|"Não (PCI Concursos)"| F["4. Link Resolver (Playwright)"]
    F --> G
    G --> H["6. Persistência (state.db + manifest.json)"]
```

---

## Estrutura de Diretórios

```text
web_sraper/
├── config.yaml                 # Parâmetros ajustáveis (keywords, ano mínimo, URLs, delays)
├── main.py                     # Orquestrador e interface CLI
├── pyproject.toml              # Metadados do projeto, dependências e config do pytest
├── requirements.txt            # Lista de dependências Python
├── src/
│   ├── models.py               # Contratos Pydantic v2, normalização de texto/slugs e filtros
│   ├── database.py             # Persistência e idempotência em SQLite (state.db)
│   ├── discovery_fapec.py      # Crawler oficial FAPEC-MS (clássico + gestor) e UFGD/FAPEC
│   ├── discovery_pci.py        # Crawler paginado do PCI Concursos (opcional)
│   ├── resolver.py             # Automação Playwright (contexto persistente) para links indiretos
│   └── downloader.py           # Download binário, validação %PDF- e geração do manifest.json
├── tests/
│   └── test_scraper.py         # Testes unitários e de integração offline (pytest)
├── browser_profile/            # Perfil persistente do Chromium (ignorado no Git)
└── data/
    ├── state.db                # Banco SQLite de controle de execução
    └── downloads/
        ├── manifest.json       # Índice JSON consolidado das provas baixadas
        └── <exam_id>/
            ├── prova.pdf
            └── gabarito.pdf
```

---

## Módulos e Funções Principais

| Módulo | Responsabilidade | Funções / Classes Principais |
| :--- | :--- | :--- |
| **`main.py`** | Orquestra o pipeline completo via CLI (`--dry-run`, `--source`, `--all-areas`, `--headful`, `--limit`, `--force`, `--clear-failed`). | `build_parser()`, `discover_exams()`, `run_pipeline()` |
| **`config.yaml`** | Centraliza regras de filtro (`organizador_exato`, `ano_minimo`, `keywords_cargo`), intervalos de delay e URLs das fontes. | Carregado via `ScraperConfig.from_yaml()` |
| **`src/models.py`** | Define modelos de dados e regras de escopo/normalização sem acentos. | `ScraperConfig`, `ExamItem` (`matches_scope()`), `ManifestEntry`, `build_exam_id()`, `normalize_text()`, `slugify()` |
| **`src/database.py`** | Gerencia a tabela `exams` no SQLite e valida a existência dos PDFs em disco. | `StateDatabase`: `register_discovered()`, `upsert_exam()`, `is_completed()`, `get_all_completed()`, `clear_failed()` |
| **`src/discovery_fapec.py`** | Fonte principal sem CAPTCHA: varre paginação de `fundacaofapec.org.br/concurso/id/200/`, `portal.concurso.fundacaofapec.org.br/edital` e editais UFGD/FAPEC (`cpta-2024`), corrigindo entidades HTML malformadas da FAPEC. | `FapecPortalDiscovery.discover()`, `parse_fapec_concursos_list()`, `parse_fapec_concurso_page()`, `parse_ufgd_cpta_page()`, `decode_fapec_text()` |
| **`src/discovery_pci.py`** | Fonte complementar/histórica: varre tabelas paginadas do PCI Concursos (`/provas/fapec` e `/provas/ufms`) com retentativas exponenciais. | `PciConcursosDiscovery.discover()`, `parse_pci_listing_html()` |
| **`src/resolver.py`** | Abre páginas de download indireto com Playwright (`persistent_context`), pausa para verificação manual no modo `--headful` e separa links de prova e gabarito definitivo. | `PlaywrightLinkResolver.resolve()`, `classify_pdf_links()` |
| **`src/downloader.py`** | Baixa PDFs com `httpx` (reaproveitando cookies/headers), valida assinatura binária `%PDF-` antes de consolidar em disco e exporta o manifesto. | `ExamDownloader.process_exam()`, `download_pdf()`, `is_valid_pdf_file()`, `export_manifest()` |
| **`tests/test_scraper.py`** | Valida normalização, exclusão de `FAPEC-AL`, idempotência SQLite, parsers HTML, classificação de links e integridade `%PDF-`. | Suíte `pytest` (10 testes) |

---

## Uso Rápido

```bash
# Instalar dependências e navegador Playwright
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/playwright install chromium

# Listar provas de TI encontradas nas fontes oficiais sem baixar
.venv/bin/python main.py --dry-run

# Baixar provas e gabaritos oficiais da FAPEC-MS (padrão)
.venv/bin/python main.py

# Baixar provas oficiais de todas as áreas (ex.: Português / Raciocínio Lógico)
.venv/bin/python main.py --all-areas

# Limpar eventuais registros FAILED antigos no state.db
.venv/bin/python main.py --clear-failed --dry-run

# Executar testes automatizados
.venv/bin/pytest -v
```
