"""Modelos Pydantic, normalização de texto/slugs e regras de filtragem."""

from __future__ import annotations

import re
import unicodedata
from enum import Enum
from pathlib import Path
from typing import Any, Literal, Optional

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator


def normalize_text(text: str) -> str:
    """Remove acentos, converte para minúsculas e normaliza espaços."""
    if not text:
        return ""
    decomposed = unicodedata.normalize("NFKD", text)
    ascii_text = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", ascii_text).strip().lower()


def slugify(text: str) -> str:
    """Converte uma string em slug seguro para nomes de arquivos e IDs."""
    normalized = normalize_text(text)
    slug = re.sub(r"[^a-z0-9]+", "_", normalized)
    return slug.strip("_")


def build_exam_id(ano: int, orgao: str, titulo_cargo: str) -> str:
    """Gera exam_id determinístico: <ano>_<orgao_slug>_<cargo_slug>."""
    orgao_slug = slugify(orgao) or "desconhecido"
    cargo_slug = slugify(titulo_cargo) or "cargo"
    return f"{ano}_{orgao_slug}_{cargo_slug}"


class ExamStatus(str, Enum):
    PENDING = "PENDING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    MISSING_GABARITO = "MISSING_GABARITO"


class ScraperConfig(BaseModel):
    organizador_exato: str = "FAPEC"
    ano_minimo: int = 2018
    keywords_cargo: list[str] = Field(
        default_factory=lambda: [
            "tecnologia da informação",
            "informática",
            "analista de ti",
            "técnico em ti",
            "técnico de ti",
            "desenvolvimento de software",
            "redes",
            "suporte",
        ]
    )
    delay_entre_requisicoes_seg: tuple[float, float] = (1.5, 3.5)
    pci_urls: list[str] = Field(
        default_factory=lambda: [
            "https://www.pciconcursos.com.br/provas/fapec",
            "https://www.pciconcursos.com.br/provas/ufms",
        ]
    )
    fapec_portal_url: str = "https://fundacaofapec.org.br/concurso/id/200/?concurso.html"
    fapec_gestor_url: str = "https://portal.concurso.fundacaofapec.org.br/edital"
    ufgd_cpta_urls: list[str] = Field(
        default_factory=lambda: [
            "https://www.ufgd.edu.br/vestibular/tecnico-administrativo-em-educacao-cpta/cpta-2024"
        ]
    )
    data_dir: Path = Path("data")
    db_path: Path = Path("data/state.db")
    downloads_dir: Path = Path("data/downloads")
    manifest_path: Path = Path("data/downloads/manifest.json")
    browser_profile_dir: Path = Path("browser_profile")
    http_timeout_seg: float = 30.0
    playwright_timeout_ms: int = 30000

    @field_validator("delay_entre_requisicoes_seg", mode="before")
    @classmethod
    def validate_delay(cls, value: Any) -> tuple[float, float]:
        if isinstance(value, (list, tuple)) and len(value) == 2:
            low, high = float(value[0]), float(value[1])
            if low < 0 or high < low:
                raise ValueError(
                    "delay_entre_requisicoes_seg deve ter valores >= 0 com min <= max."
                )
            return (low, high)
        raise ValueError("delay_entre_requisicoes_seg deve ser uma lista/tupla [min, max].")

    @classmethod
    def from_yaml(cls, path: Path) -> "ScraperConfig":
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        return cls.model_validate(raw)


class ExamItem(BaseModel):
    exam_id: str = ""
    titulo_cargo: str
    ano: int
    orgao: str
    organizadora: str
    source_url: str
    source: Literal["pci", "fapec"] = "pci"
    prova_pdf_url: Optional[str] = None
    gabarito_pdf_url: Optional[str] = None
    status: ExamStatus = ExamStatus.PENDING
    error_message: Optional[str] = None

    @field_validator("titulo_cargo", "orgao", "organizadora", "source_url")
    @classmethod
    def strip_strings(cls, value: str) -> str:
        return value.strip()

    @field_validator("ano")
    @classmethod
    def validate_ano(cls, value: int) -> int:
        if value < 1990 or value > 2100:
            raise ValueError(f"Ano inválido para prova: {value}")
        return value

    @model_validator(mode="after")
    def ensure_exam_id(self) -> "ExamItem":
        if not self.exam_id:
            self.exam_id = build_exam_id(self.ano, self.orgao, self.titulo_cargo)
        return self

    def matches_organizer(self, expected: str = "FAPEC") -> bool:
        """Verifica correspondência exata da organizadora (exclui FAPEC-AL)."""
        return self.organizadora.strip().upper() == expected.strip().upper()

    def matches_year(self, min_year: int) -> bool:
        return self.ano >= min_year

    def matches_keywords(self, keywords: list[str]) -> bool:
        """Verifica se o cargo corresponde a alguma palavra-chave normalizada."""
        normalized_title = normalize_text(self.titulo_cargo)
        if not normalized_title:
            return False
        for kw in keywords:
            norm_kw = normalize_text(kw)
            if not norm_kw:
                continue
            pattern = rf"(?<![a-z0-9]){re.escape(norm_kw)}(?![a-z0-9])"
            if re.search(pattern, normalized_title):
                return True
        return False

    def matches_scope(
        self,
        config: ScraperConfig,
        all_areas: bool = False,
    ) -> bool:
        """Aplica todas as regras de escopo da Etapa 3."""
        if not self.matches_organizer(config.organizador_exato):
            return False
        if not self.matches_year(config.ano_minimo):
            return False
        if not all_areas and not self.matches_keywords(config.keywords_cargo):
            return False
        return True


class ResolvedLinks(BaseModel):
    prova_pdf_url: Optional[str] = None
    gabarito_pdf_url: Optional[str] = None
    cookies: list[dict[str, Any]] = Field(default_factory=list)
    user_agent: Optional[str] = None


class ManifestFiles(BaseModel):
    prova: Optional[str] = None
    gabarito: Optional[str] = None


class ManifestEntry(BaseModel):
    exam_id: str
    banca: str
    orgao: str
    ano: int
    cargo: str
    source_url: str
    arquivos: ManifestFiles
    status: str
