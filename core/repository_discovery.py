"""Deterministic repository discovery: facts gathered from real files, no model needed.

Output (facts dict) is evidence for the Repository Discovery agent, which turns it
into repository-profile.md and adds judgement. Nothing here assumes a language,
package manager or test command: every command carries its `source` and whether it
was `declared` by the repo or merely `inferred`.
"""
import json
import os
import re
import shutil
from collections import Counter

from . import gitops

LANG_BY_EXT = {".py": "Python", ".js": "JavaScript", ".jsx": "JavaScript", ".mjs": "JavaScript", ".ts": "TypeScript",
               ".tsx": "TypeScript", ".java": "Java", ".kt": "Kotlin", ".go": "Go", ".rs": "Rust", ".rb": "Ruby",
               ".php": "PHP", ".cs": "C#", ".cpp": "C++", ".cc": "C++", ".c": "C", ".h": "C/C++", ".swift": "Swift",
               ".scala": "Scala", ".sh": "Shell", ".vue": "Vue", ".svelte": "Svelte", ".html": "HTML",
               ".css": "CSS", ".scss": "SCSS", ".sql": "SQL"}
SKIP = {".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build", "target", ".next"}
FRAMEWORKS = {"react": "React", "vue": "Vue", "@angular/core": "Angular", "next": "Next.js", "express": "Express",
              "fastapi": "FastAPI", "flask": "Flask", "django": "Django", "sqlalchemy": "SQLAlchemy",
              "pydantic": "Pydantic", "spring-boot-starter": "Spring Boot", "rails": "Rails", "vite": "Vite",
              "tailwindcss": "Tailwind CSS", "pytest": "pytest", "jest": "Jest", "vitest": "Vitest",
              "mocha": "Mocha", "junit": "JUnit", "playwright": "Playwright", "cypress": "Cypress",
              "alembic": "Alembic", "typescript": "TypeScript"}
NPM_KINDS = {"test": "test", "tests": "test", "lint": "lint", "typecheck": "typecheck", "type-check": "typecheck",
             "tsc": "typecheck", "check": "lint", "build": "build", "format": "format", "dev": "run", "start": "run"}
MANIFEST_NAMES = {"package.json", "pyproject.toml", "requirements.txt", "setup.py", "setup.cfg", "Pipfile", "go.mod",
                  "Cargo.toml", "pom.xml", "build.gradle", "build.gradle.kts", "Gemfile", "composer.json",
                  "Makefile", "Dockerfile", "docker-compose.yml", "uv.lock", "poetry.lock", "pnpm-lock.yaml",
                  "yarn.lock", "package-lock.json"}
CONVENTION_FILES = {".editorconfig", ".prettierrc", ".eslintrc", ".eslintrc.json", ".eslintrc.js", "eslint.config.js",
                    "eslint.config.mjs", "ruff.toml", ".flake8", "tsconfig.json", ".pre-commit-config.yaml",
                    "tox.ini", "mypy.ini", ".golangci.yml", "rustfmt.toml", "CLAUDE.md", "AGENTS.md"}


def _walk(repo):
    files = gitops.tracked_files(repo) if gitops.is_repo(repo) else []
    if files:
        return files[:30000]
    out = []
    for d, dirs, names in os.walk(repo):
        dirs[:] = [x for x in dirs if x not in SKIP]
        out += [os.path.relpath(os.path.join(d, n), repo).replace("\\", "/") for n in names]
        if len(out) > 30000:
            break
    return out


def _read(repo, rel, limit=400_000):
    try:
        with open(os.path.join(repo, rel), "r", encoding="utf-8", errors="replace") as f:
            return f.read(limit)
    except OSError:
        return ""


def _tokens(text):
    return set(re.findall(r"[a-z0-9_.@/\-]+", text.lower()))


def _py():
    return "python" if shutil.which("python") else ("python3" if shutil.which("python3") else "python")


def _cmd(kind, command, cwd, source, confidence):
    return {"kind": kind, "command": command, "cwd": cwd or ".", "source": source, "confidence": confidence}


