"""Naming a stripped build's own frames in an iOS profile (#616 item 4).

xctrace names an app's frames while it records, from the binary's symbol
table or, for a stripped build, from a dSYM that Spotlight has indexed.
Measured on Xcode 27.2 (an iOS 27.2 simulator and an iPhone 11):
- a Debug or plain Release build keeps its symbol table: every frame named;
- a stripped build (an archive's) with its dSYM indexed: every frame named
  (41 of 41) -- Xcode keeps archives where Spotlight indexes them;
- a stripped build whose dSYM is not indexed (downloaded, a CI artifact,
  anywhere Spotlight does not look): the app's frames are bare addresses;
- `xctrace symbolicate` on such a trace afterwards, given the dSYM, a
  directory of them, or neither, named 18 of its 48 app frames, and left the
  hottest (`UIApplicationDelegate.main()`, 2,014 samples) bare. `atos` with
  the same dSYM named all 48. (Xcode 27.3's release notes list that as fixed:
  "xctrace symbolicate would leave some symbols unresolved". Not measured.)

So quern names the bare ones itself, with `atos`: the dSYM is the one given
(`dsym_path`), or found by the binary's UUID in quern's build records or by
Spotlight (#614's lookup). The app's image -- its UUID and where it was
loaded -- is in each export's `<binary>` element.
"""

from __future__ import annotations

import asyncio
import html
import itertools
import re
from dataclasses import dataclass
from pathlib import Path

from server.builds import build_records, macho
from server.sources import symbolicate
from server.sources.symbolicate import Runner, SymbolFinder

#: How a launch path tells an app's own code from the system's: an app's
#: binary sits in its container on both platforms -- `.../data/Containers/...`
#: on a simulator, `/private/var/containers/...` on a device -- so the match
#: ignores case.
APP_CONTAINER = "/containers/bundle/application/"
#: Addresses per atos call: its argv, well under ARG_MAX.
ATOS_BATCH = 500
#: dSYMs looked at under a directory given as dsym_path, at most.
DSYMS_SEARCHED = 500

_BINARY = re.compile(r"<binary (?P<attrs>[^>]*)/?>")
_ATTR = re.compile(r'([\w-]+)="([^"]*)"')
#: `<frame id="4395" name="0x1008005ab" addr="..."><binary ref="835"/>`
_FRAME = re.compile(r'(?P<head><frame id="\d+" name=")(?P<name>0x[0-9a-fA-F]+)'
                    r'(?P<tail>"[^>]*>\s*<binary (?:id|ref)=")(?P<binary>\d+)"')
_HEX = re.compile(r"0x[0-9a-fA-F]+")
#: Any binary's bare frame as `show` prints it, for a trace whose app image
#: quern has not read yet.
_ANY_BARE = re.compile(r"0x[0-9a-fA-F]+ \([^()]+ \+0x[0-9a-fA-F]+\)")
#: An absolute path in a note, which the summary must not carry: a client key
#: reads it, and the path names the server's account (review).
_PATH = re.compile(r"(?<![\w.])/[^\s,;()]+")


@dataclass(frozen=True)
class AppImage:
    """The app's binary as one recording loaded it."""

    name: str
    uuid: str
    load: int

    def as_dict(self) -> dict:
        return {"binary": self.name, "uuid": self.uuid, "load_address": hex(self.load)}

    @classmethod
    def from_dict(cls, value: dict | None) -> AppImage | None:
        try:
            return cls(value["binary"], value["uuid"], int(value["load_address"], 16))
        except (TypeError, KeyError, ValueError):
            return None


def app_image(xml: str) -> tuple[AppImage | None, set[str]]:
    """The app's image in an xctrace export, and the ids its frames refer to
    it by. None when no binary in it is an installed app's."""
    image, ids = None, set()
    for m in _BINARY.finditer(xml):
        attrs = dict(_ATTR.findall(m.group("attrs")))
        if APP_CONTAINER not in attrs.get("path", "").lower() or "id" not in attrs:
            continue
        try:
            found = AppImage(attrs.get("name") or "?",
                             symbolicate.normalise_uuid(attrs.get("UUID", "")),
                             int(attrs.get("load-addr", ""), 16))
        except ValueError:
            continue
        if image is None:
            image = found
        if found == image:            # an extension's binary is another image
            ids.add(attrs["id"])
    return image, ids


