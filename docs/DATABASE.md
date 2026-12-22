# Databases: sources, targets, lookups and checks

A `database` connection can be a **source** (a table, a view or a SQL query), a **target** (a table: insert, upsert or update), and **reference data** for lookups and for
`exists` / `not exists` checks. Decisions #107-114.

## Connecting

Choose **Connect using** on the Connections page:

| Method | You give | Connects with |
|---|---|---|
| Host and port | database type (PostgreSQL, Oracle, SQL Server, MySQL, MariaDB, SQLite), host, port, database / Oracle service name or SID / SQL Server instance, extra driver options | psycopg, python-oracledb, pyodbc, PyMySQL, sqlite3 |
| JDBC URL | `jdbc:oracle:thin:@//host:1521/SERVICE`, `@host:1521:SID`, `@(DESCRIPTION=...)`, `@ALIAS?TNS_ADMIN=dir`, `jdbc:postgresql://host:5432/db?ssl=true`, `jdbc:sqlserver://host:1433;databaseName=db;encrypt=true`, `jdbc:mysql://host/db`, `jdbc:mariadb://host/db`, `jdbc:sqlite:path` | the same native drivers: **no Java is used**. The JDBC URL is only the address format; other JDBC databases (DB2, Teradata, Snowflake, ...) are refused with a pointer to ODBC |
| Oracle TNS | a TNS alias + the directory holding `tnsnames.ora` (`TNS_ADMIN`), or a full `(DESCRIPTION=...)` | python-oracledb **thin mode** (no Oracle client installation); its own parser resolves aliases, address lists and failover addresses |
| ODBC | a DSN configured by an administrator on the machine, or a connection string (`DRIVER={...};SERVER=...` / `HOSTNAME=` / `DBQ=file`); SQL dialect `generic` (any ODBC driver) or `mssql` | pyodbc with the vendor's ODBC driver |
| SQLAlchemy URL | `postgresql+psycopg://host/db` (the original form; existing connections keep working) | SQLAlchemy |

**Credentials** are always the separate *User name* setting and the write-only *Password* secret (resolved on the Secure Agent for agent-bound connections).
A password, `PWD=`, `user=`, `password=` or similar inside a URL, JDBC URL, ODBC string or extra options is **refused at save time** (settings are stored and shown in clear);
the user name and password are added to the ODBC string at connect time with ODBC escaping, so a `;` or `}` in a password cannot inject connection attributes.

**Where a connection may go** follows the same outbound policy as every other connector: loopback, link-local and cloud-metadata addresses are always refused;
private addresses only when an administrator enables `UDI_ALLOW_PRIVATE_CONNECTORS` (or the connection runs through a Secure Agent, whose own host allowlist applies).
For TNS the hosts inside `tnsnames.ora` are checked, every address of a failover list. **File-based databases** (SQLite, Access) are refused unless their directory is listed in
`UDI_DATABASE_FILE_DIRS` (on an agent: its `allowed_dirs`): without this, anyone allowed to configure a connection could open any file the server can read, including UDI's own
database. An ODBC **DSN** hides its destination; it is accepted on the control plane (an administrator configured it) and refused by an agent unless the string names a host.

> This is a change for existing database connections: before this release the database connector did not apply the outbound policy. A connection to a private address now needs
> `UDI_ALLOW_PRIVATE_CONNECTORS=1` or a Secure Agent, and SQLite files need `UDI_DATABASE_FILE_DIRS`.

## Reading: table, view or SQL query

