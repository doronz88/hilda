"""
Run C and Objective-C in the process as one LLDB expression.

Each evaluation is a compilation and a round trip to the process, so what belongs together goes in one
:class:`Script`: the calls, the bytes they are given the address of, and what is wanted back. A call of a Swift
function is added to a script by :class:`hilda.swift.call.CallBuilder`.
"""

import contextlib
import struct
from typing import TYPE_CHECKING, Any, Union

from hilda.exceptions import EvaluatingExpressionError
from hilda.lldb_importer import lldb
from hilda.swift.abi import C_U64, CScalar, natural_layout

if TYPE_CHECKING:
    from hilda.swift.client import SwiftSupport

__all__ = ["Address", "Script"]

#: A function of the process: its address, or the name of its symbol (a mangled Swift name or a C name).
Address = Union[int, str]

# Longer buffers are written to the memory of the process instead of being spelled out in the expression.
MAX_INLINE_BUFFER = 512

# How a buffer in the expression is aligned: as ``malloc`` aligns the longer ones.
BUFFER_ALIGNMENT = 16

PREFIX = "__hilda_"
#: The type an expression stores the words of a buffer through. An expression fills its structs and buffers
#: with plain stores, and copies with a plain loop: an initializer or a builtin copy compiles to a call of
#: memset or memcpy, which LLDB cannot always resolve in the process, as on a device.
WORD = f"{PREFIX}word"


