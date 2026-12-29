# Artifact provenance

Prepare a private JSON file for a selected API response or other source artifact.
Use this exact shape, replacing only fields whose values are known:

```json
{
  "provider": "Example provider",
  "dataset": "Example source records",
  "dataset_version": "",
  "retrieved_at": null,
  "source_modified_at": null,
  "request": {
    "method": "GET",
    "parameters": {"id": "Record42", "format": "json"},
    "body_sha256": null,
    "summary": "Public record 42 in JSON representation"
  }
}
```

All fields are required. Use `null` for unknown timestamps, or actual UTC values
ending in `Z`; never substitute the time of registration for an unknown download
time. The store records registration time separately. Method is `GET`, `POST` or
`LOCAL`. `LOCAL` requires empty parameters and a null body hash. A non-null body
hash is the SHA-256 of an explicitly selected public request body, not the body
itself.

Only `id`, `accession`, `query`, `format`, `page`, `offset`, `limit`, `version` and
`dataset` are allowed parameter names. Values are deliberately selected public
strings, not copied request captures. Do not include tokens, cookies, headers,
email addresses, local paths, private queries or credentials. `--source-url`
accepts a public URL without user information, query or fragment. Preserve a
public query descriptor only when it belongs in the permitted metadata.

The artifact identifier is `source:<namespace>:<public-key>`, for example
`source:example:Record42-json`. Namespace uses lowercase ASCII letters, digits,
dots, underscores or hyphens. Include the representation in the key when it
distinguishes different source material. The identifier names an artifact
family; it does not prove chemical, biological or publication equivalence.

Select `--rights unknown`, `open-access` or `licensed` from the actual source.
Rights metadata is not permission to redistribute material. `--license` and
`--title` are optional. Multiple byte versions are retained; select a particular
one by its object SHA-256 at retrieval.
