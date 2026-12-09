# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""Convert OSCAR 19 correction-page payments to the shape CARLOS reads.

OSCAR 19's invoice correction page recorded a third-party payment or refund
as a `billing_on_payment` row whose totals are all zero, with the amount on a
`billing_on_ext` row linked to it by `payment_id` (beside `payDate`,
`payMethod` and `provider_no` rows), one set per payment. CARLOS reads the
amounts from the payment row's totals and keeps ONE `billing_on_ext` row per
invoice for each running account key (`payment` holds the header's paid
amount, `refund` the refunds), read as single rows. Copied unchanged, such an
invoice reads as unpaid: settling it would collect the payments again, and the
single-row account reads fail on the repeated keys.

The import converts an invoice only when the result adds up: with each legacy
payment row's linked amounts moved into its totals, the invoice's payments less
its refunds must equal the paid amount on its header. Then:

* each legacy payment row gets its linked `payment`/`refund` amounts as
  `total_payment`/`total_refund`; a missing payment type takes the linked
  `payMethod` when that is a type id (else 0, as CARLOS records "none"), and a
  missing creator takes the linked `provider_no`;
* of the invoice's account rows (`ACCOUNT_KEYS`), the newest row of each key is
  kept: the `payment` row then holds the header's paid amount and the `refund`
  row the refunds. Every other row of the key is kept too, renamed
  `import_archived_<key>` with status '0', so nothing is deleted and the copy
  stays row-for-row.

Any other invoice the rule applies to is copied exactly as OSCAR 19 held it and
listed privately; CARLOS refuses payment writes on it until it is corrected
(`BillingPaymentHistoryValidator`).

The rewrite reaches the copy through the manifest's `value_exprs`, which read
the archive helpers built here (`{archive}` is filled by `o19etl.source_expr`).
The copy's own value check therefore proves the target holds what the helpers
say, and `check` proves the helpers leave every converted invoice in CARLOS's
shape, re-deriving that from staging.
"""
import os
from typing import Dict, List, Sequence, Tuple

PAYMENT = "billing_on_payment"
EXT = "billing_on_ext"
HEADER = "billing_on_cheader1"
TABLES = (EXT, PAYMENT)
PAYMENT_HELPER = PAYMENT + "__o19payments"
EXT_HELPER = EXT + "__o19payments"
INVOICES = HEADER + "__o19payments"
DETAILS = "billing-payments-details.tsv"
PROGRESS = "o19_payments"
REPORT = "billing_payments"
#: Keys CARLOS reads and writes as one row per invoice (BillingONExtDao).
ACCOUNT_KEYS = ("payment", "refund", "discount", "credit", "total", "payDate", "payMethod")
ARCHIVED_PREFIX = "import_archived_"
PAYMENT_COLUMNS = ("total_payment", "total_refund", "paymentTypeId", "creator")
EXT_COLUMNS = ("key_val", "value", "status")
#: A non-negative amount with at most 2 decimals; `_amount_ok` also bounds it
#: below 10^8, so it fits DECIMAL(10,2) exactly and is never rounded. No
#: braces: these fragments are spliced into str.format templates.
AMOUNT_RE = "^[0-9]+([.][0-9][0-9]?)?$"
OUTCOMES = ("converted", "unreconciled", "unreadable", "no-invoice")


def ident(value: str) -> str:
    return "`" + value.replace("`", "``") + "`"


def expression(table: str, column: str) -> str:
    """The manifest's value expression for one rewritten column: the
    helper's value where it holds one, else the staged value."""
    helper, key = (PAYMENT_HELPER, "payment_id") if table == PAYMENT else (EXT_HELPER, "id")
    return ("COALESCE((SELECT h.{0} FROM {{archive}}.{1} h WHERE h.`row_id` = s.{2}), s.{0})"
            .format(ident(column), ident(helper), ident(key)))


