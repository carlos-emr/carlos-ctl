# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (C) 2026 CARLOS Contributors
"""Live conversion of OSCAR 19 correction-page payments (o19payments)."""
import os
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
import uuid

from carlos_ctl import o19etl, o19import, o19payments
from carlos_ctl.o19payments import ident

# OSCAR 19's DDL (oscarinit.sql / oscarinit_on.sql, with its updates) and
# CARLOS's (V1__baseline_schema.sql / on/V1.0.1__on_schema.sql), reduced to
# the columns the conversion reads.
SOURCE_DDL = """
CREATE TABLE {0}.billing_on_cheader1 (id INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
  demographic_no INT, total DECIMAL(10,2), paid DECIMAL(10,2));
CREATE TABLE {0}.billing_on_payment (payment_id INT(10) NOT NULL AUTO_INCREMENT PRIMARY KEY,
  billing_no INT(6) NOT NULL, pay_date TIMESTAMP NOT NULL DEFAULT '2019-01-01 00:00:00',
  paymentTypeId INT(10), creator VARCHAR(30), total_payment DECIMAL(10,2) NOT NULL,
  total_discount DECIMAL(10,2) NOT NULL, total_refund DECIMAL(10,2) NOT NULL,
  total_credit DECIMAL(10,2) NOT NULL);
CREATE TABLE {0}.billing_on_ext (id INT(12) NOT NULL AUTO_INCREMENT PRIMARY KEY,
  billing_no INT(6), demographic_no INT(10) NOT NULL DEFAULT 0, key_val VARCHAR(50),
  value VARCHAR(255), date_time DATETIME, status CHAR(1) DEFAULT '1', payment_id INT(10),
  KEY (key_val), KEY (billing_no)) DEFAULT CHARSET=latin1;
"""
TARGET_DDL = """
CREATE TABLE {0}.billing_on_payment (payment_id INT(10) NOT NULL AUTO_INCREMENT PRIMARY KEY,
  billing_no INT(6) NOT NULL, pay_date TIMESTAMP NOT NULL DEFAULT current_timestamp()
  ON UPDATE current_timestamp(), paymentTypeId INT(10) DEFAULT NULL, creator VARCHAR(30) DEFAULT NULL,
  total_payment DECIMAL(10,2) NOT NULL, total_discount DECIMAL(10,2) NOT NULL,
  total_refund DECIMAL(10,2) NOT NULL, total_credit DECIMAL(10,2) NOT NULL)
  ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci;
CREATE TABLE {0}.billing_on_ext (id INT(12) NOT NULL AUTO_INCREMENT PRIMARY KEY,
  billing_no INT(6) DEFAULT NULL, demographic_no INT(10) NOT NULL DEFAULT 0,
  key_val VARCHAR(50) DEFAULT NULL, value VARCHAR(255) DEFAULT NULL, date_time DATETIME DEFAULT NULL,
  status CHAR(1) DEFAULT '1', payment_id INT(10) DEFAULT NULL, KEY (key_val), KEY (billing_no))
  ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_general_ci;
"""


@unittest.skipUnless(os.environ.get("CARLOS_TEST_MARIADB_SOCKET") and shutil.which("mariadb"),
                     "set CARLOS_TEST_MARIADB_SOCKET for live payment conversion regressions")
