"""Structural-biology tools exposed to Claude via Bedrock Converse tool-use.

Each tool is a plain function returning a compact string (Claude reads the
string). Network calls use only the stdlib so the agent has no heavy deps
beyond boto3. Public, key-free APIs:

  - RCSB PDB        (data.rcsb.org / search.rcsb.org)
  - AlphaFold DB    (alphafold.ebi.ac.uk)
  - ChEMBL          (ebi.ac.uk/chembl)
  - PubMed E-utils  (eutils.ncbi.nlm.nih.gov)

TOOL_SPECS is the Bedrock `toolConfig.tools` payload; dispatch() runs a call.
"""

from __future__ import annotations

import json
import urllib.parse
import urllib.request

_UA = {"User-Agent": "scripps-hackathon-bio-voice-agent/0.1"}
_TIMEOUT = 15


def _get_json(url: str, data: bytes | None = None, headers: dict | None = None):
    req = urllib.request.Request(url, data=data, headers={**_UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
        return json.loads(resp.read().decode("utf-8"))


# ---------------------------------------------------------------- RCSB PDB ---
def get_structure_summary(pdb_id: str) -> str:
    pdb_id = pdb_id.strip().upper()
    try:
        e = _get_json(f"https://data.rcsb.org/rest/v1/core/entry/{pdb_id}")
    except Exception as exc:  # noqa: BLE001
        return f"Could not fetch PDB {pdb_id}: {exc}"
    info = e.get("rcsb_entry_info", {})
    out = {
        "pdb_id": pdb_id,
        "title": e.get("struct", {}).get("title"),
        "method": e.get("exptl", [{}])[0].get("method"),
        "resolution_A": info.get("resolution_combined"),
        "polymer_entities": info.get("deposited_polymer_entity_count"),
        "ligands": info.get("nonpolymer_bound_components"),
        "released": e.get("rcsb_accession_info", {}).get("initial_release_date"),
    }
    return json.dumps(out, default=str)


def search_pdb(query: str, limit: int = 5) -> str:
    body = {
        "query": {
            "type": "terminal",
            "service": "full_text",
            "parameters": {"value": query},
        },
        "return_type": "entry",
        "request_options": {"paginate": {"start": 0, "rows": int(limit)}},
    }
    url = "https://search.rcsb.org/rcsbsearch/v2/query"
    try:
        r = _get_json(url, data=json.dumps(body).encode(),
                      headers={"Content-Type": "application/json"})
    except Exception as exc:  # noqa: BLE001
        return f"PDB search failed: {exc}"
    ids = [hit["identifier"] for hit in r.get("result_set", [])]
    return json.dumps({"query": query, "total": r.get("total_count"), "pdb_ids": ids})


# ------------------------------------------------------------- AlphaFold DB ---
def get_alphafold(uniprot_id: str) -> str:
    uniprot_id = uniprot_id.strip().upper()
    try:
        r = _get_json(f"https://alphafold.ebi.ac.uk/api/prediction/{uniprot_id}")
    except Exception as exc:  # noqa: BLE001
        return f"No AlphaFold model for {uniprot_id}: {exc}"
    if not r:
        return f"No AlphaFold model found for {uniprot_id}."
    m = r[0]
    out = {
        "uniprot": m.get("uniprotAccession"),
        "gene": m.get("gene"),
        "organism": m.get("organismScientificName"),
        "description": m.get("uniprotDescription"),
        "model_url": m.get("pdbUrl"),
        "version": m.get("latestVersion"),
    }
    return json.dumps(out, default=str)


# -------------------------------------------------------------------- ChEMBL ---
def search_chembl(query: str, limit: int = 5) -> str:
    q = urllib.parse.quote(query)
    url = f"https://www.ebi.ac.uk/chembl/api/data/molecule/search?q={q}&format=json&limit={int(limit)}"
    try:
        r = _get_json(url)
    except Exception as exc:  # noqa: BLE001
        return f"ChEMBL search failed: {exc}"
    mols = []
    for m in r.get("molecules", [])[:limit]:
        props = m.get("molecule_properties") or {}
        mols.append({
            "chembl_id": m.get("molecule_chembl_id"),
            "name": m.get("pref_name"),
            "max_phase": m.get("max_phase"),
            "mw": props.get("full_mwt"),
            "formula": props.get("full_molformula"),
        })
    return json.dumps({"query": query, "molecules": mols}, default=str)


# -------------------------------------------------------------------- PubMed ---
def search_pubmed(query: str, limit: int = 5) -> str:
    base = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
    q = urllib.parse.quote(query)
    try:
        ids = _get_json(
            f"{base}/esearch.fcgi?db=pubmed&retmode=json&retmax={int(limit)}&term={q}"
        ).get("esearchresult", {}).get("idlist", [])
        if not ids:
            return json.dumps({"query": query, "articles": []})
        summ = _get_json(
            f"{base}/esummary.fcgi?db=pubmed&retmode=json&id={','.join(ids)}"
        ).get("result", {})
    except Exception as exc:  # noqa: BLE001
        return f"PubMed search failed: {exc}"
    arts = []
    for pid in ids:
        d = summ.get(pid, {})
        arts.append({
            "pmid": pid,
            "title": d.get("title"),
            "journal": d.get("fulljournalname") or d.get("source"),
            "year": (d.get("pubdate") or "")[:4],
        })
    return json.dumps({"query": query, "articles": arts}, default=str)


# ------------------------------------------------------ Bedrock tool config ---
def _spec(name, description, props, required):
    return {"toolSpec": {
        "name": name,
        "description": description,
        "inputSchema": {"json": {
            "type": "object", "properties": props, "required": required,
        }},
    }}

TOOL_SPECS = [
    _spec("search_pdb", "Full-text search the RCSB Protein Data Bank; returns matching PDB IDs.",
          {"query": {"type": "string", "description": "free-text search term, e.g. 'PQBP1 hexamer'"},
           "limit": {"type": "integer", "description": "max results (default 5)"}}, ["query"]),
    _spec("get_structure_summary", "Get title, experimental method, resolution, ligands for one PDB entry.",
          {"pdb_id": {"type": "string", "description": "4-character PDB id, e.g. 1UBQ"}}, ["pdb_id"]),
    _spec("get_alphafold", "Get the AlphaFold predicted-structure record for a UniProt accession.",
          {"uniprot_id": {"type": "string", "description": "UniProt accession, e.g. P0DTC2"}}, ["uniprot_id"]),
    _spec("search_chembl", "Search ChEMBL for compounds/drugs by name; returns ChEMBL IDs and properties.",
          {"query": {"type": "string", "description": "compound or drug name, e.g. imatinib"},
           "limit": {"type": "integer"}}, ["query"]),
    _spec("search_pubmed", "Search PubMed for recent literature; returns titles, journals, PMIDs.",
          {"query": {"type": "string", "description": "literature query"},
           "limit": {"type": "integer"}}, ["query"]),
]

_DISPATCH = {
    "search_pdb": search_pdb,
    "get_structure_summary": get_structure_summary,
    "get_alphafold": get_alphafold,
    "search_chembl": search_chembl,
    "search_pubmed": search_pubmed,
}


def dispatch(name: str, args: dict) -> str:
    fn = _DISPATCH.get(name)
    if fn is None:
        return f"Unknown tool: {name}"
    try:
        return fn(**args)
    except TypeError as exc:
        return f"Bad arguments for {name}: {exc}"
