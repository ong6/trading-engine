"""8-K text: the streaming parser, the registration gate and the resumable download."""
from __future__ import annotations

import hashlib
import json
import random
import tracemalloc
from datetime import datetime, timezone

import duckdb
import pytest

from engine import p16_filing_sources as sources
from engine.lib import jsonl
from engine.lib.provenance import canonical_sha256
from farm.textlab import fetch_8k

ENV = {"TRADING_ENGINE_SEC_USER_AGENT": "Research contact@example.test"}
BODY = "<html><body><p>Item 2.02 Results.</p><p>" + "The company reported results. " * 12 + "</p></body></html>"
RELEASE = "<html><body><p>Revenue rose.</p><table><tr><td>$</td><td></td><td>1,200</td></tr></table></body></html>"


def document(kind, name, text):
    return f"<DOCUMENT>\n<TYPE>{kind}\n<SEQUENCE>1\n<FILENAME>{name}\n<TEXT>\n{text}\n</TEXT>\n</DOCUMENT>\n"


def submission(*documents, accession="0000000001-20-000001", clock="20200803161500", cik="0000000123", form="8-K"):
    header = (f"<SEC-DOCUMENT>{accession}.txt : 20200803\n<SEC-HEADER>{accession}.hdr.sgml : 20200803\n"
              f"<ACCEPTANCE-DATETIME>{clock}\nACCESSION NUMBER:\t\t{accession}\nCONFORMED SUBMISSION TYPE:\t{form}\n"
              f"FILER:\n\t\tCENTRAL INDEX KEY:\t\t\t{cik}\n</SEC-HEADER>\n")
    return (header + "".join(documents) + "</SEC-DOCUMENT>\n").encode()


def read(raw, sizes=None, accession="0000000001-20-000001", **options):
    stream, start = fetch_8k.SubmissionStream(**options), 0
    while start < len(raw) and not stream.done:
        size = next(sizes) if sizes else len(raw)
        stream.feed(raw[start:start + size])
        start += size
    stream.close()
    record, parts = fetch_8k.parse(stream, accession=accession, cik=123)
    return record, fetch_8k.joined_text([parts])[0]


def test_body_and_every_ex99_are_kept_in_order_and_other_documents_are_not():
    record, text = read(submission(
        document("8-K", "a.htm", BODY), document("EX-10.1", "b.htm", "<p>A contract.</p>"),
        document("EX-99.1", "c.htm", RELEASE), document("GRAPHIC", "d.jpg", "begin 644 d.jpg\nM_]C_\nend"),
        document("EX-99.2", "e.htm", "<p>Supplemental tables follow.</p>"),
        document("XML", "R1.htm", "<p>Cover page</p>"), document("EX-99.3", "never.htm", "<p>After rendered files.</p>")))
    assert text.startswith("Item 2.02 Results.\nThe company")
    assert text.endswith("Revenue rose.\n$\t1,200\n\nSupplemental tables follow.")
    assert [(item["type"], item["outcome"]) for item in record["documents"]] == [
        ("8-K", "used"), ("EX-99.1", "used"), ("EX-99.2", "used")]
    assert (record["status"], record["cut"], record["sgml_acceptance"]) == ("ok", False, "20200803161500")
    assert record["chars"] == record["chars_total"] == len(text)


def test_any_chunking_gives_the_same_record():
    raw = submission(document("8-K", "a.htm", BODY), document("EX-99.1", "c.htm", RELEASE * 40),
                     document("ZIP", "x.zip", "begin 644 x.zip\nend"))
    whole, rng = read(raw), random.Random(3)
    for _ in range(20):
        record, text = read(raw, iter(lambda: rng.randint(1, 400), None))
        assert text == whole[1]
        assert record | {"bytes_read": 0} == whole[0] | {"bytes_read": 0}


def kept(lengths, limit=48_000):
    found = fetch_8k.fair_split(lengths, limit)
    assert found == fetch_8k.fair_split(lengths, limit)
    return found


