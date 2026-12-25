"""Nox automation for the lauren framework.

This file is the canonical task runner — every check that runs in CI runs
here, and `make help` / `make <target>` mirrors `nox -l` / `nox -s <name>`.

Discoverability
---------------
List every session::

    nox -l

Run the default session set (everything that gates a PR)::

    nox

Run one session::

    nox -s tests
    nox -s lint
    nox -s docs

Pass extra arguments to the session's tool (after ``--``)::

    nox -s tests -- -k routing -v
    nox -s docs -- --strict

Design principles
-----------------
1. **Idempotent.** Every session is safe to re-run; isolated venvs prevent
   bleed-through.
2. **Reuse-friendly.** Sessions opt into ``reuse_venv=True`` whenever the
   environment is expensive to create and stable across runs (linting,
   docs, type-checking).
3. **CI parity.** A green ``nox`` locally implies green CI; both call the
   same code paths.
4. **No hidden state.** Build / release sessions wipe ``dist/`` first.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import nox

# ---------------------------------------------------------------------------
# Project layout
# ---------------------------------------------------------------------------
ROOT = Path(__file__).parent
PACKAGE_DIR = ROOT / "lauren"
TESTS_DIR = ROOT / "tests"
DOCS_BUILD_DIR = ROOT / "site"
DIST_DIR = ROOT / "dist"
BUILD_DIR = ROOT / "build"
DOCS_REQUIREMENTS = ROOT / "docs-requirements.txt"

# The cross-framework benchmark in ``benches/`` is deliberately not run from a
# nox virtualenv.  It installs ten frameworks side by side with pinned
# serializers (see ``benches/requirements-bench.txt``) plus lauren itself
# editable from this tree, so it owns its environment and the sessions below
# only prepare and drive it.
BENCH_DIR = ROOT / "benches"
BENCH_REQUIREMENTS = BENCH_DIR / "requirements-bench.txt"
BENCH_VENV = BENCH_DIR / ".venv"
BENCH_ENV_PYTHON = BENCH_VENV / "bin" / "python"
BENCH_RUNNER = BENCH_DIR / "bench.py"
BENCH_PLOTTER = BENCH_DIR / "plot_results.py"
BENCH_RESULTS = BENCH_DIR / "results" / "frameworks-inprocess.json"
#: Where ``benches/plot_results.py`` writes the figures the comparison page embeds.
BENCH_ASSETS = ROOT / "docs" / "assets"
#: The interpreter the published numbers were measured on.  Changing it changes
#: the table, so it is pinned here rather than inherited from the session.
BENCH_PYTHON_VERSION = "3.13"

# ---------------------------------------------------------------------------
# Nox global configuration
# ---------------------------------------------------------------------------
# We pin a single primary Python for most sessions; the ``tests`` session
# parametrises across the supported matrix below.
#
# ``PRIMARY_PYTHON`` is the default interpreter for single-version sessions
# (lint, typecheck, docs, build, ...). Honour the ``LAUREN_PRIMARY_PYTHON``
# env var so contributors / CI can pin to whatever interpreter is
# installed without editing this file (e.g. ``LAUREN_PRIMARY_PYTHON=3.13``).
PRIMARY_PYTHON = os.environ.get("LAUREN_PRIMARY_PYTHON", "3.12")
SUPPORTED_PYTHONS = ["3.11", "3.12", "3.13", "3.14", "3.15"]

# Default sessions when running ``nox`` with no -s argument: keep this
# list short and fast — these gate every PR locally.
# Run it again because the previous run would have fixed some of the errors
nox.options.sessions = [
    "lint",
    "tests",
    "format",
    "build",
    "build_check",
    "llms_check",
    "docs_contract",
    "prek",
]
nox.options.reuse_existing_virtualenvs = True
# Contributors can run only the Python versions they have installed. In CI a
# skipped session would be a green job that tested nothing.
IN_CI = bool(os.environ.get("CI"))
nox.options.error_on_missing_interpreters = IN_CI
nox.options.stop_on_first_error = False


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------
def _check_python(session: nox.Session) -> None:
    """Fail unless the session runs on the Python version it is meant to test.

    nox reuses an existing environment even if another version made it. In CI the version
    must also be the one nox runs on, which is the one the job is named after (``setup-python``):
    a job that forgets to set ``LAUREN_PRIMARY_PYTHON`` would test another version and pass.
    """
    code = "import sys; print('%d.%d' % sys.version_info[:2])"
    actual = str(session.run("python", "-c", code, silent=True)).strip()
    if actual != session.python:
        session.error(
            f"{session.name} needs Python {session.python}, its environment has {actual}; delete it"
        )
    running = "{}.{}".format(*sys.version_info)
    if IN_CI and actual != running:
        session.error(f"this job must test Python {running}, not {actual}: set LAUREN_PRIMARY_PYTHON")
    session.log(f"testing on Python {actual}")


@nox.session(python=SUPPORTED_PYTHONS)
def tests(session: nox.Session) -> None:
    """Run the full test suite (unit + integration + e2e + property)."""
    session.run("uv", "sync", "--extra", "dev", "--active", external=True)
    _check_python(session)
    session.run("uv", "pip", "install", "hypothesis>=6.0", external=True, success_codes=[0, 1])
    args = session.posargs or ["-q", "--ignore-glob=tests/benchmarks/test*bench.py"]
    session.run("pytest", *args)


@nox.session(python=PRIMARY_PYTHON, name="tests_unit")
def tests_unit(session: nox.Session) -> None:
    """Run only unit tests under tests/unit/."""
    session.run("uv", "sync", "--extra", "dev", "--active", external=True)
    _check_python(session)
    args = session.posargs or ["-q"]
    session.run("pytest", str(TESTS_DIR / "unit"), *args)


@nox.session(python=PRIMARY_PYTHON, name="tests_integration")
def tests_integration(session: nox.Session) -> None:
    """Run only integration tests under tests/integration/."""
    session.run("uv", "sync", "--extra", "dev", "--active", external=True)
    _check_python(session)
    args = session.posargs or ["-q"]
    session.run("pytest", str(TESTS_DIR / "integration"), *args)


@nox.session(python=PRIMARY_PYTHON, name="tests_e2e")
def tests_e2e(session: nox.Session) -> None:
    """Run only end-to-end tests under tests/e2e/."""
    session.run("uv", "sync", "--extra", "dev", "--active", external=True)
    _check_python(session)
    args = session.posargs or ["-q"]
    session.run("pytest", str(TESTS_DIR / "e2e"), *args)


@nox.session(python=PRIMARY_PYTHON, name="tests_property")
def tests_property(session: nox.Session) -> None:
    """Run property-based tests under tests/property/ (requires hypothesis)."""
    session.run("uv", "sync", "--extra", "dev", "--active", external=True)
    _check_python(session)
    session.run("uv", "pip", "install", "hypothesis>=6.0", external=True)
    args = session.posargs or ["-q"]
    session.run("pytest", str(TESTS_DIR / "property"), *args)


@nox.session(python=PRIMARY_PYTHON, name="tests_verbose")
def tests_verbose(session: nox.Session) -> None:
    """Run the full test suite with verbose output (mirrors `make test-verbose`)."""
    session.run("uv", "sync", "--extra", "dev", "--active", external=True)
    args = session.posargs or ["-v"]
    session.run("pytest", *args)


@nox.session(python=PRIMARY_PYTHON)
def coverage(session: nox.Session) -> None:
    """Run tests under coverage and print a terminal summary.

    The default surface is ``tests/unit`` + ``tests/integration`` — the fast,
    stable subset the figure is quoted against. Two directories sit outside it
    on purpose: ``tests/property`` redraws its Hypothesis examples on every run,
    so its share of the number moves with the seed, and ``tests/e2e`` drives a
    live ASGI server, spending its time in I/O rather than in code the
    integration layer does not already reach. The third exclusion is
    ``tests/benchmarks/``: those tests assert on wall-clock timings that do not
    survive coverage instrumentation overhead. The session fails below 90 %
    branch coverage (``--cov-fail-under=90``), locally and in the CI ``coverage``
    job that runs it.

    Install optional msgspec and orjson backends for this measurement; the
    separate extras matrix continues to test bare-runtime installations.

    Arguments passed after ``--`` *replace* that default list instead of
    extending it, so leaving a path unnamed makes pytest fall back to its
    ``testpaths`` (``tests``) — which is what the ``coverage`` job in
    ``.github/workflows/tests.yml`` does, and why that job measures the whole
    test tree minus benchmarks. Keep the surface narrow by naming paths::

        nox -s coverage -- tests/unit --cov-report=xml
    """
    session.run("uv", "sync", "--extra", "dev", "--active", external=True)
    _check_python(session)
    # Measure the optional validator/codec paths too. Bare-runtime behavior is
    # tested separately by the extras matrix; skipped backends must not leave
    # the canonical coverage report blind to their implementation.
    session.run(
        "uv",
        "pip",
        "install",
        "coverage[toml]",
        "pytest-cov",
        "msgspec>=0.18",
        "orjson>=3.10",
        external=True,
    )
    args = session.posargs or [
        "tests/unit",
        "tests/integration",
        "--cov-report=term-missing",
        "--ignore-glob=tests/benchmarks/test*bench.py",
    ]
    session.run(
        "pytest",
        "--cov=lauren",
        "--cov-branch",
        "--cov-fail-under=90",
        *args,
        "-q",
    )


@nox.session(python=PRIMARY_PYTHON)
def benchmark(session: nox.Session) -> None:
    """Run performance benchmarks (excluded from the default test run).

    Benchmarks live under ``tests/benchmarks/`` and are marked with
    ``@pytest.mark.benchmark``.  They are excluded from the normal ``tests``
    session via ``addopts = "-m 'not benchmark'"`` in ``pyproject.toml``.

    Run all benchmarks::

        nox -s benchmark

    Run a specific benchmark and save baseline JSON::

        nox -s benchmark -- --benchmark-save=baseline tests/benchmarks/test_routing_bench.py

    Compare against a saved baseline::

        nox -s benchmark -- --benchmark-compare=baseline
    """
    session.run("uv", "sync", "--extra", "dev", "--active", external=True)
    session.run("uv", "pip", "install", "pytest-benchmark>=4.0", external=True)
    args = session.posargs or ["-v", "-m", "benchmark", "tests/benchmarks/"]
    session.run("pytest", *args)


def _prepare_bench_env(session: nox.Session) -> None:
    """Create (once) and pin the benchmark virtualenv, leaving cwd in ``benches/``.

    Shared by every session that drives something in ``benches/`` so the two of
    them cannot drift apart on how the environment is prepared.

    ``-e ..`` in requirements-bench.txt is resolved against the working
    directory rather than against the file, so the install has to run from
    inside ``benches/`` for that entry to mean "this repository".  Running it
    from the root instead fails with "does not appear to be a Python project",
    which is why this chdirs rather than trusting the paths in the file's
    header.

    The venv is created once and then reused (it is expensive and its contents
    are pinned); the install is re-run every time so the pins are enforced even
    if something else has since been installed into it.
    """
    session.chdir(BENCH_DIR)
    if not BENCH_ENV_PYTHON.exists():
        session.run(
            "uv",
            "venv",
            str(BENCH_VENV),
            "--python",
            BENCH_PYTHON_VERSION,
            external=True,
        )
    session.run(
        "uv",
        "pip",
        "install",
        "--python",
        str(BENCH_ENV_PYTHON),
        "-r",
        str(BENCH_REQUIREMENTS),
        external=True,
    )


@nox.session(python=False, name="bench_frameworks")
def bench_frameworks(session: nox.Session) -> None:
    """Run the cross-framework benchmark and print the results artifact.

    Not to be confused with ``nox -s benchmark``.  That session runs the
    *micro*-benchmarks under ``tests/benchmarks/``, which time lauren's own
    primitives with pytest-benchmark.  This one compares lauren against seven
    other ASGI frameworks -- fastapi, starlette, litestar, blacksheep, sanic,
    falcon and quart, plus a hand-written baseline that measures the floor --
    across the five workloads defined in ``benches/workloads.py``, and writes
    the JSON document the comparison page quotes: per-workload throughput,
    p50/p95/p99 latency and a separate cold-start measurement, each as a median
    with its spread over five repeats.

    A full run is about six minutes on an 8-vCPU machine, because every
    measurement gets a fresh interpreter of its own.

    Why this owns a virtualenv
    --------------------------
    Because the numbers depend on the dependency set, not only on the framework
    versions.  Several frameworks in this field switch JSON serializer on
    whichever fast library happens to be importable -- Sanic uses ujson when it
    is present, Litestar defaults to msgspec -- so the benchmark installs into
    ``benches/.venv`` from ``benches/requirements-bench.txt`` rather than
    reusing the project environment, and pins those serializers on purpose.
    The session therefore declares ``python=False``: it does not need an
    interpreter of its own, only to prepare that environment and drive it.

    The venv is created once and then reused (it is expensive and its contents
    are pinned); the install is re-run every time so the pins are enforced even
    if something else has since been installed into it.

    Excluded from the default run the same way ``tests/benchmarks/`` is: it is
    absent from ``nox.options.sessions``, and pytest never collects
    ``benches/`` in the first place because ``testpaths`` is ``tests``.

    Examples::

        nox -s bench_frameworks
        nox -s bench_frameworks -- lauren fastapi
        nox -s bench_frameworks -- --repeat 9 --duration 1.0
        nox -s bench_frameworks -- --repeat 1 --startup-repeats 0 --out /tmp/quick.json

    Arguments after ``--`` are passed to ``benches/bench.py``; its ``--help``
    lists them, and ``--out`` redirects the artifact.  The contract those
    numbers are held to is asserted by ``benches/run.py``, which can be run
    directly for a pass/fail in seconds without waiting six minutes.
    """
    _prepare_bench_env(session)
    session.run(str(BENCH_ENV_PYTHON), str(BENCH_RUNNER), *session.posargs, external=True)
    # bench.py prints the path it actually wrote, which differs when --out was
    # passed after ``--``.  What is logged here is only ever the default -- the
    # one the docs quote and BENCH_RESULTS points at -- so it is named as the
    # default rather than as wherever this particular run landed.
    session.log(f"default results artifact: {BENCH_RESULTS.relative_to(ROOT)}")


@nox.session(python=False, name="bench_plots")
def bench_plots(session: nox.Session) -> None:
    """Render the benchmark figures from the results artifact.

    The figures on ``docs/comparisons/performance-benchmarks.md`` are committed
    SVGs, so the page builds without this session.  Run it after re-measuring,
    or after editing ``benches/plot_results.py``, to regenerate them from
    ``benches/results/frameworks-inprocess.json`` -- the artifact
    ``nox -s bench_frameworks`` writes.  Every plotted value is read from that
    artifact, so the figures cannot disagree with the tables beside them.

    It reuses the benchmark virtualenv (``_prepare_bench_env``) rather than
    making one of its own, because the only extra thing the plotting needs --
    matplotlib -- is already pinned in ``benches/requirements-bench.txt``.

    Excluded from the default run the same way ``tests/benchmarks/`` is: it is
    absent from ``nox.options.sessions``, and pytest never collects ``benches/``
    in the first place because ``testpaths`` is ``tests``.

    Examples::

        nox -s bench_plots
        nox -s bench_plots -- --out-dir /tmp/figures
        nox -s bench_plots -- --artifact /tmp/quick.json

    Arguments after ``--`` are passed to ``benches/plot_results.py``; its
    ``--help`` lists them.  The script prints the path of every SVG it writes.
    """
    _prepare_bench_env(session)
    session.run(str(BENCH_ENV_PYTHON), str(BENCH_PLOTTER), *session.posargs, external=True)
    # plot_results.py prints each file it wrote; this names the directory the
    # page's images resolve against, which is the one that matters for a build.
    session.log(f"default figures directory: {BENCH_ASSETS.relative_to(ROOT)}")


# ---------------------------------------------------------------------------
# Lint / type-check
# ---------------------------------------------------------------------------
@nox.session(python=PRIMARY_PYTHON, reuse_venv=True)
def lint(session: nox.Session) -> None:
    """Check package, tests and scripts without changing files.

    Use ``nox -s lint -- --fix`` to opt into auto-fixes.
    """
    # Match the pre-commit hook; newer defaults must not rewrite a green tree.
    session.install("ruff==0.15.12")
    extra = session.posargs
    session.run("ruff", "check", *extra, "lauren", "tests", "scripts")


@nox.session(python=PRIMARY_PYTHON, reuse_venv=True)
def format(session: nox.Session) -> None:  # noqa: A001 - intentional name
    """Auto-format the codebase with ruff.

    This *writes* changes. Run ``nox -s lint`` afterwards to verify.
    """
    session.install("ruff==0.15.12")
    session.run("ruff", "format", "lauren", "tests")
    session.run("ruff", "check", "--fix", "lauren", "tests")


@nox.session(python=PRIMARY_PYTHON, reuse_venv=True)
def typecheck(session: nox.Session) -> None:
    """Run mypy over the lauren package."""
    session.run("uv", "sync", "--extra", "dev", "--active", external=True)
    # Pinned: an unpinned mypy can redden a green branch without a single code
    # change, and the `mypy` hook in .pre-commit-config.yaml pins the same
    # version, so `prek run` and CI cannot disagree about which errors exist.
    # Pydantic is deliberately left to the project's own resolution here, so a
    # genuinely incompatible release still fails this gate loudly. Note that a
    # developer checkout keeps an ignored `uv.lock`, which can pin older
    # versions than a fresh CI checkout resolves, so a local green is not proof
    # that CI is green.
    session.run("uv", "pip", "install", "mypy==2.4.0", external=True)
    args = session.posargs or ["lauren"]
    session.run("mypy", *args)


# ---------------------------------------------------------------------------
# Documentation
# ---------------------------------------------------------------------------
@nox.session(python=PRIMARY_PYTHON, reuse_venv=True)
def docs_install(session: nox.Session) -> None:
    """Install MkDocs + Material requirements (mirrors `make docs-install`).

    Most contributors will not need to call this directly — `docs` and
    `docs_serve` install their own deps.
    """
    session.install("-r", str(DOCS_REQUIREMENTS))


@nox.session(python=PRIMARY_PYTHON, reuse_venv=True)
def reference(session: nox.Session) -> None:
    """Regenerate docs/generated-reference/ from the docstrings.

    ``nox -s reference -- --check`` only compares, as CI does.
    """
    lines = DOCS_REQUIREMENTS.read_text(encoding="utf-8").splitlines()
    session.install(*(line for line in lines if line.startswith("griffe==")))
    session.run("python", "scripts/generate_api_docs.py", *session.posargs)


@nox.session(python=PRIMARY_PYTHON, reuse_venv=True)
def docs(session: nox.Session) -> None:
    """Build the documentation site into ./site (strict mode).

    Also regenerates docs/generated-reference/ — the plain-Markdown API
    reference consumed by the lauren-website (Next.js).  The generated files
    are committed to the repo so the website's production build works without
    requiring Python.

    Strict mode treats any warning (broken link, missing nav entry,
    unresolved snippet) as an error, matching CI.
    """
    session.install("-r", str(DOCS_REQUIREMENTS))
    session.run("python", "scripts/generate_api_docs.py")
    session.run("python", "scripts/sync_doc_facts.py")
    args = session.posargs or ["--strict"]
    session.run("mkdocs", "build", *args)


@nox.session(python=PRIMARY_PYTHON, reuse_venv=True, name="docs_serve")
def docs_serve(session: nox.Session) -> None:
    """Serve the docs locally with live reload at http://localhost:8000.

    Also regenerates docs/generated-reference/ before starting the server.
    """
    session.install("-r", str(DOCS_REQUIREMENTS))
    session.run("python", "scripts/generate_api_docs.py")
    session.run("mkdocs", "serve", *session.posargs)


# ---------------------------------------------------------------------------
# Build & release
# ---------------------------------------------------------------------------
_SEMVER_TAG_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")


def _latest_release_tag() -> tuple[str, tuple[int, int, int]]:
    result = subprocess.run(
        ["git", "tag", "--list", "v*"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    tags = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    parsed: list[tuple[tuple[int, int, int], str]] = []
    for tag in tags:
        match = _SEMVER_TAG_RE.fullmatch(tag)
        if match is None:
            continue
        parsed.append(((int(match.group(1)), int(match.group(2)), int(match.group(3))), tag))
    if not parsed:
        raise RuntimeError(
            "No release tags matching v<major>.<minor>.<patch> were found. "
            "Create an initial tag such as v0.1.0 first."
        )
    version, tag = max(parsed, key=lambda item: item[0])
    return tag, version


def _version_bump_kind(session: nox.Session) -> str:
    allowed = {"--major": "major", "--minor": "minor", "--patch": "patch"}
    selected = [allowed[arg] for arg in session.posargs if arg in allowed]
    if not selected:
        return "patch"
    if len(selected) > 1:
        session.error("Choose exactly one of --major, --minor, or --patch.")
    return selected[0]


def _adjust_version(version: tuple[int, int, int], kind: str, *, delta: int) -> tuple[int, int, int]:
    major, minor, patch = version
    if kind == "major":
        major += delta
        if major < 0:
            raise ValueError("Cannot decrement major below 0.")
        return major, 0, 0
    if kind == "minor":
        minor += delta
        if minor < 0:
            raise ValueError("Cannot decrement minor below 0.")
        return major, minor, 0
    if kind == "patch":
        patch += delta
        if patch < 0:
            raise ValueError("Cannot decrement patch below 0.")
        return major, minor, patch
    raise ValueError(f"Unsupported version bump kind: {kind}")


def _render_version(version: tuple[int, int, int]) -> str:
    return ".".join(str(part) for part in version)


def _log_version_suggestion(session: nox.Session, *, action: str, delta: int) -> None:
    current_tag, current_version = _latest_release_tag()
    kind = _version_bump_kind(session)
    try:
        next_version = _adjust_version(current_version, kind, delta=delta)
    except ValueError as exc:
        session.error(str(exc))
    next_version_str = _render_version(next_version)
    next_tag = f"v{next_version_str}"
    session.log(f"Latest release tag: {current_tag}")
    session.log(f"{action} {kind}: {current_tag} -> {next_tag}")
    session.log("")
    session.log("Copy/paste:")
    session.log(f'  git tag -a {next_tag} -m "Release {next_tag}"')
    session.log("")
    session.log("Then push it with:")
    session.log(f"  git push origin {next_tag}")
    session.log("")
    session.log("Together:")
    session.log(f"  git tag -a {next_tag} -m 'Release {next_tag}' && git push origin {next_tag}")


def _clean_build_artifacts() -> None:
    for path in (DIST_DIR, BUILD_DIR):
        if path.exists():
            shutil.rmtree(path)
    # *.egg-info directories anywhere under the repo.
    for egg in ROOT.glob("*.egg-info"):
        shutil.rmtree(egg)


@nox.session(python=PRIMARY_PYTHON)
def build(session: nox.Session) -> None:
    """Build wheel + sdist into ./dist (mirrors `make build`)."""
    _clean_build_artifacts()
    session.install("build>=1.2")
    session.run("python", "-m", "build")
    if DIST_DIR.exists():
        session.log("Built artifacts:")
        for art in sorted(DIST_DIR.iterdir()):
            session.log(f"  {art.name}  ({art.stat().st_size} bytes)")


@nox.session(python=PRIMARY_PYTHON, name="ver_inc")
def ver_inc(session: nox.Session) -> None:
    """Print the next release tag after incrementing major/minor/patch.

    Examples::

        nox -s ver_inc
        nox -s ver_inc -- --minor
        nox -s ver_inc -- --major
    """
    _log_version_suggestion(session, action="Increment", delta=1)


@nox.session(python=PRIMARY_PYTHON, name="ver_dec")
def ver_dec(session: nox.Session) -> None:
    """Print the previous release tag after decrementing major/minor/patch.

    Examples::

        nox -s ver_dec -- --patch
        nox -s ver_dec -- --minor
        nox -s ver_dec -- --major
    """
    _log_version_suggestion(session, action="Decrement", delta=-1)


@nox.session(python=PRIMARY_PYTHON, name="build_check")
def build_check(session: nox.Session) -> None:
    """Validate the built distributions with ``twine check``."""
    if not DIST_DIR.exists() or not any(DIST_DIR.iterdir()):
        session.error("dist/ is empty; run `nox -s build` first or chain them: `nox -s build build_check`.")
    session.install("twine>=5.1")
    session.run("twine", "check", *[str(p) for p in DIST_DIR.iterdir()])


@nox.session(python=PRIMARY_PYTHON, name="release_test")
def release_test(session: nox.Session) -> None:
    """Upload wheel + sdist to TestPyPI (mirrors `make release-test`).

    Authentication: set ``TWINE_USERNAME=__token__`` and
    ``TWINE_PASSWORD=pypi-XXX`` in your environment. Local releases are
    rare — prefer the GitHub Actions ``release`` workflow with PyPI
    Trusted Publishing.
    """
    build(session)  # type: ignore[arg-type]
    build_check(session)  # type: ignore[arg-type]
    session.install("twine>=5.1")
    session.log("Uploading to TestPyPI...")
    session.run(
        "twine",
        "upload",
        "--repository-url",
        "https://test.pypi.org/legacy/",
        *[str(p) for p in DIST_DIR.iterdir()],
    )
    session.log("")
    session.log("Verify with:")
    session.log(
        "  pip install --index-url https://test.pypi.org/simple/ "
        "--extra-index-url https://pypi.org/simple/ lauren"
    )


@nox.session(python=PRIMARY_PYTHON)
def release(session: nox.Session) -> None:
    """Upload wheel + sdist to the real PyPI (mirrors `make release`).

    This is destructive and irreversible. Refuses to run without an
    explicit ``--yes`` posarg::

        nox -s release -- --yes

    Prefer the GitHub Actions ``release`` workflow + PyPI Trusted
    Publishing; this session is the local-only fallback.
    """
    if "--yes" not in session.posargs:
        session.error(
            "Refusing to release without --yes. "
            "Run: nox -s release -- --yes\n"
            "Better: tag the commit (`git tag vX.Y.Z && git push --tags`) "
            "and let .github/workflows/release.yml publish via OIDC."
        )
    build(session)  # type: ignore[arg-type]
    build_check(session)  # type: ignore[arg-type]
    session.install("twine>=5.1")
    session.log("Publishing to https://pypi.org/project/lauren/ ...")
    session.run("twine", "upload", *[str(p) for p in DIST_DIR.iterdir()])
    session.log("")
    session.log("Released. Verify with: pip install lauren")


# ---------------------------------------------------------------------------
# Repository hygiene
# ---------------------------------------------------------------------------
@nox.session(python=False)
def clean(session: nox.Session) -> None:
    """Remove build artefacts, caches, and the docs site (mirrors `make clean`).

    Uses ``python=False`` so we don't bother creating a virtualenv.
    """
    targets = [
        BUILD_DIR,
        DIST_DIR,
        DOCS_BUILD_DIR,
        ROOT / ".pytest_cache",
        ROOT / ".mypy_cache",
        ROOT / ".ruff_cache",
        ROOT / ".coverage",
        ROOT / "htmlcov",
        ROOT / "coverage.xml",
        ROOT / ".nox",
    ]
    for path in targets:
        if path.exists():
            session.log(f"Removing {path.relative_to(ROOT)}")
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()
    # *.egg-info directories anywhere under the repo.
    for egg in ROOT.glob("*.egg-info"):
        session.log(f"Removing {egg.relative_to(ROOT)}")
        shutil.rmtree(egg)
    # __pycache__ everywhere.
    removed = 0
    for pycache in ROOT.rglob("__pycache__"):
        # Don't traverse into virtualenvs / nox caches.
        if any(part in {".venv", "venv", ".nox"} for part in pycache.parts):
            continue
        shutil.rmtree(pycache)
        removed += 1
    if removed:
        session.log(f"Removed {removed} __pycache__ directories")


# ---------------------------------------------------------------------------
# Documentation invariants
# ---------------------------------------------------------------------------
@nox.session(python=PRIMARY_PYTHON, reuse_venv=True, name="llms_check")
def llms_check(session: nox.Session) -> None:
    """Verify every public symbol in ``lauren`` is referenced in llms-full.txt.

    This mirrors the design invariant in CONTRIBUTING.md / .CLAUDE.md:

      > Every public name is reflected in __all__ and llms-full.txt.

    Fails (exit 1) if a public symbol is missing from llms-full.txt.
    Run with ``-- --list-extras`` to also print symbols that appear in
    llms-full.txt but no longer exist in the package (cleanup hint).

    The same script (``scripts/check_llms_full.py``) is invoked by the
    ``llms-full-txt-sync`` prek hook; this session is its CI counterpart.
    """
    session.install("-e", ".")
    session.run(
        "python",
        str(ROOT / "scripts" / "check_llms_full.py"),
        *session.posargs,
    )


@nox.session(python=PRIMARY_PYTHON, reuse_venv=True, name="docs_contract")
def docs_contract(session: nox.Session) -> None:
    """Docs-as-tests: compile every doc code block, run the `run` ones, check claims.

    Covers ``lauren/llms-full.txt``, ``lauren/llms.txt``, ``README.md``,
    ``docs/**/*.md`` and ``skills/**/*.md`` (see ``scripts/check_docs_contract.py``):
    every fenced ``python`` block must compile, blocks marked ``run`` execute,
    every attribute listed in ``docs_contract.toml`` must exist, the reference
    file's structure must hold, and the generated fact regions
    (``scripts/sync_doc_facts.py``) must be current. Pass ``-- --no-run`` to
    skip executing blocks.
    """
    # `full` brings pydantic + msgspec, which several canonical examples use.
    session.install("-e", ".[full]")
    session.run("python", str(ROOT / "scripts" / "check_docs_contract.py"), *session.posargs)


# ---------------------------------------------------------------------------
# Pre-commit / prek
# ---------------------------------------------------------------------------
@nox.session(python=PRIMARY_PYTHON, reuse_venv=True)
def prek(session: nox.Session) -> None:
    """Run the prek (pre-commit) hook suite across the repository.

    Locally, you almost certainly want to install prek once globally
    (``uv tool install prek``) and let ``prek install`` wire up the
    git hook — this session exists for CI and one-off runs.

    Pass extra arguments after ``--``::

        nox -s prek -- run --all-files
        nox -s prek -- run ruff --files lauren/_di/__init__.py
    """
    # `prek` is a Rust binary distributed as a Python wheel on PyPI.
    # Pinned: keep in sync with .github/workflows/lint.yml and the install
    # hint at the top of .pre-commit-config.yaml.
    session.install("prek==0.5.3")
    args = session.posargs or ["run", "--all-files", "--show-diff-on-failure"]
    session.run("prek", *args)


# ---------------------------------------------------------------------------
# Convenience aggregator
# ---------------------------------------------------------------------------
@nox.session(python=False, name="ci")
def ci(session: nox.Session) -> None:
    """Run the full CI matrix locally (lint + tests + typecheck + docs).

    Equivalent to what GitHub Actions runs on a PR. Use sparingly — the
    full matrix can take several minutes. Most of the time you only need
    the default ``nox`` (which is ``lint`` + ``tests`` + ``typecheck``).
    """
    sessions = ["lint", "tests", "typecheck", "docs", "llms_check", "docs_contract"]
    nox_bin = shutil.which("nox") or "nox"
    for s in sessions:
        session.log(f"--- nox -s {s} ---")
        session.run(nox_bin, "-s", s, external=True)


# ---------------------------------------------------------------------------
# Backwards-compatible alias for `make help`
# ---------------------------------------------------------------------------
@nox.session(python=False, name="help")
def help_session(session: nox.Session) -> None:
    """Print every available session with its docstring (mirrors `make help`)."""
    # Lazy import keeps startup fast.
    from inspect import getdoc

    print("Available nox sessions:")
    print()
    for name, fn in sorted(globals().items()):
        if not callable(fn):
            continue
        registered = getattr(fn, "_nox_registered_sessions", None)
        if (
            registered is None
            and not getattr(fn, "python", None)
            and name
            not in {
                "benchmark",
                "bench_frameworks",
                "bench_plots",
                "tests",
                "tests_unit",
                "tests_integration",
                "tests_e2e",
                "tests_property",
                "tests_verbose",
                "coverage",
                "lint",
                "format",
                "typecheck",
                "docs_install",
                "docs",
                "docs_serve",
                "build",
                "build_check",
                "release",
                "release_test",
                "ver_inc",
                "ver_dec",
                "clean",
                "llms_check",
                "docs_contract",
                "prek",
                "ci",
                "help_session",
            }
        ):
            continue
        doc = (getdoc(fn) or "").splitlines()[0] if getdoc(fn) else ""
        print(f"  nox -s {name:<22}  {doc}")
    print()
    print("Run `nox -l` for nox's own listing or `nox -s <name> -- --help`")
    print("to see tool-specific options.")


# Sanity check: ensure every expected session is defined so `nox -l` is
# stable for tooling that parses it.
__all__ = [
    "benchmark",
    "bench_frameworks",
    "bench_plots",
    "build",
    "build_check",
    "ci",
    "clean",
    "coverage",
    "docs",
    "docs_install",
    "docs_serve",
    "format",
    "help_session",
    "lint",
    "llms_check",
    "docs_contract",
    "prek",
    "release",
    "release_test",
    "tests",
    "tests_e2e",
    "tests_integration",
    "tests_property",
    "tests_unit",
    "tests_verbose",
    "typecheck",
    "ver_dec",
    "ver_inc",
]