def _commands_for_dir(repo, d, names, files):
    """Commands for one manifest directory. `names` = basenames present in that dir."""
    cmds, tokens = [], set()
    join = lambda n: (d + "/" + n) if d else n
    for n in names:
        if n in ("package.json", "pyproject.toml", "requirements.txt", "Pipfile", "pom.xml", "Cargo.toml", "go.mod", "Gemfile", "composer.json"):
            tokens |= _tokens(_read(repo, join(n)))

    if "package.json" in names:
        pm = "pnpm" if "pnpm-lock.yaml" in names else "yarn" if "yarn.lock" in names else "npm"
        try:
            scripts = json.loads(_read(repo, join("package.json"))).get("scripts") or {}
        except ValueError:
            scripts = {}
        for key, kind in NPM_KINDS.items():
            if key in scripts:
                run = {"npm": "npm test" if key == "test" else "npm run " + key,
                       "yarn": "yarn " + key, "pnpm": "pnpm test" if key == "test" else "pnpm run " + key}[pm]
                cmds.append(_cmd(kind, run, d, join("package.json") + " scripts." + key, "declared"))

    has_py_tests = any(f.endswith(".py") and re.search(r"(^|/)(test_[^/]*|[^/]*_test)\.py$|(^|/)tests?/", f)
                       and (not d or f.startswith(d + "/")) for f in files)
    py_manifest_here = bool({"pyproject.toml", "requirements.txt", "setup.py", "Pipfile", "setup.cfg"} & set(names))
    py_manifest_anywhere = any(os.path.basename(f) in ("pyproject.toml", "requirements.txt", "setup.py", "Pipfile") for f in files)
    if py_manifest_here or (has_py_tests and not py_manifest_anywhere):
        prefix = "uv run " if "uv.lock" in names else "poetry run " if "poetry.lock" in names else ""
        if "pytest" in tokens or any(x in names for x in ("pytest.ini", "conftest.py")):
            cmds.append(_cmd("test", prefix + "pytest", d, "pytest found in dependencies/config", "inferred"))
        elif has_py_tests:
            tests_dir = join("tests")
            has_dir = any(f.startswith(tests_dir + "/") for f in files)
            init = any(f == join("tests/__init__.py") for f in files)
            arg = (" -s tests -t ." if init else " -s tests") if has_dir else ""
            cmds.append(_cmd("test", "%s -m unittest discover%s" % (_py(), arg), d, "python test files present, no runner configured", "inferred"))
        if "ruff" in tokens:
            cmds.append(_cmd("lint", prefix + "ruff check .", d, "ruff found in config", "inferred"))
        if "mypy" in tokens:
            cmds.append(_cmd("typecheck", prefix + "mypy .", d, "mypy found in config", "inferred"))
    if "go.mod" in names:
        cmds += [_cmd("test", "go test ./...", d, "go.mod", "inferred"), _cmd("build", "go build ./...", d, "go.mod", "inferred"),
                 _cmd("lint", "go vet ./...", d, "go.mod", "inferred")]
    if "Cargo.toml" in names:
        cmds += [_cmd("test", "cargo test", d, "Cargo.toml", "inferred"), _cmd("build", "cargo build", d, "Cargo.toml", "inferred")]
    if "pom.xml" in names:
        cmds.append(_cmd("test", "mvn -q test", d, "pom.xml", "inferred"))
    if "build.gradle" in names or "build.gradle.kts" in names:
        cmds.append(_cmd("test", "gradle test", d, "build.gradle", "inferred"))
    if "Gemfile" in names and any(f.startswith(join("spec") + "/") for f in files):
        cmds.append(_cmd("test", "bundle exec rspec", d, "Gemfile + spec/", "inferred"))
    if "composer.json" in names and "phpunit/phpunit" in tokens:
        cmds.append(_cmd("test", "vendor/bin/phpunit", d, "composer.json", "inferred"))
    if "Makefile" in names:
        for target in re.findall(r"^([A-Za-z0-9_.\-]+):", _read(repo, join("Makefile")), re.M):
            kind = {"test": "test", "tests": "test", "check": "test", "lint": "lint", "build": "build", "typecheck": "typecheck"}.get(target)
            if kind:
                cmds.append(_cmd(kind, "make " + target, d, join("Makefile") + " target " + target, "declared"))
    return cmds, tokens


