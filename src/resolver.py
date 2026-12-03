"""Resolução de links diretos de PDF via Playwright com contexto persistente."""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urljoin, urlparse

from src.models import ResolvedLinks, ScraperConfig, normalize_text

logger = logging.getLogger(__name__)

NON_EXAM_KEYWORDS = (
    "edital",
    "retificacao",
    "resultado",
    "homologacao",
    "convocacao",
    "inscricao",
    "cronograma",
    "manual",
    "recurso",
    "comunicado",
)

CHALLENGE_SELECTORS = (
    'iframe[src*="turnstile"]',
    'iframe[src*="challenges.cloudflare.com"]',
    'iframe[src*="recaptcha"]',
    'iframe[src*="hcaptcha"]',
    ".cf-turnstile",
    ".g-recaptcha",
    ".h-captcha",
    "#cf-challenge-running",
)


class VerificationRequiredError(RuntimeError):
    """Lançada quando uma verificação interativa exige execução com --headful."""


def _is_pdf_candidate(url: str, text: str) -> bool:
    """Identifica links que apontam para arquivos PDF ou botões explícitos de download."""
    lower_url = url.lower()
    parsed = urlparse(lower_url)
    if parsed.path.endswith(".pdf") or ".pdf?" in lower_url:
        return True
    norm_text = normalize_text(text)
    if ".pdf" in norm_text:
        return True
    return False


def _score_gabarito_link(url: str, text: str) -> int:
    combined = normalize_text(f"{text} {url}")
    if "gabarito" not in combined:
        return -1
    if "definitivo" in combined or "pos recurso" in combined or "final" in combined:
        return 100
    if "oficial" in combined:
        return 75
    if "preliminar" in combined or "provisorio" in combined:
        return 30
    return 50


def _score_prova_link(url: str, text: str, cargo_title: str = "") -> int:
    combined = normalize_text(f"{text} {url}")
    if "gabarito" in combined:
        return -1

    score = 10
    if any(
        re.search(rf"(?<![a-z0-9]){re.escape(bad)}(?![a-z0-9])", combined)
        for bad in NON_EXAM_KEYWORDS
    ):
        score -= 50

    if "prova" in combined or "caderno" in combined:
        score += 25

    if cargo_title:
        cargo_tokens = {
            tok for tok in normalize_text(cargo_title).split() if len(tok) >= 4
        }
        overlap = sum(1 for tok in cargo_tokens if tok in combined)
        score += overlap * 15

    return score


def classify_pdf_links(
    links: list[tuple[str, str]],
    cargo_title: str = "",
) -> tuple[Optional[str], Optional[str]]:
    """Classifica links coletados da página em (prova_pdf_url, gabarito_pdf_url).

    Prioriza gabarito definitivo sobre preliminar e caderno de prova correspondente ao cargo.
    """
    unique_candidates: list[tuple[str, str]] = []
    seen: set[str] = set()
    for url, text in links:
        if not url or url in seen:
            continue
        if not _is_pdf_candidate(url, text):
            continue
        seen.add(url)
        unique_candidates.append((url, text))

    gabaritos: list[tuple[int, str]] = []
    provas: list[tuple[int, str]] = []

    for url, text in unique_candidates:
        gab_score = _score_gabarito_link(url, text)
        if gab_score >= 0:
            gabaritos.append((gab_score, url))
        else:
            prova_score = _score_prova_link(url, text, cargo_title=cargo_title)
            provas.append((prova_score, url))

    gabarito_url: Optional[str] = None
    if gabaritos:
        gabaritos.sort(key=lambda item: item[0], reverse=True)
        gabarito_url = gabaritos[0][1]

    prova_url: Optional[str] = None
    if provas:
        provas.sort(key=lambda item: item[0], reverse=True)
        # Aceita o melhor candidato se não for claramente um edital/resultado negativo,
        # ou como último recurso se for o único PDF não-gabarito disponível.
        best_score, best_url = provas[0]
        if best_score > 0 or len(provas) == 1:
            prova_url = best_url

    return prova_url, gabarito_url


