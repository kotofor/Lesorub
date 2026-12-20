import csv
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from calllog.formats import InvalidCDR, parse_file
from calllog.store import FileChanged, connection, file_stamp, import_file, initialize

HEADER = (
    "cdrRecordType",
    "dateTimeOrigination",
    "callingPartyNumber",
    "originalCalledPartyNumber",
    "finalCalledPartyNumber",
    "dateTimeConnect",
    "duration",
)
FIRST = (1, 1500000000, "0100", "0200", "0300", 1500000002, 60)
SECOND = (1, 1510000000, "0400", "0500", "0500", 0, 0)


def write_cdr(path, *rows, header=HEADER):
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(header)
        writer.writerows(rows)


class ImportTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "cdr_upload"
        self.db = self.root / "test.sqlite3"
        initialize(self.db)

    def counts(self):
        with connection(self.db) as conn:
            return tuple(
                conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                for table in ("calls", "imports", "sources")
            )

    def test_no_pkid_replacement_growth_and_reordered_overlap(self):
        write_cdr(self.path, FIRST, FIRST)
        self.assertEqual(import_file(self.db, self.path), 2)
        write_cdr(self.path, SECOND)
        self.assertEqual(import_file(self.db, self.path), 1)
        write_cdr(self.path, SECOND, FIRST, FIRST, FIRST)
        self.assertEqual(import_file(self.db, self.path), 1)
        self.assertEqual(import_file(self.db, self.path), 0)
        alias = self.root / "cdr_another"
        write_cdr(alias, FIRST, SECOND, FIRST)
        self.assertEqual(import_file(self.db, alias), 0)
        self.assertEqual(self.counts(), (4, 4, 2))

    def test_missing_pkid_after_upgrade_matches_old_rows_once(self):
        write_cdr(self.path, FIRST, FIRST)
        self.assertEqual(import_file(self.db, self.path), 2)
        with connection(self.db) as conn, conn:
            conn.execute("UPDATE calls SET record_key='file:cdr_upload:' || (id + 1)")
            conn.execute("UPDATE calls SET source_fields=NULL, source_file='' WHERE id=1")
        write_cdr(self.path, SECOND, FIRST, FIRST, FIRST)
        self.assertEqual(import_file(self.db, self.path), 2)
        with connection(self.db) as conn:
            total = conn.execute("SELECT count(source_fields) FROM calls WHERE record_key GLOB 'native:*'")
            self.assertEqual(total.fetchone()[0], 4)

    def test_conflicting_pkid_rolls_back_whole_batch_but_tolerates_optional_fields(self):
        header = (*HEADER, "pkid")
        write_cdr(self.path, (*FIRST, "AAA"), header=header)
        self.assertEqual(import_file(self.db, self.path), 1)
        other = self.root / "cdr_other"
        write_cdr(other, (*SECOND, "bbb"), (*SECOND, "aaa"), header=header)
        with self.assertRaisesRegex(InvalidCDR, "pkid"):
            import_file(self.db, other)
        self.assertEqual(self.counts(), (1, 1, 1))
        write_cdr(other, (*SECOND, "bbb", ""), (*FIRST, "aaa", "extra"), header=(*header, "comment"))
        self.assertEqual(import_file(self.db, other), 1)
        self.assertEqual(self.counts(), (2, 2, 2))

    def test_malformed_csv_is_not_committed(self):
        for data in (b"", b"\xff", b'1,"incomplete', b"1,1500000000,\x00,0200,0300,0,0"):
            with self.subTest(data=data):
                if data:
                    write_cdr(self.path, FIRST)
                    with self.path.open("ab") as stream:
                        stream.write(data)
                else:
                    self.path.write_bytes(data)
                with self.assertRaises(InvalidCDR):
                    import_file(self.db, self.path)
                self.assertEqual(self.counts(), (0, 0, 0))

    def test_broken_spreadsheet_is_an_import_error(self):
        path = self.root / "cdr_broken.xlsx"
        for member in ("missing.xml", "[Content_Types].xml"):
            with self.subTest(member=member):
                with ZipFile(path, "w") as archive:
                    archive.writestr(member, "invalid XML")
                with self.assertRaisesRegex(InvalidCDR, "XLSX"):
                    import_file(self.db, path)
                self.assertEqual(self.counts(), (0, 0, 0))

    def test_change_during_or_before_import_is_retried(self):
        def append_after_read(*args):
            yield from parse_file(*args)
            write_cdr(self.path, FIRST, SECOND)

        write_cdr(self.path, FIRST)
        stamp = file_stamp(self.path.stat())
        with patch("calllog.store.parse_file", append_after_read), self.assertRaises(FileChanged):
            import_file(self.db, self.path, stamp=stamp)
        with self.assertRaises(FileChanged):
            import_file(self.db, self.path, stamp=stamp)
        self.assertEqual(self.counts(), (0, 0, 0))
        self.assertEqual(import_file(self.db, self.path, stamp=file_stamp(self.path.stat())), 2)

    def test_symlink_swap_after_scan_is_rejected(self):
        original = self.root / "cdr_original"
        write_cdr(original, FIRST)
        stamp = file_stamp(original.stat())
        self.path.symlink_to(original)
        with self.assertRaises(FileChanged):
            import_file(self.db, self.path, stamp=stamp)
        self.assertEqual(self.counts(), (0, 0, 0))
