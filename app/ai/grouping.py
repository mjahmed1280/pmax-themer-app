"""Smart grouping: cluster Search keywords into coherent themes (one asset group per theme).

The model only ASSIGNS keywords (by index) to labelled clusters; it never writes or rewrites
keywords, so nothing can be invented. Every answer is validated here and anything missing is
put in an "Other themes" cluster. Small clusters are pooled so we don't create dozens of
tiny asset groups.

Providers
  vertex : Gemini on Vertex AI in the deployment's own GCP project (runtime service account,
           no API key; needs roles/aiplatform.user + aiplatform.googleapis.com)
  mock   : deterministic word-frequency clustering for local runs and tests
"""
from __future__ import annotations

import json
import re
from collections import Counter

from app.ads.base import AdsError
from app.ads.themer import MAX_BUCKET, clean_keyword, clean_label

BATCH = 600              # keywords per model call
MIN_CLUSTER = 5          # clusters smaller than this are pooled into OTHER
OTHER = "Other themes"

SYSTEM = (
    "You group Google Ads search keywords into coherent search themes for Performance Max asset groups. "
    "Each keyword is given as '<id>|<keyword>'. Assign EVERY id to exactly one cluster. "
    "Cluster by user intent/topic (product, service, audience need), not by wording alone. "
    "Aim for clusters of about 8-25 keywords; avoid one-keyword clusters. "
    "Labels: 2-5 words, Title Case, descriptive (e.g. 'Home Loan Eligibility'), no brackets or numbering. "
    "Return only JSON. Never invent, alter or repeat keywords; use ids only."
)

SCHEMA = {
    "type": "OBJECT",
    "properties": {"clusters": {"type": "ARRAY", "items": {
        "type": "OBJECT",
        "properties": {"label": {"type": "STRING"}, "ids": {"type": "ARRAY", "items": {"type": "INTEGER"}}},
        "required": ["label", "ids"]}}},
    "required": ["clusters"],
}


class AiError(AdsError):
    """AI provider problem (shown to the user as a normal 400 message)."""


# ---------------------------------------------------------------- providers
class VertexGrouper:
    def __init__(self, project: str, location: str, model: str, timeout: int = 90):
        self.project, self.location, self.model, self.timeout = project, location, model, timeout
        self._session = None

    def _sess(self):
        if self._session is None:
            import google.auth
            from google.auth.transport.requests import AuthorizedSession
            creds, proj = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
            self.project = self.project or proj or ""
            if not self.project:
                raise AiError("AI is enabled but no GCP project could be determined (set AI_PROJECT).")
            self._session = AuthorizedSession(creds)
        return self._session

    def cluster(self, keywords: list[str]) -> list[dict]:
        sess = self._sess()
        host = "aiplatform.googleapis.com" if self.location == "global" else f"{self.location}-aiplatform.googleapis.com"
        url = (f"https://{host}/v1/projects/{self.project}/locations/{self.location}"
               f"/publishers/google/models/{self.model}:generateContent")
        body = {
            "systemInstruction": {"parts": [{"text": SYSTEM}]},
            "contents": [{"role": "user", "parts": [{"text": "\n".join(f"{i}|{k}" for i, k in enumerate(keywords))}]}],
            "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json",
                                 "responseSchema": SCHEMA, "maxOutputTokens": 32768},
        }
        try:
            r = sess.post(url, json=body, timeout=self.timeout)
        except Exception as e:                                   # network / auth
            raise AiError(f"AI service unreachable: {type(e).__name__}") from None
        if r.status_code != 200:
            hint = {403: " (grant the runtime service account roles/aiplatform.user and enable aiplatform.googleapis.com)",
                    404: " (model not available in this project/region - check AI_MODEL and AI_LOCATION)",
                    429: " (quota exceeded, try again shortly)"}.get(r.status_code, "")
            raise AiError(f"AI service returned HTTP {r.status_code}{hint}")
        try:
            text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
            return json.loads(text)["clusters"]
        except Exception:
            raise AiError("AI returned an unreadable answer; try again or use equal buckets.") from None


_STOP = {"the", "and", "for", "with", "near", "best", "online", "how", "what", "can", "get", "you", "your",
         "from", "that", "this", "are", "new", "buy", "free", "apply", "now"}


class MockGrouper:
    """Offline stand-in: group by each keyword's most frequent shared word."""

    def cluster(self, keywords: list[str]) -> list[dict]:
        toks = [[t for t in re.findall(r"[a-z0-9]+", k.lower()) if len(t) > 2 and t not in _STOP] for k in keywords]
        freq = Counter(t for ts in toks for t in set(ts))
        out: dict[str, list[int]] = {}
        for i, ts in enumerate(toks):
            best = max(ts, key=lambda t: (freq[t], t), default="misc")
            out.setdefault(best, []).append(i)
        return [{"label": f"{t.title()} Keywords", "ids": ids} for t, ids in out.items()]


def build_grouper(settings):
    if settings.ai_provider == "mock":
        return MockGrouper()
    return VertexGrouper(settings.ai_project, settings.ai_location, settings.ai_model)


# ------------------------------------------------------------------ service
def _dedupe(keywords: list[str]) -> list[str]:
    seen, out = set(), []
    for raw in keywords:
        k = clean_keyword(raw)
        if k and k.lower() not in seen:
            seen.add(k.lower())
            out.append(k)
    return out


def _sanitize(raw_clusters, n: int) -> list[tuple[str, list[int]]]:
    """Keep only valid, first-seen ids; unassigned ids become OTHER."""
    used: set[int] = set()
    out: list[tuple[str, list[int]]] = []
    for c in raw_clusters if isinstance(raw_clusters, list) else []:
        if not isinstance(c, dict):
            continue
        ids = []
        for i in c.get("ids") or []:
            if isinstance(i, int) and not isinstance(i, bool) and 0 <= i < n and i not in used:
                used.add(i)
                ids.append(i)
        if ids:
            out.append((clean_label(str(c.get("label", "")), OTHER), ids))
    rest = [i for i in range(n) if i not in used]
    if rest:
        out.append((OTHER, rest))
    return out


def group_keywords(grouper, keywords: list[str], bucket_size: int = MAX_BUCKET) -> dict:
    """-> {"groups":[{"label","keywords"}], "stats":{...}}"""
    kws = _dedupe(keywords)
    if not kws:
        raise AiError("No usable keywords to group")
    merged: dict[str, dict] = {}                 # casefolded label -> {"label", "keywords"}
    for start in range(0, len(kws), BATCH):
        batch = kws[start:start + BATCH]
        for label, ids in _sanitize(grouper.cluster(batch), len(batch)):
            slot = merged.setdefault(label.casefold(), {"label": label, "keywords": []})
            slot["keywords"].extend(batch[i] for i in ids)
    floor = min(MIN_CLUSTER, max(1, int(bucket_size or MAX_BUCKET)))
    groups, pool = [], []
    for g in merged.values():
        if len(g["keywords"]) < floor or g["label"].casefold() == OTHER.casefold():
            pool.extend(g["keywords"])
        else:
            groups.append(g)
    groups.sort(key=lambda g: -len(g["keywords"]))
    if pool:
        groups.append({"label": OTHER, "keywords": pool})
    return {"groups": groups,
            "stats": {"keywords": len(kws), "clusters": len(groups),
                      "pooled": len(pool), "calls": (len(kws) + BATCH - 1) // BATCH}}