def test_short_parts_are_kept_whole_and_their_room_goes_to_the_longer_ones():
    assert kept([4_000, 0, 6_928, 20_000]) == [4_000, 0, 6_928, 20_000]
    assert kept([82_314, 6_928, 28_980]) == [20_534, 6_928, 20_534]  # 0001193125-20-284770: one long body
    assert kept([82_314, 6_928, 9_000]) == [32_068, 6_928, 9_000]
    assert kept([90_000, 60_000, 50_000]) == [15_998, 15_999, 15_999]  # two characters of separator each


def test_the_split_at_its_boundaries():
    assert kept([20_000, 27_998]) == [20_000, 27_998]  # exactly full with the separator
    assert kept([20_000, 27_999]) == [20_000, 27_998]
    assert kept([48_000]) == [48_000] and kept([48_001]) == [48_000]
    assert kept([]) == [] and kept([0, 0]) == [0, 0]
    assert kept([9] * 5, 13) == [1] * 5  # one character each and four separators
    with pytest.raises(ValueError, match="more parts"):
        kept([9] * 5, 12)


def test_no_part_is_lost_and_no_cut_part_is_shorter_than_another():
    rng = random.Random(11)
    for _ in range(500):
        lengths = [rng.choice((0, rng.randint(1, 60), rng.randint(1, 5_000))) for _ in range(rng.randint(1, 30))]
        limit = rng.randint(100, 9_000)
        found, parts = kept(lengths, limit), sum(map(bool, lengths))
        assert all((size > 0) == (length > 0) and size <= length for size, length in zip(found, lengths, strict=True))
        cut = [size for size, length in zip(found, lengths, strict=True) if size < length]
        assert sum(found) + 2 * max(0, parts - 1) == limit if cut else found == lengths
        assert all(size >= max(found) - 1 for size in cut)
        assert found == kept([min(length, limit) for length in lengths], limit)


