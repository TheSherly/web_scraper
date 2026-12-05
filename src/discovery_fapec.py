"""Crawler dos portais oficiais da FAPEC-MS (e acervo oficial UFGD/FAPEC)."""

from __future__ import annotations

import html as html_lib
import logging
import random
import re
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Optional
from urllib.parse import unquote, urljoin, urlparse

import httpx
from bs4 import BeautifulSoup
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from src.models import ExamItem, ScraperConfig, normalize_text

logger = logging.getLogger(__name__)

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
}

NON_EXAM_PDF_KEYWORDS = (
    "edital",
    "portaria",
    "retificacao",
    "resultado",
    "homologacao",
    "convocacao",
    "inscricao",
    "inscricoes",
    "isencao",
    "isencoes",
    "cronograma",
    "recurso",
    "recursos",
    "errata",
    "comunicado",
    "local de prova",
    "locais de prova",
    "locais de provas",
    "ensalamento",
    "atendimento especial",
    "lista de",
    "relacao de",
    "relacao do",
    "relacao dos",
    "relacao das",
    "aviso",
    "banca examinadora",
    "aprovados",
    "prova preambular",
    "prova de titulos",
    "provas de titulos",
    "prova pratica",
    "provas praticas",
    "prova discursiva",
    "provas discursivas",
    "prova de redacao",
    "provas de redacao",
    "prova escrita",
    "provas escritas",
    "heteroidentificacao",
    "classificacao",
    "sorteio",
    "termos de uso",
    "politica de privacidade",
    "privacidade",
)

IGNORED_PDF_FILENAMES = ("termos.pdf", "politicas.pdf")


class RetryableFapecError(Exception):
    """Erro HTTP transitório ao consultar os portais oficiais."""


