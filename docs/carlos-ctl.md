# carlos-ctl — post-install configuration and administration

`carlos-ctl` is the administration command for a CARLOS EMR server installed
from the Debian packages. It is the one tool an operator needs day to day:
every routine job — health checks, logs, restarts, schema migrations,
certificates, the web application firewall, backups and restore drills — is a
`carlos-ctl` verb, run with `sudo`.

This page is the GitHub-readable companion to the documentation that installs
with the packages (`man carlos-ctl` and
`/usr/share/doc/carlos-emr/README.Debian`), so you can read it *before* you
have a server. For the install itself, start at the application's
[docs/install-deb.md](https://github.com/carlos-emr/carlos/blob/develop/docs/install-deb.md).

The command ships in its own package, `carlos-ctl` (this repository), which
`carlos-emr` depends on; through carlos-emr 2026.08.0-alpha15 it was part
of `carlos-emr` itself. The two version independently: the CLI is a driver
over what `carlos-emr` installs (its Flyway migrations, helper scripts,
configuration skeletons and the OSCAR 19 import manifests under
`/usr/share/carlos-emr/o19-manifest/`), so a schema change ships with
`carlos-emr` and never needs a CLI release. On a host where `carlos-emr` is
not installed every verb refuses with one line saying so, and
`carlos-ctl check` reports both package versions first.

Under the hood the command is a small shim (`/usr/sbin/carlos-ctl`) around a
Python package installed at `/usr/lib/carlos-ctl/carlos_ctl/`. The
[carlos-podman](https://github.com/carlos-emr/carlos-podman) deployment ships
its own `carlos-ctl` (project `carlos-podman-ctl`) with the same name,
language, and overlapping verbs
(`check`, `db`, `db-migrate`, `db-users`, `backup full|verify|status`,
`cert-renew`, `rotate`), so operators can move between the two deployments
without relearning. The old `carlosctl` spelling still works and prints a
deprecation note.

## The one command to remember

```bash
sudo carlos-ctl check
```

`check` probes the whole deployment — services, process ownership, network
exposure, TLS, live WAF blocking, a live DrugRef lookup, schema state, and
backup freshness — and tells you what is wrong in plain language. Run it
after installing, after upgrading, after changing configuration, and first
thing when anything misbehaves.

## The configuration loop

All operator-owned configuration lives under `/etc/carlos-emr/`. The package
writes these files once at install time and **never overwrites them again** —
an upgrade will not undo your edits. The loop is always the same: edit the
file, then run the verb beside it.

| File | What it holds | After editing, run |
|---|---|---|
| `/etc/carlos-emr/carlos-emr.env` | Site settings: host name, listen address, billing province (read-only after install), Java heap, timezone | `sudo carlos-ctl init-config` — re-renders *and applies*: nginx reload, certificate refresh, and it tells you if a restart is also needed |
| `/etc/carlos-emr/carlos.properties` | CARLOS application settings | `sudo carlos-ctl restart` |
| `/etc/carlos-emr/backup.env` | Backup repository and credentials (`RESTIC_REPOSITORY`, `RESTIC_PASSWORD`) | nothing — the next timer run reads it; prove it now with `sudo carlos-ctl backup full` |
| `/etc/carlos-emr/modsecurity/` | WAF policy and site-specific rule exclusions | `sudo carlos-ctl waf reload` |
| `/etc/carlos-emr/tomcat/` | Tomcat server configuration | `sudo carlos-ctl restart` |

Notes a first-time operator should not learn the hard way:

- `carlos-emr.env` is parsed by systemd, **not** by a shell: no command
  substitution, no variable expansion, and values with spaces need quotes.
- Upgrades never add new keys to your copy. After an upgrade, compare with
  the shipped skeleton in `/usr/share/carlos-emr/skel/` to see what is new.
- `backup.env` is deliberately unreadable by the application account — that
  separation is what stops a compromised EMR from deleting or decrypting its
  own backups. **Copy `RESTIC_PASSWORD` somewhere off the host**: without it
  every backup the machine has ever written is permanently unreadable.

## Post-install configuration, in order

The first-hour walkthrough in [docs/install-deb.md](https://github.com/carlos-emr/carlos/blob/develop/docs/install-deb.md#quickstart--the-first-hour)
covers this end to end; the short version, in the order that retires the most
risk first:

1. **Verify** — `sudo carlos-ctl check`, and confirm the eForm render browser
   (`sudo systemctl status carlos-emr-render-browser`).
2. **Credentials** — `sudo cat /etc/carlos-emr/initial-admin.txt`, log in,
   complete the forced password reset, create real named accounts, disable
   the seeded `carlosdoc` account, delete the file. If the install-time
   replacement was declined or failed, run `sudo carlos-ctl bootstrap-admin`
   before anything else.
3. **Backups offsite** — set an offsite `RESTIC_REPOSITORY` in `backup.env`,
   copy `RESTIC_PASSWORD` off the host, then prove the pipeline:
   `sudo carlos-ctl backup full && sudo carlos-ctl backup verify`.
4. **Real TLS** — once DNS resolves and port 80 is reachable:
   `sudo carlos-ctl cert acme you@example.ca`.
5. **Read the installed reference** —
   `/usr/share/doc/carlos-emr/README.Debian` marks the decisions only an
   operator can make (**DECIDE THIS**): backup custody and log retention.

## Verb reference

What `carlos-ctl --help` prints, grouped the way `man carlos-ctl` documents
it. Everything runs with `sudo`.

### Diagnosis

| Verb | What it does |
|---|---|
| `check` | Full deployment check — start here |
| `status` | systemd status of the EMR and its timers |
| `logs [args]` | The EMR/Tomcat journal (`journalctl -u carlos-emr`); `-f` follows, `-n 200` tails |

### Service control

| Verb | What it does |
|---|---|
| `restart` | Restart the EMR — applies configuration changes; the webapp takes about two minutes to redeploy |
| `start` / `stop` | Start or stop the EMR |

### Database and schema

| Verb | What it does |
|---|---|
| `db [args]` | SQL shell on the EMR database as root (interactive with no args; `-e` and redirects pass through, e.g. `sudo carlos-ctl db < f.sql`) |
| `db-info` | Show the Flyway schema migration state |
| `db-validate` | Verify the schema matches the deployed WAR |
| `db-migrate` | Apply pending migrations — **back up first**. `--local-area-code NNN` completes seven-digit phone numbers; a warning (not a failure) follows if values remain unconverted. A failed migration is cleared with `db-repair`, then `db-migrate` again |
| `db-baseline` | Adopt an existing pre-Flyway (OSCAR 19 / OpenO) database: reconcile the live schema up to the genesis, prepare the adopted data for the forward migrations, then stamp (`--dry-run`, `--stamp-only`) — see [OSCAR 19 adoption](https://github.com/carlos-emr/carlos/blob/develop/docs/oscar19-legacy-adoption.md) |
| `db-repair` | Fix `flyway_schema_history` after a failed migration |
| `db-apply-settings` | Restart MariaDB if it is not running the settings in the CARLOS drop-in |
| `db-dump` | Consistent dump to stdout |
| `db-users` | (Re)create the databases and least-privilege accounts: `carlos` (application), `drugref`, `backup` (read-only) and `carlos_report`, the read-only account Query by Example runs as. `carlos_report` gets SELECT only on the tables the deployed WAR's grant list (`WEB-INF/classes/db/reporting/carlos_report_grants.sql`) calls reportable; the list is applied again after every `db-migrate`. The list grants every login the account has, so a `carlos_report` login for any host other than localhost and 127.0.0.1 is dropped before it runs |
| `demo-data` | Load the fictitious demonstration dataset (~3000 `FAKE-` patients, 60 fake specialists) into an **empty**, freshly migrated database — what answering yes to the installer's demonstration-data question runs; refuses on any database holding patients, and the only removal is `destroy-data` |
| `phone-convert` | Convert every stored phone and fax number to E.164 — **back up first**, **stop CARLOS first** (root). `--dry-run` prints counts only and needs no stop; `--local-area-code NNN` completes seven-digit numbers. The summary counts by kind and fix, seven-digit numbers, `phoneprefix`, skipped table/field and reason, emptied values, added rows and a warning when values were not stored; never a number. Originals stay in `phone_number_original` |

### Certificates

| Verb | What it does |
|---|---|
| `cert status` | What certificate is being served |
| `cert selfsigned` | (Re)generate the self-signed certificate |
| `cert acme <email>` | Switch to a Let's Encrypt certificate (needs public DNS + port 80) |
| `cert manual` | Adopt a certificate you placed at `/etc/carlos-emr/tls/` |
| `cert-renew` | What the twice-daily renewal timer runs |

### Web application firewall

| Verb | What it does |
|---|---|
| `waf status` | ModSecurity engine state and file locations |
| `waf tail [lines]` | Recent WAF blocks, human-readable — the first stop when a request vanishes without reaching the application |
| `waf reload` | Apply edited exclusion/policy files |
| `waf detect-only` | Stop blocking (triage only — heed the warning it prints) |
| `waf blocking` | Resume blocking |

### Backups

| Verb | What it does |
|---|---|
| `backup full` | Take a backup now |
| `backup verify` | Restore the newest backup into a scratch database — the proof the pipeline works. Fails also when the file backup lacks a form release that the restored records need |
| `backup status` | When backups and restore drills last succeeded |
| `backup snapshots` | List what is in the repository |
| `backup restic <args>` | Raw restic against the configured repository |

### Native forms

See [Native forms](#native-forms-1) for how these work together.

| Verb | What it does |
|---|---|
| `forms status [--json] [--quick]` | The generation in use, every form with its state and number of saved records, historical sources without a form, and everything that is wrong. Exit status 0: in order; 1: a problem; 3: something could not be checked, for example because MariaDB did not answer. `--quick` neither asks CARLOS nor counts historical rows |
| `forms verify DIR\|ARCHIVE...` | Check packages without installing them. `--grants FILE` also compares a file of reviewed permissions with them |
| `forms install DIR\|ARCHIVE...` | Install or update forms. Shows the change and asks (`--dry-run`, `--yes`). `--grants FILE`, `--grant-source KEY`, `--grant-setting NAME`, `--grant-address PATH`, `--grant-name NAME`, `--fitting`, `--required`, `--history`, `--opens SHA256`, `--print-correction SHA256`, `--unrevoke` |
| `forms remove ID` | Stop new records of a form. Saved records stay readable, unless `--revoke` is given. `--release`, `--allow-required` |
| `forms rollback [GENERATION]` | Go back to the previous generation, or to the one named |
| `forms list-generations [--json]` | The generations on this host |
| `forms prune [--keep N]` | Delete old generations that no saved record needs |
| `forms inventory apply FILE` | Register the reviewed historical sources of this site |
| `forms convert-engine TABLE --to Aria` | Convert the MyISAM table of a historical source, with CARLOS stopped |

### Provisioning

| Verb | What it does |
|---|---|
| `init-config` | Re-render and apply configuration from `carlos-emr.env` (nginx reload, certificate refresh) |
| `bootstrap-admin` | Reset the seeded administrator credential to random values in `/etc/carlos-emr/initial-admin.txt` |
| `rotate` | Rotate every generated database password |

### Decommissioning

Removing or purging the packages **never** destroys clinical data: not the
databases, not the document store, not the backups. Deliberate destruction is
its own explicit command, and it makes you type the host's own configured
name back to it:

```bash
sudo carlos-ctl destroy-data --confirm <server-name>
```

## CDS export adapter

`carlos-ctl cds-export --help` documents the export argument contract. Clinical
execution requires the matching Java export engine and an advertised qualified
profile. The OntarioMD engine has passed installed root-delegated clinical
export/download and authenticated asynchronous browser qualification checks.
The [export command contract](cds-export-command.md) records the shared process
transport, exact delegation scope, lifecycle, compatibility and completion rules.

## Native forms

A native form package carries the FHIR R4 Questionnaire, its layout, rules,
translations, images and PDF templates. No media needs to be installed in
CARLOS beforehand. A clinic can install a new unsigned package without an
external catalogue or a list of expected digests. The installer checks the files
against the supplied manifest. The manifest digest identifies that exact release.
CARLOS reads the packages; `carlos-ctl` decides which ones are there. A package
contains no code that runs, and it cannot give itself access to anything. The
operator sees what it asks for, and decides.

Packages are installed below `/var/lib/carlos-emr/native-forms`. The property
`carlos.forms.root` changes that, and `-Dcarlos.forms.root=` in `CARLOS_JAVA_OPTS`
of `carlos-emr.env` comes before the property, as in CARLOS. Root owns the files and CARLOS can only read
them:

```
CURRENT                       name of the generation in use
HISTORY                       one line for each change: time, action, from, to
generations/<name>/policy.json     which packages, their digests and permissions
generations/<name>/inventory.json  historical sources of this site
generations/<name>/packages/...    complete copies of the packages
```

Every change writes a complete new generation beside the others, checks it with
the installed CARLOS, and then replaces `CURRENT` in one step. An interruption
at any point leaves the old generation in use. CARLOS notices a change within
seconds and needs no restart.

### Installing and updating

```bash
sudo carlos-ctl forms verify ./my-form-1.2.0.zip
sudo carlos-ctl forms install --dry-run ./my-form-1.2.0.zip
sudo carlos-ctl forms install ./my-form-1.2.0.zip
```

- A package is a directory, a zip or a tar archive. Links, unlisted files, wrong
  digests, paths that lead out of the package and oversized archives are refused.
- The installer shows the declared form standard, counts of images and PDFs,
  and the licence. A v1 package without `formStandard` uses the original
  `carlos-modular` reader at version `1.0.0`. The installed CARLOS schema
  determines which declarations it accepts. Optional manifest `extensions`
  stay with the package. Their identifiers are never fetched and their contents
  confer no permissions.
- The plan shows what the package may do. In an update, `(NEW)` marks what the
  release before it could not do.
- Four things are never given silently. Without a permission the command stops,
  names each one, and shows the options to add. `forms verify` shows the same
  beforehand. An update keeps the permissions of the release before it.

  | Option | Permission |
  |---|---|
  | `--grant-source KEY` | Read a historical source, and write to it if the form keeps its records there |
  | `--grant-setting NAME` | Read this setting of the site or of the signed-in user. CARLOS refuses a setting that looks like a credential, also with a permission |
  | `--grant-address PATH` | Answer this address of CARLOS, such as `/form/formexample`, instead of the page that is there, for everyone. Refuse any that is not a former page of this form |
  | `--grant-name NAME` | Open for this original form name or form class |

  A release that is only installed for its saved records needs no address and no name.
- For many packages the permissions can come from a file, see [below](#permissions-from-a-reviewed-file).
- The historical sources of the site are compared with the database first. Another
  key for a table that the database has registered, a missing table or a missing
  column stops the installation, because CARLOS would refuse the source and the
  form would answer with an error. The message names the key to use: the key of an
  existing table is the name of the table. If MariaDB does not answer, the command
  says `not checked`, and a dry run ends with exit status 3.
- A repository can hold the forms of several provinces. `--fitting` leaves out the
  packages whose historical source this site does not have, and names each of them
  with the reason. Without it such a package stops the command.
- One release number has one content. An older release is refused, unless
  `--history` installs it for the records that were saved with it.
- The release that an update replaces stays installed, because its records open
  with exactly that release. It is dropped by a later install, when no saved
  record or draft refers to it and the generation has been in use for a day.
  Without an answer from MariaDB nothing is dropped.
- `--opens SHA256` states that the new release was reviewed for records saved
  with an earlier manifest. It can change how clinicians open, edit and
  print those records. Repeat the review for each later release. FHIR export of an existing
  versioned response still requires the release that recorded it.

### Offering a corrected print of an earlier record

If a report clips a saved answer, an operator can install a fixed report and
offer a corrected copy alongside the original. CARLOS renders the PDF when
the clinician chooses **Print corrected copy**. This cannot recover a value
that was never saved.
Find the earlier release of the same form in `forms status --json` and use its full
`manifest` value. The example assumes `OLD_MANIFEST` contains those 64 hex digits.

```bash
sudo carlos-ctl forms install ./my-form-1.2.1.zip --print-correction "$OLD_MANIFEST" --dry-run
sudo carlos-ctl forms install ./my-form-1.2.1.zip --print-correction "$OLD_MANIFEST"
```

Install one active package at a time for this option. Repeat `--print-correction`
for each earlier installed release that needs the fix. CARLOS checks compatibility
before activating the change. A corrected print leaves saved answers, normal
printing and FHIR export with their original release. The same earlier manifest
cannot also be listed under `--opens`.

The option only applies to the active release you chose. A subsequent release
needs an explicit decision again. Revoking or dropping the original release also
removes its corrected print. `forms status` shows the mappings in effect.

### Removing and restoring releases

`forms remove` stops new records. `forms remove --revoke` also stops opening the
records of that release, and a rollback does not undo that; `--unrevoke` does.
`forms rollback` keeps the current inventory, and the releases of records that
were saved since.

### After an update of CARLOS

The installed CARLOS decides which packages it can use. A newer CARLOS can refuse a
package that the one before it accepted, so update the packages together with it, and
ask afterwards:

```bash
sudo carlos-ctl forms status
```

- The command names each installed release that this CARLOS refuses, with the reason,
  and ends with exit status 1. With `--quick` it does not ask CARLOS, so it does not
  find a refused release.
- A refused release opens no record. Its saved records stay in the database unchanged.
  If there are any, the command says so and prints the command that is needed:

  ```bash
  sudo carlos-ctl forms install PACKAGE --opens <sha256 of the refused manifest>
  ```

  `--opens` states that somebody reviewed the new release for these records. Without
  it the new release is installed for new records only, and the saved ones stay closed.
  The install then ends with the same command and the path of the new release.
- A changed package needs a new release number. With the old number it is refused,
  because one release number has one content.
- The other forms can be used and changed as before.
- `forms install` with a package that is installed already asks CARLOS again. It ends
  with exit status 1 if CARLOS now refuses that package. `forms verify PACKAGE` also
  says when the installed release of the same form is refused.

### Permissions from a reviewed file

A repository of packages can keep the permissions of its packages in one file, so
that a change of them is reviewed like a change of a package:

```bash
sudo carlos-ctl forms install --grants grants.json --fitting packed/* --dry-run
```

```json
{"format": 1, "packages": [
 {"id": "my-form", "release": "1.2.0", "manifest": "<sha256 of manifest.json>",
  "sources": ["formExample"], "settings": ["site.setting.clinic_no"],
  "addresses": ["/form/formexample"], "names": ["Example"]}]}
```

- An entry counts for the package with exactly this digest. An entry for the same
  form with another digest or release stops the command, because the package
  changed after the review.
- An entry lists what the package asks for and nothing else. More than that stops
  the command, less is refused as without a file. An empty list can be left out.
- The command names the file with its digest and the number of permissions, and the
  plan shows every one of them before the question. Entries for packages that this
  command does not install or check are left out, and it says how many.
- `--grants` can be repeated and combined with the `--grant` options.
  `forms verify --grants FILE` compares a file with packages and changes nothing.

The file is as good as its review. Take it from the same place as the packages, and
read the addresses, the names and the sources in the plan.

### Historical sources

A historical source tells CARLOS in which table earlier records are. Migrations
register the form tables of a site by themselves. A reviewed inventory file adds
what a migration cannot know, such as the tables with the rows of a record:

```bash
sudo carlos-ctl forms inventory apply --dry-run site-inventory.json
sudo carlos-ctl forms inventory apply site-inventory.json
```

The file is checked against the live database: every table and identifying column
must exist, a table that receives new records must use InnoDB, and a source keeps
the table that it had. Columns that the file leaves out keep their registered names.
Nothing is removed by leaving it out, except an installed entry with a wrong key for
a table that the database has registered. A package only names the key of a source,
never a table.

The key of an existing table is the name of that table, and a key that is in use
never changes. If a table was registered under another key by mistake, apply the
corrected file: the key is replaced as long as no installed package, record or
unsaved work names it. Otherwise the command refuses and says which key to use.

Every opened chart asks all form tables for the patient. The database migrations
give the tables that they find an index for that; an import can bring a table
without one. `forms install`, `forms inventory apply` and `forms status` then name
the table and the `ALTER TABLE` statement that adds the index. In the same way they
name a table that uses the engine MyISAM (see the next section). These are notes:
they stop nothing, and `carlos-ctl` does not change the table.

A source whose records are continued in the new engine is `frozen`: no further rows
belong in its table. `forms status` reports rows that were added later.

### Converting a MyISAM table to Aria

Some historical tables have too many columns for InnoDB and use MyISAM, which a
crash can damage. Aria holds the same rows and recovers. No other command
converts a table. Rehearse on a restored copy first, take a backup, and then:

```bash
sudo carlos-ctl forms convert-engine formExample --to Aria --dry-run
sudo carlos-ctl stop
sudo carlos-ctl forms convert-engine formExample --to Aria --confirm formExample
sudo carlos-ctl start
```

1. The checks: the table belongs to a historical source, has a primary key, no
   triggers, partitions or generated columns, passes `CHECK TABLE EXTENDED`, no
   other session uses the database, and there is space for the copies.
2. A backup of the table in `/var/lib/carlos-emr/forms-conversion` (root only). It is
   loaded into a scratch database and compared before anything else happens. It is
   not made with `mariadb-dump`, which rounds `FLOAT` values and whose file turns an
   impossible date into a zero date.
3. A copy with the engine Aria. The row count, `CHECKSUM TABLE`, the definition, the
   next identifier and a SHA-256 over every column of every row must be equal.
4. One `RENAME TABLE` gives the copy the name of the table. Both tables are compared
   again, and any difference puts the original back.

The original stays in the database as `nfold_...`. After you opened records and took a
backup, `--finish` deletes it; `--revert` puts it back as long as nothing was saved.
Both need `--confirm` as well. After an interruption run the same command again: it
continues or starts over, and never changes the original.

### Backup, restore and import

The nightly backup contains the installed forms if the installed `carlos-emr`
includes them in its file backup. `backup verify` fails when it does not and saved
records need them. After a restore, `forms status` names every release that a
restored record needs and that is not installed.

Earlier test versions of CARLOS had native forms before these packages, and their
records are in the same tables. Their files are not in a generation but in the directory that
`structured_forms_root` names and in `<that directory>.archive`. `backup verify`
looks for them there, and does not blame a backup for a release that this host does
not have. `forms status` counts such records in a note. A form that stands for their
table opens them through its columns, so they need neither that release nor `--opens`.

`import-o19` and `db-baseline` refuse a database that already holds saved native
forms: their patient numbers belong to the patients of another database.

## Phone and fax numbers

`phone-convert` rewrites stored phone and fax numbers as E.164 (for example
`+16045550123`, an extension as `;ext=22`); `db-migrate` and `demo-data` do the
same, and `db-baseline --dry-run` reports the counts and names
`carlos-ctl db-migrate --local-area-code NNN` when seven-digit numbers exist.
Before `db-users` configures the application login, `db-baseline --dry-run`
still prints the adoption plan and flags the phone preview as unavailable.

`import-o19 --local-area-code NNN` converts during the import (step `phones`,
between P6 and P7): refused with `--dev-target` and `--mariadb-arg`, kept
across `--resume` (a conflicting code is refused), shown in the dry run as
"Phone numbers (dry run)", and checked against the archive in P7. Converting
needs the service stopped; a failed migration is cleared with
`carlos-ctl db-repair` and then `carlos-ctl db-migrate`. All of it is off
beside a CARLOS whose manifest lacks the `PHONE_CONVERSION` marker.

The import preview reads the staged dump through a temporary, read-only
account. Counts reflect the tables in the dump. If the dump omits
`demographicExt`, the live conversion can add notes and preferences to
the target that the preview could not count. P7 checks these additions
against the committed run. The private import ledger stores a digest of
each new row's ID, patient number, key and value, aggregated across rows.
Verification checks that digest to detect reassigned notes and preferences.
If the import stops after conversion commits, `--resume` recovers the run's
counts. Once conversion starts, a run started without an area code must
also resume without one. `--statement-timeout` applies to both the preview
and the conversion.

On installations with phone conversion enabled, stop CARLOS before
`db-migrate`, the first `demo-data` load, or `phone-convert`. These commands
share the database lock with `import-o19`. The read-only
`phone-convert --dry-run` remains available while CARLOS is running.

If a new demo load stops during conversion, rerun `demo-data`. It checks
whether the conversion committed. If it reports a pending conversion,
keep CARLOS stopped, run `carlos-ctl phone-convert`, then retry the
installation. Existing demo loads from before this tracking began are
left alone.

## OSCAR 19 historical billing files

The dry run and live import look for nonempty files in the backed-up billing
directory. OSCAR can regenerate an older billing file under a shared name,
so the default live import keeps only unambiguous generations backed by a
file. The full source generation tables are preserved in `o19_archive`
and its CSV export. The backup's billing files are restored with the
documents tree for review.

If the clinic confirms that all eligible files with repeated exact names
belong to the highest generation IDs, pass
`--accept latest-billing-generation` before the billing copy starts.
The dry run shows how that choice affects the live rows.

The root-only `billing-files-details.txt` lists each generation's disposition.
An external `HOME_DIR` outside the archive and `--skip-documents` leave
the generation rows in the archive. A file claimed by both billing tables
or filenames that conflict under the target's unique index are also listed
there for review.

Imports that already started copying billing generations finish under their
recorded policy. See the application runbook for those mappings. [Legacy billing filename reconciliation](https://github.com/carlos-emr/carlos/blob/main/docs/o19-import-deb.md#historical-ontario-billing-filenames-beta7)

## What the dry run of an OSCAR 19 import checks

`import-o19 --dry-run` and `o19-preflight` restore the dump and give a
verdict. From 1.6.0 they also make the checks that a real import makes
before it copies the first row. Everything that would stop it there is in
one blocker, `the import would stop before it copies anything`: saved forms
that CARLOS cannot show in full, words in a column that CARLOS stores as a
number, numbers and dates outside the range of CARLOS, billing file names
that are too long, and an `--admin-user` that is already a login of the
clinic. No `--accept` option clears this blocker. Give the dry run the same
`--admin-user` and `--role-template` that the import will get.

These checks only read the restored dump and the CARLOS database. They look
at every number and date column, so the dry run takes longer than before
1.6.0. It prints a line when it starts a group of checks.

The list of `--accept` options at the end of the dry run is the one that the
import needs. It includes `no-content-digests` when the clinic sent no
content digests, and the exit status is then 1 until you add it. The import
itself also asks for `no-pre-backup` when no backup is configured.

A dry run does not check these four things, because they show only when the
import writes: consent decisions that need a privacy review, two rows that a
unique key of CARLOS does not allow side by side, a free provider number for
the new administrator, and whether the server takes the archive columns of a
very wide table. It counts the consent records that will certainly need the
review. The import writes those to a private file and asks for
`--resume --accept review-consent`.

## OSCAR 19 text encoding

`--accept keep-unrepairable-text` carries the full source value when the
import cannot verify a complete repair. Dry runs show the affected columns
and the validation report gives the retained counts.
`--accept charset-repair` authorizes the verified per-value repairs.

## OSCAR databases from other lines

The import maps one OSCAR 19 commit. A clinic on an older OSCAR, or one
that took scripts of a later line (upstream `stable`, Open-O), reaches it
with tables and columns that commit lacks. Three things help with that,
all read from names and declared types, never from a row:

- **Source fingerprint.** The preflight's `source-fingerprint` finding
  (informational, both modes) names the last of OSCAR's dated schema
  scripts (`update-YYYY-MM-DD.sql`) the source has, the exceptions on
  either side of it, and any scripts only later lines carry. The scripts
  and the tables or columns each one left are generated into
  `o19_preflight.py` by carlos's `generate_manifests.py`.
- **Adaptive columns.** A source column the map does not carry is copied
  into CARLOS's column of the same name when the manifest marks that
  column adaptive (a plainly copied table; not a key, generated, login
  or foreign-key column; inherited from OSCAR's lineage rather than
  added by a CARLOS migration) and the source's declaration holds every
  value it can carry unchanged: the same type (for an ENUM or SET, the
  same members in the same order, each spelled exactly, since case and
  inner spaces are part of a value); an integer into one that holds its
  range (ZEROFILL counts as unsigned); text into text that holds as many
  characters (a CHAR only from a CHAR, which drops trailing spaces) or,
  for the TEXT types, as many bytes once in utf8mb4, a character set
  other than utf8/utf8mb4 counted at four bytes for each byte it stores;
  bytes into bytes that hold as many (a BINARY only from the same
  BINARY, which pads). The copy must also change no value the source
  can hold: a nullable source is not copied into a column CARLOS
  declares NOT NULL or reads as a Java primitive (the copy would store
  the type's zero for its NULL), and a DATE, DATETIME or TIMESTAMP is
  not copied into a nullable CARLOS column (the copy would store a zero
  date as NULL). The manifest records CARLOS's side of both. The rule
  reads the declarations alone, so a copied column can never meet the
  width check's refusal, which no `--accept` clears; a column that might
  keeps the `unknown-as-archive` treatment it had before, every value as
  the clinic had it. A column the rule copies needs no sign-off. One it
  leaves to the archive path is an unknown column like any other: it is
  counted by `B2-unknown-columns` and preserved once
  `--accept unknown-as-archive` is given, and `columns-need-ruling`
  lists it with the reason CARLOS's same-named column was not used.
- **Adaptation ledger.** `adaptation-ledger.txt` and
  `adaptation-ledger.json`, written at P2 (dry run included), give one
  line for every staged table and, for each table the import copies or
  merges, for every column of it that is not a routine copy, with the
  decision and why. A table kept whole (reference, archive, drop or
  unknown) is its one line: every column goes where it goes. The ledger
  also names the manifest's tables the dump lacks. `adaptation-ledger.txt`
  lists them in two groups: those whose CARLOS rows stand, under
  `CARLOS's own (empty or seeded) tables stand:`, and those P4 empties of
  the rows the CARLOS host wrote there itself, under `emptied instead:`.
  `adaptation-ledger.json` lists every one in `manifest_tables_absent`
  and the ones P4 empties in `manifest_tables_absent_cleared`, and
  `counts` carries both numbers. The ledger is optional and the writes
  after it are not: P2 writes it only when the workspace's volume keeps
  16 MiB free once it is, for the content-transfer report and the run's
  state, and otherwise logs why and writes none. Both files are written
  under a `.partial` name and published once both are complete;
  `--cleanup` retires any a stopped P2 left with the rest of the run.

All of it is logged where the rest of the import is. P2 prints the
ledger's one-line summary and writes a `P2 adaptation ledger` block to
`report.txt`, after the `P2 preflight` block that records its verdict:
the source fingerprint, then the adapted columns and those awaiting a
ruling, by name. P4 writes an `adaptive columns planned`
block before its prechecks and copies: each column the copy is to fill,
with both declarations and the script CARLOS has it from, and each it is
to archive instead, with why. The rule decides from the manifest, so a
rehearsal plans what a packaged import plans. The copy writes into the
target as the target declares it, so P4 puts the target's own
declaration of each column the copy fills to the same tests, and
requires a text column to be in utf8mb4, as CARLOS declares it. A
target that declares one so that a value would change (a narrower
type, a NOT NULL that would fill a NULL, a nullable date that would
empty a zero date, text in another character set: a development build
or a hand-altered database can), or that computes it (a generated
column, which no copy can write), is refused among P4's pre-checks,
before the first write, with both declarations and why. One that
differs without changing a value, a wider type say, is named in an
`adaptive columns this target declares otherwise than the manifest`
block. A name from the dump is shown with its control characters
escaped. A declared ENUM or SET is shown by its kind and member count,
never its members, which can be values: on the console, in
`report.txt`, in the preflight report and in `adaptation-ledger.txt`.
`adaptation-ledger.json` records each adaptive or refused column's
declarations as the server reports them, members included. In
`import-debug.jsonl` the records of the operations that read or write a
table's column values (its copy's inserts and value checks, and the
copied-value checks after it) carry `adaptive_columns` when the copy
fills any: each one's source column, both declarations, character set
and script, an ENUM or SET by its kind alone. A width check's record
carries only its own column's, if that column is adaptive, and an
operation given its own small context (schema metadata, row counts, a
range's bounds) carries none. A failed read of the ledger's column
definitions, the client failing to start included, is a `failed`
record like any other P2 operation, and P2 goes on without a ledger.
So does a workspace with no room left for the ledger's block in
`report.txt`: P2 has recorded its verdict first, and removes the
ledger's files to give their space back.
With `--debug`, P2 adds an `adaptation_planned` record holding the
ledger's decisions.

The ETL contract is 8 from 1.4.0: an import whose copy started
under an earlier contract finishes with the package that started it.

## OSCAR 19 beta8 import compatibility

The beta8 pair (`carlos-ctl` 1.3.3, schema manifest format 3 and ETL contract
6) preserves `DigitalSignature.demographicId=-1` without rewriting the stored
value. Preflight refuses other invalid patient references and unsupported
module values. P4 freezes a unique owner inferred from the staged source into
an app-owned receipt; P7 verifies that receipt against the source again. A
form submitted after import cannot claim an unassigned signature, and one
without a unique source owner remains stored but unreadable. For eForms, the
receipt considers only saved source `signatureValue` and Rich Text `Letter`
fields, and rejects conflicting patients or modules. The document phase
handles the three known stock Rich Text
Letter assets according to package ownership, normalizes the exact legacy
`${oscar_image_path}/` marker, and ignores comments and script bodies when
enumerating static eForm assets. It checks clinic documents and eForm assets
against the source archive. Final verification repeats the source and
service-account readability checks. Verified private snapshots are reused
between assessment and the real import to reduce disk use.

A beta7 import that has already copied rows cannot resume under beta8.
Restore its pre-import database, document tree and import state, then run a
fresh assessment and import with the matched packages. The
[application runbook](https://github.com/carlos-emr/carlos/blob/main/docs/o19-import-deb.md#beta8-package-pair-and-a-beta7-import-already-in-progress)
has the complete recovery sequence.

### Values that OSCAR 19 left empty

OSCAR 19 has many columns without a stored value (SQL NULL). Where CARLOS needs
one, the import stores the zero of the type: `0`, an empty text, or a zero date.
A required timestamp gets the time of the import. CARLOS needs a value in a
column that it declares NOT NULL. Generic transfers also supply values for
Java primitive fields listed in `PRIMITIVE_COLUMNS`. Verbatim form transfers
preserve SQL NULL, including the Ontario and BC `formRourke2009` histories
with schema map format 9. The importer also checks for invented values when
it resumes an interrupted copy.

- Legacy generic transfers can replace empty checkbox fields with `0`. This affects `b_creatinine` and `b_acRatioUrine` in
  `formLabReq07`.
- `preventions.refused` and `.never` get an empty text. The dashboards compare
  `refused` with the number 0, so they count such a prevention as given. In
  OSCAR 19 the same comparison leaves it out.

The report of the import names every such column and the number of its rows under
"values CARLOS requires, supplied by the server". The tables of the next section
are an exception: they are copied without any change.

### A BC import that stopped with "Out of sort memory"

carlos-ctl 1.5.5 stops an import of the standard OSCAR 19 tables for BC after
the copy, in the documents phase (P5), with `ERROR 1038 (HY001): Out of sort
memory`. MariaDB refuses to sort a table with so many text columns, also when it
is empty: `formIntakeHx` has 294 columns and `formovulation` 364.

At that point every row is copied and counted. The value checks of P7 are
still to come, so do not start CARLOS. Update carlos-ctl to 1.6.0, leave
carlos-emr at its version, and repeat the import command with `--resume`. It
skips the copy, writes the CSV files and verifies the import. An import
continues only with the manifests it began with. If a newer carlos-emr brought
other manifests, restore the pre-import snapshot and start again.

An import that ran with `--accept no-pre-backup` has no snapshot to restore. Set
the server up again instead: `carlos-ctl destroy-data`, `carlos-ctl db-users`
and `carlos-ctl db-migrate`, then a new import. An import only starts on a new
installation, so CARLOS held no records of its own before it. Keep the export of
the clinic outside `/var/lib/carlos-emr/o19-import`, because `destroy-data`
deletes that directory.

1.6.0 raises `sort_buffer_size` to 64 MB for the one connection that writes
these files. The setting of the server is not changed.

### Native form history from OSCAR Galaxy 19

Use CARLOS schema map format 9 with carlos-ctl 1.6.2 or later. This adds
verbatim Rourke 2009 history in Ontario and BC to the format 8 coverage of
Rourke 2017, BC-AR 2020 and the optional native Invoice.
Form packages and their approved catalogue govern display. Import
uses the ordinary `import-o19` workflow and needs no activation option.
Older CLI versions refuse format 8. If copying already started under an
older mapping, finish with that package pair or restore the pre-import
snapshot and assess the new pair from the beginning.

A dump can omit an entire optional family. If present, include the Rourke
parent and flag table together, or the BC-AR header and both child tables.
Staging checks the mapping and destination province. Before copying, the
importer checks complete columns, compatible types, answer keys, page
numbers and the patient link for every version.
Invoice uses the reviewed 21-column profile when the source table is
present.

With schema map format 9, the BC Rourke 2009 destination contains 1,515
columns. The two source editions have 813 and 1,227 columns, including
525 in common. A stored zero stays zero. A missing column leaves a NULL,
even if the original Java model expects a primitive value. The importer
checks the columns that were present and verifies that no new answer was
invented for those that were absent. Preserve the full source if a saved
row cannot be represented on the destination. Review any locally modified
table separately before proceeding.

After transfer apply the reviewed inventory and keep the history frozen.
Use the Rourke 2009 package at 3.0.2 to inspect the earlier BC codes.
The 288 earlier fields retain their original identifiers and values.
The clinical editor never converts them into contemporary choices.

The dry run checks patient ownership. A saved form whose patient is not in the source stops the
import, and no `--accept` option changes that: the root-only
`form-links-details.txt` in the import workspace names each one with its form,
form number and patient number, after a dry run too. A person has to decide
about it.

**Archived chart forms in OSCAR Pro and OSCAR 19.** When a supported
chart parent carries `archived`, the importer stores a complete copy of
the original table in `o19_archive` under its original name. Only records
explicitly marked `0` enter the active chart. Records marked `1` remain
in the archive. A NULL or unrecognized status stops the import. On
`formGrowth0_36` with `chart_type`, only active WHO records enter the
chart. CDC plots remain in the original archive because the chart
standards differ. An unknown chart type stops the import.

For the reviewed OSCAR Pro layout, stage the five original Rourke 2009
tables, including all four pages. The joined view is unnecessary.
An orphan page or conflicting visit number stops the import. The active
chart receives the named columns from each page. Missing pages leave NULLs.
The original tables and the complete 2020 parent are retained under their
original names in `o19_archive`. Review the list before acknowledging
`unknown-as-archive` for vendor tables. Active formRourke2020 visits also
populate the native clinical table. The importer checks its 162 source
fields, their patient links and the additional destination fields.

Back up `o19_archive` separately and retain the full original dump. The
standard application backup does not dump this database. Restrict access as for the
original clinical database. It includes active and archived revisions,
with the original chart IDs, dates, blank answers and extra columns.
The copy reserves form IDs above the highest source ID for subsequent
visits. The importer compares the original definitions, rows and values
before copying active visits, during verification and before cleanup.
An interrupted copy can reuse verified originals. If verification fails,
keep the source, archive and active copies for reconciliation.

`form_boolean_value` shares its checkbox keys across editions. Match a
saved visit by its exact form name and ID. An unmatched flag cannot
belong to a later visit just because its numeric ID is the same. The
importer preserves unmatched answers in `o19_archive.form_boolean_value`
and `import_archived_form_boolean_value` for review.

On resume, an interrupted native copy can reuse a committed table only
if the saved checkpoint records the start and the source and destination
match on every row, key and value. Partial copies or conflicting history
require reconciliation. The importer never clears these tables for retry.

P4 and P7 check original values as well as counts. Blank text, absent
answers, SQL NULL, zero dates, notes and author timestamps stay distinct.
Neither `--accept unknown-as-archive` nor content sign-off can clear a
native form preservation failure. Retain the staged database and inspect
the table-level report before retrying with a corrected package pair or
complete source. Do not change the clinical data to pass a check.

If an older import put these tables in the archive, retain the archive and
source backup. Assess the live rows against the original in isolation.
Installing this version does not merge a previous archive into a live
chart. Do not repeat a fresh import over a database with later edits.
Follow the CARLOS [native form recovery guidance](https://github.com/carlos-emr/carlos/blob/feature/native-forms-2026.08/docs/native-forms/import-validation.md).

### Attachments absent from an OSCAR 19 backup

Run `import-o19 --dry-run` with the complete backup set to check the staged
document references against the archive. `preflight-documents-details.txt`
lists the affected records in the root-only import workspace.

After reviewing the list, add `--accept missing-source-documents` to the
real import to attach one PDF notice to each chart document whose original
file is absent from the OSCAR 19 backup. The notice reads **Source document
unavailable** and identifies the source backup as the gap. The private
`documents-details.txt` maps each notice to its original filename, and the
final verification report gives the count. Empty attachment files, unsafe
paths and missing HRM reports require source correction.

For a run that stopped at document reconciliation, repeat the original
command with the same inputs and add `--resume --accept missing-source-documents`.

### eForm assets absent from an OSCAR 19 backup

An eForm can ask for an image, script or stylesheet through
`${oscar_image_path}`. The same dry run reports each such reference whose file
is in neither the backup's `eform/images` directory nor the assets packaged
with CARLOS, and lists the forms and file names in
`preflight-documents-details.txt`.

First try to recover the file. Check that the clinic's `eform_image` setting
points inside the directory that was archived, and look for the form's original
package: a form imported as HTML alone never had its assets on the server.
Add a recovered file to `eform/images` on the OSCAR 19 server and export again.

When the clinic confirms a file cannot be recovered, add
`--accept missing-eform-assets` to the real import. The import then:

- carries each affected form unchanged;
- creates no stand-in file. An empty script or a blank image would answer the
  request, hide the gap, and later pass for the clinic's own file;
- lists the forms and file names in the private `documents-details.txt`, and
  gives the count in the report of the document phase and in the final
  verification report;
- checks the same list again at final verification, against the same archive.

Each affected form opens without that asset, as it does wherever the file is
absent: a missing image shows as a broken image, and a missing script can stop
a form from filling itself in or calculating. Review the listed forms with the
clinic before go-live. After the import, upload the genuine file to the eForm
Image Library to complete a form.

This sign-off is separate from `missing-source-documents`: neither implies the
other. It covers a reference that has no file at all, and nothing else:

- A file that is in the backup is not a gap, even an empty one, and is copied
  as it is. The exception is a packaged asset that CARLOS manages, such as
  `editControl2.js`: the packaged version stays in use and the backup's copy
  is kept in the private collision archive.
- A reference that names a subdirectory of `eform/images` needs the form
  edited, because CARLOS serves that directory flat. The report of the document
  phase counts these references, and no sign-off is asked for them.
- A reference that leaves `eform/images` still requires source correction.

For a run that stopped at document reconciliation on a missing eForm asset,
repeat the original command with the same inputs and add
`--resume --accept missing-eform-assets`.

### Files beside the context directory in a documents archive

A documents archive holds one context directory, as
`tar -C /var/lib/OscarDocument -czf o19-documents.tar.gz oscar` makes it. A
plain file at the archive's top level, beside that directory rather than in it
(a `file list.txt`, a checksum list or a README added to the archive), is
not part of the
clinic's document tree, and no record can refer to it. The dry run reports such
files and lists their names in `preflight-documents-details.txt`; a real
import refuses them.

Rebuild the archive from the context directory, or add
`--accept loose-document-files` to the real import. The import then:

- lists the files in the private `documents-details.txt`, and gives the count
  on the console, in the report of the document phase and in the final report;
- leaves them out of the restore. They are extracted into the import's scratch
  directory with the rest of the archive and removed with it; nothing reaches
  the documents tree.

The sign-off covers files at the archive's top level only. It never relaxes the
rule of one context directory, and a top-level file named like the context
directory is still refused. A file inside the context directory, such as
`oscar/file list.txt`, is restored with the tree and needs no sign-off. With
several document archives (a full backup and its incrementals), the sign-off
covers the top-level files of each part, which stay outside the context in the
combined archive.

For a run that stopped on these files, repeat the original command with the
same inputs and add `--resume --accept loose-document-files`.

## CDS import

`carlos-ctl cds-import` runs the same CARLOS CDS import engine as the existing
Administration → Data Management → Demographic Import web workflow. It accepts
an XML file, ZIP or directory within the application's approved source root.
It does not reinterpret source records, choose a target patient, or maintain
its own success counters. A compatible CARLOS engine is required; a bounded
capability handshake refuses older/unsupported application combinations before
clinical execution. Java 25 is required, and the Java process runs as `carlos`.

Prepare an access-controlled, immutable source and a verified database/document
backup according to the migration runbook. Configure the approved source
namespace/profile, the operator's delegation and the migration window in CARLOS;
the command does not establish those approvals by itself. Start with a dry run:

```bash
sudo carlos-ctl cds-import --input /var/lib/carlos-emr/import/batch.zip \
  --provider 999998 --source-namespace clinic-source --source-profile omd-5.2 \
  --program 1 --facility 1 --dry-run
```

After resolving preflight findings, invoke with the same reviewed source/options
without `--dry-run`. Namespace and profile are required for a new import; the
namespace identifies the approved vendor/instance rather than an arbitrary
new label to bypass prior-import protection. The engine independently checks
the invoking OS operator, active provider, privileges and program/facility
delegation. `sudo` does not grant clinical attribution by itself.

| Option | Meaning |
|---|---|
| `--input PATH` | Source XML, ZIP or directory; paths with spaces/metacharacters remain literal arguments |
| `--provider ID` | Explicit active CARLOS provider key (for example `999998` or `T099`) with approved operator delegation |
| `--source-namespace KEY`, `--source-profile KEY` | Registered source instance and supported contract; required for a new import |
| `--program ID`, `--facility ID` | Explicit target context where required by the deployment |
| `--dry-run` | Read-only clinical preflight; administrative staging/run evidence may be written |
| `--merge-existing` | Opt in to a proven unique eligible HIN + exact DOB match; default off |
| `--no-match-providers` | Preserve historical source provider identity without name matching |
| `--synthetic`, `--course ID`, `--timeshift DAYS` | Approved synthetic/anonymized workflow; course/nonzero shift require synthetic mode, which cannot merge real charts |
| `--status-submission KEY` | Read-only recovery after acceptance output loss; same verified OS operator and selected provider; unknown outcome remains uncertain, never resubmits |
| `--status RUN_ID`, `--resume RUN_ID`, `--cancel RUN_ID`, `--report RUN_ID` | Mutually exclusive existing-run operations, always with `--provider ID`; source/import options cannot be replaced |
| `--abandon --run RUN_ID --confirm RUN_ID --reason TEXT` | Close a stopped, cancelled import with `--provider ID`. Verify `ABANDONED` using `--status` as described below. |

The foreground import command streams the engine's safe progress and waits for
its outcome. It does not capture batch output in memory. The engine retains
durable per-patient/category receipts, warnings, failed/not-started/uncertain
work, checkpoints and protected event/error/completeness files. A heartbeat,
parsed-byte count or command acknowledgement is not proof of clinical completion.

```bash
sudo carlos-ctl cds-import --status RUN_ID --provider 999998
sudo carlos-ctl cds-import --report RUN_ID --provider 999998
sudo carlos-ctl cds-import --resume RUN_ID --provider 999998
```

Exit `0` means a clean complete import, verified no-op or valid dry run. For
`--status`/`--report`, it means that query succeeded: inspect the returned run
outcome to determine clinical completeness. Exit `1` means invalid arguments;
`2` configuration/runtime/protocol failure; `3` authorization denied; `4`
refused, busy, failed, partial, uncertain or otherwise incomplete import.
An interrupted process may exit `130` or the conventional signal status.
A first termination signal is relayed to the engine; a second terminates its
process group. Inspect the durable run after either interruption.
A nonzero result can coexist with committed clinical data. Never automatically
resubmit a failed input; inspect and resume/reconcile the recorded run.
Report-delivery or cleanup failure is separate from the actual clinical commit
outcome and must not be treated as proof of rollback.

A stopped import that has written charts keeps them held, and the EMR closed
for ordinary clinical work, until it completes. When it cannot complete (the
same defect stops every resume, or an upgrade changed the ruleset it is bound
to), an authorized operator can cancel the run and record an audited abandonment.
The operator's live root delegation must cover the run's provider, facility and
program. This also permits recovery of a run started by someone else or in the
browser.

```bash
sudo carlos-ctl cds-import --cancel RUN_ID --provider 999998
sudo carlos-ctl cds-import --abandon --run RUN_ID --confirm RUN_ID \
  --reason "defect stops every resume; vendor ticket 1234" --provider 999998
```

The engine requires a stopped, cancelled run with committed work and no pending
resume or review. It checks the committed rows against
their sealed receipts before releasing the held charts as incomplete. Use an
operational reason of at most 1000 characters on one line. The reason goes into
the protected run record, and other local users may see it in the command's process
arguments. Keep patient identifiers and confidential details out of the reason.

A recorded abandonment returns `4`. A refusal or incomplete outcome can also return
`4`. Invalid arguments return `1`, a handshake or runtime failure returns `2`, and
denied authority returns `3`. Check the run with the following command and confirm
`ABANDONED` before treating the chart holds as released.

```bash
sudo carlos-ctl cds-import --status RUN_ID --provider 999998
```

Each released chart needs clinical reconciliation. Check `maintenanceReleaseState`
separately. `RELEASED` confirms the maintenance window reopened. Another import
holding a chart can defer release, and a failed release can require reconciliation.
The CARLOS CDS import operator guide covers the recovery procedure.

Only `/etc/carlos-emr/carlos.properties` is selected by this host adapter; no
credential is placed in argv. The root wrapper records the verified invoking
OS/SUDO identity and creates a root-owned, service-readable attestation under
`/run/carlos-cds-delegations/`. It binds the exact request arguments, operator,
provider/operation, nonce and five-minute expiry. CARLOS independently verifies
the file's trusted ownership/permissions, request digest and explicit
operator/provider delegation; exporting an operator name alone is insufficient.
The root supervisor drops the engine to the service account, relays signals,
inherits console streams without capturing batch output, and removes only its
own ticket after execution. Root-owned expiry cleanup retires orphaned tickets
after abnormal wrapper termination. Inherited JVM-option/classpath overrides
are removed. A bounded 128 MiB probe obtains the launch budget from Java's
actual production-properties loader, including its escaping/separator rules;
Python never independently parses or guesses the effective heap. Configure
`cds.import.cliHeapMiB` in that production file (default 512, an integer of at least 128;
neither carlos-ctl nor the engine sets a maximum, the engine's Java int aside).
This is a process budget, not a guarantee that arbitrary input fits: validation,
payload handling, persistence and reporting must remain bounded by the engine.
Shared admission must reserve this heap plus process overhead across browser
and CLI workers. Do not use a larger heap as a substitute for investigating a
failed import or recovering its durable state.

## Where the rest lives

- `man carlos-ctl` — the same verbs with full detail, `FILES`, and exit
  statuses.
- `/usr/share/doc/carlos-emr/README.Debian` — the operations manual: what
  runs as whom, TLS, WAF tuning and the false-positive workflow, backups and
  point-in-time restore, upgrades, log retention as a compliance decision,
  and troubleshooting.
- [docs/install-deb.md](https://github.com/carlos-emr/carlos/blob/develop/docs/install-deb.md) — installation, the first hour, and
  a first-day troubleshooting table.