def expected_value_exprs(table: str) -> Dict[str, str]:
    columns = PAYMENT_COLUMNS if table == PAYMENT else EXT_COLUMNS
    return {column: expression(table, column) for column in columns}


def mapped(table: str, entry: dict) -> bool:
    """Whether the manifest entry carries this conversion, exactly."""
    if table not in TABLES or entry.get("class") != "copy":
        return False
    exprs = entry.get("value_exprs", {})
    return (all(exprs.get(c) == e for c, e in expected_value_exprs(table).items())
            and not set(EXT_COLUMNS if table == EXT else PAYMENT_COLUMNS)
            & set(entry.get("charset_scan", ())))


def active(src_tables, dst_tables, entries) -> bool:
    """The conversion applies when both tables are staged and copied."""
    def has(names, table):
        return table.lower() in {n.lower() for n in names}
    return all(has(src_tables, t) and has(dst_tables, t)
               and entries.get(t, {}).get("class") == "copy" for t in TABLES)


def manifest_problems(entries, src_tables, dst_tables) -> List[str]:
    if not active(src_tables, dst_tables, entries):
        return []
    return [table + ": the application manifest lacks the OSCAR 19 payment conversion; "
            "imported as it is, a payment recorded on OSCAR 19's correction page would "
            "read as unpaid. Install the fixed carlos-emr/carlos-ctl package pair"
            for table in TABLES if not mapped(table, entries.get(table, {}))]


def precheck(src_info, dst_info, entries) -> List[str]:
    problems = manifest_problems(entries, src_info, dst_info)
    if problems or not active(src_info, dst_info, entries):
        return problems
    need = {PAYMENT: ("payment_id", "billing_no", "total_payment", "total_refund",
                      "total_discount", "total_credit", "paymentTypeId", "creator"),
            EXT: ("id", "billing_no", "key_val", "value", "status", "payment_id")}
    for table, columns in need.items():
        missing = [c for c in columns if c not in src_info[table] or c not in dst_info[table]]
        if missing:
            problems.append("{0}: the payment conversion needs column(s) {1}".format(
                table, ", ".join(missing)))
    if HEADER in src_info and not {"id", "paid"} <= set(src_info[HEADER]):
        problems.append(HEADER + ": the payment conversion needs the id and paid columns")
    return problems


def _keys() -> str:
    return ", ".join("'" + k + "'" for k in ACCOUNT_KEYS)


def _amount_ok(expr: str) -> str:
    return ("(TRIM({0}) REGEXP '{1}' AND CAST(TRIM({0}) AS DECIMAL(30,2)) < 100000000)"
            .format(expr, AMOUNT_RE))


def _amount(expr: str) -> str:
    return "CAST(TRIM({0}) AS DECIMAL(10,2))".format(expr)


def _blank(expr: str) -> str:
    return "TRIM(COALESCE({0}, '')) = ''".format(expr)


def _zero_totals(alias: str) -> str:
    return " AND ".join("COALESCE({0}.{1}, 0) = 0".format(alias, ident(c)) for c in
                        ("total_payment", "total_refund", "total_discount", "total_credit"))


