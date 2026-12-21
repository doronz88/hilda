"""
Swift calls into the system frameworks of a real device, over a debugserver.

These run only when HILDA_SWIFT_REMOTE names a debugserver that is attached to a process which has Foundation
loaded, any daemon written in Swift will do:

    debugserver 0.0.0.0:1234 --attach=<pid>            # on the device
    HILDA_SWIFT_REMOTE=<device>:1234 pytest tests/test_swift/test_swift_remote.py

They cover what the local tests cannot: arm64e, where code pointers are signed and the pointers inside
metadata have to be stripped, and types whose resilience comes from the interface files of the SDK.
"""

import os
import struct

import pytest

from hilda.exceptions import SwiftError
from hilda.launch_lldb import create_hilda_client_using_remote_attach
from hilda.swift import SwiftSymbol, SwiftValue

REMOTE = os.environ.get("HILDA_SWIFT_REMOTE")
pytestmark = pytest.mark.skipif(REMOTE is None, reason="HILDA_SWIFT_REMOTE is not set")

FILE_URL = "$s10Foundation3URLV15fileURLWithPathACSSh_tcfC"
STRING_CONTENTS_OF = "$sSS10FoundationE10contentsOf8encodingSSAA3URLVh_SSAAE8EncodingVtKcfC"
UTF8_ENCODING = struct.pack("<Q", 4)


@pytest.fixture(scope="module")
def swift():
    hostname, port = REMOTE.rsplit(":", 1)
    client = create_hilda_client_using_remote_attach(hostname, int(port))
    # A failed call must not leave the process of somebody else in the middle of it.
    client.configs.evaluation_unwind_on_error = True
    yield client.swift
    client.detach()


def test_standard_library(swift):
    assert swift.type_name(swift.metadata("SaySSG")) == "Swift.Array<Swift.String>"
    text = "a string longer than fifteen bytes, made by hilda"
    assert swift.take_string(*swift.new_string(text)) == text
    assert swift.function("$sSS9hasPrefixySbSSF").bind("hello")("he") is True
    assert swift.function("$sSS10uppercasedSSyF").bind("shout this, please")() == "SHOUT THIS, PLEASE"
    assert swift.function("$sSS10describingSSx_tclufC")(1234) == "1234"


def test_collections_bridge(swift):
    array = swift.from_python([1, 2, 3], "SaySiG")
    assert (str(array), array.py()) == ("[1, 2, 3]", [1, 2, 3])
    assert swift.function("$sSa5countSivg").bind(array)() == 3


def test_resilient_struct_of_a_system_framework(swift):
    # Foundation.URL is not @frozen, which only the interface of the SDK says: it is returned in memory.
    url = swift.function(FILE_URL)("/no/such/file/for/hilda")
    assert isinstance(url, SwiftValue)
    # Describing consumes a copy, so the value is still good afterwards.
    assert [str(url) for _ in range(2)] == ["file:///no/such/file/for/hilda"] * 2
    assert swift.function("$s10Foundation3URLV4pathSSvg").bind(url)() == "/no/such/file/for/hilda"
    assert swift.function("$s10Foundation3URLV17lastPathComponentSSvg").bind(url)() == "hilda"
    assert len(str(swift.function("$s10Foundation4UUIDVACycfC")())) == 36


def test_throwing_initializer(swift):
    url = swift.function(FILE_URL)("/no/such/file/for/hilda")
    with pytest.raises(SwiftError, match="NSCocoaErrorDomain Code=260"):
        swift.function(STRING_CONTENTS_OF)(url, UTF8_ENCODING)


def test_class_of_a_system_framework(swift):
    encoder = swift.get_type("Foundation.JSONEncoder")()
    assert isinstance(encoder, SwiftSymbol)
    assert [metadata.name for metadata in encoder.classes] == ["Foundation.JSONEncoder"]
    assert "options" in encoder.fields
    assert encoder.userInfo.py() == {}
    # A generic method with a constraint, which throws, through the dispatch thunk of a resilient class.
    data = encoder.encode(1234)
    assert isinstance(data, SwiftValue) and (data.type_name, data.count) == ("Foundation.Data", 4)
    assert swift["Swift.String.init(data:encoding:)"](data, UTF8_ENCODING) == "1234"


def test_names_and_types(swift):
    url_type = swift["Foundation.URL"]
    assert (url_type.name, url_type.type_kind) == ("Foundation.URL", "struct")
    assert "Swift.Hashable" in url_type.protocols
    assert swift["Foundation.Locale"].current.identifier
    assert swift["Swift.String.hasPrefix"].bind("hello")("he") is True


def test_value_hilda_holds(swift):
    url = swift["Foundation.URL"](fileURLWithPath="/tmp/some/file.txt")
    assert url.address is None and url.pathExtension == "txt"
    # A mutating method is called like any other: what it left comes back with the result.
    url.appendPathComponent("more")
    assert url.path == "/tmp/some/file.txt/more"
    # A struct of more than a few words, changed through its setters.
    parts = swift["Foundation.URLComponents"](string="https://example.com/a?q=1")
    parts.host = "hilda.test"
    assert parts.string == "https://hilda.test/a?q=1"


def test_value_of_zero_bytes(swift):
    # The expression of a call must not need memset for a buffer of zeros: LLDB does not find it on a device.
    assert swift["Foundation.URL"](string="") is None
    date = swift["Foundation.Date"](timeIntervalSince1970=0.0)
    assert str(date.addingTimeInterval(60.0)) == "1970-01-01 00:01:00 +0000"
    assert date.py().year == 1970


def test_type_by_unqualified_name(swift):
    assert swift["URL"].name == "Foundation.URL"
    assert swift["Data"].name == "Foundation.Data"
    assert swift["String"].name == "Swift.String"
    assert str(swift["URL"](fileURLWithPath="/tmp/a.txt")) == "file:///tmp/a.txt"


def test_what_one_evaluation_does(swift):
    text = "with a \0 inside, and long enough"
    assert swift.take_string(*swift.new_string(text)) == text
    # Too long to be spelled out in the expression: it goes through memory LLDB allocates.
    long = text * 40
    assert swift.take_string(*swift.new_string(long)) == long

    url = swift["Foundation.URL"](fileURLWithPath="/tmp/some/file.txt")
    assert str(url) == "file:///tmp/some/file.txt"
    assert str(swift.cast(url, "yp")) == "file:///tmp/some/file.txt"
    assert swift.from_python({"k": [1, 2]}, "SDySSSaySiGG").py() == {"k": [1, 2]}
