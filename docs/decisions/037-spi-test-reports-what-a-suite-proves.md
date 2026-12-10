# ADR-037: `spi test` Reports What a Suite Proves

## Context

A suite's verdict counts tests (ADR-036) but does not say what a passing test proved. JUnit reports a test whose body holds no statement as a pass, so an override that drops its parent's assertion keeps a green count. Knowing which suite guards a service turns on which rows of the service's contract each test asserts on, and how strongly, which must be read from the suite's sources.

Three constraints shape the design:
- **Ephemeral artifacts.** The run directory holds the Surefire reports and suite sources, and both are discarded when the run ends.
- **Sensitive output.** Surefire reports hold captured stdout and stderr where suites log the bearer tokens the CLI minted.
- **No stored model key.** Reading a test for what it proves requires judgment, and the CLI stores no credential for a model API (ADR-023).

## Decision

`spi test --report` writes one HTML page per run from facts the CLI computes, and `--review` adds a reviewer's reading of the sources to that page. Neither takes part in a verdict or changes an exit code. Facts live in `src/spi/suite_report.py`, contract loading in `src/spi/suite_contract.py`, review execution in `src/spi/suite_review.py`, and page rendering in `src/spi/suite_page.py`.

### Stack-owned DAG smoke (`spi test dags`)

The options above apply to the descriptor suites in ADR-036. The stack-owned `spi test dags` smoke (ADR-044) has no JUnit report or service contract to review, so it accepts `--report` and refuses `--review`.

- **Page contents and location.** Drawn in `src/spi/dag_page.py` with the suite page style, the page lands at `spi-reports/spi-test-dags-<partition>.html` and embeds facts the scoreboard does not read. It lists each check with its evidence, when the CLI first saw each Workflow run running and ended while polling, the submitted record beside the record Storage returned, and the workflow and storage images tested. `--json` carries the same facts.
- **Refused runs.** Once a partition is selected, a refused smoke writes its page showing the checks that held and the one that refused. Before partition selection, it reports that no report was written.

### Computed facts and redaction

- **Status, duration, and empty tests.** Status and duration come from the Surefire and Failsafe XML the verdict reads. A passing test is marked `empty` when the body that runs for it holds no statement. The CLI matches the reported method name and parameter count in the reported class, or follows `extends` through the suite's Java sources to a parent visible via package or imports.
- **Unresolved and external tests.** A test the sources cannot settle (two identical declarations, a class declared in two modules, or a display name) stays unjudged. A test inherited from a parent outside the suite's sources is marked `outside` with that parent's name.
- **Symlink containment.** Any file reached through a link pointing outside the suite's directory is neither read nor handed to a reviewer, because a suite copied out of an image can contain a link naming a host file.
- **Failure excerpts and redaction.** For failures, the page keeps the failure message, the first 40 lines of the stack trace, and the last 40 lines of captured output. Passing tests keep no output. Every text supplied by a report (including test name, class name, and the source comment beside an empty test) is redacted before truncation. Redaction strips:
  - minted bearer tokens and env-file values whose names read as credentials, where 8 characters or longer;
  - any `Bearer` value;
  - any JWT-shaped string;
  - any value of 6 characters or more assigned to a name holding `token`, `secret`, `password`, `credential`, or `api key`.

### Multi-suite runs, output pages, and scoreboard

- **Several suites, one page.** `--suite` repeats, and `--suite all` runs `acceptance` followed by every suite listed under `contract.suites` in the resolver's report. Each suite runs under its own guards and verdict (ADR-036). The first suite that cannot run ends the command with its exit code while earlier suites keep their page. A failed suite produces exit code 3 after the remaining suites run. Because each suite resolves the deployed commit independently, a rollout between suites leaves them at different commits; the page flags that and names each suite's commit.
- **Private temporary storage.** Each page writes to `spi-reports/spi-test-<service>-<suites>.html` under the system temporary directory: inline CSS, no JavaScript, no network references, and the facts embedded as a JSON block. The directory is created with mode `0700`; if an existing directory is a link, owned by another user, or writable by others, the CLI leaves it alone and uses a fresh private directory. Each write replaces the previous page of that name and deletes CLI pages older than 7 days. The page opens in the browser only at a terminal and never when `CI` is set.
- **Scoreboard.** Each write rebuilds `spi-test-scoreboard.html` from the facts embedded in saved pages, one row per service, choosing the newest reviewed page where one exists. Because one folder serves every environment the user tests against, a scoreboard combining multiple environments names each row's environment.