def build_statements(src: str, arch: str, header_staged: bool = True) -> List[str]:
    """Build the three helpers under scratch names; `publish_statements`
    swaps them in. Deterministic in the staged rows alone."""
    s, a = ident(src), ident(arch)
    pay, ext, inv = (a + "." + ident(n + "__new") for n in (PAYMENT_HELPER, EXT_HELPER, INVOICES))
    payments, exts = s + "." + ident(PAYMENT), s + "." + ident(EXT)
    linked_amount = ("SUM(IF(e.key_val = '{0}' AND " + _amount_ok("e.value") + ", "
                     + _amount("e.value") + ", 0))")
    bad = ("SUM(IF(e.key_val IN ('payment', 'refund') AND NOT " + _blank("e.value")
           + " AND NOT " + _amount_ok("e.value") + ", 1, 0))")
    latest = ("(SELECT TRIM(x.value) FROM {0} x WHERE x.payment_id = h.row_id AND x.billing_no = "
              "h.billing_no AND x.key_val = '{{0}}' AND {{1}} ORDER BY x.id DESC LIMIT 1)".format(exts))
    # A legacy payment row: zero totals, and a linked payment or refund that
    # is not zero (or cannot be read as an amount).
    statements = [
        "DROP TABLE IF EXISTS {0}, {1}, {2}".format(pay, ext, inv),
        ("CREATE TABLE {0} (row_id BIGINT NOT NULL PRIMARY KEY, billing_no BIGINT NOT NULL, "
         "total_payment DECIMAL(10,2) NULL, total_refund DECIMAL(10,2) NULL, "
         "paymentTypeId INT NULL, creator VARCHAR(30) NULL, "
         "prior_total_payment DECIMAL(10,2) NULL, prior_total_refund DECIMAL(10,2) NULL, "
         "prior_paymentTypeId INT NULL, prior_creator VARCHAR(30) NULL, "
         "bad_amounts INT NOT NULL, KEY (billing_no)) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4").format(pay),
        ("INSERT INTO {0} (row_id, billing_no, total_payment, total_refund, prior_total_payment, "
         "prior_total_refund, prior_paymentTypeId, prior_creator, bad_amounts) "
         "SELECT p.payment_id, p.billing_no, {3}, {4}, p.total_payment, p.total_refund, "
         "p.paymentTypeId, p.creator, {5} FROM {1} p JOIN {2} e ON e.payment_id = p.payment_id "
         "AND e.billing_no = p.billing_no WHERE {6} AND e.key_val IN ('payment', 'refund') "
         "GROUP BY p.payment_id, p.billing_no, p.total_payment, p.total_refund, p.paymentTypeId, "
         "p.creator HAVING {3} <> 0 OR {4} <> 0 OR {5} > 0").format(
             pay, payments, exts, linked_amount.format("payment"), linked_amount.format("refund"),
             bad, _zero_totals("p")),
        # CARLOS records "no pay method" as type 0 (BillingONPaymentDao.createPayment)
        ("UPDATE {0} h SET paymentTypeId = IF(h.prior_paymentTypeId IS NULL OR h.prior_paymentTypeId = 0, "
         "COALESCE(CAST({1} AS UNSIGNED), 0), NULL), "
         "creator = IF(" + _blank("h.prior_creator") + ", {2}, NULL)").format(
             pay, latest.format("payMethod", "TRIM(x.value) REGEXP '^[0-9]+$' AND CHAR_LENGTH(TRIM(x.value)) <= 9"),
             latest.format("provider_no", "CHAR_LENGTH(TRIM(x.value)) BETWEEN 1 AND 30")),
        ("CREATE TABLE {0} (billing_no BIGINT NOT NULL PRIMARY KEY, legacy_payments INT NOT NULL DEFAULT 0, "
         "repeated_keys INT NOT NULL DEFAULT 0, header_paid DECIMAL(12,2) NULL, "
         "net_paid DECIMAL(12,2) NULL, refunds DECIMAL(12,2) NULL, "
         "outcome VARCHAR(16) NOT NULL DEFAULT 'converted') ENGINE=InnoDB").format(inv),
        ("INSERT INTO {0} (billing_no) SELECT billing_no FROM {1} UNION SELECT r.billing_no FROM "
         "(SELECT e.billing_no FROM {2} e WHERE e.billing_no IS NOT NULL AND e.key_val IN ({3}) "
         "GROUP BY e.billing_no, e.key_val HAVING COUNT(*) > 1) r").format(inv, pay, exts, _keys()),
        ("UPDATE {0} i SET legacy_payments = (SELECT COUNT(*) FROM {1} h WHERE h.billing_no = i.billing_no), "
         "repeated_keys = (SELECT COUNT(*) FROM (SELECT e.billing_no FROM {2} e WHERE e.key_val IN ({3}) "
         "GROUP BY e.billing_no, e.key_val HAVING COUNT(*) > 1) r WHERE r.billing_no = i.billing_no), "
         "net_paid = (SELECT SUM(COALESCE(h.total_payment, p.total_payment, 0) - "
         "COALESCE(h.total_refund, p.total_refund, 0)) FROM {4} p LEFT JOIN {1} h ON h.row_id = p.payment_id "
         "WHERE p.billing_no = i.billing_no), "
         "refunds = (SELECT SUM(COALESCE(h.total_refund, p.total_refund, 0)) FROM {4} p "
         "LEFT JOIN {1} h ON h.row_id = p.payment_id WHERE p.billing_no = i.billing_no)").format(
             inv, pay, exts, _keys(), payments),
    ]
    if header_staged:
        statements.append(
            "UPDATE {0} i LEFT JOIN {1}.{2} c ON c.id = i.billing_no SET i.header_paid = c.paid, "
            "i.outcome = CASE WHEN c.id IS NULL THEN 'no-invoice' "
            "WHEN (SELECT COALESCE(SUM(h.bad_amounts), 0) FROM {3} h WHERE h.billing_no = i.billing_no) > 0 "
            "THEN 'unreadable' WHEN c.paid IS NULL OR COALESCE(i.net_paid, 0) <> c.paid "
            "THEN 'unreconciled' ELSE 'converted' END".format(inv, s, ident(HEADER), pay))
    else:
        statements.append("UPDATE {0} SET outcome = 'no-invoice'".format(inv))
    statements += [
        # only a converted invoice changes
        ("DELETE FROM {0} WHERE billing_no IN (SELECT i.billing_no FROM {1} i "
         "WHERE i.outcome <> 'converted')").format(pay, inv),
        ("CREATE TABLE {0} (row_id BIGINT NOT NULL PRIMARY KEY, billing_no BIGINT NOT NULL, "
         "key_val VARCHAR(50) NULL, value VARCHAR(255) NULL, status CHAR(1) NULL, "
         "prior_key_val VARCHAR(50) NULL, prior_value VARCHAR(255) NULL, prior_status CHAR(1) NULL, "
         "reason VARCHAR(16) NOT NULL, KEY (billing_no)) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4").format(ext),
        # every row of a key but the newest is kept under an archived key
        ("INSERT INTO {0} (row_id, billing_no, key_val, value, status, prior_key_val, prior_value, "
         "prior_status, reason) SELECT e.id, e.billing_no, LEFT(CONCAT('{3}', e.key_val), 50), NULL, "
         "IF(e.status <=> '0', NULL, '0'), e.key_val, e.value, e.status, 'superseded' FROM {1} e "
         "JOIN {2} i ON i.billing_no = e.billing_no AND i.outcome = 'converted' "
         "WHERE e.key_val IN ({4}) AND e.id < (SELECT MAX(n.id) FROM {1} n WHERE "
         "n.billing_no = e.billing_no AND n.key_val = e.key_val)").format(
             ext, exts, inv, ARCHIVED_PREFIX, _keys()),
        # the kept payment row holds the paid amount, the kept refund row the refunds
        ("INSERT INTO {0} (row_id, billing_no, key_val, value, status, prior_key_val, prior_value, "
         "prior_status, reason) SELECT e.id, e.billing_no, NULL, CAST(IF(e.key_val = 'payment', "
         "i.header_paid, COALESCE(i.refunds, 0)) AS CHAR), NULL, e.key_val, e.value, e.status, "
         "IF(e.key_val = 'payment', 'paid-total', 'refund-total') FROM {1} e JOIN {2} i "
         "ON i.billing_no = e.billing_no AND i.outcome = 'converted' WHERE e.key_val IN "
         "('payment', 'refund') AND e.id = (SELECT MAX(n.id) FROM {1} n WHERE "
         "n.billing_no = e.billing_no AND n.key_val = e.key_val)").format(ext, exts, inv),
        "DELETE FROM {0} WHERE key_val IS NULL AND status IS NULL AND value <=> prior_value".format(ext),
    ]
    return statements


