# ADR-037: `spi test` Reports What a Suite Proves

## Context

A suite's verdict counts tests (ADR-036) but does not say what a passing test proved. JUnit reports a test whose body holds no statement as a pass, so an override that drops its parent's assertion keeps a green count. Knowing which suite guards a service turns on which rows of the service's contract each test asserts on, and how strongly, which must be read from the suite's sources.

A fork also carries suites that overlap. It can stop running a class by excluding it in `.spi/service.yaml`, and that is safe only when each test in the class repeats one that still runs. A judgment about a whole suite does not answer that; a record per test does.

Four constraints shape the design:
- **Ephemeral artifacts.** The run directory holds the Surefire reports and suite sources, and both are discarded when the run ends.
- **Sensitive output.** Surefire reports hold captured stdout and stderr where suites log the bearer tokens the CLI minted.
- **Requests hidden in a client jar.** Acceptance tests call `os-core-test` clients, so a method such as `createRecord()` shows neither the verb nor the path it sends, and some assertions live in that jar.
- **No stored model key.** Reading a test for what it proves requires judgment, and the CLI stores no credential for a model API (ADR-023).

## Decision

`spi test --report` writes one HTML page per run from facts the CLI computes, and `--review` adds a reviewer's reading of the sources to that page: a record of what each test does, and which tests repeat an acceptance test. Neither takes part in a verdict or changes an exit code. Facts live in `src/spi/suite_report.py`, contract loading in `src/spi/suite_contract.py`, review execution in `src/spi/suite_review.py`, the test records and what code derives from them in `src/spi/suite_records.py`, and page rendering in `src/spi/suite_page.py`.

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

### Test records (`--review`)

The reviewer reads one test class at a time and writes a record for each test. Code derives every row, grade, count, and verdict on the page from those records.

| Field | What it holds |
|---|---|
| `runs` | `yes`, or why the test sends nothing: excluded, disabled, setting off, or empty |
| `intent` | One sentence that claims only what the test asserts |
| `calls` | Each request: its role (under test, setup, read back, cleanup), verb, path, expected status, and caller. A call under test also holds whether it carries `data-partition-id`: `sent`, `blank`, or `none` |
| `weak` | Empty, or one sentence on what the method name promises and the code does not produce or would not notice missing |
| `checks` | Each assertion on the calls under test and read back, including those made inside helpers |
| `repeats` | The matching test in the other suite, whether both send the same input, and the checks only one of them makes |

- **Bundle.** Each read stages the class, the classes and suite helpers it uses, the suite's properties files, its Maven arguments, the contract rows, the client map, and the same files for its counterpart. Run results are not staged; the CLI joins them to the records by test name.
- **Callers.** The resolver's report does not say which caller a variable holds. The CLI matches each resolved value against the bearers it minted and stages only the variable's name and its caller's name (`deploy`, `member`, `no access`, or a role).
- **Implied checks.** The prompt counts a check that a call makes by failing, such as Gson's `getAsString` on an array, which throws unless the array holds one element. Absence and count checks name their field.
- **Shape.** The CLI refuses an answer outside the record shape and reads the class again, up to three attempts. A class with no valid answer is marked unread, and its tests are never called covered.
- **Concurrency.** Four reads run at once, with one line of progress per class.

### Client map

`src/spi/test_clients/` ships one file per `os-core-test` version: the verb and path of each client method, how the jar picks a caller and headers, and its assertion helpers. `scripts/test_client_map.py` generates each file from the jar with `javap`, and the CLI picks the file by the version in the suite's `pom.xml`. Maps ship for 1.2.1 and 2.2.1. With no file for that version, the page names the missing version, and a test that calls the jar is never called covered.

### Repeats

- **Reference suite.** Each suite in the run is compared with `acceptance`. A run without `acceptance` or without a second suite yields records and no repeats.
- **Pairing.** Classes pair by name once `Test`, `Tests`, `Integration`, `Api`, `Acceptance`, and `Azure` are removed, then by the most test methods in common. A class left unpaired is shown as having no counterpart, which keeps it.
- **Verdict.** Code sets one per test:

| Verdict | Condition |
|---|---|
| `covered` | Same input, and no read lists a check that only this test makes |
| `covered but for content type` | Same, except for a check of the response's content type |
| `sends nothing` | `runs` is anything but `yes` in every read of the test |
| `keep` | Any other test |