class TestBillingPaymentsMariaDB(unittest.TestCase):
    def setUp(self):
        self.client = ["mariadb", "--no-defaults", "--user=root", "--protocol=socket",
                       "--socket=" + os.environ["CARLOS_TEST_MARIADB_SOCKET"]]
        prefix = "payments_test_" + uuid.uuid4().hex
        self.src, self.dst, self.arch = (prefix + tail for tail in ("_src", "_dst", "_arch"))
        for schema in (self.src, self.dst, self.arch):
            self.plain("CREATE DATABASE " + ident(schema))
            self.addCleanup(self.plain, "DROP DATABASE " + ident(schema))
        self.plain(SOURCE_DDL.format(ident(self.src)))
        self.plain(TARGET_DDL.format(ident(self.dst)))
        self.writer = o19import.make_etl_query(self.client, statement_timeout=20)
        self.ledger = tempfile.TemporaryDirectory()
        self.addCleanup(self.ledger.cleanup)
        self.progress = {"tables": {}}
        self.next_ext = 1

    def plain(self, sql):
        result = subprocess.run(self.client + ["--batch", "--skip-column-names"], input=sql,
                                text=True, capture_output=True, check=True, timeout=30)
        return o19import.batch_rows(result.stdout)

    # -- OSCAR 19 data in the shapes its writers left -------------------------

    def invoice(self, invoice, paid, total="100.00"):
        self.writer("INSERT INTO {0}.billing_on_cheader1 (id, demographic_no, total, paid) "
                    "VALUES ({1}, 7, {2}, {3})".format(ident(self.src), invoice, total,
                                                         "NULL" if paid is None else paid))

    def payment(self, payment_id, invoice, paid="0.00", refund="0.00", type_id="NULL", creator="NULL"):
        self.writer("INSERT INTO {0}.billing_on_payment (payment_id, billing_no, paymentTypeId, creator, "
                    "total_payment, total_discount, total_refund, total_credit) VALUES "
                    "({1}, {2}, {3}, {4}, {5}, 0, {6}, 0)".format(
                        ident(self.src), payment_id, invoice, type_id, creator, paid, refund))

    def ext(self, invoice, key, value, payment_id=None, status="1"):
        row_id = self.next_ext
        self.next_ext += 1
        self.writer("INSERT INTO {0}.billing_on_ext (id, billing_no, demographic_no, key_val, value, "
                    "date_time, status, payment_id) VALUES ({1}, {2}, 7, '{3}', {4}, "
                    "'2019-02-03 04:05:06', '{5}', {6})".format(
                        ident(self.src), row_id, invoice, key,
                        "NULL" if value is None else "'" + value + "'", status,
                        "NULL" if payment_id is None else payment_id))
        return row_id

    def correction_page_payment(self, payment_id, invoice, amount, refund=False, method="2"):
        """BillingONPaymentDao.createPayment in OSCAR 19."""
        self.payment(payment_id, invoice)
        self.ext(invoice, "provider_no", "999998", payment_id)
        self.ext(invoice, "payDate", "2019-02-03", payment_id)
        self.ext(invoice, "refund" if refund else "payment", amount, payment_id)
        self.ext(invoice, "payMethod", method, payment_id)

    # -- the import ------------------------------------------------------------

    def entries(self):
        info = o19etl.introspect_columns(self.plain, self.dst)
        return {table: {"class": "copy", "cols": list(info[table]),
                        "value_exprs": o19payments.expected_value_exprs(table)}
                for table in o19payments.TABLES}

    def import_tables(self):
        src_info = o19etl.introspect_columns(self.plain, self.src)
        dst_info = o19etl.introspect_columns(self.plain, self.dst)
        entries = self.entries()
        self.assertEqual(o19payments.precheck(src_info, dst_info, entries), [])
        run = SimpleNamespace(query=self.writer, plain=self.plain, src=self.src, dst=self.dst,
                              arch=self.arch, src_info=src_info, state_dir=self.ledger.name,
                              progress=self.progress, counts={"copy": 0}, seed_group=set(),
                              admin_user="unused", admin_pn=None)
        for table in o19etl.etl_order(entries):
            state = self.progress["tables"].setdefault(table, {})
            o19payments.prepare(run, table, entries[table], state)
            o19etl.etl_copy_table(run, table, entries[table], state, dst_info[table], set())
            self.assertTrue(state["done"])
        return src_info, dst_info, entries

    def rows(self, sql):
        return self.plain(sql.format(dst=ident(self.dst), src=ident(self.src), arch=ident(self.arch)))

    def account(self, invoice, key):
        return self.rows("SELECT value FROM {dst}.billing_on_ext WHERE billing_no = %d AND key_val = '%s'"
                         % (invoice, key))

    # -- tests -----------------------------------------------------------------

    def test_converts_correction_page_payments_to_carlos_shape(self):
        self.invoice(1, "70.00")
        # created by the payments window: a proper payment row, unlinked account rows
        self.payment(10, 1, paid="50.00", type_id="1", creator="'111111'")
        self.ext(1, "payment", "50.00")
        self.ext(1, "payMethod", "1")
        self.ext(1, "billTo", "Insurer")
        # then two correction-page payments and a refund
        self.correction_page_payment(11, 1, "30.00")
        self.correction_page_payment(12, 1, "15.00", method="cash")
        self.correction_page_payment(13, 1, "25.00", refund=True)
        self.import_tables()

        self.assertEqual(self.rows("SELECT payment_id, total_payment, total_refund, paymentTypeId, creator "
                                   "FROM {dst}.billing_on_payment ORDER BY payment_id"),
                         [["10", "50.00", "0.00", "1", "111111"],
                          ["11", "30.00", "0.00", "2", "999998"],
                          ["12", "15.00", "0.00", "0", "999998"],
                          ["13", "0.00", "25.00", "2", "999998"]])
        # one row per account key: payment holds the paid amount, refund the refunds
        self.assertEqual(self.account(1, "payment"), [["70.00"]])
        self.assertEqual(self.account(1, "refund"), [["25.00"]])
        self.assertEqual(self.account(1, "payMethod"), [["2"]])
        self.assertEqual(self.account(1, "payDate"), [["2019-02-03"]])
        self.assertEqual(self.account(1, "billTo"), [["Insurer"]])
        # nothing deleted: the superseded rows are retired under archived keys
        self.assertEqual(int(self.rows("SELECT COUNT(*) FROM {dst}.billing_on_ext")[0][0]), self.next_ext - 1)
        self.assertEqual(self.rows("SELECT key_val, value, status FROM {dst}.billing_on_ext WHERE key_val "
                                   "LIKE 'import_archived_payment' ORDER BY id"),
                         [["import_archived_payment", "50.00", "0"],
                          ["import_archived_payment", "30.00", "0"]])
        self.assertEqual(self.rows("SELECT outcome FROM {arch}.%s" % ident(o19payments.INVOICES)),
                         [["converted"]])
        with open(os.path.join(self.ledger.name, o19payments.DETAILS), encoding="utf-8") as fh:
            self.assertIn("1\tconverted\t3\t", fh.read())
        self.assertEqual(oct(os.stat(os.path.join(self.ledger.name, o19payments.DETAILS)).st_mode & 0o777),
                         "0o600")
        lines = self.progress["report_lines"][o19payments.REPORT]
        self.assertEqual(len(lines), 1)
        self.assertIn("1 invoice(s)", lines[0])

    def test_leaves_unreconciled_and_unreadable_invoices_as_oscar_held_them(self):
        # the payments window later overwrote every payment row with its running total
        self.invoice(2, "45.00")
        self.correction_page_payment(21, 2, "45.00")
        self.correction_page_payment(22, 2, "45.00")
        # an amount that is not one
        self.invoice(3, "10.00")
        self.correction_page_payment(31, 3, "$10")
        # a payment for an invoice the dump lacks
        self.correction_page_payment(41, 4, "5.00")
        before_ext = self.rows("SELECT * FROM {src}.billing_on_ext ORDER BY id")
        before_pay = self.rows("SELECT * FROM {src}.billing_on_payment ORDER BY payment_id")
        self.import_tables()
        self.assertEqual(self.rows("SELECT * FROM {dst}.billing_on_ext ORDER BY id"), before_ext)
        self.assertEqual(self.rows("SELECT * FROM {dst}.billing_on_payment ORDER BY payment_id"), before_pay)
        self.assertEqual(self.rows("SELECT billing_no, outcome FROM {arch}.%s ORDER BY billing_no"
                                   % ident(o19payments.INVOICES)),
                         [["2", "unreconciled"], ["3", "unreadable"], ["4", "no-invoice"]])
        lines = " ".join(self.progress["report_lines"][o19payments.REPORT])
        self.assertIn("2 invoice(s) were copied as OSCAR 19 held them", lines)
        self.assertIn("1 payment record group(s)", lines)

    def test_leaves_invoices_in_carlos_shape_untouched(self):
        self.invoice(5, "20.00")
        self.payment(50, 5, paid="20.00", type_id="1")
        self.ext(5, "payment", "20.00")
        # a zero-total row whose linked amounts are zero carries no payment
        self.payment(51, 5)
        self.ext(5, "refund", "0.00", 51)
        before = self.rows("SELECT * FROM {src}.billing_on_ext ORDER BY id")
        self.import_tables()
        self.assertEqual(self.rows("SELECT * FROM {dst}.billing_on_ext ORDER BY id"), before)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM {arch}.%s" % ident(o19payments.INVOICES)), [["0"]])
        self.assertEqual(self.progress["report_lines"][o19payments.REPORT], [])

    def test_resume_after_the_first_table_rechecks_without_rebuilding(self):
        self.invoice(6, "30.00")
        self.correction_page_payment(61, 6, "30.00")
        src_info, dst_info, entries = self.import_tables()
        # a resumed run finds the ext table copied: the helpers are proven, not rebuilt
        self.progress["tables"][o19payments.PAYMENT]["done"] = False
        run = SimpleNamespace(query=self.writer, plain=self.plain, src=self.src, dst=self.dst,
                              arch=self.arch, src_info=src_info, state_dir=self.ledger.name,
                              progress=self.progress)
        self.plain("UPDATE {0}.{1} SET total_payment = 1.00".format(
            ident(self.arch), ident(o19payments.PAYMENT_HELPER)))
        with self.assertRaises(o19etl.QueryError):
            o19payments.prepare(run, o19payments.PAYMENT, entries[o19payments.PAYMENT],
                                self.progress["tables"][o19payments.PAYMENT])

    def test_verification_proves_helpers_and_copy_against_staging(self):
        self.invoice(7, "12.50")
        self.correction_page_payment(71, 7, "12.50")
        src_info, dst_info, entries = self.import_tables()
        ok, bad = o19payments.verify(self.plain, self.src, self.arch, src_info, dst_info, entries)
        self.assertEqual(bad, [])
        self.assertEqual(len(ok), 1)
        for table in o19payments.TABLES:
            key = o19etl.primary_key_columns(self.plain, self.dst)[table]
            sql = o19etl.copy_value_mismatch_sql(table, entries[table], self.src, self.dst,
                                                 dst_info[table], key, set(), self.arch)
            self.assertEqual(self.plain(sql), [["0"]])
        # a changed helper is caught
        self.plain("UPDATE {0}.{1} SET total_payment = 1.00".format(
            ident(self.arch), ident(o19payments.PAYMENT_HELPER)))
        self.assertTrue(o19payments.verify(self.plain, self.src, self.arch, src_info, dst_info, entries)[1])

    def test_manifest_without_the_rule_is_refused(self):
        self.invoice(8, "1.00")
        src_info = o19etl.introspect_columns(self.plain, self.src)
        dst_info = o19etl.introspect_columns(self.plain, self.dst)
        entries = self.entries()
        entries[o19payments.EXT] = dict(entries[o19payments.EXT], value_exprs={})
        problems = o19payments.precheck(src_info, dst_info, entries)
        self.assertEqual(len(problems), 1)
        self.assertIn("billing_on_ext", problems[0])
        self.assertTrue(o19payments.verify(self.plain, self.src, self.arch, src_info, dst_info, entries)[1])


if __name__ == "__main__":
    unittest.main()