def publish_statements(arch: str) -> List[str]:
    """Swap the scratch helpers in. An empty final table first makes the
    RENAME the same shape on the first run and on every retry."""
    a = ident(arch)
    out = []
    for name in (PAYMENT_HELPER, EXT_HELPER, INVOICES):
        fresh, old = ident(name + "__new"), ident(name + "__old")
        out += ["CREATE TABLE IF NOT EXISTS {0}.{1} LIKE {0}.{2}".format(a, ident(name), fresh),
                "DROP TABLE IF EXISTS {0}.{1}".format(a, old),
                "RENAME TABLE {0}.{1} TO {0}.{2}, {0}.{3} TO {0}.{1}".format(a, ident(name), old, fresh),
                "DROP TABLE {0}.{1}".format(a, old)]
    return out


def check_sql(src: str, arch: str, suffix: str = "") -> List[Tuple[str, str]]:
    """(failure, COUNT query) pairs proving the helpers leave every converted
    invoice in CARLOS's shape and touch nothing else. Each reads staging with
    the helpers laid over it, the way the copy's value_exprs will."""
    s, a = ident(src), ident(arch)
    pay, ext, inv = (a + "." + ident(n + suffix) for n in (PAYMENT_HELPER, EXT_HELPER, INVOICES))
    payments, exts = s + "." + ident(PAYMENT), s + "." + ident(EXT)
    over_ext = ("(SELECT e.id, e.billing_no, e.payment_id, COALESCE(h.key_val, e.key_val) AS key_val, "
                "COALESCE(h.value, e.value) AS value FROM {0} e LEFT JOIN {1} h ON h.row_id = e.id)"
                .format(exts, ext))
    over_pay = ("(SELECT p.payment_id, p.billing_no, COALESCE(h.total_payment, p.total_payment) AS "
                "total_payment, COALESCE(h.total_refund, p.total_refund) AS total_refund, "
                "p.total_discount, p.total_credit FROM {0} p LEFT JOIN {1} h ON h.row_id = p.payment_id)"
                .format(payments, pay))
    converted = "SELECT billing_no FROM {0} WHERE outcome = 'converted'".format(inv)
    return [
        ("a converted invoice still holds an account key in more than one row",
         "SELECT COUNT(*) FROM (SELECT o.billing_no FROM {0} o WHERE o.billing_no IN ({1}) AND "
         "o.key_val IN ({2}) GROUP BY o.billing_no, o.key_val HAVING COUNT(*) > 1) r".format(
             over_ext, converted, _keys())),
        ("a converted invoice still holds a zero-total payment with a linked amount",
         "SELECT COUNT(*) FROM {0} p JOIN {1} o ON o.payment_id = p.payment_id AND o.billing_no = "
         "p.billing_no WHERE p.billing_no IN ({2}) AND {3} AND o.key_val IN ('payment', 'refund') "
         "AND NOT {4} AND NOT ({5} AND {6} = 0)".format(
             over_pay, over_ext, converted, _zero_totals("p"), _blank("o.value"),
             _amount_ok("o.value"), _amount("o.value"))),
        ("a converted invoice's payments less refunds differ from its paid amount",
         "SELECT COUNT(*) FROM {0} i JOIN {1}.{2} c ON c.id = i.billing_no WHERE i.outcome = "
         "'converted' AND NOT (c.paid <=> (SELECT COALESCE(SUM(p.total_payment - p.total_refund), 0) "
         "FROM {3} p WHERE p.billing_no = i.billing_no))".format(inv, s, ident(HEADER), over_pay)),
        ("a converted invoice's payment row does not hold its paid amount",
         "SELECT COUNT(*) FROM {0} o JOIN {1} i ON i.billing_no = o.billing_no AND i.outcome = "
         "'converted' WHERE o.key_val = 'payment' AND NOT (o.value <=> CAST(i.header_paid AS CHAR))"
         .format(over_ext, inv)),
        ("a helper changes a row outside a converted invoice, or a row not staged",
         "SELECT (SELECT COUNT(*) FROM {0} h LEFT JOIN {1} p ON p.payment_id = h.row_id AND "
         "p.billing_no = h.billing_no WHERE p.payment_id IS NULL OR NOT ({2}) OR h.billing_no NOT IN "
         "({3})) + (SELECT COUNT(*) FROM {4} h LEFT JOIN {5} e ON e.id = h.row_id AND e.billing_no = "
         "h.billing_no WHERE e.id IS NULL OR h.billing_no NOT IN ({3}) OR NOT (h.prior_key_val <=> "
         "e.key_val AND h.prior_value <=> e.value AND h.prior_status <=> e.status))".format(
             pay, payments, _zero_totals("p"), converted, ext, exts)),
        ("an archived account row was not retired",
         "SELECT COUNT(*) FROM {0} h WHERE h.key_val IS NOT NULL AND NOT (h.key_val LIKE '{1}%' "
         "AND COALESCE(h.status, h.prior_status) <=> '0')".format(ext, ARCHIVED_PREFIX)),
    ]


