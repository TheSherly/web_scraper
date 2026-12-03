"""Crawler das tabelas paginadas de provas do PCI Concursos."""

from __future__ import annotations

import logging
import random
import re
import time
from collections import deque
from typing import Optional
from urllib.parse import parse_qs, urljoin, urlparse

import httpx
from bs4 import BeautifulSoup, Tag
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


class RetryableHTTPError(Exception):
    """Erro HTTP transitório elegível para retentativa (429 ou 5xx)."""


def _extract_year(text: str) -> Optional[int]:
    match = re.search(r"\b(19\d{2}|20\d{2})\b", text)
    if not match:
        return None
    return int(match.group(1))


def _extract_row_url(row: Tag, link_tag: Optional[Tag], base_url: str) -> Optional[str]:
    if link_tag and link_tag.get("href"):
        return urljoin(base_url, str(link_tag["href"]).strip())

    for attr in ("data-url", "data-href"):
        if row.get(attr):
            return urljoin(base_url, str(row[attr]).strip())

    onclick = str(row.get("onclick") or "")
    match = re.search(r"['\"](https?://[^'\"]+|/provas/download/[^'\"]+)['\"]", onclick)
    if match:
        return urljoin(base_url, match.group(1))

    return None


def _detect_column_indices(table: Tag) -> dict[str, int]:
    """Identifica dinamicamente os índices das colunas Prova, Ano, Órgão e Organizadora."""
    mapping = {"prova": 0, "ano": 1, "orgao": 2, "organizadora": 3}
    header_row = table.find("tr")
    if not header_row:
        return mapping

    headers = header_row.find_all(["th", "td"])
    if not headers:
        return mapping

    normalized_headers = [normalize_text(h.get_text(" ", strip=True)) for h in headers]
    if not any(
        any(k in h for k in ("prova", "ano", "orgao", "organizadora", "banca"))
        for h in normalized_headers
    ):
        return mapping

    found: dict[str, int] = {}
    for idx, text in enumerate(normalized_headers):
        if "prova" in text or "cargo" in text:
            found["prova"] = idx
        elif text == "ano" or "ano" in text:
            found["ano"] = idx
        elif "orgao" in text or "instituicao" in text:
            found["orgao"] = idx
        elif "organizadora" in text or "banca" in text:
            found["organizadora"] = idx

    if len(found) >= 3:
        mapping.update(found)
    return mapping


def _extract_pagination_urls(soup: BeautifulSoup, listing_base_url: str) -> list[str]:
    """Extrai URLs de paginação (páginas 2..N) pertencentes à listagem atual."""
    parsed_base = urlparse(listing_base_url)
    base_path = parsed_base.path.rstrip("/")
    # Remove possível sufixo numérico de página (ex.: /provas/fapec/2 -> /provas/fapec)
    root_path = re.sub(r"/\d+$", "", base_path)

    discovered: dict[int, str] = {}
    extra_urls: list[str] = []

    for anchor in soup.find_all("a", href=True):
        href = str(anchor["href"]).strip()
        if not href or href.startswith("#") or href.startswith("javascript:"):
            continue
        full_url = urljoin(listing_base_url, href)
        parsed = urlparse(full_url)
        if parsed.netloc != parsed_base.netloc:
            continue

        path = parsed.path.rstrip("/")
        # Padrão 1: /provas/fapec/2
        page_match = re.fullmatch(rf"{re.escape(root_path)}/(\d+)", path)
        if page_match:
            page_num = int(page_match.group(1))
            if page_num >= 1:
                discovered[page_num] = f"{parsed.scheme}://{parsed.netloc}{path}"
            continue

        # Padrão 2: ?page=2 ou ?pagina=2 no mesmo path
        if path == root_path and parsed.query:
            qs = parse_qs(parsed.query)
            for key in ("page", "pagina", "p"):
                if key in qs and qs[key][0].isdigit():
                    page_num = int(qs[key][0])
                    if page_num >= 1:
                        discovered[page_num] = full_url
                    break

        # Padrão 3: rel="next" ou texto indicando próxima página
        rel = anchor.get("rel") or []
        text_norm = normalize_text(anchor.get_text(" ", strip=True))
        if (
            "next" in rel
            or text_norm in ("proxima", "proximo", "next", ">", ">>")
        ) and path.startswith(root_path):
            extra_urls.append(full_url)

    ordered = [discovered[num] for num in sorted(discovered)]
    for url in extra_urls:
        if url not in ordered:
            ordered.append(url)
    return ordered


