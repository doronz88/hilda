"""
A Swift function that is called with Python values: the signature in its mangled name says how each one is
passed.
"""

import contextlib
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, Optional, Union

from hilda.swift import abi
from hilda.swift.call import InOut
from hilda.swift.demangle import Node
from hilda.swift.lowering import (
    KNOWN_TYPES,
    MAX_REGISTER_UNITS,
    Aggregate,
    has_dependent_layout,
    is_collection,
    is_wrapped_value,
    lower,
    register_units,
)
from hilda.swift.mangle import BOUND_GENERIC_KINDS, _protocol, mangle_type, qualified_name
from hilda.swift.members import SwiftCallable
from hilda.swift.metadata import Metadata, MetadataKind
from hilda.swift.overload import NO, WEAK, describe, fit
from hilda.swift.process import while_stopped
from hilda.swift.signature import Signature
from hilda.swift.symbol import SwiftSymbol
from hilda.swift.value import SwiftValue

if TYPE_CHECKING:
    from hilda.swift.client import SwiftSupport
    from hilda.swift.signature import Parameter
    from hilda.symbol import Symbol

__all__ = ["BoundSwiftFunction", "SwiftFunction"]

PYTHON_TYPES = {bool: "Sb", int: "Si", float: "Sd", str: "SS"}
ABI_TYPES = {
    id(abi.Bool): "Sb",
    id(abi.Int): "Si",
    id(abi.UInt): "Su",
    id(abi.Double): "Sd",
    id(abi.Float): "Sf",
    id(abi.String): "SS",
    id(abi.Int32): "s5Int32V",
    id(abi.UInt32): "s6UInt32V",
    id(abi.Int64): "s5Int64V",
    id(abi.UInt64): "s6UInt64V",
    id(abi.Int8): "s4Int8V",
    id(abi.UInt8): "s5UInt8V",
    id(abi.Int16): "s5Int16V",
    id(abi.UInt16): "s6UInt16V",
}
THIN_METATYPE_KINDS = ("Structure", "Enum", "BoundGenericStructure", "BoundGenericEnum")


def _contains_generic_parameter(node: Node) -> bool:
    return node.kind == "DependentGenericParamType" or any(_contains_generic_parameter(c) for c in node.children)


def _is_dependent_layout(node: Node) -> bool:
    """Whether the layout of a type depends on a generic parameter, which makes it passed by address."""
    node = node.unwrap()
    if not _contains_generic_parameter(node):
        return False
    if node.kind in ("BoundGenericClass", "Metatype", "ExistentialMetatype", "FunctionType", "NoEscapeFunctionType"):
        return False

    # Array<T> is one pointer whatever T is.
    return not (node.kind in BOUND_GENERIC_KINDS and KNOWN_TYPES.get(qualified_name(node)) is not None)


