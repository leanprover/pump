"""Run pump jobs for every package on Reservoir.

First, all packages are analyzed globally. Then, the latest version of each
package is analyzed and built. The latest version is the highest semver version
tag (as reported by lake, falling back to git), or the head of the default
branch if a package has no version tags.

Progress is shown in a terminal UI. Quitting cancels the currently running
batch.
"""

import asyncio
import json
from argparse import ArgumentParser
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from rich import print as rprint
from rich.style import Style
from rich.text import Text
from semver import Version
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.coordinate import Coordinate
from textual.widgets import (
    DataTable,
    Footer,
    Header,
    Label,
    ProgressBar,
    RichLog,
    Static,
)

RESERVOIR_MANIFEST_URL = "https://reservoir.lean-lang.org/index/manifest.json"

# Number of log lines to show for the selected job.
LOG_TAIL = 200

# Maximum number of job results fetched concurrently.
FETCH_CONCURRENCY = 8


class Args:
    manifest_file: Path
    refresh_manifest: bool
    pump_url: str
    poll_interval: float
    basic_username: str
    basic_password: str
    global_max_age: int | None
    max_age: int | None
    skip_version: bool
    skip_build: bool
    override_toolchain: str | None
    update: bool


############
# Manifest #
############


def load_manifest(manifest_file: Path, refresh: bool) -> Any:
    if not refresh:
        try:
            manifest = json.loads(manifest_file.read_text())
            rprint(f"Loaded manifest from {manifest_file}")
            return manifest
        except FileNotFoundError:
            pass

    rprint(f"Downloading manifest from {RESERVOIR_MANIFEST_URL}")
    res = httpx.get(RESERVOIR_MANIFEST_URL, follow_redirects=True, timeout=60)
    res.raise_for_status()
    manifest = res.json()
    manifest_file.write_text(json.dumps(manifest))
    rprint(f"Saved manifest to {manifest_file}")
    return manifest


def repos_from_manifest(manifest: Any) -> dict[tuple[str, str], list[str]]:
    """Map each GitHub (owner, repo) to the names of its Reservoir packages."""
    repos: dict[tuple[str, str], list[str]] = {}
    for package in manifest["packages"]:
        source = next(
            (s for s in package["sources"] if s.get("host") == "github"), None
        )
        if source is None:
            rprint(f"[yellow]Skipping {package['fullName']}: no GitHub source")
            continue
        owner, repo = source["fullName"].split("/")
        repos.setdefault((owner, repo), []).append(package["fullName"])
    return repos


############
# Versions #
############


def parse_version(tag: str) -> Version | None:
    try:
        return Version.parse(tag.removeprefix("v"))
    except ValueError:
        return None


@dataclass
class Target:
    label: str
    sha: str
    is_tag: bool


def choose_target(output: Any) -> Target | None:
    """Pick the latest version of a package from its global analysis."""
    git = output.get("git") or {}
    lake = output.get("lake") or {}
    tag_shas: dict[str, str] = git.get("tag_shas") or {}

    # Lake knows which tags are versions, but may be missing (e.g. no lakefile).
    tags = lake.get("version_tags")
    if tags is None:
        tags = git.get("version_tags") or []

    versions = [(v, t) for t in tags if t in tag_shas if (v := parse_version(t))]
    if versions:
        _, tag = max(versions)
        return Target(label=tag, sha=tag_shas[tag], is_tag=True)

    if sha := git.get("default_branch_sha"):
        branch = git.get("default_branch") or "HEAD"
        return Target(label=f"{branch}@{sha[:8]}", sha=sha, is_tag=False)

    return None


########
# Jobs #
########


def input_key(input: Any) -> str:
    return json.dumps(input, sort_keys=True)


def parse_timestamp(ts: str | None) -> datetime | None:
    return datetime.fromisoformat(ts) if ts else None


