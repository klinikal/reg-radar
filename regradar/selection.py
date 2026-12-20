"""What choosing a jurisdiction means - the one place that decides it.

A selection entry is one of:

    *            every regulator in the registry (the explicit "everything")
    <country>    that jurisdiction's own regulators plus those of its
                 ancestors in config/jurisdictions.yaml: `se` is Sweden's
                 regulators and the EU-wide bodies, never Malta or France;
                 `eu` is the EU-wide bodies only; `gb` has no ancestor
    <regulator>  one regulator by its registry id (`uk-fca`)

Never siblings, never descendants. Wanting several countries is listing them.
The old `<country>/*` form is gone: it is an error that says what to write.

Used by collection (config/modules.yaml, regradar.registry), the mirror scope
(regradar.mirror) and the source-health issue scope (scripts/source_health.py).
The read-side jurisdiction filter (mcpserver.queries) expands ancestors the
same way.

Every caller passes entries with where they came from, so a misspelt id fails
loudly: all bad values at once, each named as typed with its origin and the
nearest valid ids.
"""
import difflib
import logging

from regradar.taxonomy import Taxonomy

logger = logging.getLogger(__name__)

ALL = "*"

# Names people type that are not the registry's own. Small on purpose.
_ALIASES = {"uk": "gb", "great britain": "gb", "britain": "gb", "england": "gb",
            "sverige": "se", "deutschland": "de", "espana": "es", "españa": "es", "osterreich": "at"}

LIST_COMMAND = "reg-radar modules list --jurisdictions"


class SelectionError(ValueError):
    """One or more entries are not a regulator id, a jurisdiction id or `*`.
    The message is safe to show and names every bad value."""


def _candidates(regulators: list[dict], taxonomy: Taxonomy) -> dict[str, str]:
    """lower-case key -> id, over ids, names and regulator id suffixes."""
    keys: dict[str, str] = {}
    for j in taxonomy.jurisdiction_ids():
        keys[j.lower()] = j
        keys.setdefault(taxonomy.jurisdiction_name(j).lower(), j)
    for reg in regulators:
        keys[reg["id"].lower()] = reg["id"]
        for name in (reg.get("name"), reg.get("full_name")):
            if name:
                keys.setdefault(name.lower(), reg["id"])
        if "-" in reg["id"]:
            keys.setdefault(reg["id"].split("-", 1)[1].lower(), reg["id"])
    keys.update({a: i for a, i in _ALIASES.items() if i in taxonomy.jurisdiction_ids()})
    return keys


def suggest(value: str, regulators: list[dict], taxonomy: Taxonomy) -> list[str]:
    keys = _candidates(regulators, taxonomy)
    v = value.strip().lower()
    if v in keys:
        return [keys[v]]
    found: list[str] = []
    for match in difflib.get_close_matches(v, list(keys), n=6, cutoff=0.6):
        if keys[match] not in found:
            found.append(keys[match])
    return found[:3]


def classify(entry: str, regulator_ids: set, taxonomy: Taxonomy) -> str | None:
    """'all' | 'regulator' | 'jurisdiction', or None when unknown."""
    entry = entry.strip()
    if entry == ALL:
        return "all"
    if entry in regulator_ids:
        return "regulator"
    if entry.lower() in taxonomy.jurisdiction_ids():
        return "jurisdiction"
    return None


def validate(entries: list[tuple[str, str]], regulators: list[dict], taxonomy: Taxonomy) -> None:
    """entries: [(value, origin)], origin e.g. 'config/modules.yaml, entry 3'
    or 'the --jurisdiction flag'. Raises one SelectionError naming every bad
    value, so a user fixes them in one go."""
    ids = {r["id"] for r in regulators}
    lines, unmatched = [], False
    for value, origin in entries:
        if value.strip().endswith("/*") and classify(value.strip()[:-2], ids, taxonomy):
            base = value.strip()[:-2]
            lines.append(f"  {value!r} ({origin}): the `/*` form no longer exists. Write `{base}` (its own "
                         f"regulators plus those of its ancestors), list several countries, or `*` for everything.")
        elif classify(value, ids, taxonomy) is None:
            near = suggest(value, regulators, taxonomy)
            if near:
                lines.append(f"  {value!r} ({origin}): did you mean " + " or ".join(f"`{n}`" for n in near) + "?")
            else:
                unmatched = True
                lines.append(f"  {value!r} ({origin}): no close match.")
    if lines:
        text = "unknown selection value(s) - nothing was applied:\n" + "\n".join(lines)
        if unmatched:
            text += (f"\n  Jurisdiction ids: {', '.join(sorted(taxonomy.jurisdiction_ids()))}. "
                     f"`{LIST_COMMAND}` prints them with names.")
        raise SelectionError(text)


