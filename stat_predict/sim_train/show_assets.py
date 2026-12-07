"""Asset file list of a request path, resolved from the show spec (obm/shows/<show>.json + its meta specs), for
catalogue paths never requested on a real site (rust_sim ticket 05: sim-mode seqs draw the whole catalogue).

Idea: user 12-07 22:12 (read the show JSON instead of copying a sibling segment). Rules found by matching Dana's
logged fetch lists (asset_files.csv, 959 observed paths: 958 current lists and 958 next lists exact; the 1 miss is the
known log artefact of a previous request's late video):
  R0 the show JSON + every variant's icon + every layer's optionSelect icon + every option's icon;
  R1 every option's spec file of the requested variant (chosen or not);
  SEG the chosen option's segment files: seg_base_<a>_<b>.<seg_ext> per spec entity (or top-level segment_base);
  R2 images referenced inside the fetched non-video segment files (.af);
  R3 a 'source' layer of >= 2 real alternatives (no 'none' option) also fetches its DEFAULT option's segment files;
  R4 images referenced in the NEXT segment's .af files are fetched with the current request;
  R5 the variant's 'timelines' spec + icon;
  NEXT the chosen options' next-segment files (Alfu cache fill only), none on the show's last segment.
"""

import json
import re
from pathlib import Path

_IMG = re.compile(rb"assets/[\w/.-]+?\.(?:png|jpg|jpeg)")


class ShowAssets:
    """[Dishonest I/O] Resolves paths against asset roots (first root that has the file wins); caches file reads."""

    def __init__(self, roots: list[Path], show_seconds: dict[str, float]):
        self.roots = roots
        self.show_seconds = show_seconds
        self._json: dict[str, object] = {}
        self._imgs: dict[str, set[str]] = {}

    def find(self, rel: str) -> Path | None:
        for r in self.roots:
            if (r / rel).exists():
                return r / rel
        return None

    def size(self, res: str) -> int | None:
        p = self.find(res.lstrip("/"))
        return p.stat().st_size if p is not None else None

    def _load(self, rel: str):
        if rel not in self._json:
            p = self.find(rel)
            try:
                self._json[rel] = json.loads(p.read_text()) if p is not None else None
            except ValueError:
                self._json[rel] = None
        return self._json[rel]

    def seg_files(self, spec: str, a: int, b: int) -> list[str]:
        d = self._load(spec)
        if not isinstance(d, dict):
            return []
        out = [f"/{e['seg_base']}_{a}_{b}.{e['seg_ext']}" for e in d.get("entities", []) if "seg_base" in e]
        if "segment_base" in d:
            out.append(f"/{d['segment_base']}_{a}_{b}.{d['segment_ext']}")
        return out

    def images_in(self, files) -> set[str]:
        out: set[str] = set()
        for f in files:
            if f.endswith(".h264"):
                continue
            if f not in self._imgs:
                p = self.find(f.lstrip("/"))
                self._imgs[f] = {"/" + m.decode() for m in _IMG.findall(p.read_bytes())} if p is not None else set()
            out |= self._imgs[f]
        return out

    def resolve(self, path: str) -> tuple[set[str], set[str]]:
        """(own-segment resources, next-segment resources) of a request path (rules in the module doc)."""
        parts = path.split("/")  # '', offload, show, <show>, a, b, w, h, variant, style, n, layer|option ...
        show, a, b, var, style = parts[3], int(parts[4]), int(parts[5]), parts[8], parts[9]
        s = self._load(f"shows/{show}")
        if not isinstance(s, dict):
            raise FileNotFoundError(f"show spec shows/{show} not found in {self.roots}")
        own = {f"/shows/{show}"} | {"/" + v["icon"] for v in s["variants"] if v.get("icon")}
        v = next((v for v in s["variants"] if v["name"] == var and v.get("style", style) == style), None)
        if v is None:
            raise ValueError(f"{path}: variant {var}/{style} not in shows/{show}")
        chosen = dict(t.split("|", 1) for t in parts[11:])
        seg_len, cur, nxt = b - a, set(), set()
        has_next = b < self.show_seconds.get(show, float("inf"))
        for layer in v["layers"]:
            if layer.get("optionSelect", {}).get("icon"):
                own.add("/" + layer["optionSelect"]["icon"])
            opts = layer["options"]
            alternatives = layer["type"] == "source" and len(opts) > 1 and all(o["type"] != "none" for o in opts)
            for o in opts:
                if o.get("icon"):
                    own.add("/" + o["icon"])
                if not o.get("spec"):
                    continue
                own.add("/" + o["spec"])  # R1
                sel = o["name"] == chosen.get(layer["name"])
                if sel or (alternatives and o.get("default")):  # SEG + R3
                    cur.update(self.seg_files(o["spec"], a, b))
                if sel and has_next:
                    nxt.update(f for f in self.seg_files(o["spec"], b, b + seg_len) if self.find(f.lstrip("/")))
        for t in v.get("timelines", []):  # R5
            own.update("/" + t[k] for k in ("spec", "icon") if t.get(k))
        own |= cur | self.images_in(cur) | self.images_in(nxt)  # R2 + R4
        return own, nxt


def catalogue_paths(kinds: list[str], show_seconds: dict[str, float], seg_len: int = 10) -> list[str]:
    """[Honest] Every segment path of every request kind (/t_start/t_end/ placeholder), as the seq generator draws them."""
    out = []
    for k in kinds:
        show = re.search(r"/show/([^/]+)/", k).group(1)
        for s in range(int(show_seconds[show]) // seg_len):
            out.append(k.replace("/t_start/t_end/", f"/{s * seg_len}/{(s + 1) * seg_len}/", 1))
    return out