class Script:
    """
    C and Objective-C statements that the process runs as one LLDB expression, and what they leave.

    What a method returns as a ``str`` is a C expression, to use in what is added next: the name of a
    variable or of a buffer, or a call.
    """

    def __init__(self, swift: "SwiftSupport") -> None:
        self._swift = swift
        self._statements: list[str] = []
        self._names = 0
        #: (expression, scalar) of each value the script evaluates to.
        self._scalars: list[tuple[str, CScalar]] = []
        #: The bytes of each buffer that is too long to be spelled out, by its name.
        self._blocks: dict[str, bytes] = {}
        #: (name, size) of each buffer whose content comes back once the script has run.
        self._read_back: list[tuple[str, int]] = []

    def name(self, stem: str) -> str:
        """A name no other declaration of the script has."""
        self._names += 1
        return f"{PREFIX}{stem}{self._names}"

    def do(self, statement: str) -> None:
        """Add a statement or a declaration."""
        self._statements.append(statement)

    def variable(self, expression: str) -> str:
        """Keep the word an expression evaluates to in a variable, and return its name."""
        name = self.name("v")
        self.do(f"intptr_t {name} = (intptr_t)({expression});")
        return name

    def function(self, function: Address) -> str:
        """A pointer through which a function of the process can be called."""
        return self._swift.client._function_pointer_expression(f"0x{self._swift.address_of(function):x}")

    def call(self, function: Address, *arguments: Union[int, str]) -> str:
        """
        Call a C function with words. The call evaluates to the word the function returns.

        :param arguments: a word, or a C expression for one
        """
        parameters = ", ".join(["intptr_t"] * len(arguments))
        words = ", ".join(f"(intptr_t)({self._word(argument)})" for argument in arguments)
        return f"((intptr_t (*)({parameters}))({self.function(function)}))({words})"

    def message(self, receiver: Union[int, str], selector: str, *arguments: Union[int, str]) -> str:
        """Send an Objective-C message. The call evaluates to the word the method returns."""
        return self.call("objc_msgSend", receiver, self.call("sel_getUid", f'"{selector}"'), *arguments)

    def buffer(self, data: bytes, read_back: bool = False) -> str:
        """
        Put bytes where the statements can read and change them for as long as the script runs, and return
        a pointer to them.

        :param read_back: whether :meth:`run` gives what the statements left there
        """
        variable = self.name("b")
        size = max(len(data), 1)

        if size <= MAX_INLINE_BUFFER:
            self._declare_buffer(variable, data.ljust(size, b"\0"))
        else:
            self._blocks[variable] = data

        if read_back:
            self._read_back.append((variable, len(data)))

        return variable

    def scalar(self, expression: str, scalar: CScalar) -> None:
        """Have :meth:`run` give the value of an expression."""
        self._scalars.append((expression, scalar))

    def word(self, expression: Union[int, str]) -> None:
        """Have :meth:`run` give the value of an expression, as an unsigned word."""
        self.scalar(self._word(expression), C_U64)

    def run(self) -> tuple[list[Any], list[bytes]]:
        """
        Evaluate the script in the process.

        :return: the scalars and the words, then what was left in each buffer that is read back, both in
            the order they were asked for
        """
        client = self._swift.client
        offsets, size, alignment = natural_layout(tuple(scalar for _, scalar in self._scalars))
        inline: dict[str, int] = {}

        for variable, length in self._read_back:
            if variable not in self._blocks and length:
                # An array of bytes has no alignment: each one follows what is before it.
                inline[variable] = size
                size += length

        size = max((size + alignment - 1) & ~(alignment - 1), 1)

        with contextlib.ExitStack() as stack:
            # The longer buffers are in memory LLDB allocates, which takes no evaluation.
            blocks = {
                variable: stack.enter_context(self._swift._scratch(data)) for variable, data in self._blocks.items()
            }
            value = client._evaluate_expression_value(
                self._expression(blocks, inline), lldb.eLanguageTypeObjC_plus_plus
            )
            raw = value.GetData().ReadRawData(lldb.SBError(), 0, size)
            if raw is None or len(raw) < size:
                raise EvaluatingExpressionError("failed to read what the expression evaluated to")

            scalars = [
                struct.unpack_from("<" + scalar.fmt, raw, offset)[0]
                for (_, scalar), offset in zip(self._scalars, offsets)
            ]
            buffers: list[bytes] = []
            for variable, length in self._read_back:
                if variable in blocks:
                    buffers.append(client.peek(blocks[variable], length))
                else:
                    buffers.append(bytes(raw[inline[variable] : inline[variable] + length]) if length else b"")

        return scalars, buffers

    @staticmethod
    def _word(value: Union[int, str]) -> str:
        return f"0x{int(value) & 0xFFFFFFFFFFFFFFFF:x}ULL" if isinstance(value, int) else value

    def _declare_buffer(self, variable: str, data: bytes) -> None:
        self.do(f"__attribute__((aligned({BUFFER_ALIGNMENT}))) unsigned char {variable}[{len(data)}];")

        # Whole words first, then the bytes that are left.
        words = len(data) // 8
        for index in range(words):
            word = int.from_bytes(data[index * 8 : index * 8 + 8], "little")
            self.do(f"(({WORD} *){variable})[{index}] = 0x{word:x}ULL;")

        for index in range(words * 8, len(data)):
            self.do(f"{variable}[{index}] = 0x{data[index]:02x};")

    def _expression(self, blocks: dict[str, int], inline: dict[str, int]) -> str:
        """
        :param blocks: where each of the longer buffers is in the memory of the process
        :param inline: the buffers that come back with what the expression evaluates to
        """
        fields = [
            *(f"{scalar.c_type} f{index};" for index, (_, scalar) in enumerate(self._scalars)),
            *(f"unsigned char {variable}[{length}];" for variable, length in self._read_back if variable in inline),
        ]
        return "\n".join([
            f"typedef unsigned long long __attribute__((may_alias)) {WORD};",
            *(
                f"unsigned char *{variable} = (unsigned char *)0x{address:x}ULL;"
                for variable, address in blocks.items()
            ),
            *self._statements,
            f"struct {{ {' '.join(fields) or 'unsigned char unused;'} }} {PREFIX}out;",
            *(
                f"{PREFIX}out.f{index} = ({scalar.c_type})({expression});"
                for index, (expression, scalar) in enumerate(self._scalars)
            ),
            *(
                f"for (volatile unsigned long i = 0; i < {length}; i++) {PREFIX}out.{variable}[i] = {variable}[i];"
                for variable, length in self._read_back
                if variable in inline
            ),
            f"{PREFIX}out",
        ])