def bare_in_xml(xml: str, ids: set[str]) -> set[int]:
    """The app's frames that xctrace could not name: their name is their address."""
    return {int(m.group("name"), 16) for m in _FRAME.finditer(xml) if m.group("binary") in ids}


def name_xml(xml: str, ids: set[str], names: dict[int, str]) -> str:
    def named(m: re.Match) -> str:
        name = names.get(int(m.group("name"), 16)) if m.group("binary") in ids else None
        if name is None:
            return m.group(0)
        return (f'{m.group("head")}{html.escape(name, quote=True)}{m.group("tail")}'
                f'{m.group("binary")}"')
    return _FRAME.sub(named, xml)


def _in_text(image: AppImage) -> re.Pattern:
    # `0x10222b0e4 (QuernProbeScene +0x1f0ff)`, as `show` and the stacks print one.
    return re.compile(rf"(?P<addr>0x[0-9a-fA-F]+) \({re.escape(image.name)} \+0x[0-9a-fA-F]+\)")


def bare_in_text(text: str, image: AppImage) -> set[int]:
    return {int(m.group("addr"), 16) for m in _in_text(image).finditer(text)}


def name_text(text: str, image: AppImage, names: dict[int, str]) -> str:
    def named(m: re.Match) -> str:
        name = names.get(int(m.group("addr"), 16))
        return m.group(0) if name is None else f"{name} ({image.name})"
    return _in_text(image).sub(named, text)


def has_bare_frames(text: str) -> bool:
    return _ANY_BARE.search(text) is not None


def shown_name(path: Path | str) -> str:
    """A dSYM's name, not where it is: `MyApp.app.dSYM`, or the file's name."""
    path = Path(path)
    return next((p for p in reversed(path.parts) if p.endswith(".dSYM")), path.name)


def _no_paths(text: str) -> str:
    return _PATH.sub(lambda m: shown_name(m.group(0)), text)


def is_bare(name: str | None) -> bool:
    return bool(name) and _HEX.fullmatch(name) is not None


def _dwarf_at(path: Path, uuid: str) -> tuple[Path | None, str]:
    """The DWARF for `uuid` at a path given: a dSYM, its DWARF file, or a
    directory with dSYMs under it."""
    if not path.exists():
        return None, f"dsym_path {path} does not exist"
    if path.is_file():
        m = macho.read(path)
        if m is not None and uuid in m.uuids.values():
            return path, ""
        return None, f"{path} is not the DWARF of this build (UUID {uuid})"
    if path.suffix == ".dSYM":
        inside = build_records.dwarf_for(path, {uuid})
        if inside:
            return path / inside, ""
        return None, f"{path} is a dSYM of another build, not of this one (UUID {uuid})"
    looked = 0
    for dsym in itertools.islice(path.rglob("*.dSYM"), DSYMS_SEARCHED):
        looked += 1
        inside = build_records.dwarf_for(dsym, {uuid})
        if inside:
            return dsym / inside, ""
    return None, (f"none of the {looked} dSYMs under {path} is this build's (UUID {uuid})"
                  if looked else f"{path} has no dSYM under it")


