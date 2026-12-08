"""The project this agent serves: everything project-specific, read from one directory that is
NOT part of the harness or its image. SRE_PROJECT_DIR points at it; in a cluster it is a
ConfigMap mounted by the agent's Helm chart, whose `project/` folder holds the files:

    project.yaml          the GitOps repo, the charts a fix may touch, core settings, plugins on/off
    context/PROJECT.md    the project's memory section for the agent
    context/apps.md       the apps catalog data (any other context/*.md is seeded too)

A ConfigMap key cannot contain "/", so the chart stores context/apps.md as `context__apps.md`;
both forms are read. Loaded once per process (pods restart when the ConfigMap changes).
"""
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import yaml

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
    plugins: dict[str, dict]     # every plugin listed in project.yaml, with its `enabled` flag
    limits: dict = field(default_factory=dict)
    raw: dict = field(default_factory=dict)

    def section(self, key: str) -> dict:
        """A core feature's settings block in project.yaml (e.g. `alerts`, `helm_repair`)."""
        return self.raw.get(key) or {}

    @property
    def enabled_plugins(self) -> dict[str, dict]:
        """name -> settings of the plugins switched on (`enabled: true`; a listed plugin without
        the flag counts as on)."""
        return {n: {k: v for k, v in s.items() if k != "enabled"}
                for n, s in self.plugins.items() if s.get("enabled", True)}

    @property
    def app_type(self):
        """Literal of the fixable chart names, for tool argument schemas."""
        return Literal[tuple(self.charts)]

    def context_files(self) -> dict[str, str]:
        """"/<path under context/>" -> content, for context/<path>.md and flattened context__<a>__<b>.md."""
        out = {}
        for f in sorted(self.dir.rglob("*.md")):
            rel = f.relative_to(self.dir).as_posix()
            if any(part.startswith("..") for part in rel.split("/")):   # ConfigMap mount internals
                continue
            rel = rel.replace("__", "/")
            if rel.startswith("context/"):
                out["/" + rel.removeprefix("context/")] = f.read_text()
        return out


def project_dir() -> Path:
    d = os.environ.get("SRE_PROJECT_DIR")
    if not d:
        raise RuntimeError("SRE_PROJECT_DIR is not set: point it at the project directory "
                           "(the agent chart mounts its project/ folder at /project)")
    return Path(d)


def load(directory: Path | None = None) -> Project:
    d = directory or project_dir()
    raw = yaml.safe_load((d / "project.yaml").read_text()) or {}
    charts = {n: Chart(name=n, **c) for n, c in (raw.get("charts") or {}).items()}
    if not charts:
        raise ValueError(f"{d}/project.yaml lists no charts")
    project = Project(name=raw["name"], dir=d, gitops_repo=os.environ.get("GITOPS_REPO") or raw["gitops_repo"],
                      charts=charts, plugins={k: v or {} for k, v in (raw.get("plugins") or {}).items()},
                      limits=raw.get("limits") or {}, raw=raw)
    if "/PROJECT.md" not in project.context_files():
        raise ValueError(f"{d}: context/PROJECT.md is missing (the project's memory for the agent)")
    return project


PROJECT = load()
CHARTS = PROJECT.charts
App = PROJECT.app_type
