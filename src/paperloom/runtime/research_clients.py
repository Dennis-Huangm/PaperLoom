from __future__ import annotations

from contextlib import ExitStack
from functools import cached_property
import os
from pathlib import Path

from ..discovery.alphaxiv import AlphaXivClient
from ..discovery.arxiv_client import ArxivClient
from ..sources.arxiv_html import ArxivHtmlFigureClient
from ..config import AppConfig
from ..discovery.conference_discovery import ConferenceClient
from .model_access.llm import LLMClient
from .model_access.model_presets import ModelPresets
from ..discovery.metadata import MetadataVerifier
from ..sources.pdf_pipeline import PDFParser
from ..reports.report import ReportGenerator


class ResearchClients:
    """Task-owned lazy dependencies; injected adapters remain caller-owned."""

    def __init__(self, config: AppConfig, *, arxiv=None, alphaxiv=None, arxiv_html=None,
                 llm=None, verifier=None, parser=None, reporter=None, conferences=None,
                 project_root: Path | None = None):
        self.config = config
        self.project_root = Path(project_root) if project_root is not None else None
        self._stack = ExitStack()
        self._closed = False
        for name, value in (("arxiv", arxiv), ("alphaxiv", alphaxiv), ("arxiv_html", arxiv_html),
                            ("llm", llm), ("verifier", verifier), ("parser", parser), ("reporter", reporter), ("conferences", conferences)):
            if value is not None:
                self.__dict__[name] = value

    def _own(self, factory):
        if self._closed:
            raise RuntimeError("任务的客户端已关闭")
        adapter = factory()
        closer = getattr(adapter, "close", None)
        if callable(closer):
            self._stack.callback(closer)
        else:
            client = getattr(adapter, "client", None)
            if client is not None:
                self._stack.callback(client.close)
        return adapter

    @cached_property
    def arxiv(self):
        return self._own(ArxivClient)

    @cached_property
    def alphaxiv(self):
        return self._own(lambda: AlphaXivClient(
            api_key=os.getenv(self.config.discovery.alphaxiv_api_key_env, ""),
            endpoint=self.config.discovery.alphaxiv_endpoint))

    @cached_property
    def conferences(self):
        return self._own(lambda: ConferenceClient(self.config.discovery.openreview_username_env,
                                                  self.config.discovery.openreview_password_env))

    @cached_property
    def arxiv_html(self):
        return self._own(ArxivHtmlFigureClient)

    @cached_property
    def llm(self):
        def _build():
            vision_endpoint = None
            preset_id = getattr(self.config.llm, "figure_model_preset_id", "")
            if preset_id and self.project_root is not None:
                config_path = self.project_root / "config.yaml"
                if config_path.is_file():
                    vision_endpoint = ModelPresets(config_path).resolve_endpoint(preset_id)
            return LLMClient(self.config.llm, vision_endpoint=vision_endpoint)

        return self._own(_build)

    @cached_property
    def verifier(self):
        return self._own(lambda: MetadataVerifier(self.config.metadata))

    @cached_property
    def parser(self):
        return self._own(lambda: PDFParser(self.config.pdf))

    @cached_property
    def reporter(self):
        return self._own(lambda: ReportGenerator(self.llm, self.config.llm))

    def close(self):
        self._closed = True
        self._stack.close()

    def __enter__(self):
        if self._closed:
            raise RuntimeError("任务的客户端已关闭")
        return self

    def __exit__(self, *args):
        self.close()
