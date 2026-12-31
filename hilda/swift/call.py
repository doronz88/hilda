"""
Add the call of a Swift function to a script.

LLDB's clang knows the Swift calling convention: a function pointer type marked ``swiftcall`` puts the
parameter marked ``swift_context`` in the context register (``self``), ``swift_error_result`` in the error
register and ``swift_indirect_result`` in the indirect result register, and passes and returns structs the
way the Swift compiler does. So a call is one C statement and no register is set by hand.
"""

from typing import Any, Optional

from hilda.swift.abi import C_PTR, CScalar, SwiftType
from hilda.swift.script import Address, Script

__all__ = ["CallBuilder", "InOut", "direct_leaves"]


class InOut:
    """
    Bytes a call is given the address of and may change, as the context register or as an argument: a
    ``self`` or an ``inout`` argument that is not in the memory of the process. ``data`` is what the call
    left there once it is over, also when the function threw.
    """

    def __init__(self, data: bytes) -> None:
        self.data = bytes(data)

    def __repr__(self) -> str:
        return f"<InOut {len(self.data)} bytes>"


class CallBuilder:
    """Collects the parameters of one call of a Swift function, and adds the call to a script."""

    def __init__(self, script: Script, function: Address) -> None:
        """
        :param script: the script the call is added to
        :param function: the address of the function, or its mangled name
        """
        self._script = script
        self._function = function
        self._params: list[str] = []
        self._args: list[str] = []

    def _struct(self, leaves: tuple[CScalar, ...], offsets: Optional[tuple[int, ...]] = None) -> str:
        """
        Declare a struct with one field for each leaf and return its type.

        :param offsets: where Swift puts each leaf, if not at its natural offset. clang lowers a struct by the
            offsets of its fields, so they have to be the Swift ones.
        """
        name = self._script.name("s")
        fields: list[str] = []
        end = 0

        for i, leaf in enumerate(leaves):
            natural = (end + leaf.size - 1) & ~(leaf.size - 1)
            wanted = natural if offsets is None else offsets[i]
            attribute = ""

            if wanted != natural:
                # A nested struct is more aligned than its first field: say so, or the field lands too early.
                alignment = min(wanted & -wanted, 16) if wanted else 1
                if wanted < natural or (end + alignment - 1) & ~(alignment - 1) != wanted:
                    raise NotImplementedError(f"cannot give a C struct a field at offset {wanted}")

                attribute = f" __attribute__((aligned({alignment})))"

            fields.append(f"{leaf.c_type} f{i}{attribute};")
            end = wanted + leaf.size

        self._script.do(f"struct {name} {{ {' '.join(fields)} }};")
        return f"struct {name}"

    def add_direct(
        self, leaves: tuple[CScalar, ...], scalars: tuple[Any, ...], offsets: Optional[tuple[int, ...]] = None
    ) -> None:
        """Pass a value in registers."""
        if not leaves:
            return

        if len(leaves) == 1:
            self._params.append(leaves[0].c_type)
            self._args.append(leaves[0].literal(scalars[0]))
            return

        c_type = self._struct(leaves, offsets)
        variable = self._script.name("a")

        # One assignment for each field: see hilda.swift.script.WORD for why there is no initializer.
        self._script.do(f"{c_type} {variable};")
        for i, (leaf, scalar) in enumerate(zip(leaves, scalars)):
            self._script.do(f"{variable}.f{i} = {leaf.literal(scalar)};")

        self._params.append(c_type)
        self._args.append(variable)

    def add_address(self, address: int) -> None:
        """Pass the address of a value that already is in memory."""
        self._params.append(C_PTR.c_type)
        self._args.append(C_PTR.literal(address))

    def add_pointer(self, expression: str) -> None:
        """Pass a pointer given as a C expression, such as a buffer of the script."""
        self._params.append(C_PTR.c_type)
        self._args.append(f"(void *){expression}")

    def finish(
        self,
        result_leaves: tuple[CScalar, ...],
        context: Optional[str] = None,
        throws: bool = False,
        indirect_result: Optional[str] = None,
        result_offsets: Optional[tuple[int, ...]] = None,
    ) -> str:
        """
        Add the call to the script. The script then gives the scalars of the result, followed by the error
        the function threw, which is null if it did not.

        :param result_leaves: scalars of a result returned in registers; empty for none
        :param context: C expression for the context register, if the function takes one
        :param throws: whether the function has an error result
        :param indirect_result: C expression for the address the result is written to, if it is returned so
        :param result_offsets: where Swift puts each scalar of the result, if not at its natural offset
        :return: the name of the variable that holds the error, for the statements that follow the call
        """
        script = self._script
        params = list(self._params)
        args = list(self._args)
        error = script.name("error")

        if indirect_result is not None:
            params.insert(0, "__attribute__((swift_indirect_result)) void *")
            args.insert(0, f"(void *){indirect_result}")

        if context is not None or throws:
            # clang requires the error result to follow a context parameter.
            params.append("__attribute__((swift_context)) void *")
            args.append(f"(void *){context}" if context is not None else "(void *)0")

        if throws:
            params.append("__attribute__((swift_error_result)) void **")
            args.append(f"&{error}")

        if not result_leaves:
            return_type = "void"
        elif len(result_leaves) == 1:
            return_type = result_leaves[0].c_type
        else:
            return_type = self._struct(result_leaves, result_offsets)

        function_type = script.name("fn")
        script.do(
            f"typedef __attribute__((swiftcall)) {return_type} (*{function_type})({', '.join(params) or 'void'});"
        )
        script.do(f"void *{error} = 0;")
        call = f"(({function_type})({script.function(self._function)}))({', '.join(args)})"

        if not result_leaves:
            script.do(f"{call};")
        else:
            result = script.name("r")
            script.do(f"{return_type} {result} = {call};")
            if len(result_leaves) == 1:
                script.scalar(result, result_leaves[0])
            else:
                for i, leaf in enumerate(result_leaves):
                    script.scalar(f"{result}.f{i}", leaf)

        script.scalar(error, C_PTR)
        return error


def direct_leaves(type_: SwiftType) -> tuple[CScalar, ...]:
    """The scalars a result of this type comes back in, or none if it is returned by address."""
    return () if type_.indirect else type_.leaves
