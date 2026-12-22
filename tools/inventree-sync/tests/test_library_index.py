"""Tests for reliable model enumeration and read-only integration."""

from hashlib import sha256
from io import BytesIO
import logging
from pathlib import Path
import shutil

import pytest

from conftest import fake_library
from inventree_sync.library_index import LibraryIndexes, LibraryParsingError


REPO_ROOT = Path(__file__).resolve().parents[3]


def test_cache_by_resolved_path_and_kind(library_reader, tmp_path):
    first = tmp_path / "Shared.SchLib"
    nested = tmp_path / "nested"
    nested.mkdir()
    other = nested / first.name
    first.touch()
    other.touch()
    long_name = "Exposed_Pad_MixedCase_" * 5
    library_reader.entries.update({first: ["Shared", long_name], other: ["SHARED", "Library"]})
    libraries = LibraryIndexes()
    index = libraries.get(first, "symbol")
    assert index is libraries.get(nested / ".." / first.name, "symbol")
    assert index.names == {"Shared", long_name}
    assert index.case_matches("SHARED") == ("Shared",)
    assert libraries.get(other, "symbol").names == {"SHARED", "Library"}
    assert libraries.counts("symbol") == (2, 4)
    assert len(library_reader.reads) == 2
    assert all(stream.closed for _, stream in library_reader.reads)
    library_reader.entries[first] = ["New"]
    assert LibraryIndexes().get(first, "symbol").names == {"New"}


@pytest.mark.parametrize("defect,match", [
    ("count", "Incomplete model enumeration"),
    ("duplicate", "duplicate names"),
    ("bad_name", "undecodable name"),
    ("storages", "model storages"),
    ("ole_defect", "OLE container reported"),
    ("header", "Unsupported symbol library header"),
    ("io", "PermissionError"),
    ("warning", "Unreliable model index"),
    ("empty", "explicit zero model count"),
])
def test_unreliable_indexes_are_fatal_and_cached(tmp_path, monkeypatch, defect, match):
    filename = tmp_path / "Symbols.SchLib"
    filename.touch()
    library = fake_library(str(filename), ["Name"])
    reads = []

    def read_bad(path, stream):
        reads.append(stream)
        if defect == "count":
            library.ComponentCount = 2
        elif defect == "duplicate":
            return fake_library(path, ["Name", "Name"])
        elif defect == "bad_name":
            return fake_library(path, ["\ufffd"])
        elif defect == "storages":
            library.OleObj.listdir = lambda: [["Name", "Data"], ["Other", "Data"]]
        elif defect == "ole_defect":
            library.OleObj.parsing_issues.append((OSError, "invalid sector"))
        elif defect == "header":
            library.LibHeader = "unrecognized format"
        elif defect == "io":
            raise PermissionError("read blocked")
        elif defect == "warning":
            logging.getLogger("pyaltiumlib.datatypes.binaryreader").warning("short block")
        elif defect == "empty":
            empty = fake_library(path, [])
            empty._FileHeader.clear()
            return empty
        return library

    monkeypatch.setattr("inventree_sync.library_index.pyaltiumlib.read", read_bad)
    indexes = LibraryIndexes()
    for _ in range(2):
        with pytest.raises(LibraryParsingError, match=match) as caught:
            indexes.get(filename, "symbol")
        assert str(filename) in str(caught.value)
    assert len(reads) == 1 and reads[0].closed
    assert indexes.counts("symbol") == (0, 0)


@pytest.mark.parametrize("kind,suffix", [("symbol", ".SchLib"), ("footprint", ".PcbLib")])
def test_verified_empty_libraries(tmp_path, monkeypatch, kind, suffix):
    filename = tmp_path / f"Empty{suffix}"
    filename.touch()
    library = fake_library(str(filename), [])
    if kind == "footprint":
        # A metadata block precedes the explicit zero count.
        library.OleObj.openstream = lambda stream: BytesIO(b"\x05\x00\x00\x00|A=B\x00" + bytes(4))
    monkeypatch.setattr("inventree_sync.library_index.pyaltiumlib.read", lambda *args: library)
    assert LibraryIndexes().get(filename, kind).names == set()


def test_drawing_warning_does_not_invalidate_names(tmp_path, monkeypatch, capsys):
    filename = tmp_path / "Footprints.PcbLib"
    filename.touch()

    def reader(path, stream):
        logging.getLogger("pyaltiumlib.pcblib.footprint").warning("Found unsupported RecordID=255 in 'Sample'.")
        return fake_library(path, ["Sample"])

    monkeypatch.setattr("inventree_sync.library_index.pyaltiumlib.read", reader)
    notes = []
    assert LibraryIndexes(notes.append).get(filename, "footprint").names == {"Sample"}
    assert any("unsupported RecordID=255" in note for note in notes)
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("payload", [b"unsupported format", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + bytes(504)])
def test_real_invalid_binary_library_is_fatal(tmp_path, payload):
    filename = tmp_path / "Broken.SchLib"
    filename.write_bytes(payload)
    with pytest.raises(LibraryParsingError, match="Broken.SchLib"):
        LibraryIndexes().get(filename, "symbol")


@pytest.mark.parametrize("directory,kind,suffix", [
    ("symbols", "symbol", ".SchLib"), ("footprints", "footprint", ".PcbLib"),
])
def test_actual_repository_libraries(directory, kind, suffix):
    files = sorted((REPO_ROOT / directory).glob(f"*{suffix}"))
    assert files
    expected = {
        "Passives.SchLib": {"Resistor", "Capacitor", "Inductor"},
        "Diodes.SchLib": {"Diode", "Diode_Schottky"},
        "Diodes.PcbLib": {"MELF", "MiniMELF", "MicroMELF", "SOD-123", "SOD-323"},
        "QFP_Packages.PcbLib": {"LQFP-100_14X14_P0.5_EP5.6X5.6"},
    }
    libraries = LibraryIndexes()
    before = {file: sha256(file.read_bytes()).digest() for file in files}
    count = 0
    for file in files:
        index = libraries.get(file, kind)
        assert index.names and expected.get(file.name, set()) <= index.names
        count += len(index.names)
    assert libraries.counts(kind) == (len(files), count)
    assert {file: sha256(file.read_bytes()).digest() for file in files} == before


def test_real_library_of_wrong_type_is_fatal(tmp_path):
    filename = tmp_path / "Wrong.SchLib"
    shutil.copyfile(REPO_ROOT / "footprints" / "Diodes.PcbLib", filename)
    with pytest.raises(LibraryParsingError, match="Unsupported symbol library header"):
        LibraryIndexes().get(filename, "symbol")
