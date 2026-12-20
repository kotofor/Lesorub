import csv
import io
import json
import unittest
from zoneinfo import ZoneInfo

from calllog.formats import CallRecord, CmrRecord, InvalidCDR, parse_file

IDS = "cdrRecordType,globalCallID_callManagerId,globalCallID_callId"


def parse(text, filename="records.csv"):
    return list(parse_file(io.BytesIO(text.encode("utf-8")), filename, "Тест", ZoneInfo("UTC")))


class CmrFormatTest(unittest.TestCase):
    def test_cisco_columns_types_bom_and_nulls(self):
        data = (
            '\ufeff"cdrRecordType","globalCallID_callManagerId","globalCallId_callID","nodeId","directoryNum",'
            '"callIdentifier","dateTimeStamp","numberPacketsSent","numberOctetsSent","numberPacketsReceived",'
            '"numberOctetsReceived","numberPacketsLost","jitter","latency","pkid","directoryNumPartition",'
            '"globalCallId_ClusterID","deviceName","varVQMetrics","duration"\r\n'
            "INTEGER,INTEGER,INTEGER,INTEGER,VARCHAR(50),INTEGER,INTEGER,INTEGER,INTEGER,INTEGER,INTEGER,"
            "INTEGER,INTEGER,INTEGER,UNIQUEIDENTIFIER,VARCHAR(50),VARCHAR(50),VARCHAR(129),VARCHAR(600),INTEGER\r\n"
            '2,1,42,3,"0010",981,1700000000,41,3000,45,3001,-2,0,,"AbC","",'
            '"Test","Phone, 1","MLQK=4.5;CS=0",\r\n'
        )
        (record,) = parse(data, "cdr_wrong_name")
        self.assertIsInstance(record, CmrRecord)
        self.assertEqual(record.record_key, "cmr-pkid:abc")
        fields = json.loads(record.source_fields)
        self.assertEqual(fields["globalCallId_callID"], "42")
        self.assertEqual(fields["pkid"], "AbC")
        self.assertEqual(fields["directoryNum"], "0010")
        self.assertEqual(fields["deviceName"], "Phone, 1")
        self.assertEqual(fields["numberPacketsLost"], "-2")
        self.assertEqual(fields["jitter"], "0")
        self.assertEqual(fields["latency"], "")

    def test_key_independent_of_position_header_case_and_optional_columns(self):
        first, second = parse(f"{IDS},jitter,callIdentifier,pkid\n2,1,3,7,,\n2,1,3,8,,\n")
        other, same, repeated = parse(
            "Jitter,globalCallId_callID,CMRRecordType,globalCallID_callManagerID\n"
            "8,3,2,1\n7,03,2,1\n7,3,2,1\n"
        )
        self.assertTrue(first.record_key.startswith("cmr:"))
        self.assertEqual(first.record_key, same.record_key)
        self.assertEqual(first.record_key, repeated.record_key)
        self.assertEqual(second.record_key, other.record_key)
        self.assertNotEqual(first.record_key, second.record_key)

    def test_escaped_quotes_and_nested_cisco_metrics(self):
        header = f"{IDS},varVQMetrics,videoReceptionMetrics,videoTransmissionMetrics_channel2"
        metrics = ['VQMetrics="MLQK=4.50;CS=1"', 'CiscoRxVM="CS=1;RxCodec=H264"', 'CiscoTxVM="TxBw=42"']
        stream = io.StringIO()
        csv.writer(stream).writerow([2, 1, 42, *metrics])
        for line in (stream.getvalue(), "2,1,42," + ",".join(f'"{item}"' for item in metrics)):
            with self.subTest(line=line):
                (record,) = parse(header + "\n" + line)
                fields = json.loads(record.source_fields)
                self.assertEqual([fields[key] for key in header.split(",")[3:]], metrics)

    def test_incomplete_video_and_empty_counters(self):
        (record,) = parse(
            f"{IDS},videoAverageJitter,videoRoundTripTime_channel2,videoOneWayDelay,callIdentifier,dateTimeStamp\n"
            "2,1,3,8,,NA,,\n"
        )
        self.assertEqual(json.loads(record.source_fields)["videoOneWayDelay"], "NA")

    def test_reject_invalid_header(self):
        for header in (
            "cdrRecordType,globalCallId_callId,jitter",
            "cdrRecordType,globalCallID_callManagerId,jitter",
            "globalCallID_callManagerId,globalCallID_callId",
            f"{IDS},jitter,JITTER",
            f"{IDS},cmrRecordType",
            f"{IDS},globalCallIDcallId",
        ):
            with self.subTest(header=header), self.assertRaisesRegex(InvalidCDR, "строка 1"):
                parse(header + "\n")

    def test_reject_bad_record_type_ids_metrics_and_truncated_csv(self):
        for line in (
            "1,1,2,3",
            "0,1,2,3",
            "INTEGER,1,2,3",
            "2,,2,3",
            "2,1,0,3",
            "2,-1,2,3",
            "2,1,toolong,3",
            "2,1,2,3,4",
            '2,1,2,"unfinished',
            "2,1,2,\x00",
        ):
            with self.subTest(line=line), self.assertRaisesRegex(InvalidCDR, "строка 2"):
                parse(f"{IDS},jitter\n{line}\n")
        for name, value in (
            ("jitter", "-1"),
            ("latency", "12.5"),
            ("numberPacketsReceived", "-1"),
            ("numberPacketsLost", "-2.0"),
            ("numberOctetsSent", "9223372036854775808"),
            ("dateTimeStamp", "2024-01-01"),
            ("dateTimeStamp", "253402214400"),
            ("callIdentifier", "-1"),
            ("origLegCallIdentifier", "12a"),
            ("duration", "00:00:00"),
            ("videoAverageJitter_channel2", "??"),
        ):
            with self.subTest(name=name), self.assertRaisesRegex(InvalidCDR, "строка 3"):
                parse(f"{IDS},{name}\n2,1,2,1\n2,1,3,{value}\n")

    def test_cdr_still_uses_its_own_layout(self):
        header = f"{IDS},dateTimeOrigination,callingPartyNumber,originalCalledPartyNumber,finalCalledPartyNumber,dateTimeConnect,duration"
        row = ",1,100,1700000000,1001,1002,1002,1700000001,18"
        (record,) = parse(header + "\n1" + row, "cmr_wrong_name")
        self.assertIsInstance(record, CallRecord)
        with self.assertRaisesRegex(InvalidCDR, "строка 2"):
            parse(header + "\n2" + row)
