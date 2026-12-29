#!/usr/bin/env python3
# Copyright 2026, Microsoft
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Write the client map `spi test --review` reads for one os-core-test version.

    uv run python scripts/test_client_map.py 1.2.1 [--jar PATH]

Reads the jar with `javap` (a JDK on PATH) from the local Maven repository
unless --jar names it, and writes src/spi/test_clients/os-core-test-<version>.json:
the verb and path of each public client method, and the disassembly of the
jar's base test classes and assertion helpers, which suites extend and call.
Read the facts in the written file against the jar before shipping it.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import zipfile
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
OUT = _REPO_ROOT / "src" / "spi" / "test_clients"
PACKAGE = "org.opengroup.osdu.core.test."
CLIENT_PACKAGE = PACKAGE + "client."
# The jar's classes a suite extends or calls for its checks.
HELPER_PACKAGES = ("base", "util")
_METHOD = re.compile(
    r"^  ((?:public|protected|private|static|final|abstract|synchronized|\s)*)"
    r"(.*?)\s*([\w$<>]+)\((.*)\)(?: throws .*)?;$"
)
_VERB = re.compile(r"Field org/apache/hc/core5/http/Method\.(\w+):")
_STRING = re.compile(r"// String (.*)$")
_CALL = re.compile(
    r"invoke(?:virtual|special|static|interface)\s+#\d+\s+// (?:Interface)?Method "
    r"([\w/$]+\.)?(\"?[\w<>$]+\"?):(\S+)"
)
_CONCAT = re.compile(r"InvokeDynamic #(\d+):makeConcatWithConstants")
_PATHLIKE = re.compile(r"^[\w%{}:./?=&\-$]*$")
_ROUTE = re.compile(r"^[a-z_][\w\-]*(?:[/:?{]|$)")
_NOISE = re.compile(
    r"^ +(LineNumberTable|LocalVariableTable|LocalVariableTypeTable|StackMapTable):$"
)
_NOISE_LINE = re.compile(r"^ +(line \d|Start|\d+ +\d+ |frame_type|offset_delta|locals|stack)")

FACTS = """- `BaseAcceptanceTests(userTypes, serviceTypes)` sets the default user to the first entry
  of `userTypes` and the default service to the first entry of `serviceTypes`.
  `send(path, method, ...)` without a user or service uses those defaults.
- Each client (`StorageClient`, `LegalTagsClient`, `EntitlementsClient`, ...) is built with a
  user type and sends every request with that user's token, except `getSwagger` and
  `getApiDocs`, which send no `Authorization` header: their caller is `none`.
- A user type `X` takes its token from the environment variable `X_TOKEN`
  (`UserTokens.tokenVariableName`): `PRIVILEGED_USER` reads `PRIVILEGED_USER_TOKEN`.
- Every request first gets `data-partition-id`, `content-type` and `correlation-id`, then
  `Authorization` for its user (not on those two), then each entry of the extra-headers map
  is applied with `setHeader`, so an extra header replaces the default of the same name, and
  an empty value is sent as an empty header, not left out.
- A client method that gets a status outside 2xx throws `ClientException`, which carries the
  status and the parsed error body (`code`, `reason`, `message`).
- `methods` gives the verb and path of each client method, relative to the service's base
  path.
"""


def javap(jar: Path, name: str, *options: str) -> str:
    ran = subprocess.run(
        ["javap", "-p", *options, "-cp", str(jar), name], capture_output=True, text=True, check=True
    )
    return ran.stdout


def _parse(text: str) -> dict[str, list[dict]]:
    recipes: dict[int, str] = {}
    body, _, bootstrap = text.partition("BootstrapMethods:")
    index = None
    for line in bootstrap.splitlines():
        if found := re.match(r"^  (\d+): #", line):
            index = int(found.group(1))
        elif (found := re.match(r"^      #\d+ (.*)$", line)) and index is not None:
            recipes.setdefault(index, found.group(1).replace("\\u0001", "{}"))
    methods: dict[str, list[dict]] = {}
    current: dict | None = None
    for line in body.splitlines():
        if (found := _METHOD.match(line)) and not line.startswith("   "):
            mods, returned, name, args = found.groups()
            current = {"mods": mods.split(), "name": name, "args": args, "returns": returned}
            current.update(verbs=[], strings=[], calls=[])
            methods.setdefault(name, []).append(current)
            continue
        if current is None:
            continue
        if found := _VERB.search(line):
            current["verbs"].append(found.group(1))
        if found := _STRING.search(line):
            current["strings"].append(found.group(1))
        if found := _CALL.search(line):
            current["calls"].append((found.group(1) or "", found.group(2).strip('"')))
        if (found := _CONCAT.search(line)) and int(found.group(1)) in recipes:
            current["strings"].append(recipes[int(found.group(1))])
    return methods