def jurisdiction_closure(entries: list[str], taxonomy: Taxonomy) -> set[str] | None:
    """The jurisdiction ids whose regulators `entries` select: each entry and
    its ancestors. None means no restriction (`*`). The one implementation
    behind collection, the mirror, profiles and the read tools' `jurisdictions`
    argument. Entries are assumed validated (see `validate`)."""
    ids: set[str] = set()
    for entry in entries:
        entry = entry.strip()
        if entry == ALL:
            return None
        j = entry.lower()
        ids.add(j)
        ids.update(taxonomy.ancestors(j))
    return ids


def reasons(reg: dict, entries: list, regulator_ids: set, taxonomy: Taxonomy) -> list[tuple[str, str]]:
    """[(entry, why)] for every entry that selects `reg`, in entry order. `why`
    is shown to the user: `named`, `jurisdiction se`, `ancestor of se`,
    `everything`."""
    own = (reg.get("jurisdiction") or "").lower()
    out = []
    for entry in entries:
        kind = classify(entry, regulator_ids, taxonomy)
        if kind == "all":
            out.append((entry, "everything"))
        elif kind == "regulator":
            if entry.strip() == reg["id"]:
                out.append((entry, "named"))
        elif kind == "jurisdiction":
            j = entry.strip().lower()
            if own == j:
                out.append((entry, f"jurisdiction {j}"))
            elif own in jurisdiction_closure([j], taxonomy):
                out.append((entry, f"ancestor of {j}"))
    return out


def select(regulators: list[dict], taxonomy: Taxonomy, include: list[tuple[str, str]],
           exclude: list[tuple[str, str]] = (), check_enabled: bool = False) -> dict[str, list]:
    """{regulator id: [(entry, why), ...]} for the selected regulators.
    `include`/`exclude` are [(value, origin)]; exclusions are regulator ids.
    Raises SelectionError (all bad values at once). Logs a warning for an
    entry that is valid but selects nothing - with check_enabled, also when
    every regulator it selects is registry-`enabled: false` (collection)."""
    validate(list(include) + list(exclude), regulators, taxonomy)
    ids = {r["id"] for r in regulators}
    bad = [f"  {v!r} ({o}): not a regulator id (exclusions name regulators)" for v, o in exclude if v not in ids]
    if bad:
        raise SelectionError("unknown exclusion(s) - nothing was applied:\n" + "\n".join(bad))
    excluded = {v for v, _ in exclude}
    entries = [v for v, _ in include]
    chosen: dict[str, list] = {}
    per_entry: dict[str, list[dict]] = {e: [] for e in entries}
    for reg in regulators:
        if reg["id"] in excluded:
            continue
        why = reasons(reg, entries, ids, taxonomy)
        if why:
            chosen[reg["id"]] = why
            for entry, _ in why:
                per_entry[entry].append(reg)
    for (value, origin) in include:
        # For a country the question is about its own regulators: the
        # ancestors' bodies come with every country and would hide an empty one.
        regs = [r for r in per_entry[value]
                if classify(value, ids, taxonomy) != "jurisdiction"
                or (r.get("jurisdiction") or "").lower() == value.strip().lower()]
        if not regs:
            logger.warning("%r (%s) is valid but selects no regulators of its own in the registry.", value, origin)
        elif check_enabled and not any(r.get("enabled", True) for r in regs):
            logger.warning("%r (%s) selects %d regulator(s), but every one is `enabled: false` in the registry, "
                           "so nothing will be collected for it.", value, origin, len(regs))
    return chosen