class SwiftFunction(SwiftCallable):
    """
    A Swift function, callable from Python.

    ``function(*arguments)`` passes each argument the way the signature says. ``bind(instance)`` gives the
    instance for a method, and may be left out for a static method or an initializer.
    """

    def __init__(
        self,
        swift: "SwiftSupport",
        address: int,
        mangled_name: str,
        signature: Signature,
        demangled: str,
    ) -> None:
        self.swift = swift
        self.address = address
        self.mangled_name = mangled_name
        self.signature = signature
        self.demangled = demangled

    @property
    def name(self) -> str:
        return self.signature.name

    @property
    def path(self) -> tuple[str, ...]:
        """The components of the name of the declaration: ``('Foundation', 'URL', 'path')``."""
        signature = self.signature
        if signature.context is not None:
            context = qualified_name(signature.context).split(".")
        else:
            context = [signature.module] if signature.module else []

        return (*context, signature.name)

    @property
    def labels(self) -> tuple[str, ...]:
        """The argument labels of the declaration, ``'_'`` for a parameter without one."""
        signature = self.signature
        parameters = signature.parameters[1:] if signature.kind == "setter" else signature.parameters
        return tuple(parameter.label or "_" for parameter in parameters)

    @property
    def decl_name(self) -> str:
        """The name of the declaration, as Swift writes it: ``Foundation.URL.init(fileURLWithPath:)``."""
        name = ".".join(self.path)
        if self.signature.kind in ("getter", "setter") and self.signature.name != "subscript":
            return name
        return f"{name}({''.join(f'{label}:' for label in self.labels)})"

    @property
    def symbol(self) -> "Symbol":
        """The Symbol of the function, to set a breakpoint on it or to monitor it."""
        return self.swift.client.symbol(self.address)

    def __repr__(self) -> str:
        return f"<SwiftFunction {self.demangled or self.mangled_name} 0x{self.address:x}>"

    # Types

    def _metadata(
        self,
        node: Node,
        self_metadata: Optional[Metadata],
        bindings: dict[tuple[int, int], Metadata],
    ) -> Metadata:
        """The metadata of a type of the signature, with the generic parameters replaced by what they are bound to."""
        node = node.unwrap()
        if node.kind == "DependentGenericParamType":
            depth, index = node.children[0].index, node.children[1].index
            if self._context_is_generic(self_metadata) and depth == 0:
                return self_metadata.generic_argument(index)

            bound = bindings.get((depth, index))
            if bound is None:
                raise abi.ArgumentError(
                    f"cannot tell what the generic parameter {index} of {self.demangled} is; say it with generic()"
                )

            return bound

        if _contains_generic_parameter(node):
            return self._metadata_in_context(node, self_metadata)

        return Metadata(self.swift, self.swift.metadata(mangle_type(node)))

    def _metadata_in_context(self, node: Node, self_metadata: Optional[Metadata]) -> Metadata:
        """The metadata of a type built from the generic parameters of the type the function is a member of."""
        found: Optional[Metadata] = None
        descriptor = self_metadata.descriptor if self_metadata is not None else None
        if self_metadata is not None and descriptor is not None and descriptor.is_generic:
            # The runtime replaces the parameters by what the type of the instance binds them to.
            mangled = mangle_type(node)
            found = self.swift.type_by_mangled_name(
                mangled, len(mangled), descriptor.address, self_metadata.generic_arguments
            )

        if found is None:
            raise NotImplementedError(f"a type built from a generic parameter is not supported: {self.demangled}")

        return found

    @staticmethod
    def _context_is_generic(self_metadata: Optional[Metadata]) -> bool:
        descriptor = self_metadata.descriptor if self_metadata is not None else None
        return descriptor is not None and descriptor.is_generic

    def _metadata_of_value(self, value: Any) -> Metadata:
        """The metadata of the Swift type a Python value is passed as."""
        swift = self.swift
        if isinstance(value, SwiftValue):
            return value.metadata

        if isinstance(value, abi.Tagged):
            inner = value.type.inner if isinstance(value.type, abi.Indirect) else value.type
            mangled = ABI_TYPES.get(id(inner))
        elif isinstance(value, SwiftSymbol):
            return value.metadata
        else:
            mangled = PYTHON_TYPES.get(type(value))

        if mangled is None:
            raise abi.ArgumentError(f"cannot tell the Swift type of {value!r}; say it with generic()")

        return Metadata(swift, swift.metadata(mangled))

    def _convert(
        self,
        kept: list[SwiftValue],
        value: Any,
        metadata: Metadata,
        by_address: bool,
        owned: bool = False,
    ) -> abi.Tagged:
        """
        Turn an argument into what the raw call takes.

        :param kept: what has to stay alive until the call is over is added to it
        :param owned: whether the callee consumes the argument, as an initializer and a setter do. It is then
            given a copy of a value that belongs to the program, or it would release what it does not own.
        """
        swift = self.swift
        type_ = lower(swift, metadata)

        if isinstance(value, abi.Tagged):
            value = value.value

        if metadata.kind == MetadataKind.EXISTENTIAL:
            value = self._existential(value, metadata)

        if isinstance(value, (list, dict)) and is_collection(metadata):
            value = swift.from_python(value, metadata)

        value = self._struct_in_memory(value, metadata)
        if isinstance(value, SwiftValue):
            # A value made here is released once nothing refers to it, which must not be before the call.
            kept.append(value)
            passed_by_address = type_.indirect or by_address
            if passed_by_address and value._address is not None and not owned:
                return abi.Pointer(value._address)

            data = value._copy() if owned else value.peek()
            if passed_by_address:
                return abi.Indirect(size=max(len(data), 1))(data)

            return abi.Raw(type_)(type_.unpack_scalars(data))

        if owned:
            # The callee releases the object it consumes: it is given a reference of its own.
            swift.retain(value, metadata)

        if type_.indirect or by_address:
            if isinstance(value, (bytes, bytearray)):
                return abi.Indirect(size=max(len(value), 1))(bytes(value))

            if type_.indirect:
                if isinstance(value, int):
                    return abi.Pointer(int(value))

                raise abi.ArgumentError(
                    f"{metadata.name} is passed by address: give a SwiftValue, an address or bytes, got {value!r}"
                )

            return abi.Indirect(type_)(value)

        return type_(value)

    def _existential(self, value: Any, metadata: Metadata) -> Any:
        """
        Turn a value whose type conforms into what a parameter of a protocol type, or an ``Any``, takes.

        :raise TypeError: the type of the value does not conform
        """
        swift = self.swift
        if isinstance(value, SwiftValue):
            # The protocol type keeps a value of another type in a box of its own, which a cast makes.
            return value if value.metadata == metadata else swift.cast(value, metadata)

        is_object = isinstance(value, int) and not isinstance(value, bool)
        if swift.is_class_existential(metadata):
            if not is_object:
                return value

            # A protocol only classes conform to: the object is passed with its witness tables.
            value = swift.existential(value, metadata)
            return value if len(value) > 1 else value[0]

        # An instance of a class is boxed like any other value. A plain address is that of the box.
        return swift.cast(value, metadata) if isinstance(value, SwiftSymbol) else value

    def _struct_in_memory(self, value: Any, metadata: Metadata) -> Any:
        """
        A struct that travels in registers, given the way one passed by address is: by its bytes, or by where
        it is in the process. It becomes a SwiftValue; anything else is returned as it is.
        """
        if not isinstance(value, (bytes, bytearray, int)) or isinstance(value, bool):
            return value

        if not isinstance(lower(self.swift, metadata), Aggregate):
            return value

        if isinstance(value, int):
            return SwiftValue._at(self.swift, value, metadata)

        if len(value) < metadata.size:
            raise abi.ArgumentError(f"{metadata.name} is {metadata.size} bytes, got {len(value)}")

        return SwiftValue._held(self.swift, bytes(value[: metadata.size]), metadata)

    # Calling

    def arguments(self, args: Sequence[Any], labelled: dict[str, Any]) -> Optional[list[Any]]:
        """Order positional and labelled arguments as the function declares them, or None if they do not fit."""
        positional = list(args)
        remaining = dict(labelled)
        ordered: list[Any] = []

        for parameter in self.signature.parameters:
            if parameter.label is not None and parameter.label in remaining:
                ordered.append(remaining.pop(parameter.label))
            elif positional:
                ordered.append(positional.pop(0))
            else:
                return None

        return None if positional or remaining else ordered

    def _fit_one(self, value: Any, parameter: "Parameter") -> int:
        ranked = fit(value, parameter.type)
        if parameter.inout and isinstance(value, int) and not isinstance(value, bool):
            # The address of the variable.
            ranked = max(ranked, WEAK)

        return ranked

    def fit(self, args: Sequence[Any]) -> int:
        """
        Rank how well values fit the parameters, to choose between overloads.

        :param args: one value for each parameter, in order
        :return: 0 when a value is clearly not what its parameter takes; more, the closer the values are
        """
        total = 1
        for value, parameter in zip(args, self.signature.parameters):
            ranked = self._fit_one(value, parameter)
            if ranked == NO:
                return 0
            total += ranked

        return total

    def bind(self, instance: Any) -> "BoundSwiftFunction":
        return BoundSwiftFunction(self, instance)

    def generic(self, *types: Union[str, Metadata]) -> "BoundSwiftFunction":
        return BoundSwiftFunction(self, None, types)

    def _call_with(self, args: tuple[Any, ...], labelled: dict[str, Any]) -> Any:
        return self.invoke(args, labelled)

    @while_stopped("swift.client")
    def invoke(
        self,
        args: Sequence[Any],
        labelled: Optional[dict[str, Any]] = None,
        instance: Any = None,
        generics: Sequence[Union[str, Metadata]] = (),
    ) -> Any:
        """
        Call the function, saying everything: this is what calling it, a group or a bound method comes to.

        :param args: the arguments, in the order of the declaration
        :param labelled: arguments by their label, in any order
        :param instance: what a method is called on; a SwiftValue a ``mutating`` method is called on is
            changed in place. For a static method or an initializer, the type it is called on: the metatype
            of a class, or the Metadata of a struct or an enum, which says what its generic arguments are.
        :param generics: metadata bound to the generic parameters of the function, when the arguments do not
            tell: Metadata, or mangled type names such as ``'Si'``
        :raise TypeError: the arguments are not what the function takes
        :raise hilda.exceptions.SwiftError: the function threw
        """
        with contextlib.ExitStack() as stack:
            return self._call(stack, args, labelled, instance, generics)

    def _call(
        self,
        stack: contextlib.ExitStack,
        args: Any,
        labelled: Optional[dict[str, Any]],
        instance: Any,
        generics: Sequence[Union[str, Metadata]],
    ) -> Any:
        # What is made for the call and must outlive it.
        kept: list[SwiftValue] = []
        stack.callback(kept.clear)
        swift = self.swift
        signature = self.signature

        if signature.is_async:
            raise NotImplementedError(f"{self.demangled} is async: it cannot be called synchronously")
        if signature.typed_throws:
            raise NotImplementedError(f"{self.demangled} has typed throws, which is not supported")
        if signature.in_protocol:
            raise NotImplementedError(f"{self.demangled} is a member of a protocol; call it with swift_call")

        self._check_bound(instance, generics)

        if labelled:
            args = self.arguments(args, labelled)
            if args is None:
                raise abi.ArgumentError(f"{self.demangled} does not take the arguments {', '.join(labelled)}")

        if len(args) != len(signature.parameters):
            raise abi.ArgumentError(f"{self.demangled} takes {len(signature.parameters)} arguments, got {len(args)}")

        for index, (value, parameter) in enumerate(zip(args, signature.parameters)):
            if self._fit_one(value, parameter) == NO:
                taken = describe(parameter.type)
                raise abi.ArgumentError(f"{self.demangled} takes a {taken} as argument {index + 1}, got {value!r}")

        bindings: dict[tuple[int, int], Metadata] = {}
        for index, bound in enumerate(generics or []):
            if isinstance(bound, str):
                bound = Metadata(swift, swift.metadata(bound))
            bindings[(0, index)] = bound

        # Instance
        self_metadata: Optional[Metadata] = None
        context: Any = None
        trailing: list[abi.Tagged] = []
        polymorphic: list[abi.Tagged] = []

        if signature.is_member:
            is_class = signature.is_class_member
            if signature.has_self and instance is None:
                raise TypeError(f"{self.demangled} is a method: call it on an instance, or bind() one")

            if is_class:
                if signature.has_self:
                    context = int(instance)
                else:
                    context = (
                        int(instance) if instance is not None else int(swift.metadata(mangle_type(signature.context)))
                    )
            else:
                if isinstance(instance, SwiftValue):
                    # The value knows its type, generic arguments included.
                    self_metadata = instance.metadata
                elif isinstance(instance, Metadata):
                    self_metadata = instance
                else:
                    self_metadata = Metadata(swift, swift.metadata(mangle_type(signature.context)))

                generic_context = self._context_is_generic(self_metadata)
                if generic_context and signature.generic_parameter_counts:
                    raise NotImplementedError(f"a generic method of a generic type is not supported: {self.demangled}")

                # The metadata of each generic argument of the type, then the witness tables, as they are
                # in the metadata of the type.
                key_arguments = [
                    abi.Pointer(self_metadata.generic_argument(index).address)
                    for index in range(self_metadata.descriptor.generic_key_arguments if generic_context else 0)
                ]

                if not signature.has_self:
                    # A thin metatype is not passed; the generic arguments are.
                    polymorphic.extend(key_arguments)
                else:
                    self_type = lower(swift, self_metadata)
                    by_address = (
                        signature.kind == "setter"
                        or self_type.indirect
                        or register_units(self_type) > MAX_REGISTER_UNITS
                        or has_dependent_layout(swift, self_metadata)
                    )

                    # The context register is the address of self whatever the method is. A mutating method
                    # takes self there and nowhere else, and the mangled name does not say that it is one.
                    if by_address:
                        if isinstance(instance, SwiftValue):
                            context = self._lend(stack, instance)
                        elif isinstance(instance, (bytes, bytearray, int)):
                            context = instance
                        elif self_type.indirect:
                            raise TypeError(f"{self_metadata.name} is passed by address: call it on a SwiftValue")
                        else:
                            context = self_type(instance)

                        if generic_context:
                            # One argument stands for all the generic arguments: the metadata of Self.
                            polymorphic.append(abi.Pointer(int(self_metadata.address)))
                    else:
                        # A method that is not mutating takes self in registers, after its parameters, and
                        # has no use for the context register. A mutating one has no use for these registers.
                        passed, context = self._self_in_registers(stack, kept, instance, self_metadata)
                        trailing.append(passed)

                        # Known limit: a mutating method takes the metadata of Self here, as a method that
                        # is given self by address does, and not the generic arguments one by one. Which of
                        # the two a method is cannot be told, so a mutating method of a generic struct or
                        # enum that travels in registers, whose layout does not depend on its generic
                        # parameters, is given the wrong metadata.
                        polymorphic.extend(key_arguments)

        # Parameters
        call_args: list[abi.Tagged] = []

        for parameter, value in zip(signature.parameters, args):
            node = parameter.type.unwrap()

            if parameter.inout:
                lent = self._lend(stack, value) if isinstance(value, SwiftValue) else int(value)
                call_args.append(lent if isinstance(lent, InOut) else abi.Pointer(lent))
                continue

            if node.kind == "Metatype" and node.children[-1].unwrap().kind in THIN_METATYPE_KINDS:
                continue

            if node.kind == "DependentGenericParamType":
                key = (node.children[0].index, node.children[1].index)
                if not (self._context_is_generic(self_metadata) and key[0] == 0) and key not in bindings:
                    bindings[key] = self._metadata_of_value(value)

            if node.kind == "Tuple" and node.children:
                # A tuple parameter is passed as its elements.
                if _contains_generic_parameter(node):
                    raise NotImplementedError(f"a generic tuple parameter is not supported: {self.demangled}")

                for element, item in zip(node.children, value):
                    metadata = self._metadata(element.child("Type"), self_metadata, bindings)
                    call_args.append(self._convert(kept, item, metadata, False, parameter.owned))
                continue

            if _is_dependent_layout(node) and node.kind != "DependentGenericParamType":
                raise NotImplementedError(
                    f"a parameter built from a generic parameter is not supported: {self.demangled}"
                )

            metadata = self._metadata(node, self_metadata, bindings)
            by_address = node.kind == "DependentGenericParamType"
            call_args.append(self._convert(kept, value, metadata, by_address, parameter.owned))

        # Generic parameters of the function itself: metadata, then witness tables.
        for count in signature.generic_parameter_counts:
            for index in range(count):
                if (0, index) not in bindings:
                    raise abi.ArgumentError(
                        f"the generic parameter {index} of {self.demangled} is not bound; say what it is with generic()"
                    )
                polymorphic.append(abi.Pointer(int(bindings[(0, index)].address)))

        for requirement in signature.requirements:
            existential = Metadata(swift, swift.metadata(_protocol(requirement.protocol) + "_p"))
            if not existential.existential_witness_tables:
                # A marker or an Objective-C protocol has no witness table.
                continue

            bound = bindings[(requirement.depth, requirement.index)]
            table = swift.conformance(bound.address, existential.existential_protocols[0])
            if table is None:
                raise abi.ArgumentError(f"{bound.name} does not conform to {qualified_name(requirement.protocol)}")
            polymorphic.append(abi.Pointer(int(table)))

        # Result
        result_metadata: Optional[Metadata] = None
        ret: abi.SwiftType = abi.Void

        if signature.result is not None:
            result_node = signature.result.unwrap()
            result_metadata = self._metadata(result_node, self_metadata, bindings)
            result_type = lower(swift, result_metadata)

            if result_type.indirect or self._returned_by_address(result_node, result_metadata):
                if result_node.kind == "Tuple":
                    raise NotImplementedError(f"a tuple result with elements returned by address: {self.demangled}")
                stride = max(result_metadata.stride, 1)
                # A value that can be moved comes back with the call. Another stays in a block of its own.
                movable = result_metadata.is_bitwise_takable
                ret = abi.Indirect(abi.Bytes(stride)) if movable else abi.Indirect(size=stride)
            elif is_wrapped_value(result_type):
                # A struct, an enum, a tuple, a collection: its bytes become a value Hilda holds.
                ret = abi.Raw(result_type)
            else:
                ret = result_type

        value = swift.call(
            self.address, *call_args, *trailing, *polymorphic, ret=ret, context=context, throws=signature.throws
        )

        if result_metadata is None:
            return None

        if isinstance(ret, abi.Indirect):
            # The callee wrote the result where it was told to, and the value owns what it refers to.
            if ret.inner is None:
                return SwiftValue._in_block(swift, value, result_metadata)._python()

            return SwiftValue._held(swift, value[: result_metadata.size], result_metadata, owned=True)._python()

        if isinstance(ret, abi.Raw):
            data = result_type.pack_scalars(value).ljust(result_metadata.size, b"\0")[: result_metadata.size]
            # The callee returned it owned: so does the value own what it refers to.
            return SwiftValue._held(swift, data, result_metadata, owned=True)._python()

        return swift.wrap(value, result_metadata)

    @staticmethod
    def _lend(stack: contextlib.ExitStack, value: SwiftValue) -> Union[int, InOut]:
        """
        What a call that may change a value is given for its address: where the value is in the process, or
        a copy of a value Hilda holds, which takes what the call left of it once the call is over.

        :param stack: what is done once the call is over, also when the function threw, is added to it
        """
        if value._address is not None:
            return value._address

        buffer = InOut(value.peek())
        stack.callback(lambda: value._assign(buffer.data))
        return buffer

    def _self_in_registers(
        self, stack: contextlib.ExitStack, kept: list[SwiftValue], instance: Any, metadata: Metadata
    ) -> tuple[abi.Tagged, Union[int, bytes, InOut]]:
        """
        Give ``self`` to a method of a struct or an enum that travels in registers.

        :param stack: what is done once the call is over is added to it
        :param kept: what has to stay alive until the call is over is added to it
        :return: the scalars of ``self``, and what the context register is: the address of ``self``, or the
            bytes of a copy of it
        """
        instance = self._struct_in_memory(instance, metadata)
        passed = self._convert(kept, instance, metadata, False)
        if isinstance(instance, SwiftValue):
            return passed, self._lend(stack, instance)

        # A Python value is nowhere a mutating method could change it: the method is given a temporary.
        scalars = passed.type.lower(self.swift, passed.value)
        return abi.Raw(passed.type)(scalars), passed.type.pack_scalars(scalars)

    def _check_bound(self, instance: Any, generics: Sequence[Union[str, Metadata]]) -> None:
        """
        Refuse what ``bind()`` and ``generic()`` gave when the function has no use for it.

        :raise TypeError: an instance for a function that is not a member of a type, or types for a function
            that has no generic parameters
        """
        if instance is not None and not self.signature.is_member:
            raise abi.ArgumentError(f"{self.demangled} is not a member of a type: there is nothing to bind() it to")

        if generics and not self.signature.generic_parameter_counts:
            raise abi.ArgumentError(f"{self.demangled} has no generic parameters to give with generic()")

    def _returned_by_address(self, node: Node, metadata: Metadata) -> bool:
        """
        Whether a result is returned by address though the type at hand fits in registers: code written for
        a generic type returns that way what it cannot know the layout of.

        :param node: the type of the result as the signature writes it, generic parameters included
        :param metadata: the metadata of the type that is for this call
        """
        if node.kind == "DependentGenericParamType":
            return True

        if not _is_dependent_layout(node):
            return False

        # A generic struct or enum may still be laid out the same whatever its arguments are.
        return has_dependent_layout(self.swift, metadata) if node.kind in BOUND_GENERIC_KINDS else True


class BoundSwiftFunction(SwiftCallable):
    """A function with the instance it is called on, or the types of its generic parameters, already given."""

    def __init__(self, function: SwiftFunction, instance: Any, generics: tuple[Union[str, Metadata], ...] = ()) -> None:
        self.function = function
        self.instance = instance
        self.generics = generics

    def bind(self, instance: Any) -> "BoundSwiftFunction":
        return BoundSwiftFunction(self.function, instance, self.generics)

    def generic(self, *types: Union[str, Metadata]) -> "BoundSwiftFunction":
        return BoundSwiftFunction(self.function, self.instance, types)

    def _call_with(self, args: tuple[Any, ...], labelled: dict[str, Any]) -> Any:
        return self.function.invoke(args, labelled, self.instance, self.generics)

    def __repr__(self) -> str:
        return f"<bound {self.function!r}>"