### Contract review and scoring (`--review`)

- **Service contract.** `--review` fetches `api-docs` at the service's endpoint over HTTPS without a token. A row is one operation and one documented response below 500, named `METHOD /path :: code`.
- **Reviewer inputs and outputs.** The reviewer reads a bundle containing the contract rows, each suite's facts, and each suite's `.java` and `.feature` sources. It sees Surefire reports only through those facts (statuses, durations, and redacted failure excerpts). It maps each test to the contract row it protects, adds rows exercised by the suites that the contract omits, and names the suites the service needs (one, several, or none).

| Grade | What the test proves |
|---|---|
| `0` | Nothing |
| `1` | Status code |
| `2` | Response body or headers |
| `3` | State read back after a write |
| no grade | Body lies outside the suite's sources |

- **Post-review normalization.** The CLI keeps a grade only on tests that ran in that suite and were not skipped. It sets any cell whose tests are all `empty` to `0`, and sets any cell whose tests are all `outside` or `empty` to `unread`.
- **Sandboxed reviewer.** The reviewer runs as `copilot -p` with Opus 5.5 at medium effort (`SPI_TEST_REVIEW_MODEL` and `SPI_TEST_REVIEW_EFFORT` override them). Copilot receives only `view`, `grep`, and `glob` via `--available-tools`. Shell, write, and URL permissions are denied; the temporary directory is disallowed; `COPILOT_HOME` points to an empty directory with no plugins and no configured MCP servers. The working directory is the bundle, and the reviewer reads no file outside it.
- **Deterministic scoring.** A row belongs to the suite grading highest on it, `equal` on a tie, and `neither` when no suite proves anything about it; among `neither` rows, one with an unreadable test is `unread`. Hollow counts `empty` tests plus passing tests graded `0` on every row citing them. A review placing no test on a row is shown and not scored.

### Non-blocking failures

Report and review errors print a warning and leave the verdict and exit code unchanged. This covers failed fact collection, unreadable env-file credentials, an unreachable contract, a missing or nonzero-exiting reviewer, and file write failures. Sources that cannot be staged for the reviewer, or a review response the page cannot render, drop the review while keeping the run's fact page.

### Rejected alternatives

- **Rejected: judge an empty test by its duration.** Needs no source files, but a test returning after its setup runs as long as one that asserts.
- **Rejected: call a model API from the CLI.** Removes the dependency on an installed reviewer, but forces the CLI to hold an API key.
- **Rejected: let a finding fail the run.** Would turn a hollow suite red, but two reviews of the same commit differ in what they select, and a verdict that varies across runs of one image gates nothing.
- **Rejected: hand the reviewer the Surefire reports.** Holds the most evidence about failures, but captured output contains the run's minted bearer tokens.
- **Rejected: write the page beside the working directory.** Needs no printed path to locate, but the page names the environment and lands inside checkouts.

## Consequences

- The map is a reading, not a measurement. Three reviews of one partition commit each placed 30 rows with the same split and found the 15 empty authentication tests. They differed on findings below high, and one graded two create rows as state proven where the others found none. Every score inherits that variance, and the page records the reviewer, model, and effort that produced it.
- `--review` sends the suites' sources and run facts to the reviewer's service. `--report` alone sends nothing.
- Redaction works by value and pattern. A credential logged in failure output under a name that does not read as a credential reaches the page.
- The Java reader is not a compiler. It reads `.java` only and does not follow `implements`; a suite written in another language, or a test inherited from an interface default method, receives counts with no `empty` finding.
- A contract omits operations the service hides. Partition's create, update, and delete operations are absent from its `api-docs`, so their rows appear only where a reviewer adds them, and an untested hidden operation has no row.
- Three runs of partition's two suites (53 tests against 12 published rows) took 348, 357, and 387 seconds, of which the review took 154, 167, and 185 seconds.
- Pages stay in the temporary directory until a later write deletes files older than 7 days. Windows does not clear that directory, making the CLI's own deletion the only cleanup there.
- Copilot sign-in survives the empty `COPILOT_HOME` on macOS. That behavior is unproven on Linux and Windows.
- `copilot` is not part of `spi check`.
