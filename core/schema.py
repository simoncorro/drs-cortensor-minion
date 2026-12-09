"""Tiny payload validator: required fields, exact types, no empty values. Standard library only.

To adapt to a new track, edit PAYLOAD_SCHEMA (and core.guard.payload, which builds the body).
"""
import math
from dataclasses import dataclass


class SchemaError(ValueError):
    def __init__(self, problems):
        self.problems = list(problems)
        super().__init__("; ".join(self.problems))


@dataclass(frozen=True)
class Field:
    name: str
    types: tuple
    required: bool = True
    non_empty: bool = True  # text: not blank, list: not empty
    items: tuple = ()       # lists only: allowed item types; text items must not be blank


def _is_blank(value):
    return (isinstance(value, str) and not value.strip()) or (isinstance(value, (list, dict)) and not value)


def _type_problem(name, value, types):
    allowed = types
    ok = isinstance(value, allowed)
    if ok and isinstance(value, bool) and bool not in allowed:
        ok = False  # True is an int in Python, but never a number here
    if ok and isinstance(value, float) and not math.isfinite(value):
        ok = False
    if ok:
        return None
    wanted = "/".join(t.__name__ for t in types)
    return f"{name}: expected {wanted}, got {value!r}"


@dataclass(frozen=True)
class Schema:
    fields: tuple
    allow_extra: bool = False
    at_least_one_of: tuple = ()  # names of which at least one must carry content

    def validate(self, data):
        if not isinstance(data, dict):
            raise SchemaError([f"payload must be an object, got {type(data).__name__}"])
        problems = []
        for field in self.fields:
            if field.name not in data:
                if field.required:
                    problems.append(f"{field.name}: missing")
                continue
            value = data[field.name]
            problem = _type_problem(field.name, value, field.types)
            if problem:
                problems.append(problem)
                continue
            if field.non_empty and _is_blank(value):
                problems.append(f"{field.name}: is empty")
            if field.items and isinstance(value, list):
                for i, item in enumerate(value):
                    problem = _type_problem(f"{field.name}[{i}]", item, field.items)
                    if problem:
                        problems.append(problem)
                    elif _is_blank(item):
                        problems.append(f"{field.name}[{i}]: is empty")
        if not self.allow_extra:
            known = {f.name for f in self.fields}
            problems += [f"{key}: unknown field" for key in data if key not in known]
        if not problems and self.at_least_one_of and all(_is_blank(data.get(n)) or data.get(n) is None
                                                         for n in self.at_least_one_of):
            problems.append(f"nothing to send: all of {', '.join(self.at_least_one_of)} are empty")
        if problems:
            raise SchemaError(problems)


PAYLOAD_SCHEMA = Schema(
    fields=(Field("market", (str,)),
            Field("note", (str,), non_empty=False),
            Field("links", (list,), non_empty=False, items=(str,))),
    at_least_one_of=("note", "links"))