def _resolve(methods: dict, method: dict, seen: set[int]) -> tuple[list, list] | None:
    """The verbs and path strings a method sends, followed through calls within its class."""

    if id(method) in seen or len(seen) > 6:
        return None
    seen.add(id(method))
    verbs = list(method["verbs"])
    paths = [s for s in method["strings"] if _PATHLIKE.match(s) and not s.startswith("http")]
    if verbs and paths:
        return verbs, paths
    for owner, name in method["calls"]:
        for candidate in [] if owner else methods.get(name, []):
            found = None if candidate is method else _resolve(methods, candidate, seen)
            if found:
                return verbs or found[0], paths or found[1]
    return (verbs, paths) if verbs or paths else None


def _args(args: str) -> str:
    parts, depth, current = [], 0, ""
    for char in args:
        depth += (char == "<") - (char == ">")
        if char == "," and depth == 0:
            parts.append(current.strip())
            current = ""
        elif depth == 0 and char not in "<>":
            current += char
    parts += [current.strip()] if current.strip() else []
    return ", ".join(part.split(".")[-1] for part in parts)


def client_methods(jar: Path, clients: list[str]) -> list[dict]:
    rows = []
    for client in clients:
        methods = _parse(javap(jar, CLIENT_PACKAGE + client, "-v", "-constants"))
        for overloads in methods.values():
            for method in overloads:
                mods = method["mods"]
                if "public" not in mods or "static" in mods or method["name"] == client:
                    continue
                found = _resolve(methods, method, set())
                if not found or not found[0]:
                    continue
                strings = [
                    re.sub(r"%s|\{\}", "{}", s)
                    for s in found[1]
                    if re.search(r"[a-z]", s) and s.lower() != "content-type"
                ]
                routes = sorted(
                    (s for s in strings if _ROUTE.match(s)), key=lambda s: ("/" not in s, len(s))
                )
                verbs = sorted(set(found[0]))
                rows.append(
                    {
                        "client": client,
                        "method": method["name"],
                        "args": _args(method["args"]),
                        "verb": verbs[0] if len(verbs) == 1 else verbs,
                        "path": routes[0] if routes else None,
                    }
                )
    return rows


def _trimmed(text: str) -> str:
    kept, pool, table = [], False, False
    for line in text.splitlines():
        if line.startswith("Constant pool:"):
            pool = True
            continue
        if pool and line.startswith("{"):
            pool = False
        if pool:
            continue
        if _NOISE.match(line):
            table = True
            continue
        if table and _NOISE_LINE.match(line):
            continue
        table = False
        kept.append(line)
    return "\n".join(kept) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("version")
    parser.add_argument("--jar", type=Path)
    args = parser.parse_args()
    jar = args.jar or (
        Path.home()
        / ".m2/repository/org/opengroup/osdu/os-core-test"
        / args.version
        / f"os-core-test-{args.version}.jar"
    )
    with zipfile.ZipFile(jar) as archive:
        names = [n[:-6] for n in archive.namelist() if n.endswith(".class") and "$" not in n]
    prefix = PACKAGE.replace(".", "/")
    clients = sorted(
        n.rsplit("/", 1)[1]
        for n in names
        if n.startswith(prefix + "client/") and n.endswith("Client") and n.count("/") == 6
    )
    helpers = sorted(
        n for n in names if any(n.startswith(f"{prefix}{p}/") for p in HELPER_PACKAGES)
    )
    document = {
        "artifact": f"org.opengroup.osdu:os-core-test:{args.version}",
        "facts": FACTS,
        "methods": client_methods(jar, clients),
        "classes": {
            name.rsplit("/", 1)[1]: _trimmed(javap(jar, name.replace("/", "."), "-v", "-c"))
            for name in helpers
        },
    }
    OUT.mkdir(parents=True, exist_ok=True)
    out = OUT / f"os-core-test-{args.version}.json"
    out.write_text(json.dumps(document, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print(f"{out}: {len(document['methods'])} client methods, {len(document['classes'])} classes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