def format_duration(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 3600:
        return f"{seconds // 60}:{seconds % 60:02d}"
    return f"{seconds // 3600}:{seconds // 60 % 60:02d}:{seconds % 60:02d}"


# State -> (label, style)
STATES = {
    "pending": ("·", "dim"),
    "waiting": ("waiting", "dim"),
    "queued": ("queued", "blue"),
    "running": ("running", "bold yellow"),
    "ok": ("✓ ok", "green"),
    "failed": ("✗ failed", "bold red"),
    "skipped": ("– skipped", "dim"),
    "canceled": ("canceled", "magenta"),
}

DONE_STATES = {"ok", "failed", "skipped", "canceled"}

# Steps of a build_version job, each reported separately in its output.
BUILD_STEPS = ("build", "test", "lint")


@dataclass
class Job:
    kind: str
    input: Any = None
    id: str | None = None
    state: str = "pending"
    started: datetime | None = None
    finished: datetime | None = None
    exit_code: int | None = None
    output: Any = None
    log: list[Any] = field(default_factory=list)
    fetching: bool = False

    def render(self) -> Text:
        label, style = STATES[self.state]
        if self.state == "running" and self.started:
            elapsed = (datetime.now(UTC) - self.started).total_seconds()
            label = f"running {format_duration(elapsed)}"
        elif self.state in ("ok", "failed") and self.started and self.finished:
            elapsed = (self.finished - self.started).total_seconds()
            label = f"{label} {format_duration(elapsed)}"
        return Text(label, style=style)

    def duration(self) -> float | None:
        """How long the job ran or has been running, in seconds."""
        if self.started is None:
            return None
        end = self.finished or datetime.now(UTC)
        return (end - self.started).total_seconds()


@dataclass
class Package:
    owner: str
    repo: str
    names: list[str]
    target: Target | None = None
    global_: Job = field(default_factory=lambda: Job("analyze_global"))
    analyze: Job = field(default_factory=lambda: Job("analyze_version"))
    build: Job = field(default_factory=lambda: Job("build_version"))

    @property
    def key(self) -> str:
        return f"{self.owner}/{self.repo}"

    @property
    def source(self) -> Any:
        return {"type": "github", "owner": self.owner, "repo": self.repo}

    @property
    def jobs(self) -> list[Job]:
        return [self.global_, self.analyze, self.build]

    def render_target(self) -> Text:
        if self.target is None:
            return Text("")
        return Text(self.target.label, style="" if self.target.is_tag else "italic")

    def step_state(self, step: str) -> str | None:
        """The state of a build step, or None if the build has no result."""
        output = self.build.output
        if self.build.state != "ok" or not isinstance(output, dict):
            return None
        result = output.get(step)
        if result is None:
            return "skipped"
        return "ok" if result["success"] else "failed"

    def step_duration(self, step: str) -> float | None:
        output = self.build.output
        if self.step_state(step) not in ("ok", "failed"):
            return None
        result = output[step]
        started = parse_timestamp(result["started"])
        finished = parse_timestamp(result["finished"])
        if started is None or finished is None:
            return None
        return (finished - started).total_seconds()

    def render_step(self, step: str) -> Text:
        state = self.step_state(step)
        if state is None:
            return Text("")
        label, style = STATES[state]
        if (duration := self.step_duration(step)) is not None:
            label = f"{label} {format_duration(duration)}"
        return Text(label, style=style)

    def render(self) -> tuple[Text, ...]:
        return (
            Text(self.key),
            self.global_.render(),
            self.render_target(),
            self.analyze.render(),
            self.build.render(),
            *(self.render_step(step) for step in BUILD_STEPS),
        )

    def log_job(self) -> Job:
        """The job whose log is most interesting right now."""
        for state in ("running", "failed"):
            for job in self.jobs:
                if job.state == state:
                    return job
        for job in reversed(self.jobs):
            if job.state == "ok":
                return job
        return self.global_


# Column key -> (label, width or None for automatic, sort descending by default)
COLUMNS: dict[str, tuple[str, int | None, bool]] = {
    "package": ("Package", None, False),
    "global": ("Global", 14, True),
    "target": ("Latest version", None, False),
    "analyze": ("Analyze", 14, True),
    "build": ("Build", 14, True),
    "step_build": ("Lake build", 14, True),
    "step_test": ("Test", 14, True),
    "step_lint": ("Lint", 14, True),
}

# Step state -> sort value, failures first by default.
STEP_SORT = {"failed": 2, "ok": 1, "skipped": 0}


def sort_value(package: Package, column: str) -> Any:
    """The value to sort a column by, or None to put the package last."""
    match column:
        case "status":
            return status_priority(package)
        case "global":
            return package.global_.duration()
        case "target":
            return package.target and package.target.label
        case "analyze":
            return package.analyze.duration()
        case "build":
            return package.build.duration()
        case "step_build" | "step_test" | "step_lint":
            state = package.step_state(column.removeprefix("step_"))
            return None if state is None else STEP_SORT[state]
        case _:
            return package.key.lower()


def status_priority(package: Package) -> int:
    states = {job.state for job in package.jobs}
    for prio, state in enumerate(("running", "queued", "failed", "waiting", "pending")):
        if state in states:
            return prio
    return 5


class Stage:
    def __init__(self, title: str):
        self.title = title
        self.jobs: list[Job] = []
        self.batch_id: str | None = None
        self.running = False
        self.note = "not started"

    def summary(self) -> Text:
        counts: dict[str, int] = {}
        for job in self.jobs:
            counts[job.state] = counts.get(job.state, 0) + 1
        text = Text(f"{self.title}: ", style="bold")
        if not self.jobs:
            text.append(self.note, style="dim")
            return text
        parts = [
            (state, n)
            for state in STATES
            if (n := counts.get(state, 0)) and state != "pending"
        ]
        for i, (state, n) in enumerate(parts):
            if i:
                text.append(" · ", style="dim")
            text.append(f"{n} {state}", style=STATES[state][1])
        if self.note:
            text.append(f"  {self.note}", style="dim")
        return text

    @property
    def done(self) -> int:
        return sum(1 for j in self.jobs if j.state in DONE_STATES)


#######
# API #
#######


class Pump:
    def __init__(self, app: "PumpApp", url: str, auth: tuple[str, str]):
        self.app = app
        self.url = url.rstrip("/")
        self.client = httpx.AsyncClient(
            base_url=f"{self.url}/v1/", auth=auth, timeout=120
        )

    async def request(self, method: str, path: str, **kwargs: Any) -> Any:
        """Send a request, retrying idempotent ones on server/network errors."""
        delay = 1.0
        while True:
            try:
                res = await self.client.request(method, path, **kwargs)
                if res.status_code < 500:
                    if res.is_error:
                        raise ApiError(method, path, res)
                    return res.json()
                problem = f"HTTP {res.status_code}"
            except httpx.TransportError as e:
                problem = repr(e)

            if method == "POST":
                raise RuntimeError(f"{method} {path} failed: {problem}")
            self.app.log_event(
                Text(
                    f"{method} {path}: {problem}, retrying in {delay:.0f}s",
                    style="yellow",
                )
            )
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)