def parse_pci_listing_html(
    html: str,
    page_url: str,
) -> tuple[list[ExamItem], list[str]]:
    """Faz o parsing de uma página de listagem do PCI Concursos.

    Retorna:
        (lista_de_exames, lista_de_urls_de_paginacao)
    """
    soup = BeautifulSoup(html, "lxml")
    exams: list[ExamItem] = []

    tables = soup.find_all("table")
    candidate_tables = [
        t for t in tables if t.get("id") in ("lista_provas", "provas")
    ] or tables

    for table in candidate_tables:
        col_idx = _detect_column_indices(table)
        required_cols = max(col_idx.values()) + 1

        for row in table.find_all("tr"):
            cells = row.find_all("td")
            if len(cells) < required_cols:
                continue

            prova_cell = cells[col_idx["prova"]]
            ano_cell = cells[col_idx["ano"]]
            orgao_cell = cells[col_idx["orgao"]]
            org_cell = cells[col_idx["organizadora"]]

            link_tag = prova_cell.find("a", href=True) or row.find(
                "a", href=re.compile(r"/provas/download/")
            )
            source_url = _extract_row_url(row, link_tag, page_url)
            if not source_url:
                continue

            titulo_cargo = (
                link_tag.get_text(" ", strip=True)
                if link_tag
                else prova_cell.get_text(" ", strip=True)
            )
            ano = _extract_year(ano_cell.get_text(" ", strip=True))
            orgao = orgao_cell.get_text(" ", strip=True)
            organizadora = org_cell.get_text(" ", strip=True)

            if not titulo_cargo or ano is None or not orgao or not organizadora:
                continue

            try:
                exams.append(
                    ExamItem(
                        titulo_cargo=titulo_cargo,
                        ano=ano,
                        orgao=orgao,
                        organizadora=organizadora,
                        source_url=source_url,
                        source="pci",
                    )
                )
            except Exception as exc:
                logger.debug("Linha ignorada por validação Pydantic: %s", exc)

    pagination_urls = _extract_pagination_urls(soup, page_url)
    return exams, pagination_urls


class PciConcursosDiscovery:
    """Crawler paginado para descobrir provas da FAPEC no PCI Concursos."""

    def __init__(
        self,
        config: ScraperConfig,
        client: Optional[httpx.Client] = None,
    ) -> None:
        self.config = config
        self._external_client = client is not None
        self.client = client or httpx.Client(
            http2=True,
            timeout=httpx.Timeout(config.http_timeout_seg),
            headers=DEFAULT_HEADERS,
            follow_redirects=True,
        )

    def close(self) -> None:
        if not self._external_client:
            self.client.close()

    def __enter__(self) -> "PciConcursosDiscovery":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def _sleep_politely(self) -> None:
        low, high = self.config.delay_entre_requisicoes_seg
        if high > 0:
            time.sleep(random.uniform(low, high))

    @retry(
        retry=retry_if_exception_type((httpx.RequestError, RetryableHTTPError)),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1.5, min=2, max=15),
        reraise=True,
    )
    def _fetch_html(self, url: str) -> str:
        response = self.client.get(url)
        if response.status_code in (429, 500, 502, 503, 504):
            raise RetryableHTTPError(f"HTTP {response.status_code} ao acessar {url}")
        response.raise_for_status()
        return response.text

    def crawl_listing(
        self,
        start_url: str,
        max_pages: Optional[int] = None,
    ) -> list[ExamItem]:
        """Varre todas as páginas de uma listagem do PCI Concursos."""
        visited: set[str] = set()
        queue: deque[str] = deque([start_url.rstrip("/")])
        all_items: list[ExamItem] = []

        while queue:
            if max_pages is not None and len(visited) >= max_pages:
                break

            current_url = queue.popleft()
            normalized_url = current_url.rstrip("/")
            if normalized_url in visited:
                continue

            if visited:
                self._sleep_politely()

            logger.info("Varrendo listagem PCI: %s", current_url)
            try:
                html = self._fetch_html(current_url)
            except Exception as exc:
                logger.warning("Falha ao acessar %s: %s", current_url, exc)
                visited.add(normalized_url)
                continue

            visited.add(normalized_url)
            page_items, next_pages = parse_pci_listing_html(html, current_url)
            logger.debug(
                "Encontrados %d registros brutos em %s", len(page_items), current_url
            )
            all_items.extend(page_items)

            for next_url in next_pages:
                norm_next = next_url.rstrip("/")
                if norm_next not in visited and norm_next not in queue:
                    queue.append(norm_next)

        return all_items

    def discover(
        self,
        all_areas: bool = False,
        max_pages_per_url: Optional[int] = None,
    ) -> list[ExamItem]:
        """Executa a descoberta nas URLs configuradas e aplica filtro estrito de escopo."""
        filtered_by_id: dict[str, ExamItem] = {}

        for listing_url in self.config.pci_urls:
            raw_items = self.crawl_listing(listing_url, max_pages=max_pages_per_url)
            for item in raw_items:
                if not item.matches_scope(self.config, all_areas=all_areas):
                    continue
                if item.exam_id not in filtered_by_id:
                    filtered_by_id[item.exam_id] = item

        results = sorted(
            filtered_by_id.values(),
            key=lambda x: (-x.ano, x.exam_id),
        )
        logger.info(
            "Descoberta PCI concluída: %d provas elegíveis encontradas.",
            len(results),
        )
        return results