* **Table / view**: pick it from the list (the designer reads the database's catalogue), optionally choose columns. Rows are read in a stable order: the primary key, or the
  **Order by** columns you give. Views and keyless tables need *Order by* for a run that is interrupted to restart exactly where it stopped (a warning says so).
* **SQL query**: one `SELECT` (or `WITH ... SELECT`). Values go in as `:name` parameters, never typed into the SQL. The query is checked before it runs: a second statement, or any of
  `INSERT UPDATE DELETE MERGE DROP ALTER CREATE TRUNCATE GRANT EXEC CALL INTO ... FOR UPDATE SET PRAGMA LOAD ...` outside string literals and comments, is refused; and it runs in a
  **read-only transaction** where the database has one (PostgreSQL, Oracle, MySQL; SQLite `query_only`; ODBC read-only connection attribute; SQL Server has none).
  **These are defences in depth, not the control: give source connections a read-only database login.** A SELECT can still call a function with side effects or run for a long time.
* **Test** (in the designer) runs the definition in the chosen environment and shows the columns, the first rows and warnings (needs `data.preview`).
* Two result columns with the same name are refused (one value would be lost); give them aliases.

## Writing: insert, upsert, update

| Option | Meaning |
|---|---|
| Write method | `insert` (default), `upsert` (update when the key exists, else insert), `update` (existing rows only; a missing key is rejected `NO_MATCHING_ROW`) |
| Key columns | for upsert/update; default: the table's primary key |
| When the database refuses a row | `reject` (default): that row is reported, the rest are written; `fail_chunk`: nothing of the chunk is written |
| Date formats | extra `strptime` formats besides ISO `YYYY-MM-DD[ HH:MM:SS]` |
| Replace all rows | delete every existing row once per run, in the same transaction as the first rows written (also when the source is empty) |

Before anything is sent, every value is converted to its column's type (`"42"` to a number, `"2026-01-31"` to a date, `"yes"` to true) and checked against length and NOT NULL;
a value that cannot fit is rejected with a reason naming the column (`TYPE_MISMATCH`, `TOO_LONG`, `NOT_NULL`), the same way on every database. If the database itself refuses a
value (duplicate key, foreign key, check constraint), the chunk is redone row by row so that only the refused rows are rejected (`DB_REJECTED`, with the database's message
without the row values it echoes). Errors that are not about a row (permission denied, missing table) fail the chunk; a lost connection is retried.
Rejected rows appear in the run's errors like validation errors, with their record key and payload (payload visible only with `execution.view_payload`).

**Exactly once:** the rows and an entry in the `udi_write_ledger` table (created in the target database on first use; grant CREATE TABLE or create it in advance) commit in one
transaction, so a retried chunk is never written twice.

## Lookups and checks against a table, view, SQL query or file

* **Lookup** ("Reference data comes from: a connection"): match record field(s) against reference key column(s), bring fields in. *When no row matches*: keep with empty fields,
  keep with defaults, or reject (`LOOKUP_MISS`). *When several rows match*: use the first, or reject (`LOOKUP_AMBIGUOUS`). The older form (a reference *step* wired to the `ref`
  port) still works.
* **Validation rules** `exists in` and `does not exist in` (duplicate check, e.g. "order already loaded"): field(s) vs reference column(s) of a table, view, SQL query or file.
  An empty key is left to a `required` rule.
* **Database references are asked per batch** of 500 records (`... WHERE key IN (...)`, up to 400 keys per statement, composite keys as `(a = .. AND b = ..) OR ...`), and answers
  are cached for the run, so a reference table of millions of rows is never loaded. **Files and other connectors** are read once per run, up to 200,000 rows (`max_rows`), and refused
  beyond that rather than silently truncated.
* **Key comparison follows the reference column's type:** for a numeric column `"42"`, `42`, `42.0` match; for a date column `2026-01-31` matches the date; for a text column the
  comparison is exact, so `"007"` never matches `"7"`. When a query's driver does not report column types (SQLite), the type is learned from the first row.
* A lookup or check whose reference connection goes through a Secure Agent is read once (not per batch) when the flow runs on the control plane; flows run whole on the agent use
  per-batch queries there.

## What was tested (and not)

Real database engines available here: **SQLite** (file) and **Microsoft Access through Windows' own ODBC driver**. Tested end to end with them: every source kind, parameters,
ordering and restart, the read-only guard and the read-only transaction, insert / upsert / update, conversions and every reject code, row isolation after a database refusal,
exactly-once ledger, replace-all (including an empty source), keyed lookups with type-aware key matching, lookup and exists/not-exists through the engine and through the
platform API, the object picker and Test, and a real-Chrome run: three connection methods configured in the UI (host/port, JDBC, ODBC), a SQL-query source tested in the
designer, an exists-check and a lookup against tables, an upsert target, a run whose rejects are reported correctly (`frontend/e2e/database_orchestrator.py`).

**Not available, so not run against a server:** PostgreSQL, Oracle, SQL Server, MySQL/MariaDB, DB2 or any other ODBC database. For those the address building is unit-tested
(every mode), and the **real drivers** (psycopg, python-oracledb thin, PyMySQL) were made to attempt connections to closed local ports to prove the parameters reach the driver and
failures are reported clearly (Oracle: a TNS alias was resolved from a real `tnsnames.ora` and attempted). SQL generation for those databases (identifier quoting, `IN` lists,
subquery aliases, read-only transactions, savepoints, type mapping from their cursor metadata) follows each driver's documented behaviour and **has not been executed** against
them: expect small adjustments on first contact, most likely in type mapping and identifier case (Oracle upper-case names). A MySQL server runs on the authoring machine but
belongs to its owner and was deliberately not used.

## Limits

* No incremental ("changed since the last run") extraction yet: use a query parameter you set per schedule.
* No database-native bulk load (COPY, SQL*Loader, BULK INSERT): rows are written with parameterised statements in chunks.
* Upsert is "find existing keys, then update or insert" inside the chunk's transaction: correct for one writer per table; two runs writing the same keys at the same time can
  conflict (the database's unique key then rejects the loser's rows).
* Generic ODBC isolates refused rows by the database's statement-level atomicity (true for SQL Server, Oracle, MySQL, DB2, Access): for PostgreSQL over ODBC use
  `on_row_error = fail_chunk`. Some ODBC drivers report column nullability wrongly (the Access driver says NOT NULL columns are nullable); the database still refuses the value.
* If a chunk's write landed but its checkpoint did not (a crash in between), the retry skips it as already written and its per-row rejects from the first attempt are not recorded.
* The mapping sheet's lookups (Integrations > mapping sheet) still read their reference fully through a separate source step.
* The Linux image contains unixODBC but no vendor ODBC drivers (licences): add e.g. Microsoft ODBC Driver 18 for SQL Server in a derived image.