- **Partition header.** A test is `keep` when any read of it and any read of its counterpart differ on whether the call under test carries `data-partition-id`, whatever the reads say about the input. Client code adds this header out of sight, so a reader can note the difference and still call the input the same. A missing `content-type` or `correlation-id` does not separate two tests unless one of them is about its absence: some integration helpers never send `correlation-id`, and comparing it would keep every test in those suites.
- **Confirming read.** Both classes of a pair are read, each comparing itself with the other. When a pair has a test on the first two verdicts, both classes are read again. A check that any of the four reads assigns to this test alone counts against covering it.
- **Third read.** When the two reads of a class disagree on what one of its tests checks, the class is read a third time. Each test then keeps the record nearest the checks that at least two of the three reads list; with no third answer, the first read stands. A test the first read leaves out is added when both later reads hold it. Reads that only shorten a field's path (`field id` for `field records.id`) agree. The settled record is what the page shows, and it never makes a test safer to drop: the verdicts still rest on the first four reads.
- **Classes.** A class is listed as one that can stop only when no test in it is `keep`. A reported test that the first read leaves out stays on the list, as `keep` unless the later reads say it sends nothing. The page separates classes that lose nothing from classes that lose a content-type check. The list is a proposal: the CLI edits no descriptor, and a person confirms each pair against its source before excluding the class.

### Saved records

Records are written to `~/.cache/spi/test-records/<service>.json` (under `XDG_CACHE_HOME` when it is set), owner-only, holding no host, token, or run result. Each entry is keyed by a digest of its bundle, the prompt, the model, and the effort. A class whose digest matches is not read again, so a review stopped midway resumes, and a change to a class, its counterpart, or a shared helper causes a new read. A finished review keeps only the entries it used. The page prints the file's path.

### Contract rows and scoring

- **Service contract.** `--review` fetches `api-docs` at the service's endpoint over HTTPS without a token. A row is one operation and one documented response below 500, named `METHOD /path :: code`. A record adds a row the contract omits.
- **Placement.** A test lands on the row of each call under test, and at grade `1` on the row of a read back whose status it checks. A call that accepts several statuses lands on no row.

| Grade | What the test proves |
|---|---|
| `0` | Nothing |
| `1` | Status code |
| `2` | Response body or headers |
| `3` | State read back after a write |
| no grade | Body could not be read |

- **Scoring.** A row belongs to the suite grading highest on it, `equal` on a tie, and `neither` when no suite proves anything about it; among `neither` rows, one with an unreadable test is `unread`. Hollow counts passing tests that send nothing or are graded `0` on every row they reach. A review placing no test on a row is shown and not scored.
- **Suites needed.** `acceptance` is needed when it proves a row. Another suite is needed while any of its tests is `keep`.
- **Closing read.** One last read takes the records, not the sources, and writes the findings and the behavior no suite checks. The CLI drops any finding that cites a test this run did not report. Each gap lists the contract rows it covers; the CLI drops a gap that lists a row some test reaches, and the page prints the rows beside the text.

### Page sections

The page keeps its order: verdicts, totals, judgment, suites, findings, contract matrix, and each suite's detail. The records add two parts. "Which integration tests repeat an acceptance test" sits before the contract matrix and groups classes into can stop with nothing lost, can stop losing a content-type check, and keep; each class opens to its tests, their counterparts, and what is lost without them. "All tests" shows each test's record, with its `weak` sentence, beneath its status and time.

### Suites read whole

The record shape describes JUnit tests. When any suite in the run holds a `.feature` file or is not a Maven suite, one read covers the run's suites together and returns contract rows, grades, findings, and gaps, with no records or repeats. That read sees the run's facts: statuses, durations, and redacted failure excerpts. The CLI keeps a grade only on tests that ran and were not skipped, sets a cell whose tests are all `empty` to `0`, and sets a cell whose tests are all `outside` or `empty` to `unread`.

### Sandboxed reviewer

The reviewer runs as `copilot -p` with Opus 5.5 at medium effort (`SPI_TEST_REVIEW_MODEL` and `SPI_TEST_REVIEW_EFFORT` override them). Copilot receives only `view`, `grep`, and `glob` via `--available-tools`. Shell, write, and URL permissions are denied; the temporary directory is disallowed; `COPILOT_HOME` points to an empty directory with no plugins and no configured MCP servers. The working directory is the bundle, and the reviewer reads no file outside it.

### Non-blocking failures