class Namer:
    """Names one image's bare addresses, finding its dSYM the first time."""

    def __init__(self, image: AppImage, finder: SymbolFinder | None,
                 dsym_path: str | None = None, run: Runner | None = None) -> None:
        self.image = image
        self.finder = finder
        self.dsym_path = dsym_path
        self._run = run
        self.dwarf: Path | None = None
        self.source: str | None = None
        self.note = ""
        self._located = False
        self._names: dict[int, str] = {}
        self._asked: set[int] = set()
        self._lock = asyncio.Lock()

    @property
    def run(self) -> Runner:
        return self._run or symbolicate._run

    async def _locate(self) -> None:
        self._located = True
        try:
            await self._look()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 -- the frames stay bare, and the note says why
            self.dwarf, self.source = None, None
            self.note = f"the dSYM could not be looked for: {type(e).__name__}: {e}"

    async def _look(self) -> None:
        if self.dsym_path:
            self.dwarf, self.note = await asyncio.to_thread(
                _dwarf_at, Path(self.dsym_path).expanduser(), self.image.uuid)
            self.source = "dsym_path" if self.dwarf else None
            return
        if self.finder is None:
            self.note = "no dSYM lookup on this server"
            return
        lookup = await self.finder.find(self.image.uuid)
        if lookup.found is not None:
            self.dwarf, self.source = lookup.found.dwarf, lookup.found.source
        else:
            self.note = lookup.note

    async def names(self, addresses: set[int]) -> dict[int, str]:
        """Names for those it can name; the others are left out."""
        async with self._lock:
            if not self._located:
                await self._locate()
            todo = sorted(addresses - self._asked)
            if self.dwarf is not None and todo:
                for start in range(0, len(todo), ATOS_BATCH):
                    await self._atos(todo[start:start + ATOS_BATCH])
            return {a: self._names[a] for a in addresses if a in self._names}

    async def _atos(self, wanted: list[int]) -> None:
        self._asked.update(wanted)
        argv = ["xcrun", "atos", "-o", str(self.dwarf), "-arch", "arm64",
                "-l", hex(self.image.load), *(hex(a) for a in wanted)]
        try:
            code, out, err = await self.run(argv)
        except (OSError, TimeoutError) as e:
            self.note = f"atos could not run: {type(e).__name__}: {e}"
            return
        lines = out.splitlines()
        if code != 0 or len(lines) != len(wanted):
            self.note = (f"atos exited {code}: {err.strip()[:160]}" if code != 0
                         else f"atos gave {len(lines)} lines for {len(wanted)} addresses")
            return
        for address, line in zip(wanted, lines, strict=True):
            parsed = symbolicate._parse(line)
            if parsed is not None:
                self._names[address] = parsed[0]

    def report(self, bare: set[int]) -> dict:
        """The summary's `symbols`: how many of the app's frames were bare,
        how many quern named, from which dSYM, and what to do about the rest."""
        named = sum(1 for a in bare if a in self._names)
        where = shown_name(self.dwarf) if self.dwarf else None
        out = {**self.image.as_dict(), "bare_frames": len(bare), "named": named,
               "dsym": where, "dsym_from": self.source}
        stripped = (f"The app's binary has no symbols (a stripped build) and xctrace found no "
                    f"dSYM for it while recording, so {len(bare)} of its frames were bare "
                    f"addresses")
        if named == len(bare):
            out["note"] = f"{stripped}: quern named them with atos, from {where}."
        elif named:
            out["note"] = (f"{stripped}: quern named {named} of them from {where}; atos "
                           f"could not name the rest" + (f" ({self.note})" if self.note else "")
                           + ".")
        elif self.dwarf is not None:
            # Found, and atos failed: not a dSYM to go looking for (review).
            out["note"] = (f"{stripped}: quern found their dSYM, {where}, but atos named none "
                           f"of them" + (f" ({self.note})" if self.note else "") + ".")
        else:
            why = f" ({self.note})" if self.note else ""
            out["note"] = (
                f"{stripped}, and quern found no dSYM to name them either{why}. Give "
                "query_profile the dSYM with dsym_path (the owner key) to name them in its "
                f"answers, or put the dSYM (UUID {self.image.uuid}) where Spotlight indexes it "
                "before the next recording: xctrace then names every frame itself (measured). "
                "`xctrace symbolicate` on this trace named only some on Xcode 27.2 (measured: 18 "
                "of 48); Xcode 27.3's release notes say that is fixed.")
        # Names only, never where on the server's Mac: the summary is served
        # to a client key that owns the profile (review).
        out["note"] = _no_paths(out["note"])
        return out