def _count(query, sql: str) -> int:
    return int(query(sql)[0][0])


def check(query, src: str, arch: str, suffix: str = "") -> List[str]:
    return ["{0}: {1}".format(INVOICES, why) for why, sql in check_sql(src, arch, suffix)
            if _count(query, sql)]


def rebuild_matches_sql(arch: str) -> List[str]:
    """Each published helper equals a fresh rebuild (row for row)."""
    a = ident(arch)
    out = []
    for name in (PAYMENT_HELPER, EXT_HELPER, INVOICES):
        live, fresh = a + "." + ident(name), a + "." + ident(name + "__new")
        out.append("SELECT (SELECT COUNT(*) FROM (SELECT * FROM {0} EXCEPT SELECT * FROM {1}) x) + "
                   "(SELECT COUNT(*) FROM (SELECT * FROM {1} EXCEPT SELECT * FROM {0}) y)"
                   .format(live, fresh))
    return out


def counts(query, arch: str) -> Dict[str, int]:
    a = ident(arch)
    out = dict((o, 0) for o in OUTCOMES)
    for outcome, n in query("SELECT outcome, COUNT(*) FROM {0}.{1} GROUP BY outcome".format(
            a, ident(INVOICES))):
        out[str(outcome)] = int(n)
    out["payments"] = _count(query, "SELECT COUNT(*) FROM {0}.{1}".format(a, ident(PAYMENT_HELPER)))
    out["archived_rows"] = _count(query, "SELECT COUNT(*) FROM {0}.{1} WHERE key_val IS NOT NULL"
                                  .format(a, ident(EXT_HELPER)))
    return out