class PlaywrightLinkResolver:
    """Resolve links reais de download usando Playwright com perfil persistente."""

    def __init__(
        self,
        config: ScraperConfig,
        headful: bool = False,
        input_fn: Callable[[str], str] = input,
    ) -> None:
        self.config = config
        self.headful = headful
        self.input_fn = input_fn
        self._playwright: Any = None
        self._context: Any = None
        self._page: Any = None

    def start(self) -> None:
        if self._context is not None:
            return

        from playwright.sync_api import sync_playwright

        profile_dir = Path(self.config.browser_profile_dir)
        profile_dir.mkdir(parents=True, exist_ok=True)

        self._playwright = sync_playwright().start()
        self._context = self._playwright.chromium.launch_persistent_context(
            user_data_dir=str(profile_dir.resolve()),
            headless=not self.headful,
            accept_downloads=False,
            locale="pt-BR",
        )
        self._page = (
            self._context.pages[0]
            if self._context.pages
            else self._context.new_page()
        )
        self._page.set_default_timeout(self.config.playwright_timeout_ms)

    def close(self) -> None:
        if self._context is not None:
            try:
                self._context.close()
            finally:
                self._context = None
                self._page = None
        if self._playwright is not None:
            try:
                self._playwright.stop()
            finally:
                self._playwright = None

    def __enter__(self) -> "PlaywrightLinkResolver":
        self.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def _collect_page_links(self, page: Any) -> list[tuple[str, str]]:
        """Coleta todos os links relevantes (<a> e atributos data-url) da página."""
        raw_links: list[dict[str, str]] = page.evaluate(
            """() => {
                const items = [];
                for (const a of document.querySelectorAll('a[href]')) {
                    items.push({
                        href: a.getAttribute('href') || '',
                        text: (a.innerText || a.textContent || '').trim()
                    });
                }
                for (const el of document.querySelectorAll('[data-url], [data-href]')) {
                    const href = el.getAttribute('data-url') || el.getAttribute('data-href') || '';
                    if (href) {
                        items.push({
                            href,
                            text: (el.innerText || el.textContent || '').trim()
                        });
                    }
                }
                return items;
            }"""
        )

        current_url = page.url
        resolved: list[tuple[str, str]] = []
        for entry in raw_links:
            href = entry.get("href", "").strip()
            if not href or href.startswith("#") or href.startswith("javascript:"):
                continue
            resolved.append((urljoin(current_url, href), entry.get("text", "")))
        return resolved

    def _has_verification_challenge(self, page: Any) -> bool:
        """Detecta presença de desafio interativo de verificação (sem tentar resolvê-lo)."""
        for selector in CHALLENGE_SELECTORS:
            try:
                if page.locator(selector).count() > 0:
                    return True
            except Exception:
                continue

        try:
            body_text = normalize_text(page.inner_text("body")[:2000])
            if any(
                phrase in body_text
                for phrase in (
                    "verifique que voce e humano",
                    "verify you are human",
                    "checking your browser",
                    "nao sou um robo",
                    "verificacao de seguranca",
                )
            ):
                return True
        except Exception:
            pass

        return False

    def resolve(self, download_page_url: str, cargo_title: str = "") -> ResolvedLinks:
        """Navega até a página de download e extrai URLs reais de prova e gabarito."""
        self.start()
        assert self._page is not None and self._context is not None
        page = self._page

        logger.info("Resolvendo links PDF em: %s", download_page_url)
        page.goto(download_page_url, wait_until="domcontentloaded")

        # Aguarda brevemente o carregamento de links .pdf já disponíveis na página
        try:
            page.wait_for_selector('a[href$=".pdf"], a[href*=".pdf?"]', timeout=5000)
        except Exception:
            pass

        links = self._collect_page_links(page)
        prova_url, gabarito_url = classify_pdf_links(links, cargo_title=cargo_title)

        if not prova_url:
            has_challenge = self._has_verification_challenge(page)
            if self.headful:
                prompt_msg = (
                    "\n[AÇÃO MANUAL NECESSÁRIA] "
                    + (
                        "Verificação de segurança detectada"
                        if has_challenge
                        else "Links de PDF ainda não apareceram"
                    )
                    + f" em:\n  {download_page_url}\n"
                    "Resolva a verificação / aguarde o carregamento no navegador e "
                    "pressione ENTER para continuar..."
                )
                self.input_fn(prompt_msg)
                links = self._collect_page_links(page)
                prova_url, gabarito_url = classify_pdf_links(
                    links, cargo_title=cargo_title
                )
            elif has_challenge:
                raise VerificationRequiredError(
                    f"Verificação interativa detectada em {download_page_url}. "
                    "Execute novamente com --headful para resolver no navegador."
                )

        cookies = self._context.cookies()
        user_agent = page.evaluate("() => navigator.userAgent")

        return ResolvedLinks(
            prova_pdf_url=prova_url,
            gabarito_pdf_url=gabarito_url,
            cookies=cookies,
            user_agent=user_agent,
        )