def discover_facts(repo, standards_cfg=None, feature=""):
    repo = os.path.abspath(repo)
    files = _walk(repo)
    langs = Counter(LANG_BY_EXT[os.path.splitext(f)[1]] for f in files if os.path.splitext(f)[1] in LANG_BY_EXT)
    by_dir = {}
    for f in files:
        parts = f.split("/")
        if len(parts) <= 4:
            by_dir.setdefault("/".join(parts[:-1]), []).append(parts[-1])
    all_cmds, all_tokens, manifests = [], set(), []
    for d, names in by_dir.items():
        present = set(names) & (MANIFEST_NAMES | {"pytest.ini", "conftest.py", "setup.cfg"})
        if present or d == "":
            cmds, tokens = _commands_for_dir(repo, d, set(names), files)
            all_cmds += cmds
            all_tokens |= tokens
            manifests += [(d + "/" + n) if d else n for n in sorted(present & MANIFEST_NAMES)]
    seen, commands = set(), []
    for c in all_cmds:
        key = (c["command"], c["cwd"])
        if key not in seen:
            seen.add(key)
            c["tool_available"] = bool(shutil.which(c["command"].split()[0]))
            commands.append(c)
    test_files = [f for f in files if re.search(r"(^|/)(tests?|__tests__|specs?|e2e)(/|$)|(^|/)test_[^/]*$|[^/]*[._]test\.|[^/]*\.spec\.", f)]
    standards = {}
    for sid, std in ((standards_cfg or {}).get("standards") or {}).items():
        standards[sid] = _detect_standard(repo, files, all_tokens, std, feature)
    git_info = {"is_git_repo": gitops.is_repo(repo)}
    if git_info["is_git_repo"]:
        try:
            git_info.update(branch=gitops.current_branch(repo), head=gitops.head(repo),
                            uncommitted_changes=gitops.dirty_files(repo))
        except gitops.GitError:  # e.g. a repository with no commits yet
            git_info.update(branch=None, head=None, uncommitted_changes=gitops.dirty_files(repo))
    return {
        "repository": os.path.basename(repo.rstrip("/\\")), "path": repo, "git": git_info,
        "languages": langs.most_common(8), "file_count": len(files),
        "top_level": sorted({f.split("/")[0] + ("/" if "/" in f else "") for f in files})[:60],
        "manifests": manifests,
        "frameworks": sorted({name for dep, name in FRAMEWORKS.items() if dep in all_tokens}),
        "commands": commands,
        "tests": {"count": len(test_files), "sample": test_files[:15]},
        "ci": [f for f in files if f.startswith(".github/workflows/") or f in (".gitlab-ci.yml", "Jenkinsfile", "azure-pipelines.yml") or f.startswith(".circleci/")],
        "docs": [f for f in files if re.match(r"(README|CONTRIBUTING|CLAUDE|AGENTS|ARCHITECTURE)[^/]*$", f, re.I) or f.startswith("docs/")][:25],
        "convention_files": [f for f in files if os.path.basename(f) in CONVENTION_FILES][:25],
        "standards": standards,
    }


def _detect_standard(repo, files, dep_tokens, std, feature):
    signals = std.get("signals") or {}
    evidence = [("dependency '%s' in a manifest" % d) for d in (signals.get("dependencies") or []) if d.lower() in dep_tokens]
    keywords = signals.get("keywords") or []
    if keywords:
        hit_files = []
        for f in files[:4000]:
            if f.endswith((".png", ".jpg", ".svg", ".lock", ".woff", ".woff2", ".ico", ".pdf")) or f.startswith("factory-system/"):
                continue
            text = _read(repo, f, 200_000)
            hit = [k for k in keywords if k in text]
            if hit:
                hit_files.append("%s (mentions %s)" % (f, ", ".join(hit)))
                if len(hit_files) >= 5:
                    break
        evidence += hit_files
    low = (feature or "").lower()
    applies = [k for k in (std.get("applies_to_feature") or []) if re.search(r"\b%s" % re.escape(k.lower()), low)]
    return {"name": std.get("name", ""), "adopted_by_repo": bool(evidence), "evidence": evidence[:8],
            "feature_matches": applies}