def report_lines(arch: str, n: Dict[str, int]) -> List[str]:
    lines = []
    if n["converted"]:
        lines.append(
            "{0}: {1} invoice(s) with OSCAR 19 correction-page payments converted: {2} payment "
            "row(s) now carry their amounts, and {3} superseded account row(s) were kept under "
            "import_archived_ keys (status 0). Prior values are in {4}.{5} and {4}.{6}".format(
                PAYMENT, n["converted"], n["payments"], n["archived_rows"], arch,
                PAYMENT_HELPER, EXT_HELPER))
    left = n["unreconciled"] + n["unreadable"]
    if left:
        lines.append(
            "{0}: {1} invoice(s) were copied as OSCAR 19 held them because their payments do not "
            "add up to the paid amount on the invoice ({2}) or an amount could not be read ({3}). "
            "CARLOS refuses payments, refunds and settlement on them until a billing administrator "
            "corrects them; they are listed in {4}".format(
                PAYMENT, left, n["unreconciled"], n["unreadable"], DETAILS))
    if n["no-invoice"]:
        lines.append("{0}: {1} payment record group(s) name an invoice the dump does not hold; "
                     "copied unchanged (listed in {2})".format(PAYMENT, n["no-invoice"], DETAILS))
    return lines


def write_details(query, arch: str, state_dir: str) -> None:
    """Invoice numbers join to patients: private file, never the report."""
    from .o19import import write_private
    rows = query("SELECT billing_no, outcome, legacy_payments, repeated_keys, "
                 "COALESCE(header_paid, 'NULL'), COALESCE(net_paid, 'NULL') FROM {0}.{1} "
                 "ORDER BY billing_no".format(ident(arch), ident(INVOICES)))
    body = ["invoice\toutcome\tlegacy_payments\trepeated_keys\theader_paid\tpayments_less_refunds"]
    body += ["\t".join(str(v) for v in row) for row in rows]
    write_private(os.path.join(state_dir, DETAILS), "\n".join(body) + "\n")


