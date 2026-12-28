#!/usr/bin/env python3
"""Generate `src/flag_cleanup/cs_platform_members.json`.

The table says which type each member of a few .NET types gives, so that the
removal can tell the type of `DateTimeOffset.UtcNow` or `int.Parse(text)`. It is
read from .NET itself, because a hand-written list has mistakes nobody sees.

A member is in the table only if all its overloads give one type, the same in
every .NET version of `VERSIONS`, and that type is a C# keyword's, an array of
one, or in the table itself. An instance method comes with the parameters of its
overloads: an extension method of the same name is meant where none of them fits.

    python3 scripts/generate_cs_platform_members.py [--check]

Needs the .NET SDK of the newest version and the runtime of each. Stdlib only.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

VERSIONS = ("net8.0", "net10.0", "net11.0")
TABLE = Path(__file__).resolve().parent.parent / "src" / "flag_cleanup" / "cs_platform_members.json"
TYPES = (
    "System.DateTime", "System.DateTimeOffset", "System.DateOnly", "System.TimeOnly", "System.TimeSpan", "System.Guid",
    "System.String", "System.Int32", "System.Int64", "System.Int16", "System.Byte", "System.Decimal", "System.Double",
    "System.Boolean", "System.IO.Path", "System.Threading.Tasks.Task",
)
KEYWORDS = {
    "System.String": "string", "System.Boolean": "bool", "System.Char": "char", "System.Object": "object",
    "System.Byte": "byte", "System.SByte": "sbyte", "System.Int16": "short", "System.UInt16": "ushort",
    "System.Int32": "int", "System.UInt32": "uint", "System.Int64": "long", "System.UInt64": "ulong",
    "System.Single": "float", "System.Double": "double", "System.Decimal": "decimal", "System.Void": "void",
}

#: Prints one line for each public member: its type, name, kind, whether it is
#: static, what it gives, whether that may be null, and its parameters.
_PROGRAM = """
using System.Reflection;
var nulls = new NullabilityInfoContext();
foreach (var name in args)
{
    var type = Type.GetType(name, true)!;
    foreach (var m in type.GetMembers(BindingFlags.Public | BindingFlags.Static | BindingFlags.Instance))
    {
        if (m is MethodInfo { IsSpecialName: false } x)
            Row(x, "method", x.IsStatic, x.ReturnType, nulls.Create(x.ReturnParameter), x.IsGenericMethodDefinition, x.GetParameters());
        else if (m is PropertyInfo { GetMethod.IsPublic: true } p && p.GetIndexParameters().Length == 0)
            Row(p, "value", p.GetMethod!.IsStatic, p.PropertyType, nulls.Create(p), false, []);
        else if (m is FieldInfo f)
            Row(f, "value", f.IsStatic, f.FieldType, nulls.Create(f), false, []);
    }
    void Row(MemberInfo m, string kind, bool isStatic, Type gives, NullabilityInfo state, bool generic, ParameterInfo[] parameters) =>
        Console.WriteLine(string.Join("\\t", name, m.Name, kind, isStatic, gives, !gives.IsValueType && state.ReadState == NullabilityState.Nullable, generic,
            string.Join(";", parameters.Select(p => (p.IsDefined(typeof(ParamArrayAttribute)) ? "params " : p.IsOptional ? "= " : "") + p.ParameterType))));
}
"""
_PROJECT = """<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><OutputType>Exe</OutputType><TargetFrameworks>{versions}</TargetFrameworks>
<ImplicitUsings>enable</ImplicitUsings><Nullable>enable</Nullable></PropertyGroup></Project>
"""


def _spelled(name: str) -> str:
    """A type's full name as C# writes it where it has a keyword."""
    return re.sub(r"[\w.]+", lambda m: KEYWORDS.get(m[0], m[0]), name)


def _members(lines: list[str]) -> dict[tuple[str, str], tuple | None]:
    """Of one version: what each member of a type is, `None` where that isn't one thing."""
    rows: dict[tuple[str, str], list[list[str]]] = {}
    for line in lines:
        owner, name, *row = line.split("\t")
        rows.setdefault((owner, name), []).append(row)
    found: dict[tuple[str, str], tuple | None] = {}
    for key, overloads in rows.items():
        kinds, gives = {r[0] for r in overloads}, {_spelled(r[2]) for r in overloads}
        given = gives.pop()
        if len(kinds) != 1 or gives or given == "void" or given.removesuffix("[]") not in {*KEYWORDS.values(), *TYPES}:
            found[key] = None
            continue
        maybe = "?" if any(r[3] == "True" for r in overloads) else ""
        statics = any(r[1] == "True" for r in overloads)
        instance = [r for r in overloads if r[1] == "False"]
        takes = sorted("; ".join(_spelled(p) for p in r[5].split(";")) for r in instance if r[4] == "False")
        found[key] = kinds.pop(), given + maybe, statics, takes if instance else None
    return found


def generate() -> str:
    environment = {**os.environ, "DOTNET_NOLOGO": "1", "DOTNET_CLI_TELEMETRY_OPTOUT": "1", "DOTNET_CLI_UI_LANGUAGE": "en"}
    versions = []
    with tempfile.TemporaryDirectory() as folder:
        Path(folder, "members.csproj").write_text(_PROJECT.format(versions=";".join(VERSIONS)))
        Path(folder, "Program.cs").write_text(_PROGRAM)
        for version in VERSIONS:
            run = subprocess.run(["dotnet", "run", "-f", version, "--", *TYPES], cwd=folder, env=environment, capture_output=True, text=True)
            if run.returncode:
                raise SystemExit(f"{version}: {run.stdout}{run.stderr}")
            versions.append(_members([line for line in run.stdout.splitlines() if "\t" in line]))
    oldest, *others = versions
    table: dict[str, dict[str, dict]] = {name: {"static": {}, "static()": {}, "instance": {}, "instance()": {}} for name in TYPES}
    for (owner, name), member in sorted(oldest.items()):
        same = [v.get((owner, name)) for v in others]
        if member is None or any(o is None or o[:3] != member[:3] for o in same):
            continue
        kind, given, statics, takes = member
        call = "()" if kind == "method" else ""
        if statics:
            table[owner]["static" + call][name] = given
        if takes is not None:
            table[owner]["instance" + call][name] = [given, *takes] if call else given
    lines = []
    for owner, groups in table.items():
        members = [f'  "{group}": {{\n' + ",\n".join(f'   "{name}": {json.dumps(value)}' for name, value in found.items()) + "\n  }"
                   for group, found in groups.items() if found]
        lines.append(f' "{owner}": {{\n' + ",\n".join(members) + "\n }")
    return "{\n" + ",\n".join(lines) + "\n}\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--check", action="store_true", help="compare with the table instead of writing it")
    check = parser.parse_args().check
    text = generate()
    if not check:
        TABLE.write_text(text)
        return 0
    if TABLE.read_text() == text:
        return 0
    print(f"{TABLE.name} differs from what .NET says; run {Path(__file__).name}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