class ApiError(Exception):
    def __init__(self, method: str, path: str, res: httpx.Response):
        super().__init__(f"{method} {path}: HTTP {res.status_code}: {res.text.strip()}")
        self.status_code = res.status_code


#######
# App #
#######


def link_style(url: str, *, dim: bool = False, underline: bool = False) -> Style:
    """A style that makes text a link, openable with a plain click.

    Textual captures the mouse, so the terminal's own hyperlink handling may need
    a modifier key. The @click action opens the URL on a normal click as well.
    """
    return Style(
        dim=dim,
        underline=underline,
        link=url,
        meta={"@click": f"app.open_url({url!r})"},
    )


class InfoPane(Static):
    """The package info in the detail pane, tracking which job line is hovered.

    Each job line carries its index in the "job" style meta.
    """

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        # Textual's link hover highlight flickers on every mouse move, because
        # the highlighted link gets a new link id and so no longer counts as
        # hovered. Clicking links still works without it.
        self.auto_links = False

    def on_mouse_move(self, event: events.MouseMove) -> None:
        self.set_hovered(event.style.meta.get("job"))

    def on_leave(self, event: events.Leave) -> None:
        self.set_hovered(None)

    def set_hovered(self, index: int | None) -> None:
        app = self.app
        assert isinstance(app, PumpApp)
        if app.hovered_job != index:
            app.hovered_job = index
            app.refresh_detail()