def decode_fapec_text(text: str) -> str:
    """Corrige entidades HTML malformadas da FAPEC (ex.: T%eacute;cnico -> Técnico) e limpa metadados."""
    if not text:
        return ""
    # A FAPEC às vezes grava entidades HTML usando '%' no lugar de '&' (ex.: %eacute;, %aacute;)
    fixed = re.sub(r"%([a-zA-Z]{2,10});", r"&\1;", text)
    fixed = html_lib.unescape(fixed)
    # Remove metadados de tamanho adicionados nos links do site antigo
    fixed = re.sub(r"\s*Tipo:\s*pdf\b.*$", "", fixed, flags=re.IGNORECASE)
    # Remove texto genérico de botão 'DOWNLOAD' no final
    fixed = re.sub(r"\s*\bDOWNLOAD\b\s*$", "", fixed, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", fixed).strip()


def _infer_year(text: str, url: str = "") -> Optional[int]:
    """Infere o ano do concurso priorizando o texto/título e a URL."""
    for source in (text, url):
        if not source:
            continue
        matches = re.findall(r"(?<!\d)(20\d{2})(?!\d)", source)
        years = [int(y) for y in matches if 2000 <= int(y) <= 2100]
        if years:
            return max(years)
    return None


def _infer_orgao(contest_title: str) -> str:
    """Extrai uma identificação curta do órgão a partir do título do concurso."""
    cleaned = decode_fapec_text(contest_title)
    if not cleaned:
        return "FAPEC-MS"

    sigla_match = re.search(
        r"\b(UFMS|UFGD|UEMS|IFMS|PCMS|PMMS|CBMMS|SEFAZ|DETRAN|SANESUL|AGEPREV|TJMS|MP-MS|MP/MS|MPMS|DPMS|TCE|ALE-MS|ALEMS|AGEPEN)\b",
        cleaned,
        flags=re.IGNORECASE,
    )
    if sigla_match:
        sigla = sigla_match.group(1).upper().replace("-", "").replace("/", "")
        return sigla

    pref_match = re.search(
        r"(Prefeitura\s+(?:Municipal\s+)?de\s+[^-–|/(]+|Câmara\s+(?:Municipal\s+)?de\s+[^-–|/(]+|Município\s+de\s+[^-–|/(]+)",
        cleaned,
        flags=re.IGNORECASE,
    )
    if pref_match:
        return pref_match.group(1).strip()

    short = re.split(r"[-–|/]", cleaned)[0].strip()
    return short[:80] if short else "FAPEC-MS"


def _contains_keyword(normalized_text: str, keywords: tuple[str, ...]) -> bool:
    for kw in keywords:
        if re.search(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", normalized_text):
            return True
    return False


def _score_gabarito(url: str, text: str) -> int:
    """Pontua prioridade de gabarito (definitivo > oficial > preliminar)."""
    combined = normalize_text(f"{decode_fapec_text(text)} {url}")
    if "gabarito" not in combined:
        return -1
    # Evita priorizar apenas 'resultado dos recursos contra gabaritos' quando há o gabarito em si
    is_only_recurso = (
        ("recurso" in combined or "recursos" in combined)
        and "retificacao" not in combined
        and not re.search(r"gabarito\s+definitiv|gabaritos?\s+definitiv|gabarito\s+defintiv", combined)
    )
    if re.search(r"definitiv|defintiv|pos recurso|final", combined):
        if "retificacao" in combined:
            return 110
        return 85 if is_only_recurso else 100
    if "oficial" in combined:
        return 70
    if "preliminar" in combined or "provisorio" in combined:
        return 30
    return 40 if is_only_recurso else 55


def _is_probable_exam_pdf(url: str, text: str) -> bool:
    """Determina se um link PDF aparenta ser um caderno de prova."""
    lower_url = url.lower()
    if any(lower_url.endswith(bad) for bad in IGNORED_PDF_FILENAMES):
        return False

    clean_text = decode_fapec_text(text)
    filename = urlparse(url).path.rsplit("/", 1)[-1]
    # Avalia rótulo do link + nome do arquivo (sem o caminho /uploads/edital/ que existe em todos os PDFs)
    combined = normalize_text(f"{clean_text} {filename}")
    if "gabarito" in combined:
        return False
    if _contains_keyword(combined, NON_EXAM_PDF_KEYWORDS):
        return False
    if re.search(r"(?<![a-z0-9])(prova|provas|caderno|questoes)(?![a-z0-9])", combined):
        return True
    return False


def _clean_cargo_from_link(text: str, url: str) -> str:
    """Extrai o nome limpo do cargo de rótulos como 'Prova (Analista de TI)' ou 'Caderno de Prova - ...'."""
    candidate = decode_fapec_text(text)
    if not candidate or normalize_text(candidate) in ("baixar", "download", "pdf", "prova"):
        filename = urlparse(url).path.rsplit("/", 1)[-1]
        candidate = re.sub(r"\.pdf$", "", filename, flags=re.IGNORECASE)
        candidate = re.sub(r"[_-]+", " ", candidate)

    # Padrão comum da FAPEC: "Prova (Técnico Tecnologia da Informação)" ou "Caderno de Questões (Área de TI)"
    paren_match = re.match(
        r"^(?:caderno\s+de\s+(?:provas?|quest[õo]es)|prova\s+objetiva|prova)\s*\((.+?)\)*\s*$",
        candidate,
        flags=re.IGNORECASE,
    )
    if paren_match:
        candidate = paren_match.group(1).strip(" )")
    else:
        candidate = re.sub(
            r"^(?:caderno\s+de\s+(?:provas?|quest[õo]es)|prova\s+objetiva|prova)\s*[-–:]?\s*",
            "",
            candidate,
            flags=re.IGNORECASE,
        ).strip()

    return candidate or decode_fapec_text(text) or "Prova"


def _extract_fapec_pagination_urls(soup: BeautifulSoup, page_url: str) -> list[str]:
    """Extrai links de paginação do portal clássico da FAPEC (/concurso/id/200/p/N/... ou /concurso/p/N/...)."""
    parsed_base = urlparse(page_url)
    base_prefix = re.sub(r"/p/\d+/?$", "", parsed_base.path.rstrip("/"))
    pages: dict[int, str] = {}

    for anchor in soup.find_all("a", href=True):
        href = str(anchor["href"]).strip()
        if not href or href.startswith("#") or href.startswith("javascript:"):
            continue
        full_url = urljoin(page_url, href)
        parsed = urlparse(full_url)
        if parsed.netloc.lower() != parsed_base.netloc.lower():
            continue
        match = re.search(rf"^{re.escape(base_prefix)}/p/(\d+)/?$", parsed.path.rstrip("/"))
        if match:
            page_num = int(match.group(1))
            if page_num >= 1:
                pages[page_num] = full_url

    return [pages[n] for n in sorted(pages)]


def parse_fapec_concursos_list(html: str, base_url: str) -> list[dict[str, Any]]:
    """Extrai links de editais/concursos publicados nos portais oficiais da FAPEC-MS."""
    soup = BeautifulSoup(html, "lxml")
    seen_urls: set[str] = set()
    concursos: list[dict[str, Any]] = []

    for anchor in soup.find_all("a", href=True):
        href = str(anchor["href"]).strip()
        if not href or href.startswith("#") or href.startswith("javascript:"):
            continue
        full_url = urljoin(base_url, href)
        parsed = urlparse(full_url)
        host = parsed.netloc.lower()

        # Mantém apenas domínios oficiais da FAPEC-MS (exclui portal.fapec.org.br de AL)
        if "fundacaofapec.org.br" not in host:
            continue

        path_norm = parsed.path.rstrip("/").lower()

        # Ignora links de paginação, notícias, arquivos institucionais e rotas genéricas
        if re.search(r"/p/\d+$", path_norm):
            continue
        if path_norm in ("", "/concurso", "/concursos", "/edital", "/index.php"):
            continue
        if any(
            skip in path_norm
            for skip in (
                "/contato",
                "/sobre",
                "/noticia",
                "/noticias",
                "/transparencia",
                "/politica",
                "/login",
                "/cadastro",
                "/sic",
                "/pagina/",
                "/edital/index/",
                "/concurso/id/",
            )
        ):
            continue
        if any(path_norm.endswith(ext) for ext in (".pdf", ".jpg", ".png")):
            continue

        # Aceita rotas reais de página de concurso/edital:
        # 1. Portal clássico: /concurso/visualizar/id/<ID>/...
        # 2. Portal novo: /edital/ver/<ID>
        # 3. Fallback compatível com /concurso/<slug>
        is_classic_detail = "/concurso/visualizar/id/" in path_norm
        is_new_portal_detail = "/edital/ver/" in path_norm
        is_generic_contest = path_norm.startswith("/concurso/") and len(path_norm) > len("/concurso/")

        if not (is_classic_detail or is_new_portal_detail or is_generic_contest):
            continue

        text = decode_fapec_text(anchor.get_text(" ", strip=True))
        if not text or normalize_text(text) in (
            "home",
            "inicio",
            "concursos",
            "editais",
            "saiba mais",
            "mais detalhes",
            "inscricoes abertas",
        ):
            card = anchor.find_parent(["article", "li", "tr"]) or anchor.find_parent(
                "div", class_=lambda c: c and any(k in c for k in ("card", "item", "box"))
            )
            title = decode_fapec_text(card.get_text(" ", strip=True)) if card else text
        else:
            title = text

        # Remove metadados de rodapé dos cards ("Modalidade: ... Situação: ... Início: DD/MM/AAAA")
        # para não sobrescrever o ano real do concurso com datas de migração/publicação do portal.
        title = re.split(
            r"\b(?:Modalidade|Situa[çc][ãa]o|In[íi]cio|Fim)\s*:",
            title,
            maxsplit=1,
            flags=re.IGNORECASE,
        )[0].strip() or title

        if full_url in seen_urls:
            continue

        seen_urls.add(full_url)
        concursos.append(
            {
                "title": title[:200],
                "url": full_url,
                "ano": _infer_year(title, full_url),
                "orgao": _infer_orgao(title),
            }
        )

    return concursos


def _extract_pdf_entries(soup: BeautifulSoup, page_url: str) -> list[tuple[str, str]]:
    """Extrai pares (pdf_url, label_contextual) suportando tanto o portal clássico quanto o portal novo."""
    entries: list[tuple[str, str]] = []
    seen_pdfs: set[str] = set()

    for anchor in soup.find_all("a", href=True):
        href = str(anchor["href"]).strip()
        if not href:
            continue
        full_url = urljoin(page_url, href)
        lower_url = full_url.lower()
        if ".pdf" not in lower_url:
            continue
        if any(lower_url.endswith(bad) for bad in IGNORED_PDF_FILENAMES):
            continue
        if full_url in seen_pdfs:
            continue
        seen_pdfs.add(full_url)

        label = decode_fapec_text(anchor.get_text(" ", strip=True))
        # No portal novo (portal.concurso.fundacaofapec.org.br/edital/ver/*),
        # o texto do <a> é apenas "DOWNLOAD" e o título fica no <p> dentro de .list-group-item / .row
        if not label or normalize_text(label) in ("download", "baixar", "pdf", "visualizar", "ver"):
            container = (
                anchor.find_parent("div", class_="list-group-item")
                or anchor.find_parent("tr")
                or anchor.find_parent("div", class_="row")
                or anchor.find_parent("li")
            )
            if container:
                p_tag = container.find("p")
                raw_ctx = (
                    p_tag.get_text(" ", strip=True)
                    if p_tag
                    else container.get_text(" ", strip=True)
                )
                label = decode_fapec_text(raw_ctx)

        entries.append((full_url, label))

    return entries


def parse_fapec_concurso_page(
    html: str,
    page_url: str,
    contest_meta: dict[str, Any],
) -> list[ExamItem]:
    """Extrai e pareia cadernos de prova (.pdf) e gabaritos definitivos de uma página de edital."""
    soup = BeautifulSoup(html, "lxml")

    page_title = contest_meta.get("title") or ""
    h1 = soup.find("h1")
    h4 = soup.find("h4")
    if h1 and h1.get_text(strip=True):
        page_title = decode_fapec_text(h1.get_text(" ", strip=True))
    elif h4 and h4.get_text(strip=True):
        page_title = re.sub(
            r"^VER\s+EDITAL\s*",
            "",
            decode_fapec_text(h4.get_text(" ", strip=True)),
            flags=re.IGNORECASE,
        )

    # Prioriza o ano explícito no título real da página (<h1>/<h4>) e na URL antes do resumo do card
    ano = (
        _infer_year(page_title, page_url)
        or contest_meta.get("ano")
        or _infer_year(soup.get_text(" ", strip=True)[:3000])
    )
    if ano is None:
        return []

    orgao = _infer_orgao(page_title) if page_title else (contest_meta.get("orgao") or "FAPEC-MS")

    pdf_links = _extract_pdf_entries(soup, page_url)

    gabaritos: list[tuple[int, str, str]] = []
    provas: list[tuple[str, str]] = []

    for pdf_url, label in pdf_links:
        gab_score = _score_gabarito(pdf_url, label)
        if gab_score >= 0:
            gabaritos.append((gab_score, pdf_url, label))
        elif _is_probable_exam_pdf(pdf_url, label):
            provas.append((pdf_url, label))

    if not provas:
        return []

    gabaritos.sort(key=lambda item: item[0], reverse=True)
    default_gabarito_url = gabaritos[0][1] if gabaritos else None

    exams: list[ExamItem] = []
    for prova_url, label in provas:
        cargo = _clean_cargo_from_link(label, prova_url)
        cargo_tokens = {
            tok for tok in normalize_text(cargo).split() if len(tok) >= 4
        }

        # Tenta parear gabarito específico do cargo; caso não haja, usa o gabarito definitivo geral
        matched_gab_url = default_gabarito_url
        best_match_score = -1
        for base_score, gab_url, gab_label in gabaritos:
            gab_norm = normalize_text(f"{gab_label} {gab_url}")
            overlap = sum(1 for tok in cargo_tokens if tok in gab_norm)
            if overlap > 0:
                total_score = base_score + overlap * 20
                if total_score > best_match_score:
                    best_match_score = total_score
                    matched_gab_url = gab_url

        try:
            exams.append(
                ExamItem(
                    titulo_cargo=cargo,
                    ano=ano,
                    orgao=orgao,
                    organizadora="FAPEC",
                    source_url=page_url,
                    source="fapec",
                    prova_pdf_url=prova_url,
                    gabarito_pdf_url=matched_gab_url,
                )
            )
        except Exception as exc:
            logger.debug("Item FAPEC ignorado na validação: %s", exc)

    return exams


def parse_ufgd_cpta_page(
    cpta_html: str,
    cpta_url: str,
    provas_anteriores_html: Optional[str] = None,
    provas_anteriores_url: Optional[str] = None,
) -> list[ExamItem]:
    """Extrai caderno compilado e gabarito definitivo de CPTA da UFGD organizados pela FAPEC.

    Só retorna registros se a página oficial confirmar explicitamente a banca FAPEC.
    """
    soup = BeautifulSoup(cpta_html, "lxml")
    full_text_norm = normalize_text(cpta_html)
    if "fapec" not in full_text_norm:
        return []

    ano = _infer_year(cpta_url) or _infer_year(soup.get_text(" ", strip=True)[:2000])
    if ano is None:
        return []

    # Procura gabarito definitivo na própria página do CPTA
    gabaritos: list[tuple[int, str]] = []
    for anchor in soup.find_all("a", href=True):
        href = urljoin(cpta_url, str(anchor["href"]).strip())
        if ".pdf" not in href.lower():
            continue
        row = anchor.find_parent(["tr", "li", "p"])
        ctx = decode_fapec_text(
            row.get_text(" ", strip=True) if row else anchor.get_text(" ", strip=True)
        )
        score = _score_gabarito(unquote(href), ctx)
        if score >= 0:
            gabaritos.append((score, href))

    gabaritos.sort(key=lambda x: x[0], reverse=True)
    gabarito_url = gabaritos[0][1] if gabaritos else None

    # Procura o PDF compilado do ano na página 'Provas Anteriores'
    prova_url: Optional[str] = None
    if provas_anteriores_html and provas_anteriores_url:
        pa_soup = BeautifulSoup(provas_anteriores_html, "lxml")
        for anchor in pa_soup.find_all("a", href=True):
            href = urljoin(provas_anteriores_url, str(anchor["href"]).strip())
            if ".pdf" not in href.lower():
                continue
            filename_norm = normalize_text(unquote(urlparse(href).path.rsplit("/", 1)[-1]))
            if str(ano) in filename_norm and ("prova" in filename_norm or "cpta" in filename_norm):
                prova_url = href
                break

    if not prova_url:
        return []

    return [
        ExamItem(
            titulo_cargo=f"CPTA {ano} - Caderno Compilado de Provas (inclui Tecnologia da Informação)",
            ano=ano,
            orgao="UFGD",
            organizadora="FAPEC",
            source_url=cpta_url,
            source="fapec",
            prova_pdf_url=prova_url,
            gabarito_pdf_url=gabarito_url,
        )
    ]


class FapecPortalDiscovery:
    """Crawler dos portais oficiais da FAPEC-MS (clássico, gestor de editais e acervo UFGD/FAPEC)."""

    def __init__(
        self,
        config: ScraperConfig,
        client: Optional[httpx.Client] = None,
    ) -> None:
        self.config = config
        self._external_client = client is not None
        self.client = client or self._create_http_client()

    def close(self) -> None:
        if not self._external_client:
            self.client.close()

    def __enter__(self) -> "FapecPortalDiscovery":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def _create_http_client(self) -> httpx.Client:
        return httpx.Client(
            http2=True,
            timeout=httpx.Timeout(self.config.http_timeout_seg),
            headers=DEFAULT_HEADERS,
            follow_redirects=True,
        )

    def _sleep_politely(self, cap_seconds: Optional[float] = None) -> None:
        low, high = self.config.delay_entre_requisicoes_seg
        if cap_seconds is not None:
            low = min(low, cap_seconds * 0.5)
            high = min(high, cap_seconds)
        if high > 0:
            time.sleep(random.uniform(low, high))

    @retry(
        retry=retry_if_exception_type((httpx.RequestError, RetryableFapecError)),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1.5, min=2, max=15),
        reraise=True,
    )
    def _fetch_html(self, url: str, client: Optional[httpx.Client] = None) -> str:
        active_client = client or self.client
        response = active_client.get(url)
        if response.status_code in (429, 500, 502, 503, 504):
            raise RetryableFapecError(f"HTTP {response.status_code} ao acessar {url}")
        response.raise_for_status()
        return response.text

    def _crawl_portal_listing(
        self,
        start_url: str,
        max_pages: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        """Varre todas as páginas de listagem do portal oficial da FAPEC."""
        visited: set[str] = set()
        queue: deque[str] = deque([start_url])
        concursos_by_url: dict[str, dict[str, Any]] = {}

        while queue:
            if max_pages is not None and len(visited) >= max_pages:
                break

            current_url = queue.popleft()
            if current_url in visited:
                continue

            if visited:
                self._sleep_politely(cap_seconds=0.35)

            logger.info("Consultando listagem FAPEC: %s", current_url)
            try:
                html = self._fetch_html(current_url)
            except Exception as exc:
                logger.warning("Não foi possível acessar %s: %s", current_url, exc)
                visited.add(current_url)
                continue

            visited.add(current_url)
            soup = BeautifulSoup(html, "lxml")

            for contest in parse_fapec_concursos_list(html, current_url):
                concursos_by_url.setdefault(contest["url"], contest)

            for next_page in _extract_fapec_pagination_urls(soup, current_url):
                if next_page not in visited and next_page not in queue:
                    queue.append(next_page)

        return list(concursos_by_url.values())

    def _discover_ufgd_cpta(self, all_areas: bool) -> list[ExamItem]:
        """Coleta cadernos compilados oficiais da UFGD para editais CPTA realizados pela FAPEC."""
        if not self.config.ufgd_cpta_urls:
            return []

        items: list[ExamItem] = []
        provas_cache: dict[str, str] = {}

        for cpta_url in self.config.ufgd_cpta_urls:
            logger.info("Consultando acervo oficial UFGD/FAPEC: %s", cpta_url)
            try:
                cpta_html = self._fetch_html(cpta_url)
            except Exception as exc:
                logger.warning("Falha ao acessar %s: %s", cpta_url, exc)
                continue

            soup = BeautifulSoup(cpta_html, "lxml")
            pa_link = soup.find("a", href=re.compile(r"provas-anteriores", re.IGNORECASE))
            pa_url = urljoin(cpta_url, str(pa_link["href"])) if pa_link and pa_link.get("href") else None

            pa_html: Optional[str] = None
            if pa_url:
                if pa_url not in provas_cache:
                    try:
                        provas_cache[pa_url] = self._fetch_html(pa_url)
                    except Exception as exc:
                        logger.warning("Falha ao acessar %s: %s", pa_url, exc)
                pa_html = provas_cache.get(pa_url)

            for item in parse_ufgd_cpta_page(cpta_html, cpta_url, pa_html, pa_url):
                if item.matches_scope(self.config, all_areas=all_areas):
                    items.append(item)

        return items

    def discover(
        self,
        all_areas: bool = False,
        max_contests: Optional[int] = None,
        max_listing_pages: Optional[int] = None,
    ) -> list[ExamItem]:
        """Varre o portal oficial FAPEC-MS, o gestor de editais e acervos oficiais UFGD/FAPEC."""
        portal_roots = [
            url
            for url in (self.config.fapec_portal_url, self.config.fapec_gestor_url)
            if url
        ]
        concursos_by_url: dict[str, dict[str, Any]] = {}

        for root_url in portal_roots:
            for contest in self._crawl_portal_listing(root_url, max_pages=max_listing_pages):
                title_norm = normalize_text(contest["title"])
                # Ignora vestibulares/PASSE (não são concursos públicos de cargos)
                if any(skip in title_norm for skip in ("vestibular", "passe/ufms", "passe ufms")):
                    continue
                if contest["ano"] is not None and contest["ano"] < self.config.ano_minimo:
                    continue
                concursos_by_url.setdefault(contest["url"], contest)

        filtered_by_id: dict[str, ExamItem] = {}
        contests_list = list(concursos_by_url.values())
        if max_contests is not None:
            contests_list = contests_list[:max_contests]

        total_contests = len(contests_list)
        logger.info(
            "Inspecionando %d páginas de concursos/editais oficiais da FAPEC...",
            total_contests,
        )

        def _collect_from_contest(
            contest: dict[str, Any],
            client: httpx.Client,
        ) -> list[ExamItem]:
            try:
                html = self._fetch_html(contest["url"], client=client)
            except Exception as exc:
                logger.warning("Falha ao carregar edital %s: %s", contest["url"], exc)
                return []

            items = parse_fapec_concurso_page(html, contest["url"], contest)
            return [
                item
                for item in items
                if item.matches_scope(self.config, all_areas=all_areas)
            ]

        def _log_progress(done: int) -> None:
            if done == total_contests or done % 10 == 0:
                logger.info(
                    "Progresso FAPEC: %d/%d páginas inspecionadas (%d provas elegíveis).",
                    done,
                    total_contests,
                    len(filtered_by_id),
                )

        if self._external_client is not None or total_contests <= 1:
            for idx, contest in enumerate(contests_list, start=1):
                if idx > 1:
                    self._sleep_politely(cap_seconds=0.25)
                for item in _collect_from_contest(contest, self.client):
                    filtered_by_id.setdefault(item.exam_id, item)
                _log_progress(idx)
        else:
            thread_local = threading.local()
            thread_clients: list[httpx.Client] = []
            clients_lock = threading.Lock()

            def _worker(contest: dict[str, Any]) -> list[ExamItem]:
                local_client = getattr(thread_local, "client", None)
                if local_client is None:
                    local_client = self._create_http_client()
                    thread_local.client = local_client
                    with clients_lock:
                        thread_clients.append(local_client)
                return _collect_from_contest(contest, local_client)

            max_workers = min(4, total_contests)
            executor = ThreadPoolExecutor(max_workers=max_workers)
            interrupted = False
            try:
                futures = [executor.submit(_worker, contest) for contest in contests_list]
                for done, future in enumerate(as_completed(futures), start=1):
                    for item in future.result():
                        filtered_by_id.setdefault(item.exam_id, item)
                    _log_progress(done)
            except BaseException:
                interrupted = True
                executor.shutdown(wait=False, cancel_futures=True)
                raise
            finally:
                if not interrupted:
                    executor.shutdown(wait=True)
                for local_client in thread_clients:
                    local_client.close()

        for item in self._discover_ufgd_cpta(all_areas=all_areas):
            filtered_by_id.setdefault(item.exam_id, item)

        results = sorted(
            filtered_by_id.values(),
            key=lambda x: (-x.ano, x.exam_id),
        )
        logger.info(
            "Descoberta FAPEC oficial concluída: %d provas elegíveis encontradas.",
            len(results),
        )
        return results