def test_a_long_filing_keeps_the_start_of_every_document_and_records_the_cut():
    long = "<p>" + "word " * 9_000 + "</p>"
    record, text = read(submission(document("8-K", "a.htm", long), document("EX-99.1", "b.htm", RELEASE),
                                   document("EX-99.2", "c.htm", long)))
    assert len(text) == record["chars"] == 48_000 and record["cut"]
    body, release, last = record["documents"]
    assert release["chars_kept"] == release["chars"] and "\n\nRevenue rose.\n$\t1,200\n\nword word" in text
    room = 48_000 - 4 - release["chars"]
    assert (body["chars_kept"], last["chars_kept"]) == (room // 2, room - room // 2)
    assert record["chars_total"] == body["chars"] + release["chars"] + last["chars"] + 4


@pytest.mark.parametrize("name, content, outcome", [
    ("a.pdf", "<PDF>\nbegin 644 a.pdf\nM)5!$\nend\n</PDF>", "pdf"), ("a.htm", "begin 644 a.bin\nM)5!$\nend", "binary"),
    ("a.htm", "<html><body><img src='s1.jpg'></body></html>", "image_only"), ("a.htm", "<html></html>", "no_text"),
    ("a.htm", "<img src='s.jpg'><p style='display: none'>Slide one: revenue rose by a tenth.</p>", "used_hidden"),
    ("a.txt", "Caf\u00e9 results were strong this quarter.", "used"),
])
def test_an_exhibit_without_text_names_its_cause(name, content, outcome):
    raw = submission(document("8-K", "b.htm", BODY), document("EX-99.1", name, content))
    record, _text = read(raw.decode().encode("cp1252"))
    assert (record["documents"][1]["outcome"], record["status"]) == (outcome, "ok")


def test_an_unclosed_hidden_paragraph_hides_only_itself():
    release = ("<P style='display: none'><FONT>Page break<P>Net income rose to $4 million."
               "<P style='display:none'>x<TABLE><TR><TD>Sales</TD><TD>9</TD></TR></TABLE>")
    _record, text = read(submission(document("8-K", "b.htm", BODY), document("EX-99.1", "a.htm", release)))
    assert text.endswith("\n\nNet income rose to $4 million.\nSales\t9")


def test_footnote_marks_source_line_breaks_and_invisible_characters():
    release = ("<p>Sales\nrose to $5.00<sup>2</sup> on the 3<SUP>rd</SUP> and\n9.1%<font style='vertical-align: super'>"
               "<b>1</b></font> of\nassets<span style='position:relative;top:-3.5pt'>3</span></p><table><tr><td>\u200b</td><td>Total\u200b</td><td>\u200b7</td></tr></table>")
    _record, text = read(submission(document("8-K", "b.htm", BODY), document("EX-99.1", "a.htm", release),
                                    document("EX-99.2", "a.txt", "Line one\nLine two of plain text")))
    assert text.endswith("Sales rose to $5.00 2 on the 3rd and 9.1% 1 of assets 3\nTotal\t7\n\nLine one\nLine two of plain text")


def test_a_filing_without_a_readable_body_is_not_ok():
    assert read(submission(document("EX-99.1", "a.htm", RELEASE)))[0]["status"] == "no_body"
    assert read(submission(document("8-K", "a.htm", "<img src='x.jpg'>")))[0]["status"] == "body_unreadable"


def test_cover_symbols_come_from_the_inline_tags():
    tag = '<ix:nonNumeric contextRef="c" name="dei:TradingSymbol" id="i"><span>{}</span></ix:nonNumeric>'
    body = BODY.replace("</body>", tag.format("brk.a") + tag.format("BRK.B") + "</body>")
    assert read(submission(document("8-K", "a.htm", body)))[0]["trading_symbols"] == ["BRK.A", "BRK.B"]


def test_a_truncated_or_misidentified_submission_is_refused():
    raw = submission(document("8-K", "a.htm", BODY))
    with pytest.raises(ValueError, match="truncated"):
        read(raw[:-40])
    with pytest.raises(ValueError, match="identity"):
        read(raw, accession="0000000001-20-000002")
    with pytest.raises(ValueError, match="identity"):
        read(submission(document("8-K", "a.htm", BODY), cik="0000000999"))


def test_memory_stays_bounded_when_a_document_is_huge():
    block = b"<p>" + b"x" * 65_000 + b"</p>"
    stream = fetch_8k.SubmissionStream(max_kept=1_000_000)
    tracemalloc.start()
    stream.feed(submission().split(b"</SEC-DOCUMENT>")[0] + b"<DOCUMENT>\n<TYPE>EX-99.1\n<FILENAME>a.htm\n<TEXT>\n")
    for _ in range(400):  # 26 MB on one line
        stream.feed(block)
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    stream.feed(b"\n</TEXT>\n</DOCUMENT>\n</SEC-DOCUMENT>\n")
    assert peak < 4_000_000 and stream.read_bytes > 26_000_000
    assert stream.complete and stream.documents[0]["raw_cut"] and len(stream.documents[0]["raw"]) == 1_000_000


def filing(number=1, filed="2020-08-03", label="2020-08-03T20:15:00.000Z", year=20):
    return {"accession": f"0000000001-{year}-{number:06d}", "cik": 123, "filed": filed, "label": label}


@pytest.fixture
def rig(tmp_path):
    asked = []

    def serve(answers=None):
        def fetch(url, agent, stream):
            asked.append(url.rsplit("/", 1)[1][:-4])
            assert agent == ENV["TRADING_ENGINE_SEC_USER_AGENT"]
            status, raw = (answers or {}).get(asked[-1], (200, None))
            if status == 200:
                stream.feed(raw or submission(document("8-K", "a.htm", BODY), accession=asked[-1]))
                stream.close()
            now = datetime.now(timezone.utc)
            return sources.SecResponse(status, "text/plain", {}, bytes(stream.header), now, now, url,
                                       stream.read_bytes, True)
        return fetch

    def run(filings, answers=None, **options):
        if "registration" not in options:
            path = tmp_path / "fixture-reg.json"
            sha = "a" * 64
            path.write_text(json.dumps({"status": "frozen", "parser_version": fetch_8k.PARSER_VERSION, "filings_sha256": sha}))
            options.update(registration=path, registration_sha256=hashlib.sha256(path.read_bytes()).hexdigest(), filings_sha256=sha)
        return fetch_8k.download(filings, tmp_path / "out", fetch=serve(answers), sleep=options.pop("sleep", lambda _s: None),
                                 environ=options.pop("environ", ENV), lock_path=tmp_path / "sec.lock", **options)

    return run, asked, tmp_path / "out"


def test_download_records_each_filing_once_and_resumes_after_a_crash(rig):
    run, asked, out = rig
    filings = [filing(1), filing(2), filing(3)]
    assert run(filings, limit=2) == {"status": "completed", "counts": {"ok": 2}}
    records = out / "records.jsonl"
    records.write_bytes(records.read_bytes()[:-30])  # killed while writing the second record
    assert run(filings)["counts"] == {"ok": 2}
    assert asked == ["0000000001-20-000001", "0000000001-20-000002", "0000000001-20-000002", "0000000001-20-000003"]
    rows = jsonl.read(records)
    assert [row["accession"] for row in rows] == [item["accession"] for item in filings]
    for row in rows:
        parts = json.loads((out / "text" / f"{row['accession']}.json").read_text())
        assert canonical_sha256(parts) == row["parts_sha256"]
        assert list(map(len, parts)) == [item["chars"] for item in row["documents"]]
    assert run(filings)["counts"] == {} and len(asked) == 4


def test_requests_are_spaced_and_need_the_configured_contact(rig):
    run, asked, _out = rig
    waits = []
    run([filing(1), filing(2), filing(3)], sleep=waits.append)
    spacing = [wait for wait in waits if wait > sources.MIN_START_SPACING_SECONDS]  # the rest are the dispatcher's
    assert len(spacing) == 2 and max(spacing) <= fetch_8k.REQUEST_SPACING_SECONDS
    assert run([filing(4)], environ={}) == {
        "status": "stopped", "reason": "unconfigured", "counts": {"failed: unconfigured": 1}}
    assert len(asked) == 3


def test_a_pause_or_repeated_failure_stops_the_run_and_a_missing_filing_does_not(rig):
    run, asked, out = rig
    filings = [filing(number) for number in range(1, 9)]
    first, second = filings[0]["accession"], filings[1]["accession"]
    stopped = run(filings, {first: (404, None), second: (429, None)})
    assert (stopped["status"], stopped["reason"]) == ("stopped", "http_429") and len(asked) == 2
    assert run(filings)["reason"] == "dispatcher_paused" and len(asked) == 2
    (out.parent / "sec.lock").unlink()
    broken = {item["accession"]: (200, b"<SEC-DOCUMENT>\ncut") for item in filings}
    assert run(filings, broken)["status"] == "stopped" and len(asked) == 2 + fetch_8k.MAX_CONSECUTIVE_FAILURES
    wrong = submission(document("8-K", "a.htm", BODY), accession="0000000009-20-000009")
    assert run(filings, {filings[7]["accession"]: (200, wrong)})["counts"] == {"ok": 6, "unparseable": 1}
    assert [row["status"] for row in jsonl.read(out / "records.jsonl")] == ["not_found"] + ["ok"] * 6 + ["unparseable"]


def test_a_second_refusal_in_a_day_pauses_the_shared_dispatcher_to_the_next_session(rig):
    run, _asked, out = rig
    lock, answers = out.parent / "sec.lock", {filing(1)["accession"]: (403, None)}
    for _ in range(2):
        assert run([filing(1)], answers)["reason"] == "http_403"
        state = json.loads(lock.read_text())
        lock.write_text(json.dumps(state | {"pause_until": None}))
    assert (state["reason"], state["blocked"]) == ("repeated_403", False)


def test_transient_failure_is_pending_not_completed(rig):
    run, asked, _ = rig
    item = filing()
    result = run([item], {item["accession"]: (503, None)})
    assert result["status"] == "incomplete"
    assert run([item])["status"] == "completed" and len(asked) == 2


@pytest.mark.parametrize("late", [
    filing(filed="2025-08-06", label="2025-08-05T20:15:00.000Z"),
    filing(filed="2025-08-05", label="2025-08-06T00:15:00.000Z"),  # read as New York time it is late
    filing(filed="2025-08-05", label=None),
])
def test_later_filings_are_refused_without_a_frozen_registration(rig, tmp_path, late):
    run, asked, _out = rig
    with pytest.raises(fetch_8k.FetchRefused, match="frozen registration"):
        run([filing(1), late], registration=None)
    path = tmp_path / "registration.json"
    good = {"status": "frozen", "parser_version": fetch_8k.PARSER_VERSION, "filings_sha256": "f" * 64}
    for change in ({"status": "draft"}, {"parser_version": "other"}, {"filings_sha256": "0" * 64}):
        path.write_text(json.dumps(good | change))
        with pytest.raises(fetch_8k.FetchRefused, match=next(iter(change))):
            run([late], registration=path, filings_sha256="f" * 64,
                registration_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
    path.write_text(json.dumps(good))
    with pytest.raises(fetch_8k.FetchRefused, match="hash differs"):
        run([late], registration=path, filings_sha256="f" * 64, registration_sha256="0" * 64)
    assert asked == []
    sha256 = hashlib.sha256(path.read_bytes()).hexdigest()
    assert run([late], registration=path, registration_sha256=sha256, filings_sha256="f" * 64)["counts"] == {"ok": 1}
    with pytest.raises(fetch_8k.FetchRefused, match="another parser version or registration"):
        run([filing(2)])


def test_a_mislabelled_later_filing_is_discarded_when_its_header_shows_the_date(rig):
    run, _asked, out = rig
    late = submission(document("8-K", "a.htm", BODY), clock="20250806070000")
    with pytest.raises(fetch_8k.FetchRefused, match="discarded"):
        run([filing(1)], {filing(1)["accession"]: (200, late)})
    assert not (out / "text").exists() and jsonl.read(out / "records.jsonl") == []


def test_joined_filings_share_one_limit():
    short, long = ["s" * 900, "", "t" * 98], ["a" * 48_000, "b" * 5_000, "c" * 48_000]
    text, sizes = fetch_8k.joined_text([short, [], long])
    assert sizes == [[900, 0, 98], [], [20_997, 5_000, 20_997]]
    assert text == "\n\n".join(["s" * 900, "t" * 98, "a" * 20_997, "b" * 5_000, "c" * 20_997])
    assert len(text) == 48_000 and fetch_8k.joined_text([short, [], long]) == (text, sizes)
    assert fetch_8k.joined_text([long, long])[1] == [[9_497, 5_000, 9_498]] * 2
    assert fetch_8k.joined_text([short]) == ("s" * 900 + "\n\n" + "t" * 98, [[900, 0, 98]])


def test_the_http_reader_stops_at_the_first_rendered_file(monkeypatch):
    raw = submission(document("8-K", "a.htm", BODY), document("XML", "R1.htm", "x" * 900_000))
    served = []

    class Response:
        status_code, headers, url = 200, {"content-type": "text/plain"}, "https://example.test/x"

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def iter_content(self, size):
            for start in range(0, len(raw), size):
                served.append(start)
                yield raw[start:start + size]

    monkeypatch.setattr(fetch_8k.requests, "get", lambda url, **options: Response())
    stream = fetch_8k.SubmissionStream()
    response = fetch_8k.stream_response(Response.url, "agent a@b.test", stream)
    assert stream.stopped_early and len(served) == 1 and response.observed_size_bytes == 65_536
    assert fetch_8k.parse(stream, accession="0000000001-20-000001")[0]["status"] == "ok"


def test_the_download_command_reads_the_event_table_and_refuses_late_filings(tmp_path, capsys):
    table = tmp_path / "filings.parquet"
    for filed, options in (("2025-08-01", ["--limit", "0"]), ("2025-08-07", [])):
        duckdb.sql(f"""SELECT '0000000001-25-000001' AS accession, 123 AS cik, DATE '{filed}' AS filed,
            '{filed}T14:00:00.000Z' AS label, true AS eligible""").write_parquet(str(table), overwrite=True)
        command = ["download", "--filings", str(table), "--out", str(tmp_path / "out"), *options]
        with pytest.raises(SystemExit):
            fetch_8k.main(command)
        path = tmp_path / "reg.json"
        path.write_text(json.dumps({"status": "frozen", "parser_version": fetch_8k.PARSER_VERSION,
                                    "filings_sha256": hashlib.sha256(table.read_bytes()).hexdigest()}))
        command += ["--registration", str(path), "--registration-sha256"]
        if options:
            fetch_8k.main([*command, hashlib.sha256(path.read_bytes()).hexdigest()])
            assert json.loads(capsys.readouterr().out) == {"status": "completed", "counts": {}}
        else:
            with pytest.raises(fetch_8k.FetchRefused, match="hash differs"):
                fetch_8k.main([*command, "0"*64])