class PumpApp(App[None]):
    TITLE = "Reservoir packages"

    CSS = """
    #stages { height: auto; padding: 0 1; }
    .stage { height: 1; }
    .stage ProgressBar { width: 50; }
    .stage Label { width: 1fr; padding-left: 1; }
    #main { height: 1fr; }
    #packages { width: 1fr; }
    #detail { width: 35%; max-width: 90; border-left: solid $primary; }
    #info { height: auto; padding: 0 1; }
    #log { height: 1fr; }
    #events { height: 7; border-top: solid $primary; }
    """

    BINDINGS = [
        Binding("q", "quit", "Quit (cancels batch)"),
        Binding("ctrl+c", "quit", "Quit", show=False, priority=True),
        Binding("c", "cancel", "Cancel batch"),
        Binding("s", "toggle_sort", "Sort by name/status"),
        Binding("l", "cycle_log", "Switch log"),
    ]

    def __init__(self, args: Args, repos: dict[tuple[str, str], list[str]]):
        super().__init__()
        self.args = args
        self.pump = Pump(
            self, args.pump_url, (args.basic_username, args.basic_password)
        )
        self.packages = {
            p.key: p
            for (owner, repo), names in sorted(repos.items())
            for p in [Package(owner, repo, names)]
        }
        self.global_stage = Stage("Global analysis")
        self.version_stage = Stage("Latest versions")
        self.active_stage: Stage | None = None
        self.canceled = False
        # Column to sort the table by ("status" sorts by overall status), and
        # whether to sort opposite to the column's default direction.
        self.sort_column = "package"
        self.sort_reverse = False
        # Package keys in the order the table currently shows them.
        self.row_order: list[str] = []
        self.rendered: dict[str, tuple[str, ...]] = {}
        self.selected: str | None = None
        self.detail_job: Job | None = None
        # Index into Package.jobs of the job whose log to show, or None to pick
        # one automatically. Applies to all packages.
        self.log_index: int | None = None
        # Index into Package.jobs of the job line under the mouse, if any.
        self.hovered_job: int | None = None
        self.detail_busy = False
        self.detail_info: Text | None = None
        self.fetch_limit = asyncio.Semaphore(FETCH_CONCURRENCY)

    def compose(self) -> ComposeResult:
        yield Header()
        with Vertical(id="stages"):
            for name in ("global", "version"):
                with Horizontal(classes="stage"):
                    yield ProgressBar(id=f"{name}-bar", show_eta=False)
                    yield Label(id=f"{name}-label")
        with Horizontal(id="main"):
            yield DataTable(id="packages", cursor_type="row", zebra_stripes=True)
            with Vertical(id="detail"):
                yield InfoPane(id="info")
                yield RichLog(id="log", wrap=False, max_lines=LOG_TAIL)
        yield RichLog(id="events", markup=True, wrap=True, max_lines=1000)
        yield Footer()

    def on_mount(self) -> None:
        self.sub_title = self.pump.url
        if self.args.override_toolchain:
            self.sub_title += f" · toolchain {self.args.override_toolchain}"
        if self.args.update:
            self.sub_title += " · lake update"
        table = self.query_one(DataTable)
        for key, (label, width, _) in COLUMNS.items():
            table.add_column(label, key=key, width=width)
        self.rebuild_table()
        self.refresh_ui()
        self.set_interval(1, self.refresh_ui)
        self.set_interval(self.args.poll_interval, self.refresh_detail_log)
        self.run_worker(self.pipeline(), exit_on_error=False)

    ##########
    # Events #
    ##########

    def log_event(self, message: str | Text) -> None:
        stamp = datetime.now().strftime("%H:%M:%S")
        line = Text(f"{stamp} ", style="dim")
        line.append_text(
            Text.from_markup(message) if isinstance(message, str) else message
        )
        self.query_one("#events", RichLog).write(line)

    ############
    # Pipeline #
    ############

    async def pipeline(self) -> None:
        try:
            await self.run_global_stage()
            if self.args.skip_version or self.canceled:
                return
            await self.run_version_stage()
            if not self.canceled:
                self.log_event("[bold green]All done.[/] Press q to quit.")
        except Exception as e:
            self.log_event(Text(f"Error: {e}", style="bold red"))

    async def run_global_stage(self) -> None:
        for p in self.packages.values():
            p.global_.input = {"type": "analyze_global", "source": p.source}
            p.global_.state = "waiting"
        await self.run_batch(
            self.global_stage,
            [p.global_ for p in self.packages.values()],
            self.args.global_max_age,
        )

        for p in self.packages.values():
            if p.global_.state != "ok":
                for job in (p.analyze, p.build):
                    job.state = "skipped"
                continue
            p.target = choose_target(p.global_.output)
            if p.target is None:
                self.log_event(
                    Text(f"{p.key}: no version or default branch found", style="yellow")
                )
                for job in (p.analyze, p.build):
                    job.state = "skipped"

        failed = [p.key for p in self.packages.values() if p.global_.state == "failed"]
        if failed:
            self.log_event(
                Text(f"Global analysis failed for: {', '.join(failed)}", style="red")
            )

    async def run_version_stage(self) -> None:
        jobs = []
        for p in self.packages.values():
            if p.target is None:
                continue
            p.analyze.input = {
                "type": "analyze_version",
                "source": p.source,
                "sha": p.target.sha,
            }
            p.analyze.state = "waiting"
            jobs.append(p.analyze)
            if self.args.skip_build:
                p.build.state = "skipped"
            else:
                p.build.input = {
                    "type": "build_version",
                    "source": p.source,
                    "sha": p.target.sha,
                }
                if self.args.override_toolchain:
                    p.build.input["override_toolchain"] = self.args.override_toolchain
                if self.args.update:
                    p.build.input["update"] = True
                p.build.state = "waiting"
                jobs.append(p.build)
        await self.run_batch(self.version_stage, jobs, self.args.max_age)

    async def run_batch(
        self, stage: Stage, jobs: list[Job], max_age: int | None
    ) -> None:
        stage.jobs = jobs
        if not jobs:
            stage.note = "nothing to do"
            return

        by_input = {input_key(j.input): j for j in jobs}
        body: dict[str, Any] = {"jobs": [{"input": j.input} for j in jobs]}
        if max_age is not None:
            body["max_age_seconds"] = max_age

        stage.note = "submitting batch"
        self.log_event(f"{stage.title}: submitting {len(jobs)} jobs")
        batch = await self.pump.request("POST", "batch", json=body)
        stage.batch_id = batch["id"]
        stage.running = True
        stage.note = ""
        self.active_stage = stage
        self.log_event(f"{stage.title}: batch [bold]{batch['id'][:12]}[/] created")

        fetches: list[asyncio.Task[None]] = []
        try:
            while True:
                for job_id, status in batch["jobs"].items():
                    job = by_input[input_key(status["input"])]
                    job.id = job_id
                    if job.state in DONE_STATES or job.fetching:
                        continue
                    if status["finished"]:
                        job.fetching = True
                        fetches.append(asyncio.create_task(self.fetch_result(job)))
                    elif status["started"]:
                        job.state = "running"
                        job.started = parse_timestamp(status["started"])
                    elif status["queued"]:
                        job.state = "queued"
                if not batch["running"]:
                    break
                await asyncio.sleep(self.args.poll_interval)
                batch = await self.pump.request("GET", f"batch/{stage.batch_id}")
            await asyncio.gather(*fetches)
        finally:
            stage.running = False
            if self.active_stage is stage:
                self.active_stage = None
            if self.canceled:
                for job in jobs:
                    if job.state not in DONE_STATES and not job.fetching:
                        job.state = "canceled"

        stage.note = "canceled" if self.canceled else "done"
        self.log_event(f"{stage.title}: {stage.summary().plain.split(': ', 1)[1]}")

    async def fetch_result(self, job: Job) -> None:
        try:
            async with self.fetch_limit:
                result = await self.pump.request("GET", f"job/{job.id}")
        except Exception as e:
            job.state = "failed"
            self.log_event(Text(f"Could not fetch job {job.id}: {e}", style="red"))
            return
        finally:
            job.fetching = False

        job.started = parse_timestamp(result["started"])
        job.finished = parse_timestamp(result["finished"])
        job.exit_code = result["exit_code"]
        job.output = result["output"]
        job.log = (result.get("log") or [])[-LOG_TAIL:]
        job.state = "ok" if job.output is not None else "failed"
        if job is self.detail_job:
            self.detail_job = None  # Force the log to be redrawn.

    ######
    # UI #
    ######

    def refresh_ui(self) -> None:
        for name, stage in (
            ("global", self.global_stage),
            ("version", self.version_stage),
        ):
            self.query_one(f"#{name}-label", Label).update(stage.summary())
            bar = self.query_one(f"#{name}-bar", ProgressBar)
            bar.update(total=len(stage.jobs) or None, progress=stage.done)

        table = self.query_one(DataTable)
        columns = tuple(COLUMNS)
        for key, package in self.packages.items():
            cells = package.render()
            plain = tuple(c.plain for c in cells)
            old = self.rendered.get(key)
            if plain == old:
                continue
            for i, (column, cell) in enumerate(zip(columns, cells)):
                if old is None or old[i] != plain[i]:
                    table.update_cell(key, column, cell)
            self.rendered[key] = plain

        # Updates may have changed the order, e.g. when a job finished.
        if [p.key for p in self.sorted_packages()] != self.row_order:
            self.rebuild_table()

        self.refresh_detail()

    def sort_descending(self) -> bool:
        default = COLUMNS.get(self.sort_column, ("", None, False))[2]
        return default != self.sort_reverse

    def sorted_packages(self) -> list[Package]:
        column = self.sort_column
        # Packages without a value (e.g. jobs that haven't started) always go
        # last. Ties keep the order by name, since sorting is stable.
        by_name = sorted(self.packages.values(), key=lambda p: p.key.lower())
        values = {p.key: sort_value(p, column) for p in by_name}
        present = [p for p in by_name if values[p.key] is not None]
        present.sort(key=lambda p: values[p.key], reverse=self.sort_descending())
        return present + [p for p in by_name if values[p.key] is None]

    def rebuild_table(self) -> None:
        table = self.query_one(DataTable)
        column = self.sort_column
        packages = self.sorted_packages()
        self.row_order = [p.key for p in packages]

        for key, col in table.columns.items():
            label = COLUMNS[key.value][0]
            if key.value == column:
                # Down for the column's default order: A to Z for text, longest
                # first for durations.
                label += " ▲" if self.sort_reverse else " ▼"
            col.label = Text(label)
        if not table.row_count:
            # The first row's highlight event selects it.
            self.fill_table(packages)
            return
        # Reorder the rows in place instead of refilling the table, which would
        # reset the scroll position.
        selected = table.coordinate_to_cell_key(table.cursor_coordinate).row_key
        order = {key: i for i, key in enumerate(self.row_order)}
        table.sort("package", key=lambda cell: order[cell.plain])
        # The cursor stays at the same index, so move it back to the selected
        # package. Setting it directly skips the watcher, which would scroll the
        # cursor into view and post a highlight event.
        row = table.get_row_index(selected)
        table.set_reactive(DataTable.cursor_coordinate, Coordinate(row, 0))
        table.refresh()

    def fill_table(self, packages: list[Package]) -> None:
        table = self.query_one(DataTable)
        table.clear()
        for p in packages:
            table.add_row(*p.render(), key=p.key)
        self.rendered = {p.key: tuple(c.plain for c in p.render()) for p in packages}

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        self.selected = event.row_key.value
        self.detail_job = None
        self.refresh_detail()

    def refresh_detail(self) -> None:
        if self.selected is None:
            return
        p = self.packages[self.selected]

        info = Text()
        info.append(p.key, style="bold")
        info.append(f"\n{', '.join(p.names)}", style="dim")
        repo_url = f"https://github.com/{p.key}"
        info.append("\n")
        info.append(repo_url, style=link_style(repo_url, dim=True))
        if p.target:
            info.append(f"\nLatest version: {p.target.label} ({p.target.sha})")
        log_job = p.log_job() if self.log_index is None else p.jobs[self.log_index]
        for i, job in enumerate(p.jobs):
            # Clicking the line outside the job's link shows that job's log.
            select = Style(meta={"@click": f"app.select_log({i})", "job": i})
            line = Text()
            if job is log_job:
                line.append("▶ ")
            elif i == self.hovered_job:
                line.append("▶ ", style="dim")
            else:
                line.append("  ")
            line.append(job.kind)
            # Link to the run while the job is in the queue, and to its result once
            # it finished. Otherwise, the job page may show an outdated result.
            link = None
            if job.id and job.state in ("queued", "running"):
                link = f"{self.pump.url}/queue/{job.id}", "(run)"
            elif job.id and job.state in ("ok", "failed"):
                link = f"{self.pump.url}/job/{job.id}", "(job)"
            if link:
                url, label = link
                line.append(" ")
                line.append(label, style=link_style(url, underline=True))
            line.pad_right(2 + 22 - line.cell_len)
            line.append_text(job.render())
            line.stylize_before(select)
            info.append("\n")
            info.append_text(line)
        mode = "automatic" if self.log_index is None else "fixed"
        info.append(f"\nLog: {mode} (l to switch)", style="dim")
        if info != self.detail_info:
            self.detail_info = info
            self.query_one("#info", Static).update(info)

        if log_job is not self.detail_job:
            self.detail_job = log_job
            self.show_log(log_job.log)
            if log_job.state == "running":
                self.call_later(self.refresh_detail_log)

    def show_log(self, lines: list[Any]) -> None:
        log = self.query_one("#log", RichLog)
        log.clear()
        # Pump serializes lines as [source, timestamp, text], where source is
        # 0 for pump, 1 for stdout, and 2 for stderr.
        for source, _, text in lines:
            style = {0: "cyan", 2: "yellow"}.get(source, "")
            log.write(Text(text, style=style))

    async def refresh_detail_log(self) -> None:
        job = self.detail_job
        if job is None or job.state != "running" or job.id is None or self.detail_busy:
            return
        self.detail_busy = True
        try:
            res = await self.pump.client.get(
                f"queue/{job.id}", params={"from": -LOG_TAIL}
            )
            if res.status_code == 200 and job is self.detail_job:
                self.show_log(res.json()["log"])
        except httpx.HTTPError:
            pass
        except Exception as e:  # Showing the live log is best-effort.
            self.log_event(
                Text(f"Could not show log of job {job.id}: {e!r}", style="red")
            )
        finally:
            self.detail_busy = False

    ###########
    # Actions #
    ###########

    async def cancel_active_batch(self) -> None:
        stage = self.active_stage
        self.canceled = True
        if stage is None or stage.batch_id is None or not stage.running:
            return
        self.log_event(f"{stage.title}: canceling batch {stage.batch_id[:12]}")
        try:
            await self.pump.request("DELETE", f"batch/{stage.batch_id}")
        except Exception as e:
            self.log_event(Text(f"Could not cancel batch: {e}", style="red"))

    async def action_cancel(self) -> None:
        await self.cancel_active_batch()

    async def action_quit(self) -> None:
        await self.cancel_active_batch()
        self.exit()

    def action_open_url(self, url: str) -> None:
        self.open_url(url)

    def action_cycle_log(self) -> None:
        """Cycle through automatic, then each job of a package."""
        if self.selected is None:
            return
        count = len(self.packages[self.selected].jobs)
        if self.log_index is None:
            self.log_index = 0
        elif self.log_index + 1 < count:
            self.log_index += 1
        else:
            self.log_index = None
        self.refresh_detail()

    def action_select_log(self, index: int) -> None:
        """Show the log of a specific job, or go back to automatic if clicked again."""
        self.log_index = None if self.log_index == index else index
        self.refresh_detail()

    def action_toggle_sort(self) -> None:
        self.sort_column = "package" if self.sort_column == "status" else "status"
        self.sort_reverse = False
        self.rebuild_table()

    def on_data_table_header_selected(self, event: DataTable.HeaderSelected) -> None:
        """Sort by the clicked column, or reverse the order if already sorted by it."""
        column = event.column_key.value
        if column == self.sort_column:
            self.sort_reverse = not self.sort_reverse
        else:
            self.sort_column = column
            self.sort_reverse = False
        self.rebuild_table()


