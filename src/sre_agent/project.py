"""The project this agent serves: everything project-specific, read from one directory.

    projects/<name>/project.yaml   charts a fix may touch, core feature settings, optional plugins, limits
    projects/<name>/context/       PROJECT.md (memory) and project skills, seeded under /agent/

SRE_PROJECT_DIR points at any such directory (e.g. a mounted ConfigMap); otherwise
SRE_PROJECT=<name> picks one under projects/ (default sre-demo). Loaded once per process.
"""
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
# The GitOps repo's main branch, mounted read-only by a git-sync sidecar: GITOPS_ROOT is the
# volume, GITOPS_DIR the symlink git-sync swaps atomically to each new commit.
GITOPS_ROOT = Path(os.environ.get("GITOPS_ROOT", "/git"))
GITOPS_DIR = GITOPS_ROOT / "main"


@dataclass(frozen=True)
class Chart:
    name: str
    dir: str                     # chart directory in the GitOps repo
    namespace: str               # where ArgoCD deploys it (release name = chart name)
    source: str | None = None    # the app's code in the GitOps repo, if any


@dataclass(frozen=True)
class Project:
    name: str
    dir: Path
    gitops_repo: str
    charts: dict[str, Chart]
    plugins: dict[str, dict]
    limits: dict = field(default_factory=dict)
    raw: dict = field(default_factory=dict)

    def section(self, key: str) -> dict:
        """A core feature's settings block in project.yaml (e.g. `alerts`, `helm_repair`)."""
        return self.raw.get(key) or {}

    @property
    def context_dir(self) -> Path:
        return self.dir / "context"

    @property
    def app_type(self):
        """Literal of the fixable chart names, for tool argument schemas."""
        return Literal[tuple(self.charts)]


def project_dir() -> Path:
    if d := os.environ.get("SRE_PROJECT_DIR"):
        return Path(d)
    return REPO_ROOT / "projects" / os.environ.get("SRE_PROJECT", "sre-demo")


def load(directory: Path | None = None) -> Project:
    d = directory or project_dir()
    raw = yaml.safe_load((d / "project.yaml").read_text()) or {}
    charts = {n: Chart(name=n, **c) for n, c in (raw.get("charts") or {}).items()}
    if not charts:
        raise ValueError(f"{d}/project.yaml lists no charts")
    if not (d / "context" / "PROJECT.md").is_file():
        raise ValueError(f"{d}/context/PROJECT.md is missing (the project's memory for the agent)")
    return Project(name=raw["name"], dir=d, gitops_repo=os.environ.get("GITOPS_REPO") or raw["gitops_repo"],
                   charts=charts, plugins={k: v or {} for k, v in (raw.get("plugins") or {}).items()},
                   limits=raw.get("limits") or {}, raw=raw)


PROJECT = load()
CHARTS = PROJECT.charts
App = PROJECT.app_type