Report and review errors print a warning and leave the verdict and exit code unchanged. This covers failed fact collection, unreadable env-file credentials, an unreachable contract, a missing or nonzero-exiting reviewer, and file write failures. Sources that cannot be staged for the reviewer, or a review response the page cannot render, drop the review while keeping the run's fact page. A class that cannot be read is marked unread and the rest of the review stands.

### Rejected alternatives

- **Rejected: judge an empty test by its duration.** Needs no source files, but a test returning after its setup runs as long as one that asserts.
- **Rejected: call a model API from the CLI.** Removes the dependency on an installed reviewer, but forces the CLI to hold an API key.
- **Rejected: let a finding fail the run.** Would turn a hollow suite red, but two reviews of the same commit differ in what they select, and a verdict that varies across runs of one image gates nothing.
- **Rejected: hand the reviewer the Surefire reports.** Holds the most evidence about failures, but captured output contains the run's minted bearer tokens.
- **Rejected: put the per-test read behind its own option.** Leaves the cost and output of `--review` unchanged, but gives one page two reviews that can disagree about the same test.
- **Rejected: read a whole suite in one call.** Costs one call per service, but returns grades per row, which cannot show that one test repeats another.
- **Rejected: act on a single read of each pair.** Avoids the confirming reads, but over partition and storage a second pass overturned 5 of the first pass's 62 covered verdicts, and the first overturned none of the second's 57.
- **Rejected: run `javap` during the review.** Handles any jar version, but the paired mode requires only a container engine, not a JDK or a Maven cache (ADR-036).
- **Rejected: keep the records beside the page.** Leaves nothing outside the temporary directory, but the seven-day cleanup would discard them and each review would start over.
- **Rejected: write the page beside the working directory.** Needs no printed path to locate, but the page names the environment and lands inside checkouts.

## Consequences

- A covered verdict is a reading, not a proof. Before the prompt counted implied checks, all four reads agreed on 52 storage tests, and reading both sources by hand found 8 of them wrong. With the rule, each of 48 reads over 12 storage pairs was right: the 10 tests known to be wrong became `keep`, and 53 others kept their verdicts. The rule was written from those same errors, so its reach on other services is unproven. Reads by one model share blind spots, and agreement does not replace the person's check.
- Records are accurate where they were measured. A hand check found 0 of 54 partition judgments and 0 of 60 sampled storage judgments wrong, and the calls recorded matched the request log for 317 and 318 of 318 tests across two passes.
- Two passes placed 352 of 358 tests on the same rows and agreed on 289 of 318 repeats, so counts can move between reviews of one commit. The page records the reviewer, model, and effort that produced it.
- A first review takes longer than the suites' single read. Storage needs 62 reads and 44 confirming reads, 135 minutes of reading in total; partition needs 21 reads and 16 minutes. Four at once read 75 classes in 22 minutes, which puts storage near 34 minutes and partition near 4. Later reviews read only what changed.
- Search, schema, file, and indexer hold `.feature` files, so their suites are read whole and get no list of repeats.
- Each `os-core-test` version a fork adopts needs a client map in a stack release. Until then, tests that call the jar stay `keep`. Legal pins 1.2.2, which has no map yet.
- The levers are coarser than the verdicts. A fork excludes whole classes, so a covered test beside a `keep` test keeps running.
- The closing read selects, and two runs over one commit select differently. Five runs over storage's records each cited 8 findings and 8 gaps, in 88 to 143 seconds. Without listed rows, one run claimed that no test checks a 401 where one does. The listed rows hold when the sentence beside them overstates, so the rows are the claim. The `weak` sentence stays on the test's record whether or not the closing read selects it; two passes agreed on 25 tests and differed on 7.
- The caller matching is unproven.
- `--review` sends the suites' sources, helpers, and properties files to the reviewer's service, and run facts as well for suites read whole. `--report` alone sends nothing.
- Redaction works by value and pattern. A credential logged in failure output under a name that does not read as a credential reaches the page.
- The Java reader is not a compiler. It reads `.java` only and does not follow `implements`; a suite written in another language, or a test inherited from an interface default method, receives counts with no `empty` finding.
- A contract omits operations the service hides. Partition's create, update, and delete operations are absent from its `api-docs`, so their rows appear only where a reviewer adds them, and an untested hidden operation has no row.
- Pages stay in the temporary directory until a later write deletes files older than 7 days. Windows does not clear that directory, making the CLI's own deletion the only cleanup there.
- Copilot sign-in survives the empty `COPILOT_HOME` on macOS. That behavior is unproven on Linux and Windows.
- `copilot` is not part of `spi check`.