def print_summary(app: PumpApp) -> None:
    for stage in (app.global_stage, app.version_stage):
        rprint(stage.summary())
    for p in app.packages.values():
        failed = [job.kind for job in p.jobs if job.state == "failed"]
        failed += [f"lake {s}" for s in BUILD_STEPS if p.step_state(s) == "failed"]
        if failed:
            rprint(Text.assemble(("✗ ", "red"), f"{p.key}: {', '.join(failed)} failed"))
    for stage in (app.global_stage, app.version_stage):
        unfinished = any(job.state not in DONE_STATES for job in stage.jobs)
        if stage.batch_id and unfinished and not app.canceled:
            rprint(
                f"[yellow]{stage.title}: batch {stage.batch_id} may still be running."
                f" Cancel it with DELETE {app.pump.url}/v1/batch/{stage.batch_id}"
            )


def main() -> None:
    parser = ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("-m", "--manifest-file", type=Path, default="manifest.json")
    parser.add_argument(
        "--refresh-manifest",
        action="store_true",
        help="download the manifest even if the manifest file exists",
    )
    parser.add_argument("-u", "--pump-url", default="http://127.0.0.1:5800")
    parser.add_argument("-i", "--poll-interval", type=float, default=2)
    parser.add_argument("-U", "--basic-username", default="foo")
    parser.add_argument("-P", "--basic-password", default="bar")
    parser.add_argument(
        "--max-age",
        type=int,
        metavar="SECONDS",
        help="rerun version jobs whose results are older than this (0 reruns all)",
    )
    parser.add_argument(
        "--global-max-age",
        type=int,
        metavar="SECONDS",
        help="rerun global analyses whose results are older than this (0 reruns all)",
    )
    parser.add_argument(
        "--skip-version", action="store_true", help="only run the global analysis"
    )
    parser.add_argument(
        "--skip-build", action="store_true", help="analyze but don't build versions"
    )
    parser.add_argument(
        "-T",
        "--override-toolchain",
        metavar="TOOLCHAIN",
        help="build with this toolchain, e.g. leanprover/lean4:v4.20.0",
    )
    parser.add_argument(
        "--update",
        action="store_true",
        help="run `lake update` before building versions",
    )
    args = parser.parse_args(namespace=Args())

    manifest = load_manifest(args.manifest_file, args.refresh_manifest)
    repos = repos_from_manifest(manifest)
    rprint(f"Found {len(repos)} repos in manifest")

    app = PumpApp(args, repos)
    app.run()
    print_summary(app)


if __name__ == "__main__":
    main()