def prepare(run, table: str, entry: dict, state: dict) -> None:
    """Build (or, once either table is copied, re-prove) the helpers before
    the first of the two tables is copied."""
    from .o19etl import QueryError, save_progress
    if not mapped(table, entry):
        raise QueryError(table + ": missing the OSCAR 19 payment conversion")
    tables = run.progress.setdefault("tables", {})
    copied = any(tables.get(t, {}).get("done") for t in TABLES)
    ledger = run.progress.setdefault(PROGRESS, {})
    if not (copied and ledger.get("built")):
        if copied:
            raise QueryError(table + ": the OSCAR 19 payment conversion helpers are missing for a "
                             "table already copied; restore the pre-import snapshot and start over")
        for sql in build_statements(run.src, run.arch, HEADER in run.src_info):
            run.query(sql)
        issues = check(run.plain, run.src, run.arch, "__new")
        if issues:
            raise QueryError("; ".join(issues))
        for sql in publish_statements(run.arch):
            run.query(sql)
        ledger["built"] = True
        save_progress(run.state_dir, run.progress)
    issues = check(run.plain, run.src, run.arch)
    if issues:
        raise QueryError("; ".join(issues))
    n = counts(run.plain, run.arch)
    write_details(run.plain, run.arch, run.state_dir)
    run.progress.setdefault("report_lines", {})[REPORT] = report_lines(run.arch, n)
    save_progress(run.state_dir, run.progress)


def verify(query, src: str, arch: str, src_info, dst_info, entries) -> Tuple[List[str], List[str]]:
    """P7: the helpers the copy read still equal a rebuild from staging and
    still leave every converted invoice in CARLOS's shape. That the target
    holds the helpers' values is the copy's own value check."""
    if not active(src_info, dst_info, entries):
        return [], []
    bad = manifest_problems(entries, src_info, dst_info)
    if bad:
        return [], bad
    try:
        failures = check(query, src, arch)
        for sql in build_statements(src, arch, HEADER in src_info):
            query(sql)
        if any(_count(query, sql) for sql in rebuild_matches_sql(arch)):
            failures.append(INVOICES + ": the conversion helpers differ from a rebuild from staging")
        query("DROP TABLE IF EXISTS {0}".format(", ".join(
            ident(arch) + "." + ident(n + "__new") for n in (PAYMENT_HELPER, EXT_HELPER, INVOICES))))
    except (RuntimeError, ValueError, KeyError, IndexError, TypeError):
        return [], [INVOICES + ": the OSCAR 19 payment conversion could not be verified"]
    if failures:
        return [], failures
    return [INVOICES + ": converted invoices balance and hold one account row per key; "
            "helpers match staging"], []


def staged(names: Sequence[str]) -> bool:
    lowered = {n.lower() for n in names}
    return all(t in lowered for t in TABLES)
