---
name: scraper-schema-and-fields
description: "Use when specifying fields (target_fields, schema_text, or field_instructions), when asking what a site can provide, or when output came back missing fields. Input-layer precedence, validate-first discipline, the discovery ladder, and declared-unavailable vs missing."
---

# Schema and fields

How to specify fields, what the platform does with each layer, and how to
learn what a site can give before committing.

## (a) Three input layers and precedence

1. `target_fields` — a list of names whose ORDER is a contract: output
   key order follows it.
2. `schema_text` — validated server-side; derived fields become enforced
   targets, per-field `description`s become extraction instructions.
3. `field_instructions` — up to 100 entries of up to 300 characters each;
   overrides schema descriptions and persists across re-runs via the
   stored schema.

## (b) Validate first

`validate_schema` (pass `schema` or `schema_text` — exactly one) returns
`valid`, `derived_fields`, `detected_content_type`, and the FULL issue
list. Create-time `schema_invalid` returns only reduced issues — check
before creating, not after.

## (c) The discovery ladder

1. `check_site` — free: for a known host, the union of every field name
   ever learned. Prefer it before burning a discovery call.
2. `discover_fields` — expensive live render; treat it as scarce: the
   budget is per key, an empty list is a valid success, homepage URLs are
   rejected.
3. Ask the user.

## (d) Reading the outcome

`fields_unavailable` on a completed job is platform-DECLARED
unavailability — the site lacks the field; the job is still a success. Do
not chase the field with retries. A field that is empty but NOT declared
unavailable is a quality issue worth reporting.

## (e) Content types

The six registry content-type keys (`product`, `article`, `job_posting`,
`forum_thread`, `serp`, `page_content`) drive the core field vocabulary
and the output key. The wrong `content_type` means the wrong field
vocabulary.
